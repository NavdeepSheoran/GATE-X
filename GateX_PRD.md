# GateX — Product Requirements Document

Version 1.0 | Proposed design

## Product requirements document

### 01 / Product vision

GateX is a self-hosted HTTP API gateway that provides a single controlled entry point to backend services. It implements traffic routing, authentication, quotas, balancing and resilience in Python rather than outsourcing those decisions to an existing gateway.

### Problem and users

Developers need consistent security and traffic policies across services; operators need visibility and failure isolation. Primary users are backend developers, platform administrators and API consumers. The initial deployment is a local demonstration environment, not a regulated production system.

### Goals and non-goals

Deliver a working, reproducible gateway with measurable correctness and performance. Demonstrate asynchronous networking, concurrency, distributed state and operational reliability. Non-goals: replacing commercial gateways at internet scale, billing, service mesh, arbitrary public upstream URLs, full HTTP/2 or WebSocket proxying in the MVP.

### Release scope

P0 (MVP): HTTP reverse proxy, static routes, API keys, round robin, Redis fixed-window limits, health checks, timeouts, circuit breakers, logs and tests. P1: persistent dynamic configuration, admin APIs, token bucket, weighted balancing, metrics and Docker deployment. P2: dashboard, public-response caching, least connections, sliding window, canary routing and tracing.

### Success criteria

A new developer can run the demo with Docker Compose, register or configure services, send authenticated requests, observe distribution and quotas, simulate failure and recovery, and reproduce the published tests. All targets are proposed, not achieved.

## Functional requirements

### FR-01 / Routing and proxy (P0)

Match method and longest segment-boundary path prefix; use only registered upstreams. Preserve query strings, request body, status and end-to-end headers. Strip hop-by-hop headers and untrusted forwarding headers. Acceptance: GET, POST, PATCH and DELETE integration tests preserve semantics; unmatched routes return 404.

### FR-02 / Authentication (P0)

Require a valid API key for protected routes. Generate high-entropy keys, store only keyed hashes, support expiry, scopes and revocation. Acceptance: missing/invalid keys return 401; insufficient scope returns 403; revoked keys fail within documented cache TTL (target 5 seconds).

### FR-03 / Rate limiting (P0/P1)

Enforce per-key, per-route quotas atomically in Redis across replicas. Fixed window first; token bucket next. Return 429 and Retry-After when exhausted. Acceptance: 200 simultaneous attempts against a fresh quota of 100 admit exactly 100 under controlled conditions.

### FR-04 / Load balancing (P0/P1)

Select healthy upstreams with round robin; add weighted round robin. Acceptance: 300 sequential requests across three healthy replicas distribute 100 each; a removed replica receives no new traffic after health state updates.

### FR-05 / Resilience (P0)

Use bounded timeouts, periodic health probes and per-upstream circuit breakers. Return 503 if no eligible upstream, 504 on timeout, 502 on connection/protocol failure. Acceptance: injected failures open the circuit; cooldown permits a bounded probe; successful probe restores traffic.

### FR-06 / Observability (P0/P1)

Generate request IDs, structured logs and counters/histograms for latency, status, upstream and quota rejection. Acceptance: a request can be correlated across demo services; secrets are absent from logs; metrics use bounded labels.

## Management and architecture

### FR-07 / Control plane (P1)

Authenticated administrators create, update and disable services, routes, upstreams and API keys. Validate route conflicts and upstream allowlists. Store versioned configuration in PostgreSQL; refresh gateway snapshots within five seconds. Acceptance: valid updates apply without restart; invalid changes preserve last good configuration.

### FR-08 / Dashboard and cache (P2)

Show traffic, p95 latency, status distribution, upstream health and key usage. Cache only explicitly eligible public GET responses with TTL, bounded size and correct cache keys. Acceptance: repeated eligible requests hit cache; private responses and authorization-dependent data never leak across users.

### Architecture and data ownership

Client -> NGINX (optional TLS edge) -> FastAPI gateway -> demo service replicas. Redis stores quota counters and shared circuit state; PostgreSQL stores services, routes, upstreams, keys, permissions and audit events. Prometheus scrapes metrics; Grafana visualizes them. HTTPX uses a shared async connection pool per worker.

### API contract

Public: ANY /api/{path}, GET /health. Private management: POST/GET /admin/services, PATCH/DELETE /admin/services/{id}, POST /admin/routes, POST /admin/upstreams, POST /admin/api-keys, DELETE /admin/api-keys/{id}, GET /admin/health. Internal: GET /metrics. Admin endpoints are not exposed through the proxy.

### Configuration defaults

Example policy: 100 requests/minute, 5-second upstream timeout, health probe every 10 seconds, circuit opens after 5 consecutive qualifying failures, 30-second cooldown. All values configurable; defaults are design decisions for the demo.

## Quality, security and delivery

### Non-functional requirements

Bound request sizes and concurrency; stream large responses; close upstream connections on cancellation. Use TLS at the edge, private service networking, least-privilege credentials, protected admin access and redacted logs. Reject arbitrary upstream URLs and redirects to prevent SSRF. Do not retry non-idempotent requests automatically.

### Failure policy

If Redis is unavailable, protected quota-controlled routes fail closed with 503. If PostgreSQL is unavailable, use the last valid configuration snapshot for a bounded interval; reject admin writes. If all upstreams fail, return 503. Use graceful shutdown and explicit readiness checks.

### Verification and performance

Pytest unit tests for algorithms; integration tests with real Redis/PostgreSQL; concurrent quota and failover tests; Locust load tests against direct and proxied endpoints. Aspirational targets: 1,000 requests/s, p95 added overhead under 20 ms, 85% core coverage. Record hardware, payload, concurrency, duration, error rate and baseline; revise targets after measurement.

### Delivery milestones

Week 1: proxy and demo services. Week 2: routing, balancing and Redis quotas. Week 3: authentication, database and management APIs. Week 4: health checks, circuit breaker and fault injection. Week 5: metrics and optional UI. Week 6: Docker, CI, benchmarks and documentation. Week 7: optional enhancements.

### Release gate and risks

Ship when P0 tests pass, secrets are excluded, failure behavior is documented and setup is reproducible. Risks: proxy protocol edge cases, race conditions, Redis outages, stale configuration and excessive scope. Mitigate with bounded MVP, atomic operations, integration tests and explicit limitations. Open decisions: hosting provider, admin identity provider, final benchmark environment and UI framework.