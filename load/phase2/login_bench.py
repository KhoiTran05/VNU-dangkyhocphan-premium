#!/usr/bin/env python3
"""Đo trước và sau cải tiến đăng nhập (vách ngăn LoginGate) trên một máy Linux, ví dụ Kaggle CPU.

Dựng môi trường giống notebook pha 1 (PostgreSQL, backend và k6 chung một máy, -Xmx2g, giới hạn
tốc độ nâng rất cao), build backend ở hai phiên bản rồi chạy:

  profile  JFR trên bản trước trong kịch bản pha 1: phần CPU của Java nằm trong BCrypt
  S2       sức chứa đăng nhập: tải đến cố định từng mức (lượt/giây), mỗi lượt gửi một lần
  S3       bão đăng nhập: N sinh viên khác nhau đến đều, mỗi người thử lại tới khi có token
  S1       kịch bản pha 1 (load/k6/full_scenario.js) ở các mức VU, kiểm bất biến sau mỗi lần

Mỗi kịch bản chạy `reps` lần, đổi thứ tự phiên bản giữa các lần (A B, B A) để giảm ảnh hưởng của
máy thay đổi theo thời gian. Kết quả ghi dần vào `out/login_results/`; `report()` vẽ biểu đồ, viết
summary.md và đóng gói zip.

Dùng trong notebook (xem load/notebooks/loadtest_login_kaggle.ipynb) hoặc dòng lệnh:
  python load/phase2/login_bench.py --out /kaggle/working
"""
from __future__ import annotations

import argparse
import dataclasses
import gzip
import json
import os
import pathlib
import platform
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

try:
    import resource
except ImportError:  # Windows: script chỉ dành cho Linux, nhưng vẫn cho import để đọc kết quả
    resource = None


# --------------------------------------------------------------------------- cấu hình

def _variants():
    return [
        {"name": "truoc", "ref": "base", "env": {}, "label": "Trước (pha 1)"},
        {"name": "sau", "ref": "new", "env": {}, "label": "Sau: P = CPU-1, Q = 30, Retry-After thích ứng"},
        {"name": "sau-P2", "ref": "new", "env": {"LOGIN_MAX_CONCURRENT": "2"}, "label": "Sau: P = 2"},
        {"name": "sau-P4", "ref": "new", "env": {"LOGIN_MAX_CONCURRENT": "4"}, "label": "Sau: P = 4"},
        {"name": "sau-R1", "ref": "new", "env": {"LOGIN_RETRY_AFTER_MAX": "1"}, "label": "Sau: Retry-After cố định 1 s"},
    ]


@dataclass
class Config:
    repo_url: str = "https://github.com/KhoiTran05/VNU-dangkyhocphan-premium.git"
    new_ref: str = "feat/login-gate"
    base_ref: str = "11bbb13"            # main lúc bắt đầu pha 2: mã pha 1 sau refactor
    work: str = "/tmp/dkhp2"
    out: str = "/kaggle/working"
    students: int = 10000
    student_password: str = "LoadTest2026"
    k6_version: str = "0.54.0"
    java_opts: list = field(default_factory=lambda: ["-Xmx2g"])
    reps: int = 2
    variants: list = field(default_factory=_variants)
    warmup_seconds: int = 20
    idle_cpu_pct: float = 10.0
    # S2: sức chứa đăng nhập
    s2_rates: list = field(default_factory=lambda: [20, 40, 60, 80, 100])
    s2_duration: int = 60
    s2_variants: list = field(default_factory=lambda: ["truoc", "sau", "sau-P2", "sau-P4"])
    # S3: bão đăng nhập
    s3_students: int = 10000
    s3_rate: int = 100
    s3_deadline: int = 600
    s3_variants: list = field(default_factory=lambda: ["truoc", "sau", "sau-R1", "sau-P4"])
    # S1: kịch bản pha 1
    s1_vus: list = field(default_factory=lambda: [100, 300, 500, 1000])
    s1_variants: list = field(default_factory=lambda: ["truoc", "sau"])
    # profile JFR
    profile_vus: int = 500
    profile_variants: list = field(default_factory=lambda: ["truoc", "sau"])

    @classmethod
    def quick(cls, **kw):
        """Cấu hình rút gọn để chạy thử toàn bộ đường ống trong vài phút."""
        base = dict(students=2000, reps=1, warmup_seconds=5, s2_rates=[10, 40], s2_duration=15,
                    s2_variants=["truoc", "sau"], s3_students=600, s3_rate=60, s3_deadline=90, s3_variants=["truoc", "sau"],
                    s1_vus=[50], profile_vus=50, profile_variants=["truoc"])
        base.update(kw)
        return cls(**base)


class Context:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.work = pathlib.Path(cfg.work)
        self.src = self.work / "src"
        self.base = self.work / "base"
        self.out = pathlib.Path(cfg.out)
        self.results = self.out / "login_results"
        self.raw = self.work / "raw"
        self.logs = self.results / "logs"
        for d in (self.work, self.results, self.raw, self.logs, self.results / "charts"):
            d.mkdir(parents=True, exist_ok=True)
        self.owner_password = secrets.token_hex(12)
        self.api_password = secrets.token_hex(12)
        self.jwt_secret = secrets.token_urlsafe(48)
        self.base_url = "http://127.0.0.1:8080/api/v1"
        self.pg_env = {**os.environ, "PGHOST": "127.0.0.1", "PGPASSWORD": self.owner_password}
        self.jars: dict[str, pathlib.Path] = {}
        self.commits: dict[str, str] = {}
        self.meta: dict = {"config": dataclasses.asdict(cfg)}
        self.sampler: Sampler | None = None
        _raise_fd_limit()

    def variant(self, name):
        for v in self.cfg.variants:
            if v["name"] == name:
                return v
        raise KeyError(name)

    def save_meta(self):
        (self.results / "meta.json").write_text(json.dumps(self.meta, ensure_ascii=False, indent=2, default=str))


# --------------------------------------------------------------------------- tiện ích

def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def sh(cmd, check=True, env=None, cwd=None, show=False, timeout=None):
    r = subprocess.run(cmd, shell=True, executable="/bin/bash", text=True, capture_output=True,
                       env=env, cwd=cwd, timeout=timeout)
    if show:
        if r.stdout.strip():
            print(r.stdout[-3000:])
        if r.stderr.strip():
            print(r.stderr[-1500:])
    if check and r.returncode:
        raise RuntimeError(f"Lệnh lỗi ({r.returncode}): {cmd}\n{r.stdout[-1500:]}\n{r.stderr[-1500:]}")
    return r


