package vn.edu.vnu.registration.api;

import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.stereotype.Component;
import vn.edu.vnu.registration.domain.exception.BusinessException;

import java.util.Arrays;
import java.util.Map;
import java.util.concurrent.Semaphore;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.function.LongSupplier;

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
 *
 * <p>Retry-After thích ứng: nếu mọi lượt bị từ chối cùng được hẹn "1 giây nữa", hàng nghìn người
 * chờ sẽ gửi lại mỗi giây và máy chủ tốn CPU chỉ để trả 503. Cổng giữ một lịch hẹn theo từng giây
 * trong {@code [retryAfterMin, retryAfterMax]}; mỗi giây nhận tối đa khoảng
 * {@value #RETRY_BUDGET_FACTOR} lần số lượt đăng nhập xử lý được trong một giây (ước từ thời gian
 * giữ suất trung bình). Lượt bị từ chối được hẹn vào giây sớm nhất còn chỗ, nên ai bị từ chối trước
 * thường được hẹn sớm hơn. Đặt {@code retryAfterMax = retryAfterMin} để dùng Retry-After cố định.</p>
 */
@Component
public class LoginGate {
    private static final Logger LOG = LoggerFactory.getLogger(LoginGate.class);
    private static final Permit NO_OP = () -> { };
    /** Số lượt hẹn mỗi giây so với sức xử lý: lớn hơn 1 để cổng không trống khi có người lỡ hẹn. */
    static final double RETRY_BUDGET_FACTOR = 1.5;
    /** Thời gian giữ suất giả định trước khi đo được, gần thời gian một lần BCrypt cost 10. */
    private static final double INITIAL_SERVICE_SECONDS = 0.1;
    private static final double SERVICE_EWMA_WEIGHT = 0.2;
    private static final long NANOS_PER_SECOND = 1_000_000_000L;

    private final boolean enabled;
    private final int maxConcurrent;
    private final int maxWaiting;
    private final long maxWaitMillis;
    private final int retryAfterMin;
    private final int retryAfterMax;
    private final LongSupplier nanoClock;
    private final Semaphore running;
    private final AtomicInteger inside = new AtomicInteger();

    private final Object scheduleLock = new Object();
    private double serviceSeconds = INITIAL_SERVICE_SECONDS;
    private final long[] slotSecond;
    private final int[] slotCount;

    @Autowired
    public LoginGate(
            @Value("${app.login-gate.enabled:true}") boolean enabled,
            @Value("${app.login-gate.max-concurrent:0}") int maxConcurrent,
            @Value("${app.login-gate.max-waiting:30}") int maxWaiting,
            @Value("${app.login-gate.max-wait-ms:2000}") long maxWaitMillis,
            @Value("${app.login-gate.retry-after-seconds:1}") int retryAfterMin,
            @Value("${app.login-gate.retry-after-max-seconds:60}") int retryAfterMax
    ) {
        this(enabled, maxConcurrent, maxWaiting, maxWaitMillis, retryAfterMin, retryAfterMax, System::nanoTime);
    }

    LoginGate(boolean enabled, int maxConcurrent, int maxWaiting, long maxWaitMillis,
              int retryAfterMin, int retryAfterMax, LongSupplier nanoClock) {
        if (maxConcurrent < 0 || maxWaiting < 0 || maxWaitMillis < 0 || retryAfterMin < 1 || retryAfterMax < retryAfterMin) {
            throw new IllegalArgumentException("Cấu hình login-gate không hợp lệ");
        }
        this.enabled = enabled;
        this.maxConcurrent = maxConcurrent > 0 ? maxConcurrent : defaultConcurrency();
        this.maxWaiting = maxWaiting;
        this.maxWaitMillis = maxWaitMillis;
        this.retryAfterMin = retryAfterMin;
        this.retryAfterMax = retryAfterMax;
        this.nanoClock = nanoClock;
        this.running = new Semaphore(this.maxConcurrent, true);
        this.slotSecond = new long[retryAfterMax + 1];
        this.slotCount = new int[retryAfterMax + 1];
        Arrays.fill(slotSecond, Long.MIN_VALUE);
        LOG.info("login-gate enabled={} maxConcurrent={} maxWaiting={} maxWaitMs={} retryAfter={}..{}",
                enabled, this.maxConcurrent, maxWaiting, maxWaitMillis, retryAfterMin, retryAfterMax);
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
        long acquiredAt = nanoClock.getAsLong();
        var released = new AtomicBoolean();
        return () -> {
            if (released.compareAndSet(false, true)) {
                recordService(nanoClock.getAsLong() - acquiredAt);
                running.release();
                inside.decrementAndGet();
            }
        };
    }

    public int maxConcurrent() { return maxConcurrent; }

    public int maxWaiting() { return maxWaiting; }

    /** Số lượt đang chạy cộng đang chờ; dùng cho kiểm thử. */
    int inside() { return inside.get(); }

    /** Số lượt hẹn tối đa cho mỗi giây, theo sức xử lý ước lượng hiện tại. */
    int retryBudgetPerSecond() {
        synchronized (scheduleLock) {
            return budget();
        }
    }

    private void recordService(long nanos) {
        double seconds = Math.max(0, nanos) / (double) NANOS_PER_SECOND;
        synchronized (scheduleLock) {
            serviceSeconds += SERVICE_EWMA_WEIGHT * (seconds - serviceSeconds);
        }
    }

    private int budget() {
        double perSecond = maxConcurrent / Math.max(serviceSeconds, 1e-3);
        return Math.max(1, (int) Math.ceil(perSecond * RETRY_BUDGET_FACTOR));
    }

    /** Giây sớm nhất trong [min, max] còn chỗ; hết chỗ thì hẹn max. */
    int nextRetryAfter() {
        if (retryAfterMax == retryAfterMin) return retryAfterMin;
        long now = Math.floorDiv(nanoClock.getAsLong(), NANOS_PER_SECOND);
        synchronized (scheduleLock) {
            int budget = budget();
            for (int delay = retryAfterMin; delay <= retryAfterMax; delay++) {
                long second = now + delay;
                int i = (int) Math.floorMod(second, (long) slotSecond.length);
                if (slotSecond[i] != second) {
                    slotSecond[i] = second;
                    slotCount[i] = 0;
                }
                if (slotCount[i] < budget) {
                    slotCount[i]++;
                    return delay;
                }
            }
            return retryAfterMax;
        }
    }

    private BusinessException busy() {
        return new BusinessException(503, "LOGIN_BUSY", "Hệ thống đang xử lý nhiều lượt đăng nhập, vui lòng thử lại sau.",
                Map.of("retryAfter", nextRetryAfter()));
    }

    @FunctionalInterface
    public interface Permit extends AutoCloseable {
        @Override
        void close();
    }
}
