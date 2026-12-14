# 06 / Testing & Benchmarking

## Test Suite Layout

```text
tests/
├── unit/
│   ├── test_routing.py          # Segment-boundary prefix & method matching
│   ├── test_balancer.py         # Round-robin (300 reqs -> 100 each) & weighted balancing
│   ├── test_circuit_breaker.py  # Threshold tripping, cooldown, half-open probe, recovery
│   └── test_security.py         # Key hashing, SSRF allowlist, header sanitization
└── integration/
    └── test_proxy_e2e.py        # End-to-end proxy, auth 401/403, rate limit 429/503, circuit trip
```

## Running Tests

```powershell
pytest -v --cov=gatex --cov-report=term-missing
```

## Verification Mapping to PRD Acceptance Criteria

| Requirement | Test Coverage |
| --- | --- |
| **FR-01** GET/POST/PATCH/DELETE semantics, 404 on unmatched | `test_proxy_e2e.py::test_proxy_methods_and_auth_semantics`, `test_routing.py` |
| **FR-02** 401 missing/invalid/revoked key, 403 insufficient scope | `test_proxy_e2e.py::test_insufficient_scope_returns_403`, `test_security.py` |
| **FR-03** Atomic quota enforcement, 429 + `Retry-After`, 503 on Redis outage | `test_proxy_e2e.py::test_rate_limit_and_redis_fail_closed` |
| **FR-04** 300 requests -> 100 per healthy replica; removed replica gets 0 | `test_balancer.py::test_round_robin_300_requests_equal_distribution` |
| **FR-05** Injected failures open circuit; cooldown probe restores traffic | `test_circuit_breaker.py`, `test_proxy_e2e.py::test_circuit_breaker_opens_on_upstream_failures` |
| **FR-06** Request ID correlation, secret redaction, bounded Prometheus labels | `test_proxy_e2e.py`, `gatex/core/logging.py`, `gatex/observability/metrics.py` |

## Load Testing (Locust)

Aspirational PRD targets (to be measured and recorded against real hardware):
- **Throughput**: 1,000 requests/s
- **Added Proxy Overhead**: p95 < 20 ms
- **Core Test Coverage**: >= 85%

When recording benchmark results, always document:
1. Hardware specs (CPU, RAM, OS)
2. Payload size & HTTP method
3. Concurrency (Locust users / spawn rate) & duration
4. Direct upstream baseline vs. GateX proxied p50/p95/p99 latency & error rate