def _raise_fd_limit():
    # 10 000 VU của k6 giữ tới 10 000 kết nối; giới hạn mặc định 1024 file sẽ làm k6 lỗi.
    if resource is None:
        return
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    target = hard if hard != resource.RLIM_INFINITY else 1_048_576
    target = min(target, 1_048_576)
    if soft < target:
        resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))


def _pct(values, q):
    import numpy as np
    return float(np.percentile(values, q)) if len(values) else float("nan")


# --------------------------------------------------------------------------- chuẩn bị

def install_tools(ctx: Context):
    log("Cài JDK 17, PostgreSQL, k6 (giống notebook pha 1)")
    sh("apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "
       "openjdk-17-jdk-headless postgresql postgresql-contrib unzip curl git > /dev/null")
    if not shutil.which("k6"):
        v = ctx.cfg.k6_version
        url = f"https://github.com/grafana/k6/releases/download/v{v}/k6-v{v}-linux-amd64.tar.gz"
        sh(f"curl -sL {url} | tar xz -C /tmp && mv /tmp/k6-v{v}-linux-amd64/k6 /usr/local/bin/k6")
    missing = []
    for mod in ("psutil", "pandas", "matplotlib"):
        try:
            __import__(mod)
        except ImportError:
            missing.append(mod)
    if missing:
        sh(f"{sys.executable} -m pip install -q {' '.join(missing)}")


def prepare_sources(ctx: Context):
    """Clone repo (nếu chưa có), checkout bản sau ở src/, bản trước ở base/, build cả hai jar."""
    cfg = ctx.cfg
    if not (ctx.src / ".git").exists():
        sh(f"git clone -q {cfg.repo_url} {ctx.src}")
    sh(f"git -C {ctx.src} fetch -q origin")
    sh(f"git -C {ctx.src} checkout -q {cfg.new_ref}")
    sh(f"git -C {ctx.src} pull -q --ff-only origin {cfg.new_ref}", check=False)
    if ctx.base.exists():
        sh(f"git -C {ctx.src} worktree remove --force {ctx.base}", check=False)
        shutil.rmtree(ctx.base, ignore_errors=True)
    sh(f"git -C {ctx.src} worktree prune && git -C {ctx.src} worktree add -q --detach {ctx.base} {cfg.base_ref}")
    for name, d in (("new", ctx.src), ("base", ctx.base)):
        sh(r"sed -i 's/\r$//' mvnw docker/initdb/*.sh; sed -i '1s/^\xef\xbb\xbf//' load/k6/accounts.json", cwd=d)
        ctx.commits[name] = sh("git rev-parse --short HEAD", cwd=d).stdout.strip()
        log(f"Build {name} @ {ctx.commits[name]}")
        sh("sh ./mvnw -B -ntp -q -DskipTests package", cwd=d)
        ctx.jars[name] = next((d / "target").glob("course-registration-*.jar"))
    ctx.meta["commits"] = ctx.commits
    ctx.save_meta()
    log(f"Bản trước {ctx.commits['base']}, bản sau {ctx.commits['new']}")


def setup_db(ctx: Context):
    """Giống cell 4 của notebook pha 1: schema, tài khoản API quyền tối thiểu, dữ liệu mẫu."""
    log(f"Dựng PostgreSQL, nạp {ctx.cfg.students} sinh viên")
    sh("service postgresql start && sleep 3")
    role = pathlib.Path("/tmp/role.sql")
    role.write_text(f"DROP DATABASE IF EXISTS dkhp; DROP ROLE IF EXISTS dkhp_api; DROP ROLE IF EXISTS dkhp_app;\n"
                    f"CREATE ROLE dkhp_app LOGIN SUPERUSER PASSWORD '{ctx.owner_password}';\n")
    os.chmod(role, 0o644)
    sh("su postgres -c 'psql -q -f /tmp/role.sql' && su postgres -c 'createdb -O dkhp_app dkhp'")
    role.unlink()
    initdb = ctx.src / "docker" / "initdb"
    for f in sorted(initdb.glob("*.sql")):
        sh(f"psql -U dkhp_app -d dkhp -v ON_ERROR_STOP=1 -q -f {f.relative_to(ctx.src)}", env=ctx.pg_env, cwd=ctx.src)
    role_env = {**ctx.pg_env, "POSTGRES_USER": "dkhp_app", "POSTGRES_DB": "dkhp",
                "DB_USER": "dkhp_api", "DB_PASSWORD": ctx.api_password}
    for f in sorted(initdb.glob("*.sh")):
        sh(f"sh {f.relative_to(ctx.src)}", env=role_env, cwd=ctx.src)
    sh(f"psql -U dkhp_app -d dkhp -v ON_ERROR_STOP=1 -q -v pw='{ctx.cfg.student_password}' "
       f"-v students={ctx.cfg.students} -v period_status=OPEN -f docker/seed/seed_dev.sql", env=ctx.pg_env, cwd=ctx.src)
    n = sh("psql -U dkhp_app -d dkhp -Atc \"SELECT count(*) FROM account WHERE role='STUDENT'\"", env=ctx.pg_env).stdout.strip()
    ctx.meta["students_in_db"] = int(n)
    ctx.save_meta()


def hardware(ctx: Context):
    info = {"platform": platform.platform(), "python": sys.version.split()[0], "cpu_count": os.cpu_count()}
    lscpu = sh("lscpu", check=False).stdout
    (ctx.results / "lscpu.txt").write_text(lscpu)
    for key in ("Model name", "Thread(s) per core", "Core(s) per socket", "Socket(s)", "CPU MHz", "CPU max MHz", "L3 cache"):
        m = re.search(rf"^{re.escape(key)}:\s*(.+)$", lscpu, re.M)
        if m:
            info[key] = m.group(1).strip()
    info["mem_total_mb"] = int(sh("awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo", check=False).stdout.strip() or 0)
    info["java"] = sh("java -version 2>&1 | head -1", check=False).stdout.strip()
    info["postgres"] = sh("psql --version", check=False).stdout.strip()
    info["k6"] = sh("k6 version", check=False).stdout.strip()
    info["ulimit_n"] = resource.getrlimit(resource.RLIMIT_NOFILE)[0] if resource else None
    ctx.meta["hardware"] = info
    ctx.save_meta()
    for k, v in info.items():
        print(f"{k:>20}: {v}")
    return info


