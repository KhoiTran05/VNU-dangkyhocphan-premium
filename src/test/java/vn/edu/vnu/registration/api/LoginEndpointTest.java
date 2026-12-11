package vn.edu.vnu.registration.api;

import com.fasterxml.jackson.databind.ObjectMapper;
import org.junit.jupiter.api.Test;
import vn.edu.vnu.registration.domain.RegistrationService;
import vn.edu.vnu.registration.domain.auth.AuthService;
import vn.edu.vnu.registration.domain.auth.model.*;
import vn.edu.vnu.registration.domain.exception.BusinessException;
import vn.edu.vnu.registration.domain.port.AccountRepository;
import vn.edu.vnu.registration.domain.port.RegistrationPeriodRepository;
import vn.edu.vnu.registration.domain.port.TokenGateway;

import java.time.Clock;
import java.time.Instant;
import java.time.ZoneOffset;
import java.util.Optional;

import static org.assertj.core.api.Assertions.*;
import static org.mockito.Mockito.*;
import static vn.edu.vnu.registration.api.ApiDtos.LoginRequest;

/** Thứ tự trong POST /auth/login: vách ngăn trước, giới hạn theo mã sau, rồi mới kiểm mật khẩu. */
class LoginEndpointTest {
    private static final Instant NOW = Instant.parse("2026-10-25T03:00:00Z");
    private final Clock clock = Clock.fixed(NOW, ZoneOffset.UTC);

    private ApiController controller(LoginGate gate, MemoryRateLimiter limiter) {
        var accounts = mock(AccountRepository.class);
        when(accounts.accountByCode("SV1")).thenReturn(Optional.of(new Account(1, "SV1", "Sinh viên 1", "hash-of-pw", Role.STUDENT)));
        var periods = mock(RegistrationPeriodRepository.class);
        when(periods.currentPeriod()).thenReturn(Optional.of(new RegistrationPeriod("2026-1", NOW.minusSeconds(3600), NOW.minusSeconds(60), NOW.plusSeconds(3600), PeriodStatus.OPEN, 20)));
        var tokens = mock(TokenGateway.class);
        when(tokens.issue(any())).thenReturn(new Token("token-1", "Bearer", 3600));
        var auth = new AuthService(accounts, periods, tokens, (raw, hash) -> "pw".equals(raw) && "hash-of-pw".equals(hash), "dummy", clock);
        var service = new RegistrationService(auth, null, null, null, clock);
        return new ApiController(service, limiter, gate, new ObjectMapper(), clock);
    }

    private static int status(Runnable action) {
        try { action.run(); return 200; }
        catch (BusinessException e) { return e.status(); }
    }

    @Test
    void busyRejectionsDoNotConsumePerCodeLoginQuota() {
        var gate = new LoginGate(true, 1, 0, 0, 1, 1);
        var api = controller(gate, new MemoryRateLimiter(clock, 1_000, 1_000, 2));
        var request = new LoginRequest("SV1", "pw");

        try (var held = gate.enter()) {
            for (int i = 0; i < 5; i++) assertThat(status(() -> api.login(request))).isEqualTo(503);
        }
        // Hạn mức 2 lần/phút vẫn còn nguyên sau 5 lần bị 503.
        assertThat(api.login(request).accessToken()).isEqualTo("token-1");
        assertThat(status(() -> api.login(request))).isEqualTo(200);
        assertThat(status(() -> api.login(request))).isEqualTo(429);
        assertThat(gate.inside()).isZero();
    }

    @Test
    void permitIsReturnedWhenLoginFails() {
        var gate = new LoginGate(true, 1, 0, 0, 1, 1);
        var api = controller(gate, new MemoryRateLimiter(clock, 1_000, 1_000, 1_000));
        assertThat(status(() -> api.login(new LoginRequest("SV1", "sai")))).isEqualTo(401);
        assertThat(status(() -> api.login(new LoginRequest("SV1", "x".repeat(40) + "ệ".repeat(20))))).isEqualTo(400);
        assertThat(gate.inside()).isZero();
        assertThat(status(() -> api.login(new LoginRequest("SV1", "pw")))).isEqualTo(200);
    }

    @Test
    void busyResponseCarriesRetryAfterHeader() {
        var handler = new ApiExceptionHandler();
        var busy = new BusinessException(503, "LOGIN_BUSY", "bận", java.util.Map.of("retryAfter", 1));
        var response = handler.business(busy);
        assertThat(response.getStatusCode().value()).isEqualTo(503);
        assertThat(response.getHeaders().getFirst("Retry-After")).isEqualTo("1");
        assertThat(response.getBody().code()).isEqualTo("LOGIN_BUSY");

        var noDetails = handler.business(new BusinessException(503, "AUTH_NOT_CONFIGURED", "chưa cấu hình"));
        assertThat(noDetails.getHeaders().getFirst("Retry-After")).isNull();
    }
}
