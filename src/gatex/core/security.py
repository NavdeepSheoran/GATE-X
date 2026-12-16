"""Security helpers: API key hashing, SSRF validation, and header sanitization."""

import hashlib
import hmac
import secrets
from urllib.parse import urlparse

HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "trailers",
        "transfer-encoding",
        "upgrade",
    }
)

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

GATEWAY_CREDENTIAL_HEADERS = frozenset(
    {
        "x-api-key",
        "x-admin-token",
    }
)

GATEWAY_API_KEY_PREFIX = "gx_live_"


def generate_api_key(prefix: str = GATEWAY_API_KEY_PREFIX) -> str:
    """Generate a high-entropy API key."""
    return f"{prefix}{secrets.token_urlsafe(32)}"


def hash_api_key(raw_key: str, pepper: str) -> str:
    """Compute keyed HMAC-SHA256 digest of an API key."""
    return hmac.new(
        pepper.encode("utf-8"),
        raw_key.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def verify_api_key(
    raw_key: str,
    expected_hash: str,
    pepper: str,
) -> bool:
    """Constant-time verification against the stored API key hash."""
    candidate = hash_api_key(raw_key, pepper)
    return hmac.compare_digest(candidate, expected_hash)


def validate_upstream_url(
    url: str,
    allowed_hosts: set[str],
) -> str:
    """Validate an upstream URL against its scheme and host allowlist."""
    parsed = urlparse(url)

    if parsed.scheme not in {"http", "https"}:
        raise ValueError(
            f"Unsupported upstream scheme: {parsed.scheme!r}"
        )

    if not parsed.hostname:
        raise ValueError(
            "Upstream URL must include a hostname"
        )

    hostname = parsed.hostname.lower()

    if hostname not in allowed_hosts:
        raise ValueError(
            f"Upstream host {hostname!r} is not in the configured allowlist"
        )

    if parsed.username is not None or parsed.password is not None:
        raise ValueError(
            "Upstream URL must not embed credentials"
        )

    return url.rstrip("/")


def is_gateway_authorization(value: str) -> bool:
    """Identify Bearer authorization containing a gateway API key."""
    parts = value.strip().split(maxsplit=1)

    if len(parts) != 2:
        return False

    scheme, credential = parts

    return (
        scheme.lower() == "bearer"
        and credential.strip().startswith(GATEWAY_API_KEY_PREFIX)
    )


def sanitize_request_headers(
    headers: dict[str, str],
    request_id: str,
    client_host: str | None = None,
) -> dict[str, str]:
    """Remove unsafe headers and gateway credentials before forwarding."""
    connection_tokens: set[str] = set()

    for key, value in headers.items():
        if key.lower() == "connection":
            connection_tokens.update(
                token.strip().lower()
                for token in value.split(",")
                if token.strip()
            )

    blocked = (
        HOP_BY_HOP_HEADERS
        | UNTRUSTED_FORWARDING_HEADERS
        | GATEWAY_CREDENTIAL_HEADERS
        | connection_tokens
        | {"host", "x-request-id"}
    )

    cleaned: dict[str, str] = {}

    for key, value in headers.items():
        normalized_key = key.lower()

        if normalized_key in blocked:
            continue

        if (
            normalized_key == "authorization"
            and is_gateway_authorization(value)
        ):
            continue

        cleaned[key] = value

    cleaned["X-Request-ID"] = request_id

    if client_host:
        cleaned["X-Forwarded-For"] = client_host

    return cleaned


def sanitize_response_headers(
    headers: dict[str, str],
) -> dict[str, str]:
    """Strip hop-by-hop headers from an upstream response."""
    connection_tokens: set[str] = set()

    for key, value in headers.items():
        if key.lower() == "connection":
            connection_tokens.update(
                token.strip().lower()
                for token in value.split(",")
                if token.strip()
            )

    blocked = HOP_BY_HOP_HEADERS | connection_tokens

    return {
        key: value
        for key, value in headers.items()
        if key.lower() not in blocked
    }