def bcrypt_bench(ctx: Context, seconds=5):
    """Chạy load/phase2/BcryptBench.java với spring-security-crypto lấy từ jar của backend."""
    lib = ctx.work / "lib"
    lib.mkdir(exist_ok=True)
    sh(f"unzip -o -j -q {ctx.jars['new']} 'BOOT-INF/lib/spring-security-crypto-*.jar' -d {lib}")
    jar = next(lib.glob("spring-security-crypto-*.jar"))
    r = sh(f"java -cp {jar} {ctx.src}/load/phase2/BcryptBench.java {seconds}", timeout=900)
    rows = [json.loads(line) for line in r.stdout.splitlines() if line.startswith("{")]
    (ctx.results / "bcrypt_bench.json").write_text(json.dumps(rows, indent=2))
    for row in rows:
        print(row)
    ctx.meta["bcrypt"] = rows
    ctx.save_meta()
    return rows


# --------------------------------------------------------------------------- backend và lấy mẫu

class Sampler(threading.Thread):
    """Mỗi giây ghi CPU (% của một lõi) và RAM của Java, PostgreSQL (tổng các tiến trình), k6 và toàn máy."""

    def __init__(self):
        super().__init__(daemon=True)
        import psutil
        self.psutil = psutil
        self.rows = []
        self.java_pid = None
        self.stop_event = threading.Event()
        self._procs = {}

    def _cpu(self, names):
        cpu, rss = 0.0, 0.0
        for p in self.psutil.process_iter(["name"]):
            try:
                if p.info["name"] in names or (self.java_pid and p.pid == self.java_pid and "java" in names):
                    key = p.pid
                    if key not in self._procs:
                        self._procs[key] = p
                        p.cpu_percent(None)
                        continue
                    cpu += self._procs[key].cpu_percent(None)
                    rss += self._procs[key].memory_info().rss
            except (self.psutil.NoSuchProcess, self.psutil.AccessDenied):
                self._procs.pop(p.pid, None)
        return cpu, rss / 1e6

    def run(self):
        ps = self.psutil
        ps.cpu_percent(None)
        while not self.stop_event.wait(1.0):
            java = self._cpu({"java"})
            pg = self._cpu({"postgres"})
            k6 = self._cpu({"k6"})
            self.rows.append({"t": time.time(), "sys_cpu": ps.cpu_percent(None),
                              "java_cpu": java[0], "java_rss_mb": java[1],
                              "pg_cpu": pg[0], "pg_rss_mb": pg[1], "k6_cpu": k6[0], "k6_rss_mb": k6[1]})

    def window(self, t0, t1):
        rows = [r for r in self.rows if t0 <= r["t"] <= t1]
        if not rows:
            return {}
        out = {}
        for k in ("sys_cpu", "java_cpu", "pg_cpu", "k6_cpu"):
            out[f"{k}_avg"] = round(sum(r[k] for r in rows) / len(rows), 1)
        for k in ("java_cpu", "k6_cpu", "java_rss_mb", "pg_rss_mb", "k6_rss_mb"):
            out[f"{k}_max"] = round(max(r[k] for r in rows), 1)
        return out


def ensure_sampler(ctx: Context):
    if ctx.sampler is None or not ctx.sampler.is_alive():
        ctx.sampler = Sampler()
        ctx.sampler.start()
    return ctx.sampler


