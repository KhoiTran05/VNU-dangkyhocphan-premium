// Bão đăng nhập: STUDENTS sinh viên khác nhau đến đều trong STUDENTS / RATE giây. Mỗi sinh viên
// gửi POST /auth/login và thử lại tới khi có token hoặc quá DEADLINE giây kể từ lần gửi đầu.
//
//   k6 run -e BASE_URL=http://127.0.0.1:8080/api/v1 -e STUDENT_PASSWORD=... -e STUDENTS=10000 -e RATE=100 load/k6/login_storm.js
//
// Cách thử lại giống một ứng dụng phía sinh viên:
//   - 503 có Retry-After (LOGIN_BUSY): chờ đúng Retry-After giây cộng ngẫu nhiên dưới 1 giây rồi gửi lại
//     (Retry-After là thời gian chờ tối thiểu; máy chủ đã tự rải lịch hẹn nên client không cần rải thêm);
//   - hết thời hạn 60 s (status 0) hoặc lỗi 5xx khác: chờ 1–2 s rồi gửi lại;
//   - 400/401/403: lỗi cấu hình kịch bản, dừng sinh viên đó.
// Chỉ số chính: time_to_token_ms, thời gian từ lần gửi đầu tới khi có token, tính cả các lần thử lại.
//
// Mọi VU được tạo sẵn trước khi chạy (preAllocatedVUs = STUDENTS): khi bản trước bị nghẽn, mỗi sinh
// viên giữ VU hàng chục giây, k6 không kịp tạo thêm VU giữa chừng và sẽ bỏ lượt đến (dropped_iterations).
import http from 'k6/http';
import exec from 'k6/execution';
import { sleep } from 'k6';
import { Counter, Trend } from 'k6/metrics';

const BASE_URL = __ENV.BASE_URL || 'http://127.0.0.1:8080/api/v1';
const PASSWORD = __ENV.STUDENT_PASSWORD || 'password123';
const STUDENTS = parseInt(__ENV.STUDENTS || '10000', 10);
const RATE = parseInt(__ENV.RATE || '100', 10);
const DEADLINE_MS = parseInt(__ENV.DEADLINE || '600', 10) * 1000;
const MAX_VUS = parseInt(__ENV.MAX_VUS || String(STUDENTS), 10);
const ARRIVAL_SECONDS = Math.ceil(STUDENTS / RATE);

const timeToToken = new Trend('time_to_token_ms');
const attemptsPerStudent = new Trend('attempts_per_student');
const studentOk = new Counter('student_ok');
const studentGaveUp = new Counter('student_gave_up');
const studentFatal = new Counter('student_fatal');
const loginOk = new Counter('login_ok');
const loginBusy = new Counter('login_busy');
const loginTimeout = new Counter('login_timeout');
const loginError = new Counter('login_error');

export const options = {
  discardResponseBodies: true,
  scenarios: {
    login_storm: {
      executor: 'constant-arrival-rate',
      rate: RATE,
      timeUnit: '1s',
      duration: `${ARRIVAL_SECONDS}s`,
      preAllocatedVUs: MAX_VUS,
      maxVUs: MAX_VUS,
      gracefulStop: `${Math.ceil(DEADLINE_MS / 1000) + 70}s`,
    },
  },
};

function code(index) {
  return 'SV' + String((index % STUDENTS) + 1).padStart(5, '0');
}

export default function () {
  // constant-arrival-rate có thể khởi thêm một lượt ở mốc cuối; mỗi sinh viên chỉ đến một lần.
  const index = exec.scenario.iterationInTest;
  if (index >= STUDENTS) return;
  const body = JSON.stringify({ code: code(index), password: PASSWORD });
  const params = { headers: { 'Content-Type': 'application/json' } };
  const start = Date.now();
  let attempts = 0;
  for (;;) {
    attempts++;
    const res = http.post(`${BASE_URL}/auth/login`, body, params);
    let waitSeconds;
    if (res.status === 200) {
      loginOk.add(1);
      studentOk.add(1);
      timeToToken.add(Date.now() - start);
      attemptsPerStudent.add(attempts);
      return;
    }
    if (res.status === 503 && res.headers['Retry-After']) {
      loginBusy.add(1);
      waitSeconds = parseFloat(res.headers['Retry-After']) + Math.random();
    } else if (res.status === 400 || res.status === 401 || res.status === 403) {
      loginError.add(1);
      studentFatal.add(1);
      return;
    } else {
      if (res.status === 0) loginTimeout.add(1); else loginError.add(1);
      waitSeconds = 1 + Math.random();
    }
    if (Date.now() - start + waitSeconds * 1000 > DEADLINE_MS) {
      studentGaveUp.add(1);
      attemptsPerStudent.add(attempts);
      return;
    }
    sleep(waitSeconds);
  }
}
