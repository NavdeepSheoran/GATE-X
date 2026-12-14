"""Prometheus metrics with bounded label cardinality."""

from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest

REQUEST_COUNT = Counter(
    "gatex_requests_total",
    "Total HTTP requests processed by GateX",
    ["method", "route_id", "status_code", "upstream_id"],
)

REQUEST_LATENCY = Histogram(
    "gatex_request_duration_seconds",
    "End-to-end request latency in seconds",
    ["method", "route_id"],
    buckets=(0.005, 0.01, 0.02, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
)

QUOTA_REJECTIONS = Counter(
    "gatex_quota_rejections_total",
    "Total requests rejected due to rate limit exhaustion",
    ["route_id"],
)

CIRCUIT_TRIPS = Counter(
    "gatex_circuit_trips_total",
    "Total circuit breaker state transitions to open",
    ["upstream_id"],
)


def render_metrics() -> tuple[bytes, str]:
    """Return Prometheus text exposition payload and content-type."""
    return generate_latest(), CONTENT_TYPE_LATEST

