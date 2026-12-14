# 03 / Security & Authentication

## API Key Lifecycle

1. **Generation**: `POST /admin/api-keys` generates a high-entropy token (`gx_live_<32-byte urlsafe random>`) using Python's `secrets.token_urlsafe(32)`.
2. **Storage**: GateX **never stores raw API keys**. It computes a keyed HMAC-SHA256 digest using `GATEX_KEY_PEPPER` and stores only the hex digest, scopes, optional `expires_at`, and `revoked` status.
3. **Verification**: Incoming requests supply the key via `X-API-Key` or `Authorization: Bearer <key>`. Verification uses `hmac.compare_digest` for constant-time comparison.
4. **Revocation & Cache TTL**: Key lookups are cached in memory for `GATEX_KEY_CACHE_TTL_SECONDS` (default `5` seconds). `DELETE /admin/api-keys/{id}` immediately marks the key revoked and evicts its cache entry on the local node; across replicas, revocation takes effect within the 5-second cache TTL.
5. **Scopes**: Routes can specify `required_scope` (e.g., `demo:read`). Keys without the required scope receive `403 Forbidden`.

## SSRF Prevention

- **Upstream Allowlist**: `POST /admin/upstreams` validates every upstream URL via `validate_upstream_url`:
  - Only `http` and `https` schemes are permitted.
  - Embedded credentials (`user:pass@host`) are rejected.
  - Hostnames must be explicitly listed in `GATEX_ALLOWED_UPSTREAM_HOSTS`.
- **Redirect Rejection**: The shared `httpx.AsyncClient` is configured with `follow_redirects=False` so upstreams cannot redirect the gateway to internal/metadata endpoints.

## Header Sanitization

At gateway ingress (`sanitize_request_headers`), GateX strips:
- **Hop-by-hop headers** (RFC 9110): `connection`, `keep-alive`, `proxy-authenticate`, `proxy-authorization`, `te`, `trailers`, `transfer-encoding`, `upgrade`, plus any header names listed in the `Connection` header.
- **Untrusted forwarding headers**: `forwarded`, `x-forwarded-for`, `x-forwarded-host`, `x-forwarded-proto`, `x-forwarded-port`, `x-real-ip`, and `host`.
- GateX then injects trusted `X-Request-ID` and `X-Forwarded-For` headers.

At egress (`sanitize_response_headers`), hop-by-hop headers from the upstream response are stripped before returning to the client.

## Log Redaction

`gatex.core.logging.JsonFormatter` automatically redacts sensitive keys (`authorization`, `x-api-key`, `x-admin-token`, `cookie`, `set-cookie`, `api_key`, `secret`, `password`, `token`) by replacing their values with `[REDACTED]`.

