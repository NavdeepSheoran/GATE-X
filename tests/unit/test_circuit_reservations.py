"""Tests for generation-aware circuit breaker reservations."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

import pytest

from gatex.resilience.circuit_breaker import (
    CircuitBreakerRegistry,
    CircuitState,
)


class FakeClock:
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
        cooldown_seconds=10,
        half_open_max_probes=1,
        clock=clock,
    )


def reserve(registry, upstream_id="upstream-1"):
    reservation = registry.reserve_request(upstream_id)
    assert reservation is not None
    return reservation


def open_circuit(registry, upstream_id="upstream-1"):
    for index in range(3):
        reservation = reserve(registry, upstream_id)
        assert registry.complete_failure(reservation) is (index == 2)

    assert registry.get_state(upstream_id) == CircuitState.OPEN


# --- Reservation identity ---


def test_closed_circuit_reservation(registry):
    reservation = reserve(registry)

    assert reservation.upstream_id == "upstream-1"
    assert reservation.generation == 0
    assert reservation.is_probe is False
    assert reservation.reservation_id


@pytest.mark.parametrize("count", [2, 10, 100, 1000])
def test_unique_reservation_ids(registry, count):
    reservations = [
        reserve(registry)
        for _ in range(count)
    ]

    identifiers = {
        reservation.reservation_id
        for reservation in reservations
    }

    assert len(identifiers) == count

    for reservation in reservations:
        assert registry.release_reservation(reservation)


def test_closed_reservation_success(registry):
    reservation = reserve(registry)

    assert registry.complete_success(reservation) is True
    assert registry.get_state("upstream-1") == CircuitState.CLOSED


def test_closed_reservation_release(registry):
    reservation = reserve(registry)

    assert registry.release_reservation(reservation) is True
    assert registry.get_state("upstream-1") == CircuitState.CLOSED


def test_failure_below_threshold(registry):
    reservation = reserve(registry)

    assert registry.complete_failure(reservation) is False
    assert registry.get_state("upstream-1") == CircuitState.CLOSED


def test_failure_threshold(registry):
    open_circuit(registry)

    assert registry.reserve_request("upstream-1") is None


def test_success_resets_failures(registry):
    for _ in range(2):
        registry.complete_failure(reserve(registry))

    registry.complete_success(reserve(registry))
    registry.complete_failure(reserve(registry))

    assert registry.get_state("upstream-1") == CircuitState.CLOSED


# --- Single-use completion ---


@pytest.mark.parametrize(
    "first_action",
    [
        "complete_success",
        "complete_failure",
        "release_reservation",
    ],
)
@pytest.mark.parametrize(
    "second_action",
    [
        "complete_success",
        "complete_failure",
        "release_reservation",
    ],
)
def test_reservation_cannot_be_consumed_twice(
    registry,
    first_action,
    second_action,
):
    reservation = reserve(registry)

    getattr(registry, first_action)(reservation)

    assert getattr(
        registry,
        second_action,
    )(reservation) is False


def test_duplicate_failure_does_not_trip_circuit(registry):
    reservation = reserve(registry)

    for _ in range(100):
        assert registry.complete_failure(reservation) is False

    assert registry.get_state("upstream-1") == CircuitState.CLOSED

    assert registry.complete_failure(reserve(registry)) is False
    assert registry.complete_failure(reserve(registry)) is True


# --- Invalid reservation protection ---


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("upstream_id", "unknown"),
        ("generation", 999),
        ("reservation_id", "invalid-reservation"),
        ("is_probe", True),
    ],
)
@pytest.mark.parametrize(
    "action",
    [
        "complete_success",
        "complete_failure",
        "release_reservation",
    ],
)
def test_modified_reservation_rejected(
    registry,
    field,
    value,
    action,
):
    original = reserve(registry)
    modified = replace(original, **{field: value})

    assert getattr(registry, action)(modified) is False
    assert registry.complete_success(original) is True


def test_reservation_from_another_registry_rejected(
    registry,
    clock,
):
    other = CircuitBreakerRegistry(clock=clock)

    foreign = reserve(other)
    local = reserve(registry)

    assert registry.complete_success(foreign) is False
    assert registry.release_reservation(foreign) is False
    assert registry.complete_success(local) is True
    assert other.complete_success(foreign) is True


# --- Cooldown and recovery ---


@pytest.mark.parametrize("elapsed", [0, 1, 5, 9.999])
def test_open_circuit_rejects_reservations(
    registry,
    clock,
    elapsed,
):
    open_circuit(registry)
    clock.advance(elapsed)

    assert registry.reserve_request("upstream-1") is None


@pytest.mark.parametrize("elapsed", [10, 11, 100])
def test_half_open_reservation(registry, clock, elapsed):
    open_circuit(registry)
    clock.advance(elapsed)

    reservation = reserve(registry)

    assert reservation.is_probe is True
    assert reservation.generation > 0

    assert (
        registry.get_state("upstream-1")
        == CircuitState.HALF_OPEN
    )

    assert registry.reserve_request("upstream-1") is None


def test_successful_probe_closes_circuit(registry, clock):
    open_circuit(registry)
    clock.advance(10)

    probe = reserve(registry)

    assert registry.complete_success(probe) is True
    assert registry.get_state("upstream-1") == CircuitState.CLOSED

    next_request = reserve(registry)

    assert next_request.is_probe is False
    assert next_request.generation > probe.generation
    assert registry.release_reservation(next_request)


def test_failed_probe_reopens_circuit(registry, clock):
    open_circuit(registry)
    clock.advance(10)

    probe = reserve(registry)

    assert registry.complete_failure(probe) is True
    assert registry.get_state("upstream-1") == CircuitState.OPEN
    assert registry.reserve_request("upstream-1") is None


def test_failed_probe_restarts_cooldown(registry, clock):
    open_circuit(registry)
    clock.advance(10)

    registry.complete_failure(reserve(registry))

    clock.advance(9)

    assert registry.reserve_request("upstream-1") is None

    clock.advance(1)

    assert reserve(registry).is_probe is True


def test_cancelled_probe_restores_capacity(registry, clock):
    open_circuit(registry)
    clock.advance(10)

    probe = reserve(registry)

    assert registry.reserve_request("upstream-1") is None
    assert registry.release_reservation(probe) is True

    replacement = reserve(registry)

    assert replacement.is_probe is True
    assert replacement.reservation_id != probe.reservation_id
    assert replacement.generation == probe.generation


def test_duplicate_release_cannot_release_replacement(
    registry,
    clock,
):
    open_circuit(registry)
    clock.advance(10)

    original = reserve(registry)

    assert registry.release_reservation(original) is True

    replacement = reserve(registry)

    assert registry.release_reservation(original) is False
    assert registry.reserve_request("upstream-1") is None
    assert registry.complete_success(replacement) is True


# --- Stale request protection ---


@pytest.mark.parametrize(
    "action",
    [
        "complete_success",
        "complete_failure",
        "release_reservation",
    ],
)
def test_old_closed_request_cannot_change_open_circuit(
    registry,
    action,
):
    old = reserve(registry)

    open_circuit(registry)

    assert getattr(registry, action)(old) is False
    assert registry.get_state("upstream-1") == CircuitState.OPEN


@pytest.mark.parametrize(
    "action",
    [
        "complete_success",
        "complete_failure",
        "release_reservation",
    ],
)
def test_old_request_cannot_corrupt_recovery(
    registry,
    clock,
    action,
):
    old = reserve(registry)

    open_circuit(registry)
    clock.advance(10)

    probe = reserve(registry)

    assert probe.generation > old.generation
    assert getattr(registry, action)(old) is False

    assert (
        registry.get_state("upstream-1")
        == CircuitState.HALF_OPEN
    )

    assert registry.reserve_request("upstream-1") is None
    assert registry.complete_success(probe) is True


@pytest.mark.parametrize(
    "action",
    [
        "complete_success",
        "complete_failure",
        "release_reservation",
    ],
)
def test_old_probe_cannot_corrupt_next_recovery(
    registry,
    clock,
    action,
):
    open_circuit(registry)
    clock.advance(10)

    old_probe = reserve(registry)

    assert registry.complete_failure(old_probe) is True

    clock.advance(10)

    new_probe = reserve(registry)

    assert new_probe.generation > old_probe.generation
    assert getattr(registry, action)(old_probe) is False
    assert registry.reserve_request("upstream-1") is None
    assert registry.complete_success(new_probe) is True


@pytest.mark.parametrize("cycles", [1, 3, 10, 50])
def test_repeated_generations(registry, clock, cycles):
    previous_generation = -1

    for _ in range(cycles):
        open_circuit(registry)
        clock.advance(10)

        probe = reserve(registry)

        assert probe.generation > previous_generation

        previous_generation = probe.generation

        assert registry.complete_success(probe) is True


# --- Multiple probes ---


@pytest.mark.parametrize("limit", [1, 2, 3, 5, 10])
def test_tracked_probe_capacity(clock, limit):
    registry = CircuitBreakerRegistry(
        failure_threshold=3,
        cooldown_seconds=10,
        half_open_max_probes=limit,
        clock=clock,
    )

    open_circuit(registry)
    clock.advance(10)

    probes = [
        reserve(registry)
        for _ in range(limit)
    ]

    assert all(probe.is_probe for probe in probes)
    assert registry.reserve_request("upstream-1") is None

    assert registry.release_reservation(probes[0]) is True

    replacement = reserve(registry)

    assert registry.reserve_request("upstream-1") is None
    assert registry.release_reservation(replacement) is True

    for probe in probes[1:]:
        assert registry.release_reservation(probe) is True


@pytest.mark.parametrize("limit", [2, 3, 5])
def test_success_invalidates_other_recovery_probes(
    clock,
    limit,
):
    registry = CircuitBreakerRegistry(
        failure_threshold=3,
        cooldown_seconds=10,
        half_open_max_probes=limit,
        clock=clock,
    )

    open_circuit(registry)
    clock.advance(10)

    probes = [
        reserve(registry)
        for _ in range(limit)
    ]

    assert registry.complete_success(probes[0]) is True

    for probe in probes[1:]:
        assert registry.complete_success(probe) is False
        assert registry.complete_failure(probe) is False
        assert registry.release_reservation(probe) is False

    assert registry.get_state("upstream-1") == CircuitState.CLOSED


@pytest.mark.parametrize("limit", [2, 3, 5])
def test_failure_invalidates_other_recovery_probes(
    clock,
    limit,
):
    registry = CircuitBreakerRegistry(
        failure_threshold=3,
        cooldown_seconds=10,
        half_open_max_probes=limit,
        clock=clock,
    )

    open_circuit(registry)
    clock.advance(10)

    probes = [
        reserve(registry)
        for _ in range(limit)
    ]

    assert registry.complete_failure(probes[0]) is True

    for probe in probes[1:]:
        assert registry.complete_success(probe) is False
        assert registry.complete_failure(probe) is False
        assert registry.release_reservation(probe) is False

    assert registry.get_state("upstream-1") == CircuitState.OPEN


# --- Upstream isolation ---


def test_reservations_are_upstream_specific(registry):
    first = reserve(registry, "upstream-1")
    second = reserve(registry, "upstream-2")

    open_circuit(registry, "upstream-1")

    assert registry.complete_success(first) is False
    assert registry.complete_success(second) is True

    assert registry.get_state("upstream-1") == CircuitState.OPEN
    assert registry.get_state("upstream-2") == CircuitState.CLOSED


def test_recovery_isolation(registry, clock):
    open_circuit(registry, "upstream-1")
    open_circuit(registry, "upstream-2")

    clock.advance(10)

    first = reserve(registry, "upstream-1")
    second = reserve(registry, "upstream-2")

    assert registry.release_reservation(first) is True

    assert registry.can_attempt("upstream-1") is True
    assert registry.can_attempt("upstream-2") is False

    assert registry.complete_success(second) is True


# --- Legacy compatibility ---


def test_legacy_release_cannot_release_tracked_probe(
    registry,
    clock,
):
    open_circuit(registry)
    clock.advance(10)

    probe = reserve(registry)

    registry.release_probe("upstream-1")

    assert registry.reserve_request("upstream-1") is None
    assert registry.complete_success(probe) is True


def test_legacy_and_tracked_probe_capacity(clock):
    registry = CircuitBreakerRegistry(
        failure_threshold=3,
        cooldown_seconds=10,
        half_open_max_probes=2,
        clock=clock,
    )

    open_circuit(registry)
    clock.advance(10)

    assert registry.allow_request("upstream-1") is True

    tracked = reserve(registry)

    assert registry.reserve_request("upstream-1") is None

    registry.release_probe("upstream-1")
    registry.release_probe("upstream-1")

    replacement = reserve(registry)

    assert registry.reserve_request("upstream-1") is None
    assert registry.release_reservation(tracked) is True
    assert registry.release_reservation(replacement) is True


def test_legacy_failure_while_open_does_not_extend_cooldown(
    registry,
    clock,
):
    open_circuit(registry)
    clock.advance(5)

    registry.record_failure("upstream-1")

    clock.advance(5)

    assert reserve(registry).is_probe is True


# --- Concurrent reservations ---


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
def test_concurrent_tracked_reservations(
    clock,
    workers,
    limit,
):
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
        return registry.reserve_request("upstream-1")

    with ThreadPoolExecutor(max_workers=workers) as executor:
        results = list(executor.map(attempt, range(workers)))

    granted = [
        result
        for result in results
        if result is not None
    ]

    assert len(granted) == limit
    assert results.count(None) == workers - limit

    assert len({
        result.reservation_id
        for result in granted
    }) == limit

    for reservation in granted:
        assert registry.release_reservation(reservation)


@pytest.mark.parametrize("workers", [2, 8, 16, 32])
@pytest.mark.parametrize(
    "action",
    ["complete_success", "release_reservation"],
)
def test_concurrent_duplicate_completion(
    registry,
    workers,
    action,
):
    reservation = reserve(registry)
    barrier = Barrier(workers, timeout=10)

    def complete(_):
        barrier.wait()
        return getattr(registry, action)(reservation)

    with ThreadPoolExecutor(max_workers=workers) as executor:
        results = list(executor.map(complete, range(workers)))

    assert results.count(True) == 1
    assert results.count(False) == workers - 1


@pytest.mark.parametrize("workers", [2, 8, 16, 32])
def test_concurrent_duplicate_probe_failure(
    registry,
    clock,
    workers,
):
    open_circuit(registry)
    clock.advance(10)

    probe = reserve(registry)
    barrier = Barrier(workers, timeout=10)

    def fail(_):
        barrier.wait()
        return registry.complete_failure(probe)

    with ThreadPoolExecutor(max_workers=workers) as executor:
        results = list(executor.map(fail, range(workers)))

    assert results.count(True) == 1
    assert results.count(False) == workers - 1
    assert registry.get_state("upstream-1") == CircuitState.OPEN


@pytest.mark.parametrize("workers", [2, 8, 16, 32])
def test_concurrent_success_and_release(
    registry,
    clock,
    workers,
):
    open_circuit(registry)
    clock.advance(10)

    probe = reserve(registry)
    barrier = Barrier(workers, timeout=10)

    def finish(index):
        barrier.wait()

        if index % 2 == 0:
            return registry.complete_success(probe)

        return registry.release_reservation(probe)

    with ThreadPoolExecutor(max_workers=workers) as executor:
        results = list(executor.map(finish, range(workers)))

    assert results.count(True) == 1
    assert results.count(False) == workers - 1
    assert registry.can_attempt("upstream-1") is True


# --- Reservation lifecycle ---


@pytest.mark.parametrize("count", [10, 100, 1000])
def test_completed_reservations_are_removed(registry, count):
    for _ in range(count):
        reservation = reserve(registry)

        assert registry.complete_success(reservation) is True

    assert not registry._circuits["upstream-1"].reservations


def test_transition_clears_outstanding_reservations(registry):
    old_requests = [
        reserve(registry)
        for _ in range(100)
    ]

    open_circuit(registry)

    assert not registry._circuits["upstream-1"].reservations

    for reservation in old_requests:
        assert registry.release_reservation(reservation) is False