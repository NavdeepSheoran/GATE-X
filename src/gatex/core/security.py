"""Security helpers: API key generation/hashing, SSRF validation, header sanitization."""

import hashlib
import hmac
import secrets
from urllib.parse import urlparse

# RFC 9110 Section 7.6.1 hop-by-hop headers
HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
    }
)

# Untrusted client-supplied forwarding headers stripped at gateway ingress
UNTRUSTED_FORWARDING_HEADERS = frozenset(
    {
        "forwarded",
        "x-forwarded-for",
        "x-forwarded-host",
        "x-forwarded-proto",
        "x-forwarded-port",
        "x-real-ip",
    }
)


def generate_api_key(prefix: str = "gx_live_") -> str:
    """Generate a high-entropy API key."""
    return f"{prefix}{secrets.token_urlsafe(32)}"


def hash_api_key(raw_key: str, pepper: str) -> str:
    """Compute keyed HMAC-SHA256 digest of an API key."""
    return hmac.new(
        pepper.encode("utf-8"),
        raw_key.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def verify_api_key(raw_key: str, expected_hash: str, pepper: str) -> bool:
    """Constant-time verification of a raw API key against its stored hash."""
    candidate = hash_api_key(raw_key, pepper)
    return hmac.compare_digest(candidate, expected_hash)


def validate_upstream_url(url: str, allowed_hosts: set[str]) -> str:
    """Validate an upstream URL against scheme and host allowlist to prevent SSRF."""
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError(f"Unsupported upstream scheme: {parsed.scheme!r}")
    if not parsed.hostname:
        raise ValueError("Upstream URL must include a hostname")
    hostname = parsed.hostname.lower()
    if hostname not in allowed_hosts:
        raise ValueError(
            f"Upstream host {hostname!r} is not in the configured allowlist"
        )
    if parsed.username or parsed.password:
        raise ValueError("Upstream URL must not embed credentials")
    return url.rstrip("/")


def sanitize_request_headers(
    headers: dict[str, str],
    request_id: str,
    client_host: str | None = None,
) -> dict[str, str]:
    """Strip hop-by-hop and untrusted forwarding headers, then attach request ID."""
    connection_tokens: set[str] = set()
    for k, v in headers.items():
        if k.lower() == "connection":
            connection_tokens.update(t.strip().lower() for t in v.split(",") if t.strip())

    blocked = HOP_BY_HOP_HEADERS | UNTRUSTED_FORWARDING_HEADERS | connection_tokens | {"host"}
    cleaned: dict[str, str] = {}
    for key, value in headers.items():
        if key.lower() not in blocked:
            cleaned[key] = value

    cleaned["X-Request-ID"] = request_id
    if client_host:
        cleaned["X-Forwarded-For"] = client_host
    return cleaned


def sanitize_response_headers(headers: dict[str, str]) -> dict[str, str]:
    """Strip hop-by-hop headers from an upstream response."""
    connection_tokens: set[str] = set()
    for k, v in headers.items():
        if k.lower() == "connection":
            connection_tokens.update(t.strip().lower() for t in v.split(",") if t.strip())

    blocked = HOP_BY_HOP_HEADERS | connection_tokens
    return {k: v for k, v in headers.items() if k.lower() not in blocked}

