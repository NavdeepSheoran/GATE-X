"""Round-robin and weighted round-robin load balancers."""

import itertools
import threading
from collections import defaultdict

from gatex.models.domain import Upstream


class RoundRobinBalancer:
    """Thread-safe per-service round-robin upstream selector."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counters: dict[str, itertools.count] = defaultdict(itertools.count)

    def select(self, service_id: str, candidates: list[Upstream]) -> Upstream | None:
        if not candidates:
            return None
        with self._lock:
            idx = next(self._counters[service_id])
        return candidates[idx % len(candidates)]


class WeightedRoundRobinBalancer:
    """Smooth weighted round-robin selector (Nginx-style) per service."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._current_weights: dict[str, dict[str, int]] = defaultdict(dict)

    def select(self, service_id: str, candidates: list[Upstream]) -> Upstream | None:
        if not candidates:
            return None
        if len(candidates) == 1:
            return candidates[0]

        with self._lock:
            weights = self._current_weights[service_id]
            active_ids = {u.id for u in candidates}
            # Prune removed upstreams
            for uid in list(weights.keys()):
                if uid not in active_ids:
                    del weights[uid]

            total_weight = sum(max(1, u.weight) for u in candidates)
            best: Upstream | None = None
            best_weight = -10**9

            for u in candidates:
                w = max(1, u.weight)
                weights[u.id] = weights.get(u.id, 0) + w
                if weights[u.id] > best_weight:
                    best_weight = weights[u.id]
                    best = u

            assert best is not None
            weights[best.id] -= total_weight
            return best