def _http(ctx, method, path, body=None, timeout=10):
    req = urllib.request.Request(ctx.base_url + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json"})
    try:
        r = urllib.request.urlopen(req, timeout=timeout)
        return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


class Backend:
    def __init__(self, ctx: Context, variant: dict, tag: str):
        self.ctx, self.variant, self.tag = ctx, variant, tag
        self.jar = ctx.jars[variant["ref"]]
        self.log_path = ctx.logs / f"app_{tag}.log"
        self.proc = None
        self.gate = None

    def start(self):
        ctx = self.ctx
        env = {**os.environ,
               "DB_URL": "jdbc:postgresql://127.0.0.1:5432/dkhp", "DB_USER": "dkhp_api", "DB_PASSWORD": ctx.api_password,
               "JWT_SECRET": ctx.jwt_secret, "SERVER_ADDRESS": "127.0.0.1", "HEALTH_ALLOWED_IPS": "127.0.0.1,::1",
               "RATE_LIMIT_IP": "100000000", "RATE_LIMIT_ACCOUNT": "100000000", "RATE_LIMIT_LOGIN": "100000000",
               **self.variant["env"]}
        self._log = open(self.log_path, "w")
        self.proc = subprocess.Popen(["java", *ctx.cfg.java_opts, "-jar", str(self.jar)], env=env,
                                     stdout=self._log, stderr=subprocess.STDOUT, start_new_session=True)
        for _ in range(120):
            if self.proc.poll() is not None:
                raise RuntimeError(f"Backend dừng sớm, xem {self.log_path}")
            try:
                if _http(ctx, "GET", "/health", timeout=2)[0] == 200:
                    break
            except Exception:
                pass
            time.sleep(1.5)
        else:
            raise RuntimeError(f"Backend không lên, xem {self.log_path}")
        status, body = _http(ctx, "POST", "/auth/login", {"code": "SV00001", "password": ctx.cfg.student_password})
        assert status == 200, (status, body)
        m = re.search(r"login-gate enabled=(\w+) maxConcurrent=(\d+) maxWaiting=(\d+) maxWaitMs=(\d+) retryAfter=(\d+)\.\.(\d+)",
                      self.log_path.read_text())
        self.gate = {"enabled": m.group(1) == "true", "max_concurrent": int(m.group(2)), "max_waiting": int(m.group(3)),
                     "max_wait_ms": int(m.group(4)), "retry_after": f"{m.group(5)}..{m.group(6)}"} if m else None
        ensure_sampler(ctx).java_pid = self.proc.pid
        log(f"Backend {self.variant['name']} ({self.tag}) sẵn sàng, pid {self.proc.pid}, vách ngăn: {self.gate}")
        return self

    def log_offset(self):
        self._log.flush()
        return self.log_path.stat().st_size

    def server_logins(self, offset):
        """Đếm các dòng log request POST theo status từ vị trí offset (chỉ có đăng nhập trong S2/S3)."""
        self._log.flush()
        counts, api_ms = {}, []
        with open(self.log_path, "rb") as f:
            f.seek(offset)
            for line in f.read().decode("utf-8", "replace").splitlines():
                m = re.search(r"method=POST status=(\d+) apiMs=(\d+)", line)
                if m:
                    counts[m.group(1)] = counts.get(m.group(1), 0) + 1
                    if m.group(1) == "200":
                        api_ms.append(int(m.group(2)))
        return counts, api_ms

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        if getattr(self, "_log", None):
            self._log.close()
        with open(self.log_path, "rb") as src, gzip.open(str(self.log_path) + ".gz", "wb") as dst:
            shutil.copyfileobj(src, dst)
        self.log_path.unlink()


def wait_idle(ctx: Context, backend: Backend, limit=300):
    """Chờ Java xử lý hết phần tồn đọng: CPU Java dưới ngưỡng 3 giây liên tiếp."""
    import psutil
    p = psutil.Process(backend.proc.pid)
    p.cpu_percent(None)
    t0, calm = time.time(), 0
    while time.time() - t0 < limit:
        calm = calm + 1 if p.cpu_percent(1.0) < ctx.cfg.idle_cpu_pct else 0
        if calm >= 3:
            break
    return round(time.time() - t0 - 3, 1)


def run_k6(ctx: Context, script: str, env: dict, tag: str, timeout=3600, raw=True):
    out_csv = ctx.raw / f"{tag}.csv.gz"
    summary = ctx.raw / f"{tag}_summary.json"
    args = " ".join(f"-e {k}={v}" for k, v in {"BASE_URL": ctx.base_url, "STUDENT_PASSWORD": ctx.cfg.student_password, **env}.items())
    cmd = (f"k6 run --quiet --no-color {args} --summary-trend-stats 'avg,med,p(95),p(99),max' "
           f"--summary-export {summary} {'--out csv=' + str(out_csv) if raw else ''} {script}")
    t0 = time.time()
    r = subprocess.run(cmd, shell=True, executable="/bin/bash", cwd=ctx.src, text=True, capture_output=True, timeout=timeout)
    t1 = time.time()
    (ctx.logs / f"k6_{tag}.txt").write_text(r.stdout[-20000:] + "\n" + r.stderr[-20000:])
    if r.returncode not in (0, 99):   # 99: vượt ngưỡng của script, vẫn có số liệu
        raise RuntimeError(f"k6 lỗi {r.returncode}: {r.stderr[-2000:]}")
    return {"csv": out_csv if raw else None, "summary": summary, "t0": t0, "t1": t1, "rc": r.returncode}


def warmup(ctx: Context, backend: Backend):
    if ctx.cfg.warmup_seconds > 0:
        run_k6(ctx, "load/k6/login_capacity.js", {"RATE": 10, "DURATION": f"{ctx.cfg.warmup_seconds}s",
                                                   "STUDENTS": ctx.cfg.students}, f"warmup_{backend.tag}", raw=False)
        wait_idle(ctx, backend)


def reset_enrollments(ctx: Context):
    sh('psql -U dkhp_app -d dkhp -q -c "TRUNCATE enrollment, idempotency_record RESTART IDENTITY; '
       'UPDATE section SET enrolled_count = 0"', env=ctx.pg_env)


def invariants(ctx: Context):
    r = sh("psql -U dkhp_app -d dkhp -f docker/verify/invariants.sql", env=ctx.pg_env, cwd=ctx.src, check=False)
    rows = [int(x) for x in re.findall(r"\((\d+) rows?\)", r.stdout)]
    return "PASS" if len(rows) == 7 and sum(rows) == 0 else f"FAIL {rows}"


def _order(names, rep):
    return list(names) if rep % 2 == 1 else list(reversed(names))


# --------------------------------------------------------------------------- đọc kết quả k6

def read_k6(path, metrics):
    import pandas as pd
    cols = ["metric_name", "timestamp", "metric_value", "status", "name", "method"]
    parts = []
    for chunk in pd.read_csv(path, usecols=cols, chunksize=500_000, low_memory=False):
        parts.append(chunk[chunk.metric_name.isin(metrics)])
    df = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame(columns=cols)
    df["status"] = pd.to_numeric(df["status"], errors="coerce").fillna(0).astype(int)
    return df


def _counter(df, name):
    return int(df.loc[df.metric_name == name, "metric_value"].sum())


def _gauge_max(df, name):
    v = df.loc[df.metric_name == name, "metric_value"]
    return int(v.max()) if len(v) else 0


def _lat(values):
    return {"p50": round(_pct(values, 50)), "p95": round(_pct(values, 95)), "p99": round(_pct(values, 99)),
            "max": round(float(max(values))) if len(values) else float("nan")}


# --------------------------------------------------------------------------- profile JFR

def _jdk_tool(name):
    java = shutil.which("java")
    cand = pathlib.Path(os.path.realpath(java)).parent / name if java else None
    return str(cand) if cand and cand.exists() else shutil.which(name)


def profile(ctx: Context):
    """JFR trong kịch bản pha 1 ở profile_vus VU: phần mẫu CPU của Java có BCrypt trong ngăn xếp."""
    jcmd, jfr = _jdk_tool("jcmd"), _jdk_tool("jfr")
    if not jcmd or not jfr:
        log("Không có jcmd/jfr, bỏ qua profile")
        return []
    rows = []
    for name in ctx.cfg.profile_variants:
        v = ctx.variant(name)
        be = Backend(ctx, v, f"profile_{name}").start()
        try:
            warmup(ctx, be)
            reset_enrollments(ctx)
            rec = ctx.raw / f"profile_{name}.jfr"
            sh(f"{jcmd} {be.proc.pid} JFR.start name=p settings=profile filename={rec}")
            run_k6(ctx, "load/k6/full_scenario.js", {"VUS": ctx.cfg.profile_vus}, f"profile_{name}", raw=False)
            sh(f"{jcmd} {be.proc.pid} JFR.stop name=p")
            wait_idle(ctx, be)
        finally:
            be.stop()
        r = subprocess.run([jfr, "print", "--json", "--events", "jdk.ExecutionSample", str(rec)],
                           capture_output=True, text=True)
        events = json.loads(r.stdout)["recording"]["events"]
        total, bcrypt, tops = 0, 0, {}
        for e in events:
            frames = e["values"]["stackTrace"]["frames"]
            if not frames:
                continue
            total += 1
            names = [f["method"]["type"]["name"] for f in frames]
            if any("BCrypt" in n for n in names):
                bcrypt += 1
            top = frames[0]["method"]
            key = f"{top['type']['name']}.{top['name']}"
            tops[key] = tops.get(key, 0) + 1
        top10 = sorted(tops.items(), key=lambda kv: -kv[1])[:10]
        row = {"variant": name, "vus": ctx.cfg.profile_vus, "samples": total, "bcrypt_samples": bcrypt,
               "bcrypt_share_pct": round(100 * bcrypt / total, 1) if total else None,
               "top_frames": [{"frame": k, "pct": round(100 * c / total, 1)} for k, c in top10]}
        rows.append(row)
        log(f"Profile {name}: {bcrypt}/{total} mẫu CPU Java có BCrypt ({row['bcrypt_share_pct']} %)")
    (ctx.results / "profile.json").write_text(json.dumps(rows, ensure_ascii=False, indent=2))
    return rows


# --------------------------------------------------------------------------- S2 sức chứa đăng nhập

S2_METRICS = {"http_req_duration", "login_ok", "login_busy", "login_timeout", "login_error", "dropped_iterations", "vus"}


def analyze_s2(path, duration):
    df = read_k6(path, S2_METRICS)
    req = df[df.metric_name == "http_req_duration"]
    ok = req[req.status == 200].metric_value.to_numpy()
    n = len(req)
    row = {"requests": n, "ok": _counter(df, "login_ok"), "busy": _counter(df, "login_busy"),
           "timeout": _counter(df, "login_timeout"), "error": _counter(df, "login_error"),
           "dropped": _counter(df, "dropped_iterations"),
           "vus_max": _gauge_max(df, "vus")}
    row["ok_per_s"] = round(row["ok"] / duration, 1)
    row["busy_pct"] = round(100 * row["busy"] / n, 1) if n else 0.0
    row["fail_pct"] = round(100 * (row["timeout"] + row["error"]) / n, 2) if n else 0.0
    row.update({f"ok_{k}_ms": v for k, v in _lat(ok).items()})
    row["all_p95_ms"] = round(_pct(req.metric_value.to_numpy(), 95)) if n else float("nan")
    return row


def scenario_s2(ctx: Context):
    import pandas as pd
    cfg = ctx.cfg
    rows = []
    out = ctx.results / "s2_login_capacity.csv"
    for rep in range(1, cfg.reps + 1):
        for name in _order(cfg.s2_variants, rep):
            v = ctx.variant(name)
            be = Backend(ctx, v, f"s2_{name}_r{rep}").start()
            try:
                warmup(ctx, be)
                for rate in cfg.s2_rates:
                    tag = f"s2_{name}_r{rep}_{rate}"
                    r = run_k6(ctx, "load/k6/login_capacity.js",
                               {"RATE": rate, "DURATION": f"{cfg.s2_duration}s", "STUDENTS": cfg.students}, tag)
                    drain = wait_idle(ctx, be)
                    row = {"variant": name, "rep": rep, "rate": rate, "duration_s": cfg.s2_duration,
                           "gate": json.dumps(be.gate) if be.gate else "", **analyze_s2(r["csv"], cfg.s2_duration),
                           "drain_s": drain, **ctx.sampler.window(r["t0"], r["t1"])}
                    rows.append(row)
                    pd.DataFrame(rows).to_csv(out, index=False)
                    log(f"S2 {name:>7} r{rep} {rate:>4}/s: OK {row['ok_per_s']:>6}/s  p95 OK {row['ok_p95_ms']:>7} ms  "
                        f"bận {row['busy_pct']:>5} %  hỏng {row['fail_pct']:>5} %  Java {row.get('java_cpu_avg')} %  dư {drain} s")
            finally:
                be.stop()
    return pd.DataFrame(rows)


# --------------------------------------------------------------------------- S3 bão đăng nhập

S3_METRICS = {"http_req_duration", "time_to_token_ms", "attempts_per_student", "student_ok", "student_gave_up",
              "student_fatal", "login_ok", "login_busy", "login_timeout", "login_error", "dropped_iterations", "vus"}


def analyze_s3(path, students):
    import numpy as np
    df = read_k6(path, S3_METRICS)
    req = df[df.metric_name == "http_req_duration"]
    ttt = df[df.metric_name == "time_to_token_ms"]
    start = float(req.timestamp.min()) if len(req) else 0.0
    done_t = np.sort(ttt.timestamp.to_numpy().astype(float) - start)
    row = {"students": students, "ok": _counter(df, "student_ok"), "gave_up": _counter(df, "student_gave_up"),
           "fatal": _counter(df, "student_fatal"), "dropped": _counter(df, "dropped_iterations"),
           "requests": len(req), "login_ok": _counter(df, "login_ok"), "busy": _counter(df, "login_busy"),
           "timeout": _counter(df, "login_timeout"), "error": _counter(df, "login_error"),
           "vus_max": _gauge_max(df, "vus")}
    row.update({f"ttt_{k}_ms": v for k, v in _lat(ttt.metric_value.to_numpy()).items()})
    att = df.loc[df.metric_name == "attempts_per_student", "metric_value"].to_numpy()
    row["attempts_avg"] = round(float(att.mean()), 2) if len(att) else float("nan")
    row["attempts_p95"] = round(_pct(att, 95), 1)
    row["t_50pct_s"] = float(done_t[int(0.5 * students) - 1]) if len(done_t) >= 0.5 * students else None
    row["t_95pct_s"] = float(done_t[int(0.95 * students) - 1]) if len(done_t) >= 0.95 * students else None
    row["t_all_s"] = float(done_t[-1]) if len(done_t) == students else None
    row["requests_per_token"] = round(len(req) / row["ok"], 2) if row["ok"] else None
    timeline = np.bincount(done_t.astype(int)).cumsum() if len(done_t) else np.array([])
    return row, timeline


def scenario_s3(ctx: Context):
    import pandas as pd
    cfg = ctx.cfg
    rows, timelines = [], {}
    out = ctx.results / "s3_login_storm.csv"
    timeout = cfg.s3_students // cfg.s3_rate + cfg.s3_deadline + 300
    for rep in range(1, cfg.reps + 1):
        for name in _order(cfg.s3_variants, rep):
            v = ctx.variant(name)
            tag = f"s3_{name}_r{rep}"
            be = Backend(ctx, v, tag).start()
            try:
                warmup(ctx, be)
                offset = be.log_offset()
                r = run_k6(ctx, "load/k6/login_storm.js",
                           {"STUDENTS": cfg.s3_students, "RATE": cfg.s3_rate, "DEADLINE": cfg.s3_deadline}, tag, timeout=timeout)
                drain = wait_idle(ctx, be)
                server, api_ms = be.server_logins(offset)
            finally:
                be.stop()
            row, timeline = analyze_s3(r["csv"], cfg.s3_students)
            server_ok = server.get("200", 0)
            row = {"variant": name, "rep": rep, "rate": cfg.s3_rate, "deadline_s": cfg.s3_deadline,
                   "gate": json.dumps(be.gate) if be.gate else "", **row,
                   "server_ok": server_ok, "wasted_ok": server_ok - row["login_ok"],
                   "server_api_p95_ms": round(_pct(api_ms, 95)) if api_ms else None,
                   "wall_s": round(r["t1"] - r["t0"], 1), "drain_s": drain, **ctx.sampler.window(r["t0"], r["t1"])}
            rows.append(row)
            timelines[tag] = timeline.tolist()
            pd.DataFrame(rows).to_csv(out, index=False)
            (ctx.results / "s3_timelines.json").write_text(json.dumps(timelines))
            log(f"S3 {name:>7} r{rep}: có token {row['ok']}/{row['students']}, bỏ cuộc {row['gave_up']}, "
                f"chờ p50 {row['ttt_p50_ms']} p95 {row['ttt_p95_ms']} ms, 95 % xong sau {row['t_95pct_s']} s, "
                f"lượt 200 bị bỏ phí {row['wasted_ok']}")
    return pd.DataFrame(rows)


# --------------------------------------------------------------------------- S1 kịch bản pha 1

S1_METRICS = {"http_req_duration"}


def analyze_s1(path):
    import pandas as pd
    df = read_k6(path, S1_METRICS)
    path_col = df["name"].astype(str).str.replace(r"^https?://[^/]+/api/v1", "", regex=True).str.replace(r"\?.*$", "", regex=True)
    df["endpoint"] = df["method"].astype(str) + " " + path_col.str.replace(r"/\d+$", "/{id}", regex=True)
    dur = float(df.timestamp.max() - df.timestamp.min()) or 1.0
    login = df[df.endpoint == "POST /auth/login"]
    enroll = df[df.endpoint == "POST /enrollments"]
    st = df.status
    login_busy = int(((df.endpoint == "POST /auth/login") & (st == 503)).sum())
    business = st.isin([409, 422])
    real_err = (~st.between(200, 399)) & ~business & ~((df.endpoint == "POST /auth/login") & (st == 503))
    row = {"requests": len(df), "rps": round(len(df) / dur, 1),
           **{f"all_{k}_ms": v for k, v in _lat(df.metric_value.to_numpy()).items()},
           "login_requests": len(login), "login_ok": int((login.status == 200).sum()),
           "login_p95_ms": round(_pct(login.metric_value.to_numpy(), 95)) if len(login) else None,
           "login_ok_p95_ms": round(_pct(login[login.status == 200].metric_value.to_numpy(), 95)) if len(login) else None,
           "enroll_p95_ms": round(_pct(enroll.metric_value.to_numpy(), 95)) if len(enroll) else None,
           "enroll_201": int((enroll.status == 201).sum()),
           "login_ok_per_s": round(int((login.status == 200).sum()) / dur, 1),
           "enroll_ok_per_s": round(int((enroll.status == 201).sum()) / dur, 1),
           # p95 các phản hồi được phục vụ: bỏ 503 bận (rất nhanh, sẽ kéo p95 xuống giả tạo) và lỗi thật
           "served_p95_ms": round(_pct(df[~real_err & ~((df.endpoint == "POST /auth/login") & (st == 503))].metric_value.to_numpy(), 95)),
           "login_busy": login_busy, "errors": int(real_err.sum()),
           "error_pct": round(100 * real_err.mean(), 3),
           "statuses": json.dumps({str(k): int(v) for k, v in st.value_counts().sort_index().items()})}
    return row


def scenario_s1(ctx: Context):
    import pandas as pd
    cfg = ctx.cfg
    rows = []
    out = ctx.results / "s1_phase1_scenario.csv"
    for rep in range(1, cfg.reps + 1):
        for name in _order(cfg.s1_variants, rep):
            v = ctx.variant(name)
            be = Backend(ctx, v, f"s1_{name}_r{rep}").start()
            try:
                warmup(ctx, be)
                for vus in cfg.s1_vus:
                    reset_enrollments(ctx)
                    tag = f"s1_{name}_r{rep}_{vus}"
                    r = run_k6(ctx, "load/k6/full_scenario.js", {"VUS": vus}, tag)
                    drain = wait_idle(ctx, be)
                    row = {"variant": name, "rep": rep, "vus": vus, **analyze_s1(r["csv"]),
                           "invariants": invariants(ctx), "drain_s": drain, **ctx.sampler.window(r["t0"], r["t1"])}
                    rows.append(row)
                    pd.DataFrame(rows).to_csv(out, index=False)
                    log(f"S1 {name:>7} r{rep} {vus:>5} VU: {row['rps']:>6} req/s  p95 {row['all_p95_ms']:>7} ms  "
                        f"login p95 {row['login_p95_ms']} ms  503 bận {row['login_busy']}  lỗi {row['error_pct']} %  "
                        f"bất biến {row['invariants']}")
            finally:
                be.stop()
    return pd.DataFrame(rows)


# --------------------------------------------------------------------------- báo cáo

def _agg(df, keys, cols):
    """Trung bình theo keys và khoảng min–max giữa các lần lặp."""
    g = df.groupby(keys)[cols]
    mean, lo, hi = g.mean(), g.min(), g.max()
    out = mean.round(1)
    for c in cols:
        out[c + "_min"], out[c + "_max"] = lo[c].round(1), hi[c].round(1)
    return out.reset_index()


def _fmt(mean, lo, hi, digits=0):
    if mean != mean:   # NaN
        return "—"
    f = f"{{:,.{digits}f}}"
    s = f.format(mean).replace(",", " ")
    if lo != hi:
        s += f" ({f.format(lo).replace(',', ' ')}–{f.format(hi).replace(',', ' ')})"
    return s


def report(ctx: Context):
    """Vẽ biểu đồ, viết summary.md, đóng gói login_results.zip và login_raw.zip."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import pandas as pd

    res, charts = ctx.results, ctx.results / "charts"
    labels = {v["name"]: v["label"] for v in ctx.cfg.variants}
    md = ["# Kết quả đo cải tiến đăng nhập", ""]
    meta = json.loads((res / "meta.json").read_text()) if (res / "meta.json").exists() else {}
    hw = meta.get("hardware", {})
    md += [f"- Commit trước: `{meta.get('commits', {}).get('base')}`, sau: `{meta.get('commits', {}).get('new')}`",
           f"- Máy: {hw.get('Model name')}, {hw.get('cpu_count')} vCPU, {hw.get('Thread(s) per core')} luồng/lõi, "
           f"RAM {hw.get('mem_total_mb')} MB; {hw.get('java')}; {hw.get('postgres')}; {hw.get('k6')}",
           f"- Số liệu: trung bình {ctx.cfg.reps} lần lặp, trong ngoặc là min–max.", ""]

    bench = res / "bcrypt_bench.json"
    if bench.exists():
        rows = json.loads(bench.read_text())
        single = [r for r in rows if r["kind"] == "single"]
        par = pd.DataFrame([r for r in rows if r["kind"] == "parallel"])
        md += ["## BCrypt trên máy đo", "", "| cost | ms/lần (1 luồng) |", "|---:|---:|"]
        md += [f"| {r['cost']} | {r['ms_per_hash']:.1f} |" for r in single]
        if len(par):
            md += ["", "| Luồng | lượt/giây | ms/lượt TB | ms/lượt p95 |", "|---:|---:|---:|---:|"]
            md += [f"| {r.threads} | {r.hashes_per_s:.1f} | {r.mean_ms:.1f} | {r.p95_ms:.1f} |" for r in par.itertuples()]
            fig, ax = plt.subplots(1, 2, figsize=(11, 3.8))
            ax[0].plot(par.threads, par.hashes_per_s, marker="o"); ax[0].set_xscale("log")
            ax[0].set_xlabel("số luồng băm cùng lúc"); ax[0].set_ylabel("lượt/giây"); ax[0].set_title("Thông lượng BCrypt cost 10")
            ax[1].plot(par.threads, par.mean_ms, marker="o", color="#d1495b"); ax[1].set_xscale("log"); ax[1].set_yscale("log")
            ax[1].set_xlabel("số luồng băm cùng lúc"); ax[1].set_ylabel("ms mỗi lượt"); ax[1].set_title("Thời gian mỗi lượt")
            plt.tight_layout(); plt.savefig(charts / "bcrypt.png", dpi=130); plt.close()
        md.append("")

    prof = res / "profile.json"
    if prof.exists():
        md += ["## Phần CPU của Java nằm trong BCrypt (JFR, kịch bản pha 1)", "", "| Phiên bản | VU | mẫu | có BCrypt |", "|---|---:|---:|---:|"]
        for r in json.loads(prof.read_text()):
            md.append(f"| {labels.get(r['variant'], r['variant'])} | {r['vus']} | {r['samples']} | {r['bcrypt_share_pct']} % |")
        md.append("")

    s2p = res / "s2_login_capacity.csv"
    if s2p.exists():
        s2 = pd.read_csv(s2p)
        cols = ["ok_per_s", "ok_p50_ms", "ok_p95_ms", "ok_p99_ms", "busy_pct", "fail_pct", "java_cpu_avg", "pg_cpu_avg", "k6_cpu_avg", "drain_s"]
        cols = [c for c in cols if c in s2]
        a = _agg(s2, ["variant", "rate"], cols)
        md += ["## S2. Sức chứa đăng nhập (mỗi lượt gửi một lần)", "",
               "| Phiên bản | Đến (lượt/s) | Thành công (lượt/s) | p50 (ms) | p95 (ms) | p99 (ms) | Bị 503 bận (%) | Hỏng (%) | CPU Java (%) | Dư sau tải (s) |",
               "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
        for r in a.itertuples():
            d = r._asdict()
            md.append("| " + " | ".join([labels.get(r.variant, r.variant), str(r.rate)] + [
                _fmt(d[c], d[c + "_min"], d[c + "_max"], 1 if c in ("busy_pct", "fail_pct", "ok_per_s") else 0)
                for c in ["ok_per_s", "ok_p50_ms", "ok_p95_ms", "ok_p99_ms", "busy_pct", "fail_pct", "java_cpu_avg", "drain_s"] if c in d]) + " |")
        md.append("")
        fig, ax = plt.subplots(1, 2, figsize=(12, 4))
        for name, g in a.groupby("variant"):
            ax[0].errorbar(g.rate, g.ok_p95_ms, yerr=[g.ok_p95_ms - g.ok_p95_ms_min, g.ok_p95_ms_max - g.ok_p95_ms],
                           marker="o", capsize=3, label=labels.get(name, name))
            ax[1].plot(g.rate, g.ok_per_s, marker="o", label=labels.get(name, name))
        mx = a.rate.max()
        ax[1].plot([0, mx], [0, mx], ls=":", color="grey", label="đến = xong")
        ax[0].set_yscale("log"); ax[0].set_xlabel("lượt đến mỗi giây"); ax[0].set_ylabel("p95 lượt thành công (ms)")
        ax[0].set_title("Độ trễ đăng nhập"); ax[0].legend(fontsize=8)
        ax[1].set_xlabel("lượt đến mỗi giây"); ax[1].set_ylabel("lượt thành công mỗi giây"); ax[1].set_title("Thông lượng đăng nhập")
        ax[1].legend(fontsize=8)
        plt.tight_layout(); plt.savefig(charts / "s2_login_capacity.png", dpi=130); plt.close()

    s3p = res / "s3_login_storm.csv"
    if s3p.exists():
        s3 = pd.read_csv(s3p)
        md += ["## S3. Bão đăng nhập", "",
               "| Phiên bản | Lần | Có token | Bỏ cuộc | Chờ p50 (ms) | Chờ p95 (ms) | Chờ p99 (ms) | Số lần gửi TB | 95 % có token sau (s) | Tất cả sau (s) | Lượt 200 bỏ phí | Bị 503 | Hết hạn 60 s | Yêu cầu / token | CPU Java / k6 (%) |",
               "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
        for r in s3.sort_values(["variant", "rep"]).itertuples():
            md.append(f"| {labels.get(r.variant, r.variant)} | {r.rep} | {r.ok}/{r.students} | {r.gave_up} | {r.ttt_p50_ms} | {r.ttt_p95_ms} | "
                      f"{r.ttt_p99_ms} | {r.attempts_avg} | {r.t_95pct_s if r.t_95pct_s == r.t_95pct_s else '—'} | "
                      f"{r.t_all_s if r.t_all_s == r.t_all_s else '—'} | {r.wasted_ok} | {r.busy} | {r.timeout} | "
                      f"{r.requests_per_token} | {r.java_cpu_avg:.0f} / {r.k6_cpu_avg:.0f} |")
        md.append("")
        tl = json.loads((res / "s3_timelines.json").read_text()) if (res / "s3_timelines.json").exists() else {}
        fig, ax = plt.subplots(figsize=(9, 4))
        for tag, series in tl.items():
            ax.plot(range(len(series)), series, label=tag.replace("s3_", ""))
        ax.axhline(ctx.cfg.s3_students, ls=":", color="grey")
        ax.set_xlabel("giây từ lúc bắt đầu"); ax.set_ylabel("số sinh viên đã có token"); ax.set_title("Bão đăng nhập: tiến độ có token")
        ax.legend(fontsize=8); plt.tight_layout(); plt.savefig(charts / "s3_timeline.png", dpi=130); plt.close()

    s1p = res / "s1_phase1_scenario.csv"
    if s1p.exists():
        s1 = pd.read_csv(s1p)
        cols = ["rps", "all_p50_ms", "all_p95_ms", "all_p99_ms", "served_p95_ms", "login_p95_ms", "login_ok_p95_ms", "enroll_p95_ms",
                "login_ok_per_s", "enroll_ok_per_s", "error_pct", "login_busy"]
        a = _agg(s1, ["variant", "vus"], cols)
        inv = s1.groupby(["variant", "vus"]).invariants.agg(lambda x: "PASS" if all(v == "PASS" for v in x) else "FAIL").reset_index()
        a = a.merge(inv, on=["variant", "vus"])
        md += ["## S1. Kịch bản pha 1 (full_scenario.js)", "",
               "| Phiên bản | VU | req/s | p50 (ms) | p95 (ms) | p95 không tính 503 bận (ms) | p99 (ms) | Đăng nhập OK p95 (ms) | Đăng ký p95 (ms) | Đăng nhập OK/s | Đăng ký 201/s | 503 bận | Lỗi (%) | Bất biến |",
               "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|"]
        for r in a.itertuples():
            d = r._asdict()
            cells = [_fmt(d[c], d[c + "_min"], d[c + "_max"], 1 if c in ("rps", "login_ok_per_s", "enroll_ok_per_s") else (3 if c == "error_pct" else 0))
                     for c in ["rps", "all_p50_ms", "all_p95_ms", "served_p95_ms", "all_p99_ms", "login_ok_p95_ms", "enroll_p95_ms",
                               "login_ok_per_s", "enroll_ok_per_s", "login_busy", "error_pct"]]
            md.append(f"| {labels.get(r.variant, r.variant)} | {r.vus} | " + " | ".join(cells) + f" | {r.invariants} |")
        md.append("")
        fig, ax = plt.subplots(1, 2, figsize=(12, 4))
        for name, g in a.groupby("variant"):
            ax[0].plot(g.vus, g.all_p95_ms, marker="o", label=labels.get(name, name))
            ax[1].plot(g.vus, g.rps, marker="o", label=labels.get(name, name))
        ax[0].axhline(3000, ls=":", color="grey"); ax[0].set_yscale("log")
        ax[0].set_xlabel("VU"); ax[0].set_ylabel("p95 toàn hệ thống (ms)"); ax[0].set_title("Kịch bản pha 1: độ trễ"); ax[0].legend(fontsize=8)
        ax[1].set_xlabel("VU"); ax[1].set_ylabel("req/s"); ax[1].set_title("Kịch bản pha 1: thông lượng"); ax[1].legend(fontsize=8)
        plt.tight_layout(); plt.savefig(charts / "s1_phase1_scenario.png", dpi=130); plt.close()

    (res / "summary.md").write_text("\n".join(md), encoding="utf-8")
    zip_main = shutil.make_archive(str(ctx.out / "login_results"), "zip", res)
    zip_raw = shutil.make_archive(str(ctx.out / "login_raw"), "zip", ctx.raw)
    log(f"Đã ghi {res / 'summary.md'}; gói {zip_main} ({os.path.getsize(zip_main) / 1e6:.1f} MB), "
        f"{zip_raw} ({os.path.getsize(zip_raw) / 1e6:.1f} MB)")
    return "\n".join(md)


def run_all(ctx: Context, install=True, steps=("profile", "s2", "s3", "s1")):
    if install:
        install_tools(ctx)
    prepare_sources(ctx)
    setup_db(ctx)
    hardware(ctx)
    bcrypt_bench(ctx)
    for step in steps:
        {"profile": profile, "s2": scenario_s2, "s3": scenario_s3, "s1": scenario_s1}[step](ctx)
    return report(ctx)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="/kaggle/working")
    ap.add_argument("--work", default="/tmp/dkhp2")
    ap.add_argument("--repo-url", default=Config.repo_url)
    ap.add_argument("--new-ref", default=Config.new_ref)
    ap.add_argument("--base-ref", default=Config.base_ref)
    ap.add_argument("--quick", action="store_true", help="cấu hình rút gọn để chạy thử")
    ap.add_argument("--no-install", action="store_true")
    ap.add_argument("--steps", default="profile,s2,s3,s1")
    a = ap.parse_args()
    kw = dict(out=a.out, work=a.work, repo_url=a.repo_url, new_ref=a.new_ref, base_ref=a.base_ref)
    cfg = Config.quick(**kw) if a.quick else Config(**kw)
    print(run_all(Context(cfg), install=not a.no_install, steps=tuple(s for s in a.steps.split(",") if s)))
