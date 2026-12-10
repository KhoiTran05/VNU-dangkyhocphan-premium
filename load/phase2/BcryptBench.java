import org.springframework.security.crypto.bcrypt.BCrypt;

import java.util.ArrayList;
import java.util.Collections;
import java.util.List;
import java.util.concurrent.CountDownLatch;

/**
 * Đo BCrypt trên máy chạy thử tải, dùng đúng thư viện backend dùng (spring-security-crypto).
 *   1. Thời gian một lần kiểm mật khẩu ở cost 8, 10, 12, một luồng.
 *   2. Cost 10 với T luồng cùng băm liên tục: số lượt/giây và thời gian mỗi lượt.
 *      T lớn hơn số CPU cho thấy chia CPU làm mỗi lượt chậm đi mà không tăng số lượt/giây.
 * Chạy: java -cp spring-security-crypto.jar BcryptBench.java [giây mỗi mức]
 * In ra JSON một dòng mỗi phép đo.
 */
public class BcryptBench {
    static final String PW = "LoadTest2026";

    public static void main(String[] args) throws Exception {
        double seconds = args.length > 0 ? Double.parseDouble(args[0]) : 5;
        int cpus = Runtime.getRuntime().availableProcessors();
        System.out.printf("{\"kind\":\"env\",\"cpus\":%d,\"java\":\"%s\"}%n", cpus, System.getProperty("java.version"));
        for (int cost : new int[]{8, 10, 12}) {
            String hash = BCrypt.hashpw(PW, BCrypt.gensalt(cost));
            for (int i = 0; i < 3; i++) BCrypt.checkpw(PW, hash);
            int n = cost == 12 ? 8 : cost == 10 ? 30 : 100;
            long t = System.nanoTime();
            for (int i = 0; i < n; i++) BCrypt.checkpw(PW, hash);
            System.out.printf("{\"kind\":\"single\",\"cost\":%d,\"ms_per_hash\":%.2f}%n", cost, (System.nanoTime() - t) / 1e6 / n);
        }
        String hash = BCrypt.hashpw(PW, BCrypt.gensalt(10));
        List<Integer> levels = new ArrayList<>(List.of(1, 2, 3, 4, 6, 8, 16, 64, 200));
        if (!levels.contains(cpus)) levels.add(cpus);
        Collections.sort(levels);
        for (int threads : levels) parallel(hash, threads, seconds);
    }

    static void parallel(String hash, int threads, double seconds) throws Exception {
        List<Long> durations = Collections.synchronizedList(new ArrayList<>());
        CountDownLatch ready = new CountDownLatch(threads), go = new CountDownLatch(1), done = new CountDownLatch(threads);
        long[] window = new long[2];
        for (int i = 0; i < threads; i++) {
            Thread worker = new Thread(() -> {
                ready.countDown();
                try { go.await(); } catch (InterruptedException e) { return; }
                long deadline = window[0] + (long) (seconds * 1e9);
                while (System.nanoTime() < deadline) {
                    long s = System.nanoTime();
                    BCrypt.checkpw(PW, hash);
                    durations.add(System.nanoTime() - s);
                }
                done.countDown();
            });
            worker.setDaemon(true);
            worker.start();
        }
        ready.await();
        window[0] = System.nanoTime();
        go.countDown();
        done.await();
        window[1] = System.nanoTime();
        List<Long> sorted = new ArrayList<>(durations);
        Collections.sort(sorted);
        double elapsed = (window[1] - window[0]) / 1e9;
        double mean = sorted.stream().mapToLong(Long::longValue).average().orElse(0) / 1e6;
        double p95 = sorted.isEmpty() ? 0 : sorted.get(Math.max(0, (int) Math.ceil(0.95 * sorted.size()) - 1)) / 1e6;
        System.out.printf("{\"kind\":\"parallel\",\"cost\":10,\"threads\":%d,\"hashes\":%d,\"seconds\":%.2f,\"hashes_per_s\":%.1f,\"mean_ms\":%.1f,\"p95_ms\":%.1f}%n",
                threads, sorted.size(), elapsed, sorted.size() / elapsed, mean, p95);
    }
}
