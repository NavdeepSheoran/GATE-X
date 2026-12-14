# 02 / API Contract

## Endpoint Surface

### Public Proxy Plane

| Method | Path | Description |
| --- | --- | --- |
| `ANY` | `/api/{path}` | Reverse-proxies matched requests to a healthy upstream replica. Preserves query string, body, status code, and end-to-end headers. |
| `GET` | `/health` | Public readiness/liveness endpoint returning gateway status, version, snapshot version, and upstream health counts. |

### Internal Observability

| Method | Path | Description |
| --- | --- | --- |
| `GET` | `/metrics` | Prometheus text exposition endpoint. Should not be exposed publicly through the edge proxy. |

### Private Control Plane (`/admin/*`)

All `/admin/*` endpoints require the `X-Admin-Token` header matching `GATEX_ADMIN_TOKEN`. Admin endpoints are never routed through `/api/{path}`.

| Method | Path | Description |
| --- | --- | --- |
| `POST` | `/admin/services` | Register a new backend service (`201 Created`, `409` on duplicate name). |
| `GET` | `/admin/services` | List all registered services. |
| `PATCH` | `/admin/services/{id}` | Update service name, description, or `enabled` flag. |
| `DELETE` | `/admin/services/{id}` | Delete a service and its associated routes/upstreams (`204 No Content`). |
| `POST` | `/admin/routes` | Create a route for a service. Validates method/prefix conflicts (`400` on conflict). |
| `POST` | `/admin/upstreams` | Register an upstream URL for a service. Validates scheme and `GATEX_ALLOWED_UPSTREAM_HOSTS` allowlist. |
| `POST` | `/admin/api-keys` | Generate a high-entropy API key with scopes and optional `expires_at`. Returns raw key **once**. |
| `DELETE` | `/admin/api-keys/{id}` | Revoke an API key (`204 No Content`). |
| `GET` | `/admin/health` | Admin health summary including snapshot version and upstream counts. |

## Standard Error Codes

| HTTP Status | `error` Code | Cause |
| --- | --- | --- |
| `401` | `unauthorized` | Missing, invalid, expired, or revoked API key (or invalid `X-Admin-Token`). |
| `403` | `forbidden` | Valid API key lacks the route's `required_scope`. |
| `404` | `route_not_found` | No enabled route matches the request method and path prefix. |
| `413` | `payload_too_large` | Request body exceeds `GATEX_MAX_REQUEST_BODY_BYTES`. |
| `429` | `rate_limit_exceeded` | Per-key, per-route quota exhausted. Includes `Retry-After` header. |
| `502` | `bad_gateway` | Upstream connection or protocol failure. |
| `503` | `service_unavailable` | No eligible healthy upstream, open circuit breaker, or Redis unavailable. |
| `504` | `gateway_timeout` | Upstream did not respond within `timeout_seconds`. |

