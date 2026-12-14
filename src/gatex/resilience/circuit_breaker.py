"""Per-upstream circuit breaker with CLOSED, OPEN, and HALF_OPEN states."""

import threading
import time
from dataclasses import dataclass
from enum import Enum


class CircuitState(str, Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


@dataclass
class _UpstreamCircuit:
    state: CircuitState = CircuitState.CLOSED
    consecutive_failures: int = 0
    opened_at: float = 0.0
    half_open_in_flight: int = 0


class CircuitBreakerRegistry:
    """Thread-safe registry of per-upstream circuit breakers."""

    def __init__(
        self,
        failure_threshold: int = 5,
        cooldown_seconds: float = 30.0,
        half_open_max_probes: int = 1,
        clock=time.monotonic,
    ) -> None:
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

    def get_state(self, upstream_id: str) -> CircuitState:
        with self._lock:
            circuit = self._get(upstream_id)
            if (
                circuit.state == CircuitState.OPEN
                and (self._clock() - circuit.opened_at) >= self._cooldown_seconds
            ):
                circuit.state = CircuitState.HALF_OPEN
                circuit.half_open_in_flight = 0
            return circuit.state

    def allow_request(self, upstream_id: str) -> bool:
        with self._lock:
            circuit = self._get(upstream_id)
            now = self._clock()
            if circuit.state == CircuitState.CLOSED:
                return True
            if circuit.state == CircuitState.OPEN:
                if (now - circuit.opened_at) >= self._cooldown_seconds:
                    circuit.state = CircuitState.HALF_OPEN
                    circuit.half_open_in_flight = 1
                    return True
                return False
            # HALF_OPEN: permit only bounded probes
            if circuit.half_open_in_flight < self._half_open_max_probes:
                circuit.half_open_in_flight += 1
                return True
            return False

    def record_success(self, upstream_id: str) -> None:
        with self._lock:
            circuit = self._get(upstream_id)
            circuit.consecutive_failures = 0
            circuit.half_open_in_flight = 0
            circuit.state = CircuitState.CLOSED

    def record_failure(self, upstream_id: str) -> None:
        with self._lock:
            circuit = self._get(upstream_id)
            if circuit.state == CircuitState.HALF_OPEN:
                circuit.state = CircuitState.OPEN
                circuit.opened_at = self._clock()
                circuit.half_open_in_flight = 0
                return

            circuit.consecutive_failures += 1
            if circuit.consecutive_failures >= self._failure_threshold:
                circuit.state = CircuitState.OPEN
                circuit.opened_at = self._clock()
                circuit.half_open_in_flight = 0

