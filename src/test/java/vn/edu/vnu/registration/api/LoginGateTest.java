package vn.edu.vnu.registration.api;

import org.junit.jupiter.api.Test;
import vn.edu.vnu.registration.domain.exception.BusinessException;

import java.util.ArrayList;
import java.util.Map;
import java.util.concurrent.*;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicLong;

import static org.assertj.core.api.Assertions.*;

class LoginGateTest {
    private static void assertBusy(Runnable action) {
        assertThatThrownBy(action::run).isInstanceOfSatisfying(BusinessException.class, e -> {
            assertThat(e.status()).isEqualTo(503);
            assertThat(e.body().code()).isEqualTo("LOGIN_BUSY");
            assertThat(e.body().details()).isEqualTo(Map.of("retryAfter", 1));
        });
    }

    @Test
    void rejectsImmediatelyWhenRunningAndWaitingSlotsAreFull() {
        var gate = new LoginGate(true, 1, 0, 5_000, 1, 1);
        var first = gate.enter();
        long start = System.nanoTime();
        assertBusy(gate::enter);
        assertThat((System.nanoTime() - start) / 1_000_000).as("hàng chờ đầy phải từ chối ngay, không chờ maxWait").isLessThan(1_000);
        assertThat(gate.inside()).isEqualTo(1);
        first.close();
        assertThat(gate.inside()).isZero();
        gate.enter().close();
    }

    @Test
    void waiterGetsSlotWhenReleasedAndTimesOutOtherwise() throws Exception {
        var gate = new LoginGate(true, 1, 1, 200, 1, 1);
        var holder = gate.enter();
        var pool = Executors.newSingleThreadExecutor();
        try {
            long start = System.nanoTime();
            var timedOut = pool.submit(() -> { gate.enter().close(); return null; });
            assertThatThrownBy(timedOut::get).hasCauseInstanceOf(BusinessException.class);
            assertThat((System.nanoTime() - start) / 1_000_000).isGreaterThanOrEqualTo(150);
            assertThat(gate.inside()).isEqualTo(1);

            var waiter = pool.submit(() -> { try (var p = gate.enter()) { return gate.inside(); } });
            Thread.sleep(50);
            holder.close();
            assertThat(waiter.get(2, TimeUnit.SECONDS)).isEqualTo(1);
            assertThat(gate.inside()).isZero();
        } finally {
            pool.shutdownNow();
        }
    }

    @Test
    void closeIsIdempotentAndDisabledGateNeverRejects() {
        var gate = new LoginGate(true, 1, 0, 0, 1, 1);
        var permit = gate.enter();
        permit.close();
        permit.close();
        var a = gate.enter();
        assertBusy(gate::enter);
        a.close();

        var off = new LoginGate(false, 1, 0, 0, 1, 1);
        var permits = new ArrayList<LoginGate.Permit>();
        for (int i = 0; i < 10; i++) permits.add(off.enter());
        permits.forEach(LoginGate.Permit::close);
    }

    @Test
    void neverRunsMoreThanMaxConcurrentUnderContention() throws Exception {
        var gate = new LoginGate(true, 2, 100, 5_000, 1, 1);
        var running = new AtomicInteger();
        var peak = new AtomicInteger();
        var pool = Executors.newFixedThreadPool(16);
        try {
            var tasks = new ArrayList<Callable<Void>>();
            for (int i = 0; i < 64; i++) {
                tasks.add(() -> {
                    try (var p = gate.enter()) {
                        peak.accumulateAndGet(running.incrementAndGet(), Math::max);
                        Thread.sleep(2);
                        running.decrementAndGet();
                    }
                    return null;
                });
            }
            for (var f : pool.invokeAll(tasks)) f.get();
        } finally {
            pool.shutdownNow();
        }
        assertThat(peak.get()).isBetween(1, 2);
        assertThat(gate.inside()).isZero();
    }

    @Test
    void defaultConcurrencyLeavesOneCpuButNeverZero() {
        var gate = new LoginGate(true, 0, 30, 2_000, 1, 1);
        assertThat(gate.maxConcurrent()).isEqualTo(Math.max(1, Runtime.getRuntime().availableProcessors() - 1));
        assertThatThrownBy(() -> new LoginGate(true, -1, 0, 0, 1, 1)).isInstanceOf(IllegalArgumentException.class);
        assertThatThrownBy(() -> new LoginGate(true, 1, 0, 0, 0, 0)).isInstanceOf(IllegalArgumentException.class);
        assertThatThrownBy(() -> new LoginGate(true, 1, 0, 0, 5, 4)).isInstanceOf(IllegalArgumentException.class);
    }

    private static int retryAfterOfRejection(LoginGate gate) {
        try {
            gate.enter().close();
        } catch (BusinessException e) {
            return (Integer) ((Map<?, ?>) e.body().details()).get("retryAfter");
        }
        throw new AssertionError("expected LOGIN_BUSY");
    }

    @Test
    void adaptiveRetryAfterBooksEarliestSecondWithRoom() {
        var nanos = new AtomicLong(10_000_000_000L);
        var gate = new LoginGate(true, 1, 0, 0, 1, 3, nanos::get);
        // Chưa đo được: giả định 0,1 s mỗi lượt, 1 suất, nên mỗi giây hẹn ceil(10 * 1,5) = 15 lượt.
        assertThat(gate.retryBudgetPerSecond()).isEqualTo(15);
        try (var held = gate.enter()) {
            var delays = new ArrayList<Integer>();
            for (int i = 0; i < 50; i++) delays.add(retryAfterOfRejection(gate));
            assertThat(delays.subList(0, 15)).containsOnly(1);
            assertThat(delays.subList(15, 30)).containsOnly(2);
            assertThat(delays.subList(30, 50)).containsOnly(3);
            // Sang giây sau: giây 12 và 13 đã đủ hẹn, giây 14 còn trống.
            nanos.addAndGet(1_000_000_000L);
            assertThat(retryAfterOfRejection(gate)).isEqualTo(3);
            // Lịch cũ đã qua thì được dùng lại.
            nanos.addAndGet(10_000_000_000L);
            assertThat(retryAfterOfRejection(gate)).isEqualTo(1);
        }
    }

    @Test
    void retryBudgetFollowsMeasuredServiceTime() {
        var nanos = new AtomicLong();
        var gate = new LoginGate(true, 2, 0, 0, 1, 60, nanos::get);
        for (int i = 0; i < 60; i++) {
            var permit = gate.enter();
            nanos.addAndGet(400_000_000L);
            permit.close();
        }
        // 2 suất, 0,4 s mỗi lượt: 5 lượt mỗi giây, hẹn tối đa ceil(5 * 1,5) = 8 lượt mỗi giây.
        assertThat(gate.retryBudgetPerSecond()).isEqualTo(8);
    }
}
