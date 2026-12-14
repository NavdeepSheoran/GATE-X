"""Unit tests for per-upstream circuit breaker."""

from gatex.resilience.circuit_breaker import CircuitBreakerRegistry, CircuitState


class FakeClock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_circuit_opens_after_threshold_and_recovers_after_cooldown() -> None:
    clock = FakeClock()
    cb = CircuitBreakerRegistry(
        failure_threshold=5,
        cooldown_seconds=30.0,
        half_open_max_probes=1,
        clock=clock,
    )

    for _ in range(4):
        assert cb.allow_request("u1") is True
        cb.record_failure("u1")
        assert cb.get_state("u1") == CircuitState.CLOSED

    assert cb.allow_request("u1") is True
    cb.record_failure("u1")
    assert cb.get_state("u1") == CircuitState.OPEN
    assert cb.allow_request("u1") is False

    # Advance past cooldown -> HALF_OPEN allows 1 bounded probe
    clock.advance(30.0)
    assert cb.allow_request("u1") is True
    assert cb.allow_request("u1") is False

    # Probe succeeds -> CLOSED
    cb.record_success("u1")
    assert cb.get_state("u1") == CircuitState.CLOSED
    assert cb.allow_request("u1") is True


def test_half_open_failure_reopens_circuit() -> None:
    clock = FakeClock()
    cb = CircuitBreakerRegistry(failure_threshold=2, cooldown_seconds=10.0, clock=clock)
    cb.record_failure("u1")
    cb.record_failure("u1")
    assert cb.get_state("u1") == CircuitState.OPEN

    clock.advance(10.0)
    assert cb.allow_request("u1") is True
    cb.record_failure("u1")
    assert cb.get_state("u1") == CircuitState.OPEN

