# 04 / Traffic Routing & Resilience

## Route Matching (`gatex.routing.matcher`)

Routes are matched by:
1. **Enabled state**: Both the `Route` and its parent `Service` must have `enabled=True`.
2. **HTTP Method**: The request method must appear in `route.methods` (or `ANY` / `*`).
3. **Longest Segment-Boundary Prefix**: A prefix `/api/users` matches `/api/users` and `/api/users/42`, but **not** `/api/users-admin`. Among all matching routes, the route with the longest `path_prefix` wins.

## Load Balancing (`gatex.routing.balancer`)

GateX provides:
- `RoundRobinBalancer`: Uniform cyclic distribution across healthy upstreams.
- `WeightedRoundRobinBalancer` (active in `main.py`): Smooth weighted round-robin (Nginx-style). When all upstreams have `weight=1`, it behaves identically to Round Robin; when weights differ (e.g., `3, 2, 1`), traffic is distributed smoothly in proportion without burstiness.

Unhealthy upstreams, disabled upstreams, and upstreams whose circuit breaker is `OPEN` are excluded from selection.

## Atomic Rate Limiting (`gatex.resilience.rate_limiter`)

Per-key, per-route quotas are enforced in Redis using an atomic Lua script (`INCR` + conditional `EXPIRE` on first hit in the 60-second window bucket):
- Key format: `gatex:rl:<route_id>:<key_id>:<epoch_minute_bucket>`
- On exhaustion (`current > limit`), GateX returns `429 Too Many Requests` with `Retry-After: <ttl>` and increments `gatex_quota_rejections_total`.
- Successful requests include `X-RateLimit-Remaining` and `X-RateLimit-Reset` response headers.
- **Fail-Closed**: If Redis is unreachable or raises `RedisError`, GateX returns `503 Service Unavailable`.

## Circuit Breaker (`gatex.resilience.circuit_breaker`)

Each upstream has an independent state machine:

```text
          5 consecutive failures
  CLOSED ────────────────────────► OPEN
    ▲                                │
    │                                │ 30s cooldown elapsed
    │    probe succeeds              ▼
    └─────────────────────────── HALF_OPEN
                                     │
                                     │ probe fails
                                     └──────────► OPEN
```

- **Qualifying failures**: Upstream timeouts (`504`), connection/protocol errors (`502`), and `5xx` responses.
- **Bounded probing**: In `HALF_OPEN`, at most 1 concurrent probe is permitted (`half_open_max_probes=1`).

## Health Probes & Timeouts

- `HealthChecker` (`gatex.resilience.health_checker`) runs an async loop every `GATEX_HEALTH_PROBE_INTERVAL_SECONDS` (default `10.0s`), issuing `GET <upstream_url><health_path>` with a `2.0s` timeout. Status `200..399` marks the upstream healthy; otherwise unhealthy.
- Upstream proxy calls use `route.timeout_seconds` (default `5.0s`). Non-idempotent requests are never retried automatically.

