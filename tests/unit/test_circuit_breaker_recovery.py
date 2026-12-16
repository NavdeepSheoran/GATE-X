"""Regression tests for circuit breaker eligibility and recovery."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from gatex.resilience.circuit_breaker import (
    CircuitBreakerRegistry,
    CircuitState,
)


class FakeClock:
    """Deterministic monotonic clock for recovery testing."""

    def __init__(self):
        self.current = 100.0

    def __call__(self):
        return self.current

    def advance(self, seconds):
        self.current += seconds


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def registry(clock):
    return CircuitBreakerRegistry(
        failure_threshold=3,
        cooldown_seconds=10.0,
        half_open_max_probes=1,
        clock=clock,
    )


def open_circuit(registry, upstream_id="upstream-1"):
    for _ in range(3):
        registry.record_failure(upstream_id)

    assert registry.get_state(upstream_id) == CircuitState.OPEN


# --- Constructor validation ---


@pytest.mark.parametrize("threshold", [0, -1, -100])
def test_invalid_failure_threshold(threshold):
    with pytest.raises(ValueError):
        CircuitBreakerRegistry(failure_threshold=threshold)


@pytest.mark.parametrize("cooldown", [0, -1, -30])
def test_invalid_cooldown(cooldown):
    with pytest.raises(ValueError):
        CircuitBreakerRegistry(cooldown_seconds=cooldown)


@pytest.mark.parametrize("limit", [0, -1, -10])
def test_invalid_probe_limit(limit):
    with pytest.raises(ValueError):
        CircuitBreakerRegistry(half_open_max_probes=limit)


# --- Closed circuit behavior ---


def test_new_circuit_is_closed(registry):
    assert registry.get_state("upstream-1") == CircuitState.CLOSED


def test_closed_circuit_is_eligible(registry):
    assert registry.can_attempt("upstream-1") is True


def test_closed_circuit_allows_requests(registry):
    for _ in range(100):
        assert registry.allow_request("upstream-1") is True


def test_failure_below_threshold(registry):
    registry.record_failure("upstream-1")
    registry.record_failure("upstream-1")

    assert registry.get_state("upstream-1") == CircuitState.CLOSED
    assert registry.can_attempt("upstream-1") is True


def test_success_resets_failure_count(registry):
    registry.record_failure("upstream-1")
    registry.record_failure("upstream-1")

    registry.record_success("upstream-1")
    registry.record_failure("upstream-1")

    assert registry.get_state("upstream-1") == CircuitState.CLOSED


def test_threshold_opens_circuit(registry):
    open_circuit(registry)

    assert registry.can_attempt("upstream-1") is False
    assert registry.allow_request("upstream-1") is False


# --- Cooldown boundaries ---


@pytest.mark.parametrize("elapsed", [0, 1, 5, 9, 9.999])
def test_cooldown_not_completed(registry, clock, elapsed):
    open_circuit(registry)
    clock.advance(elapsed)

    assert registry.can_attempt("upstream-1") is False
    assert registry.allow_request("upstream-1") is False
    assert registry.get_state("upstream-1") == CircuitState.OPEN


@pytest.mark.parametrize("elapsed", [10, 10.001, 20, 100])
def test_cooldown_completed(registry, clock, elapsed):
    open_circuit(registry)
    clock.advance(elapsed)

    assert registry.can_attempt("upstream-1") is True
    assert registry.allow_request("upstream-1") is True

    assert (
        registry.get_state("upstream-1")
        == CircuitState.HALF_OPEN
    )


# --- Non-reserving eligibility checks ---


@pytest.mark.parametrize("checks", [1, 10, 100, 1000])
def test_eligibility_does_not_consume_probe(
    registry,
    clock,
    checks,
):
    open_circuit(registry)
    clock.advance(10)

    for _ in range(checks):
        assert registry.can_attempt("upstream-1") is True

    assert registry.allow_request("upstream-1") is True
    assert registry.allow_request("upstream-1") is False


def test_half_open_eligibility_does_not_reserve(
    registry,
    clock,
):
    open_circuit(registry)
    clock.advance(10)

    assert (
        registry.get_state("upstream-1")
        == CircuitState.HALF_OPEN
    )

    for _ in range(100):
        assert registry.can_attempt("upstream-1") is True

    assert registry.allow_request("upstream-1") is True
    assert registry.can_attempt("upstream-1") is False


@pytest.mark.parametrize("count", [2, 3, 5, 10])
def test_unselected_upstreams_keep_probe_capacity(
    registry,
    clock,
    count,
):
    upstreams = [
        f"upstream-{index}"
        for index in range(count)
    ]

    for upstream_id in upstreams:
        open_circuit(registry, upstream_id)

    clock.advance(10)

    eligible = [
        upstream_id
        for upstream_id in upstreams
        if registry.can_attempt(upstream_id)
    ]

    assert len(eligible) == count

    selected = eligible[0]

    assert registry.allow_request(selected) is True
    assert registry.can_attempt(selected) is False

    for upstream_id in eligible[1:]:
        assert registry.can_attempt(upstream_id) is True
        assert registry.allow_request(upstream_id) is True


# --- Probe limits ---


@pytest.mark.parametrize("limit", [1, 2, 3, 5, 10])
def test_half_open_probe_limit(clock, limit):
    registry = CircuitBreakerRegistry(
        failure_threshold=3,
        cooldown_seconds=10,
        half_open_max_probes=limit,
        clock=clock,
    )

    open_circuit(registry)
    clock.advance(10)

    for _ in range(limit):
        assert registry.allow_request("upstream-1") is True

    assert registry.allow_request("upstream-1") is False
    assert registry.can_attempt("upstream-1") is False


# --- Probe release ---


def test_released_probe_can_be_reserved_again(
    registry,
    clock,
):
    open_circuit(registry)
    clock.advance(10)

    assert registry.allow_request("upstream-1") is True
    assert registry.allow_request("upstream-1") is False

    registry.release_probe("upstream-1")

    assert registry.can_attempt("upstream-1") is True
    assert registry.allow_request("upstream-1") is True


def test_release_does_not_close_half_open_circuit(
    registry,
    clock,
):
    open_circuit(registry)
    clock.advance(10)

    assert registry.allow_request("upstream-1") is True

    registry.release_probe("upstream-1")

    assert (
        registry.get_state("upstream-1")
        == CircuitState.HALF_OPEN
    )


def test_release_without_reservation(registry, clock):
    open_circuit(registry)
    clock.advance(10)

    registry.get_state("upstream-1")
    registry.release_probe("upstream-1")

    assert registry.allow_request("upstream-1") is True
    assert registry.allow_request("upstream-1") is False


def test_release_closed_circuit(registry):
    registry.release_probe("upstream-1")

    assert registry.get_state("upstream-1") == CircuitState.CLOSED


def test_release_open_circuit(registry):
    open_circuit(registry)

    registry.release_probe("upstream-1")

    assert registry.get_state("upstream-1") == CircuitState.OPEN
    assert registry.can_attempt("upstream-1") is False


def test_release_unknown_upstream(registry):
    registry.release_probe("unknown")

    assert registry.get_state("unknown") == CircuitState.CLOSED


@pytest.mark.parametrize("limit", [2, 3, 5])
def test_release_restores_only_one_slot(clock, limit):
    registry = CircuitBreakerRegistry(
        failure_threshold=3,
        cooldown_seconds=10,
        half_open_max_probes=limit,
        clock=clock,
    )

    open_circuit(registry)
    clock.advance(10)

    for _ in range(limit):
        assert registry.allow_request("upstream-1") is True

    registry.release_probe("upstream-1")

    assert registry.allow_request("upstream-1") is True
    assert registry.allow_request("upstream-1") is False


# --- Recovery outcomes ---


def test_successful_probe_closes_circuit(registry, clock):
    open_circuit(registry)
    clock.advance(10)

    assert registry.allow_request("upstream-1") is True

    registry.record_success("upstream-1")

    assert registry.get_state("upstream-1") == CircuitState.CLOSED

    for _ in range(20):
        assert registry.allow_request("upstream-1") is True


def test_failed_probe_reopens_circuit(registry, clock):
    open_circuit(registry)
    clock.advance(10)

    assert registry.allow_request("upstream-1") is True

    registry.record_failure("upstream-1")

    assert registry.get_state("upstream-1") == CircuitState.OPEN
    assert registry.can_attempt("upstream-1") is False


def test_failed_probe_restarts_cooldown(registry, clock):
    open_circuit(registry)
    clock.advance(10)

    assert registry.allow_request("upstream-1") is True

    registry.record_failure("upstream-1")
    clock.advance(9)

    assert registry.can_attempt("upstream-1") is False

    clock.advance(1)

    assert registry.can_attempt("upstream-1") is True
    assert registry.allow_request("upstream-1") is True


@pytest.mark.parametrize("cycles", [1, 3, 10])
def test_repeated_recovery_failures(registry, clock, cycles):
    open_circuit(registry)

    for _ in range(cycles):
        clock.advance(10)

        assert registry.allow_request("upstream-1") is True

        registry.record_failure("upstream-1")

        assert (
            registry.get_state("upstream-1")
            == CircuitState.OPEN
        )

    clock.advance(10)

    assert registry.allow_request("upstream-1") is True

    registry.record_success("upstream-1")

    assert registry.get_state("upstream-1") == CircuitState.CLOSED


# --- Upstream isolation ---


def test_open_circuit_does_not_block_other_upstream(registry):
    open_circuit(registry, "upstream-1")

    assert registry.can_attempt("upstream-1") is False
    assert registry.can_attempt("upstream-2") is True
    assert registry.allow_request("upstream-2") is True


def test_probe_release_is_isolated(registry, clock):
    open_circuit(registry, "upstream-1")
    open_circuit(registry, "upstream-2")

    clock.advance(10)

    assert registry.allow_request("upstream-1") is True
    assert registry.allow_request("upstream-2") is True

    registry.release_probe("upstream-1")

    assert registry.can_attempt("upstream-1") is True
    assert registry.can_attempt("upstream-2") is False


def test_recovery_success_is_isolated(registry, clock):
    open_circuit(registry, "upstream-1")
    open_circuit(registry, "upstream-2")

    clock.advance(10)

    assert registry.allow_request("upstream-1") is True
    assert registry.allow_request("upstream-2") is True

    registry.record_success("upstream-1")

    assert registry.get_state("upstream-1") == CircuitState.CLOSED

    assert (
        registry.get_state("upstream-2")
        == CircuitState.HALF_OPEN
    )

    assert registry.can_attempt("upstream-2") is False


# --- Concurrent probe reservation ---


@pytest.mark.parametrize(
    ("workers", "limit"),
    [
        (2, 1),
        (8, 1),
        (16, 1),
        (32, 1),
        (8, 2),
        (16, 3),
        (32, 5),
    ],
)
def test_concurrent_probe_reservation(clock, workers, limit):
    registry = CircuitBreakerRegistry(
        failure_threshold=3,
        cooldown_seconds=10,
        half_open_max_probes=limit,
        clock=clock,
    )

    open_circuit(registry)
    clock.advance(10)

    barrier = Barrier(workers, timeout=10)

    def attempt(_):
        barrier.wait()
        return registry.allow_request("upstream-1")

    with ThreadPoolExecutor(max_workers=workers) as executor:
        results = list(executor.map(attempt, range(workers)))

    assert results.count(True) == limit
    assert results.count(False) == workers - limit


@pytest.mark.parametrize("workers", [2, 8, 16, 32])
def test_concurrent_eligibility_checks(clock, workers):
    registry = CircuitBreakerRegistry(
        failure_threshold=3,
        cooldown_seconds=10,
        clock=clock,
    )

    open_circuit(registry)
    clock.advance(10)

    barrier = Barrier(workers, timeout=10)

    def check(_):
        barrier.wait()
        return registry.can_attempt("upstream-1")

    with ThreadPoolExecutor(max_workers=workers) as executor:
        results = list(executor.map(check, range(workers)))

    assert all(results)

    assert registry.allow_request("upstream-1") is True
    assert registry.allow_request("upstream-1") is False


@pytest.mark.parametrize("workers", [2, 8, 16])
def test_concurrent_release_restores_capacity(clock, workers):
    registry = CircuitBreakerRegistry(
        failure_threshold=3,
        cooldown_seconds=10,
        half_open_max_probes=workers,
        clock=clock,
    )

    open_circuit(registry)
    clock.advance(10)

    for _ in range(workers):
        assert registry.allow_request("upstream-1") is True

    assert registry.can_attempt("upstream-1") is False

    barrier = Barrier(workers, timeout=10)

    def release(_):
        barrier.wait()
        registry.release_probe("upstream-1")

    with ThreadPoolExecutor(max_workers=workers) as executor:
        list(executor.map(release, range(workers)))

    for _ in range(workers):
        assert registry.allow_request("upstream-1") is True

    assert registry.allow_request("upstream-1") is False