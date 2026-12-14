# 01 / Architecture & Data Ownership

## System Overview

GateX acts as the single controlled HTTP entry point for backend services. Traffic flows through the following topology:

```text
Client
  │
  ▼
NGINX (Optional TLS / Edge Proxy)
  │
  ▼
GateX FastAPI Gateway (Async HTTPX Pool)
  ├──► Redis       (Atomic quota counters, shared rate-limit state)
  ├──► PostgreSQL  (Services, routes, upstreams, API keys, audit events)
  └──► Upstreams   (Demo service replicas / registered backends)

Prometheus ──(scrapes /metrics)──► GateX ──► Grafana (Visualization)
```

## Data Ownership

| Component | Owned Data | Notes |
| --- | --- | --- |
| **GateX Gateway** | In-memory versioned `ConfigSnapshot`, per-worker `httpx.AsyncClient` pool, per-upstream circuit breaker state, short-lived API key cache | Refreshes configuration snapshots without restart |
| **Redis** | Per-key, per-route fixed-window quota counters (`gatex:rl:<route_id>:<key_id>:<bucket>`) | Atomic Lua script execution across gateway replicas |
| **PostgreSQL** | Persistent services, routes, upstreams, API key metadata/hashes, permissions, and audit events | Control-plane source of truth (P1) |
| **Prometheus & Grafana** | Time-series metrics scraped from `GET /metrics` | Latency histograms, status counts, quota rejections, circuit trips |

## Request Lifecycle (`ANY /api/{path}`)

1. **Correlation**: Extract incoming `X-Request-ID` or generate a new UUID4 hex ID; bind to structured logging context.
2. **Route Matching**: Match HTTP method and longest segment-boundary `path_prefix` against enabled routes/services. Unmatched routes return `404`.
3. **Authentication & Authorization**: If `auth_required` is enabled on the route, extract `X-API-Key` (or `Authorization: Bearer <key>`), verify HMAC-SHA256 hash against the 5-second TTL key cache / store, check revocation and expiry (`401`), and verify `required_scope` (`403`).
4. **Rate Limiting**: Execute atomic Redis fixed-window Lua script for `(route_id, key_id)`. Exceeding quota returns `429` with `Retry-After`.
5. **Payload Bounding**: Enforce `GATEX_MAX_REQUEST_BODY_BYTES` (`413` if exceeded).
6. **Upstream Selection**: Filter enabled & healthy upstreams for the target service, exclude open circuit breakers, and select one via Weighted Round Robin. If none are eligible, return `503`.
7. **Header Sanitization & Forwarding**: Strip hop-by-hop and untrusted forwarding headers, attach `X-Request-ID` and `X-Forwarded-For`, and forward via the shared `httpx.AsyncClient` with `follow_redirects=False` and route `timeout_seconds`.
8. **Resilience Accounting**: Record success/failure in the per-upstream circuit breaker (`502`/`504`/5xx count as failures).
9. **Observability**: Emit Prometheus metrics and a redacted structured JSON access log.

## Failure Policy

| Dependency Failure | Gateway Behavior |
| --- | --- |
| **Redis unavailable** | Protected quota-controlled routes **fail closed** with `503 Service Unavailable`. |
| **PostgreSQL unavailable** | Gateway continues serving from the last valid `ConfigSnapshot` for a bounded interval; Admin writes are rejected. |
| **All upstreams unhealthy / circuits open** | Returns `503 Service Unavailable`. |
| **Upstream timeout** | Returns `504 Gateway Timeout` and increments upstream failure count. |
| **Upstream connection / protocol error** | Returns `502 Bad Gateway` and increments upstream failure count. |

