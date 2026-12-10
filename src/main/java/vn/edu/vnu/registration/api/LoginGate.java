package vn.edu.vnu.registration.api;

import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.stereotype.Component;
import vn.edu.vnu.registration.domain.exception.BusinessException;

import java.util.Map;
import java.util.concurrent.Semaphore;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicInteger;

/**
 * Vách ngăn (bulkhead) cho POST /auth/login.
 *
 * <p>Mỗi lượt đăng nhập tốn một lần BCrypt, khoảng vài chục ms CPU liên tục. Không có giới hạn thì
 * mọi lượt đăng nhập đang chờ cùng chia CPU với nhau và với các request khác, độ trễ tăng không giới
 * hạn khi quá tải. Cổng này cho tối đa {@code maxConcurrent} lượt chạy cùng lúc theo thứ tự đến và
 * tối đa {@code maxWaiting} lượt chờ; vượt quá, hoặc chờ quá {@code maxWaitMillis}, thì trả ngay
 * 503 LOGIN_BUSY kèm Retry-After.</p>
 *
 * <p>Lượt bị từ chối chưa đọc DB và chưa kiểm mật khẩu, nên được từ chối trước giới hạn tốc độ
 * theo mã đăng nhập: thử lại sau 503 không làm hao hạn mức của sinh viên.</p>
 */
@Component
public class LoginGate {
    private static final Logger LOG = LoggerFactory.getLogger(LoginGate.class);
    private static final Permit NO_OP = () -> { };

    private final boolean enabled;
    private final int maxConcurrent;
    private final int maxWaiting;
    private final long maxWaitMillis;
    private final int retryAfterSeconds;
    private final Semaphore running;
    private final AtomicInteger inside = new AtomicInteger();

    public LoginGate(
            @Value("${app.login-gate.enabled:true}") boolean enabled,
            @Value("${app.login-gate.max-concurrent:0}") int maxConcurrent,
            @Value("${app.login-gate.max-waiting:30}") int maxWaiting,
            @Value("${app.login-gate.max-wait-ms:2000}") long maxWaitMillis,
            @Value("${app.login-gate.retry-after-seconds:1}") int retryAfterSeconds
    ) {
        if (maxConcurrent < 0 || maxWaiting < 0 || maxWaitMillis < 0 || retryAfterSeconds < 1) {
            throw new IllegalArgumentException("Cấu hình login-gate không hợp lệ");
        }
        this.enabled = enabled;
        this.maxConcurrent = maxConcurrent > 0 ? maxConcurrent : defaultConcurrency();
        this.maxWaiting = maxWaiting;
        this.maxWaitMillis = maxWaitMillis;
        this.retryAfterSeconds = retryAfterSeconds;
        this.running = new Semaphore(this.maxConcurrent, true);
        LOG.info("login-gate enabled={} maxConcurrent={} maxWaiting={} maxWaitMs={} retryAfter={}",
                enabled, this.maxConcurrent, maxWaiting, maxWaitMillis, retryAfterSeconds);
    }

    /** Mặc định chừa một CPU cho các request khác; máy một CPU thì vẫn cho một lượt. */
    static int defaultConcurrency() {
        return Math.max(1, Runtime.getRuntime().availableProcessors() - 1);
    }

    /**
     * Xin một suất đăng nhập. Gọi trong try-with-resources để luôn trả suất.
     *
     * @throws BusinessException 503 LOGIN_BUSY khi hàng chờ đầy hoặc chờ quá lâu
     */
    public Permit enter() {
        if (!enabled) return NO_OP;
        if (inside.incrementAndGet() > maxConcurrent + maxWaiting) {
            inside.decrementAndGet();
            throw busy();
        }
        boolean acquired = false;
        try {
            acquired = running.tryAcquire(maxWaitMillis, TimeUnit.MILLISECONDS);
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
        } finally {
            if (!acquired) inside.decrementAndGet();
        }
        if (!acquired) throw busy();
        var released = new AtomicBoolean();
        return () -> {
            if (released.compareAndSet(false, true)) {
                running.release();
                inside.decrementAndGet();
            }
        };
    }

    public int maxConcurrent() { return maxConcurrent; }

    public int maxWaiting() { return maxWaiting; }

    /** Số lượt đang chạy cộng đang chờ; dùng cho kiểm thử. */
    int inside() { return inside.get(); }

    private BusinessException busy() {
        return new BusinessException(503, "LOGIN_BUSY", "Hệ thống đang xử lý nhiều lượt đăng nhập, vui lòng thử lại sau.",
                Map.of("retryAfter", retryAfterSeconds));
    }

    @FunctionalInterface
    public interface Permit extends AutoCloseable {
        @Override
        void close();
    }
}
