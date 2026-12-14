# 07 / Roadmap, Risks & Open Decisions

## Release Scope

| Priority | Features | Status in Initial Setup |
| --- | --- | --- |
| **P0 (MVP)** | HTTP reverse proxy, static/in-memory routes, API keys (HMAC + scopes + revocation), round-robin, Redis fixed-window limits, health checks, timeouts, circuit breakers, structured logs, unit & integration tests | Implemented |
| **P1** | Persistent dynamic configuration in PostgreSQL, Admin APIs, Docker Compose deployment, Prometheus metrics, weighted round-robin | Admin APIs, WRR, Metrics, and Docker Compose implemented; PostgreSQL persistence adapter pending |
| **P2** | Management Dashboard UI, public-response caching, least-connections balancing, sliding-window rate limiting, canary routing, distributed tracing | Planned |

## Delivery Milestones (7-Week Plan)

1. **Week 1**: Core reverse proxy and demo backend services.
2. **Week 2**: Prefix routing, load balancing, and atomic Redis quotas.
3. **Week 3**: API key authentication, PostgreSQL persistence, and Admin APIs.
4. **Week 4**: Health probes, circuit breakers, and fault injection.
5. **Week 5**: Prometheus metrics, Grafana dashboards, and optional UI.
6. **Week 6**: Docker Compose, CI pipeline, Locust benchmarks, and documentation.
7. **Week 7**: Optional P2 enhancements (response cache, sliding window, canary routing).

## Risks & Mitigations

| Risk | Mitigation |
| --- | --- |
| **Proxy protocol edge cases** (hop-by-hop headers, redirects) | Strict RFC 9110 header stripping and `follow_redirects=False` |
| **Rate-limit race conditions across replicas** | Atomic Redis Lua script (`INCR` + `EXPIRE`) |
| **Redis outage** | Explicit fail-closed `503` policy on quota-controlled routes |
| **Stale configuration / bad admin updates** | Atomic `ConfigSnapshot` validation; invalid updates preserve last good config |
| **SSRF via upstream registration** | Strict scheme + `GATEX_ALLOWED_UPSTREAM_HOSTS` allowlist |

## Open Decisions (from PRD)

- **Hosting provider**: Local Docker Compose for demo; cloud target TBD.
- **Admin identity provider**: Static `X-Admin-Token` for MVP; OIDC/JWT for production TBD.
- **Final benchmark environment**: Dedicated host specs for reproducible Locust runs TBD.
- **UI framework**: TBD for P2 management dashboard.

