"""Thread-safe circuit breakers with generation-aware reservations."""

import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from uuid import uuid4


class CircuitState(str, Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


@dataclass(frozen=True)
class CircuitReservation:
    """Single-use permission to forward an upstream request."""

    upstream_id: str
    generation: int
    reservation_id: str
    is_probe: bool


@dataclass
class _UpstreamCircuit:
    state: CircuitState = CircuitState.CLOSED
    consecutive_failures: int = 0
    opened_at: float = 0.0
    half_open_in_flight: int = 0
    generation: int = 0
    reservations: dict[str, CircuitReservation] = field(
        default_factory=dict
    )


class CircuitBreakerRegistry:
    """Thread-safe registry of per-upstream circuit breakers."""

    def __init__(
        self,
        failure_threshold: int = 5,
        cooldown_seconds: float = 30.0,
        half_open_max_probes: int = 1,
        clock=time.monotonic,
    ) -> None:
        if failure_threshold < 1:
            raise ValueError("Failure threshold must be positive")

        if cooldown_seconds <= 0:
            raise ValueError("Cooldown must be positive")

        if half_open_max_probes < 1:
            raise ValueError("Half-open probe limit must be positive")

        self._failure_threshold = failure_threshold
        self._cooldown_seconds = cooldown_seconds
        self._half_open_max_probes = half_open_max_probes
        self._clock = clock
        self._lock = threading.Lock()
        self._circuits: dict[str, _UpstreamCircuit] = {}

    def _get(self, upstream_id: str) -> _UpstreamCircuit:
        if upstream_id not in self._circuits:
            self._circuits[upstream_id] = _UpstreamCircuit()

        return self._circuits[upstream_id]

    @staticmethod
    def _transition(
        circuit: _UpstreamCircuit,
        state: CircuitState,
    ) -> None:
        """Invalidate outstanding reservations on state changes."""

        circuit.generation += 1
        circuit.state = state
        circuit.half_open_in_flight = 0
        circuit.reservations.clear()

    def _advance_state(
        self,
        circuit: _UpstreamCircuit,
    ) -> None:
        if (
            circuit.state == CircuitState.OPEN
            and self._clock() - circuit.opened_at
            >= self._cooldown_seconds
        ):
            self._transition(
                circuit,
                CircuitState.HALF_OPEN,
            )

    def _apply_success(
        self,
        circuit: _UpstreamCircuit,
    ) -> None:
        circuit.consecutive_failures = 0

        if circuit.state != CircuitState.CLOSED:
            self._transition(
                circuit,
                CircuitState.CLOSED,
            )

    def _apply_failure(
        self,
        circuit: _UpstreamCircuit,
    ) -> bool:
        """Return True when this failure opens the circuit."""

        if circuit.state == CircuitState.OPEN:
            return False

        if circuit.state == CircuitState.HALF_OPEN:
            self._transition(
                circuit,
                CircuitState.OPEN,
            )
            circuit.opened_at = self._clock()
            return True

        circuit.consecutive_failures += 1

        if (
            circuit.consecutive_failures
            >= self._failure_threshold
        ):
            self._transition(
                circuit,
                CircuitState.OPEN,
            )
            circuit.opened_at = self._clock()
            return True

        return False

    def get_state(
        self,
        upstream_id: str,
    ) -> CircuitState:
        with self._lock:
            circuit = self._get(upstream_id)
            self._advance_state(circuit)
            return circuit.state

    def can_attempt(
        self,
        upstream_id: str,
    ) -> bool:
        """Check eligibility without reserving a probe."""

        with self._lock:
            circuit = self._get(upstream_id)

            if circuit.state == CircuitState.CLOSED:
                return True

            if circuit.state == CircuitState.OPEN:
                return (
                    self._clock() - circuit.opened_at
                    >= self._cooldown_seconds
                )

            return (
                circuit.half_open_in_flight
                < self._half_open_max_probes
            )

    def reserve_request(
        self,
        upstream_id: str,
    ) -> CircuitReservation | None:
        """Reserve a request with unique ownership."""

        with self._lock:
            circuit = self._get(upstream_id)
            self._advance_state(circuit)

            if circuit.state == CircuitState.OPEN:
                return None

            is_probe = (
                circuit.state == CircuitState.HALF_OPEN
            )

            if (
                is_probe
                and circuit.half_open_in_flight
                >= self._half_open_max_probes
            ):
                return None

            reservation = CircuitReservation(
                upstream_id=upstream_id,
                generation=circuit.generation,
                reservation_id=uuid4().hex,
                is_probe=is_probe,
            )

            circuit.reservations[
                reservation.reservation_id
            ] = reservation

            if is_probe:
                circuit.half_open_in_flight += 1

            return reservation

    def _consume_reservation(
        self,
        reservation: CircuitReservation,
    ) -> _UpstreamCircuit | None:
        """Consume a valid reservation exactly once."""

        circuit = self._circuits.get(
            reservation.upstream_id
        )

        if circuit is None:
            return None

        if reservation.generation != circuit.generation:
            return None

        stored = circuit.reservations.get(
            reservation.reservation_id
        )

        if stored != reservation:
            return None

        del circuit.reservations[
            reservation.reservation_id
        ]

        if reservation.is_probe:
            circuit.half_open_in_flight -= 1

        return circuit

    def release_reservation(
        self,
        reservation: CircuitReservation,
    ) -> bool:
        """Release only the reservation owned by this request."""

        with self._lock:
            return (
                self._consume_reservation(reservation)
                is not None
            )

    def complete_success(
        self,
        reservation: CircuitReservation,
    ) -> bool:
        """Apply a successful result if ownership is valid."""

        with self._lock:
            circuit = self._consume_reservation(
                reservation
            )

            if circuit is None:
                return False

            self._apply_success(circuit)
            return True

    def complete_failure(
        self,
        reservation: CircuitReservation,
    ) -> bool:
        """Return True only when a valid failure opens a circuit."""

        with self._lock:
            circuit = self._consume_reservation(
                reservation
            )

            if circuit is None:
                return False

            return self._apply_failure(circuit)

    # Legacy compatibility methods.
    # New gateway requests must use reservation tokens.

    def allow_request(
        self,
        upstream_id: str,
    ) -> bool:
        """Legacy request permission without ownership tracking."""

        with self._lock:
            circuit = self._get(upstream_id)
            self._advance_state(circuit)

            if circuit.state == CircuitState.CLOSED:
                return True

            if circuit.state == CircuitState.OPEN:
                return False

            if (
                circuit.half_open_in_flight
                >= self._half_open_max_probes
            ):
                return False

            circuit.half_open_in_flight += 1
            return True

    def release_probe(
        self,
        upstream_id: str,
    ) -> None:
        """Release an untracked legacy recovery probe."""

        with self._lock:
            circuit = self._get(upstream_id)

            tracked_probes = sum(
                reservation.is_probe
                for reservation in circuit.reservations.values()
            )

            if (
                circuit.state == CircuitState.HALF_OPEN
                and circuit.half_open_in_flight
                > tracked_probes
            ):
                circuit.half_open_in_flight -= 1

    def record_success(
        self,
        upstream_id: str,
    ) -> None:
        """Legacy success reporting."""

        with self._lock:
            circuit = self._get(upstream_id)
            self._apply_success(circuit)

    def record_failure(
        self,
        upstream_id: str,
    ) -> None:
        """Legacy failure reporting."""

        with self._lock:
            circuit = self._get(upstream_id)
            self._apply_failure(circuit)