"""Unit tests for gateway security helpers."""

import re

import pytest

from gatex.core.security import (
    generate_api_key,
    hash_api_key,
    is_gateway_authorization,
    sanitize_request_headers,
    sanitize_response_headers,
    validate_upstream_url,
    verify_api_key,
)

PEPPER = "security-test-pepper"
RAW_KEY = "gx_live_security_test_key"
ALLOWED_HOSTS = {"localhost", "demo-service-1", "127.0.0.1"}


# --- Original security regression tests ---


def test_api_key_generation_and_verification():
    raw = generate_api_key()

    assert raw.startswith("gx_live_")
    assert len(raw) > 40

    pepper = "test-pepper"
    digest = hash_api_key(raw, pepper)

    assert digest != raw
    assert verify_api_key(raw, digest, pepper) is True
    assert verify_api_key(raw + "x", digest, pepper) is False


def test_ssrf_upstream_allowlist():
    allowed = {"localhost", "demo-service-1"}

    assert (
        validate_upstream_url(
            "http://localhost:8001/",
            allowed,
        )
        == "http://localhost:8001"
    )

    with pytest.raises(ValueError):
        validate_upstream_url(
            "http://169.254.169.254/latest/meta-data",
            allowed,
        )

    with pytest.raises(ValueError):
        validate_upstream_url(
            "ftp://localhost:8001",
            allowed,
        )


def test_header_sanitization_strips_hop_by_hop_and_untrusted_forwarding():
    raw = {
        "Host": "evil.example.com",
        "Connection": "keep-alive, x-custom-hop",
        "Keep-Alive": "timeout=5",
        "X-Custom-Hop": "secret",
        "X-Forwarded-For": "1.2.3.4",
        "Forwarded": "for=1.2.3.4",
        "Accept": "application/json",
    }

    cleaned = sanitize_request_headers(
        raw,
        request_id="req-123",
        client_host="10.0.0.5",
    )

    assert "Host" not in cleaned
    assert "Connection" not in cleaned
    assert "X-Custom-Hop" not in cleaned
    assert "Forwarded" not in cleaned
    assert cleaned["X-Forwarded-For"] == "10.0.0.5"
    assert cleaned["X-Request-ID"] == "req-123"
    assert cleaned["Accept"] == "application/json"

    resp_cleaned = sanitize_response_headers(
        {
            "Transfer-Encoding": "chunked",
            "Content-Type": "application/json",
        }
    )

    assert "Transfer-Encoding" not in resp_cleaned
    assert resp_cleaned["Content-Type"] == "application/json"


# --- API key generation and hashing ---


def test_generated_keys_are_unique():
    keys = {generate_api_key() for _ in range(1000)}

    assert len(keys) == 1000


def test_generated_key_format():
    key = generate_api_key()

    assert re.fullmatch(
        r"gx_live_[A-Za-z0-9_-]{43}",
        key,
    )


def test_custom_key_prefix():
    key = generate_api_key("gx_test_")

    assert key.startswith("gx_test_")


def test_hash_is_deterministic():
    assert hash_api_key(
        RAW_KEY,
        PEPPER,
    ) == hash_api_key(
        RAW_KEY,
        PEPPER,
    )


def test_hash_format():
    digest = hash_api_key(RAW_KEY, PEPPER)

    assert re.fullmatch(r"[0-9a-f]{64}", digest)


def test_different_peppers_produce_different_hashes():
    assert hash_api_key(
        RAW_KEY,
        "pepper-one",
    ) != hash_api_key(
        RAW_KEY,
        "pepper-two",
    )


def test_different_keys_produce_different_hashes():
    assert hash_api_key(
        "gx_live_first",
        PEPPER,
    ) != hash_api_key(
        "gx_live_second",
        PEPPER,
    )


def test_wrong_pepper_rejected():
    digest = hash_api_key(RAW_KEY, PEPPER)

    assert not verify_api_key(
        RAW_KEY,
        digest,
        "wrong-pepper",
    )


@pytest.mark.parametrize(
    "invalid_hash",
    ["", "invalid", "0" * 64, "f" * 64],
)
def test_invalid_hash_rejected(invalid_hash):
    assert not verify_api_key(
        RAW_KEY,
        invalid_hash,
        PEPPER,
    )


# --- Gateway authorization detection ---


@pytest.mark.parametrize(
    "authorization",
    [
        "Bearer gx_live_test",
        "bearer gx_live_test",
        "BEARER gx_live_test",
        "BeArEr gx_live_test",
        "Bearer   gx_live_test",
        " Bearer gx_live_test ",
        "Bearer\tgx_live_test",
        "Bearer gx_live_",
    ],
)
def test_gateway_authorization_detected(authorization):
    assert is_gateway_authorization(authorization)


@pytest.mark.parametrize(
    "authorization",
    [
        "",
        "Bearer",
        "Bearer ",
        "Basic",
        "Basic dXNlcjpwYXNz",
        "Bearer upstream-token",
        "Bearer GX_LIVE_test",
        "Digest username=test",
        "Token gx_live_test",
        "gx_live_test",
    ],
)
def test_non_gateway_authorization(authorization):
    assert not is_gateway_authorization(authorization)


# --- Gateway credential removal ---


@pytest.mark.parametrize(
    "header",
    [
        "X-API-Key",
        "x-api-key",
        "X-Api-Key",
        "X-API-KEY",
        "X-Admin-Token",
        "x-admin-token",
        "X-ADMIN-TOKEN",
        "X-AdMiN-ToKeN",
    ],
)
def test_gateway_credential_header_removed(header):
    cleaned = sanitize_request_headers(
        {header: RAW_KEY},
        "request-1",
    )

    assert header.lower() not in {
        name.lower() for name in cleaned
    }


@pytest.mark.parametrize(
    "header",
    [
        "Authorization",
        "authorization",
        "AUTHORIZATION",
        "AuThOrIzAtIoN",
    ],
)
def test_gateway_bearer_header_removed(header):
    cleaned = sanitize_request_headers(
        {header: f"Bearer {RAW_KEY}"},
        "request-1",
    )

    assert "authorization" not in {
        name.lower() for name in cleaned
    }


def test_all_gateway_credentials_removed():
    cleaned = sanitize_request_headers(
        {
            "X-API-Key": RAW_KEY,
            "X-Admin-Token": "admin-secret",
            "Authorization": f"Bearer {RAW_KEY}",
            "Content-Type": "application/json",
        },
        "request-1",
    )

    assert cleaned == {
        "Content-Type": "application/json",
        "X-Request-ID": "request-1",
    }


@pytest.mark.parametrize(
    "authorization",
    [
        "Bearer upstream-access-token",
        "Basic dXNlcjpwYXNz",
        "Digest username=test",
        "Token upstream-secret",
    ],
)
def test_upstream_authorization_preserved(authorization):
    cleaned = sanitize_request_headers(
        {
            "Authorization": authorization,
            "X-API-Key": RAW_KEY,
        },
        "request-1",
    )

    assert cleaned["Authorization"] == authorization
    assert "X-API-Key" not in cleaned


# --- Hop-by-hop header protection ---


@pytest.mark.parametrize(
    "header",
    [
        "Connection",
        "Keep-Alive",
        "Proxy-Authenticate",
        "Proxy-Authorization",
        "TE",
        "Trailer",
        "Trailers",
        "Transfer-Encoding",
        "Upgrade",
        "Host",
    ],
)
def test_request_hop_by_hop_headers_removed(header):
    cleaned = sanitize_request_headers(
        {header: "test-value"},
        "request-1",
    )

    assert header.lower() not in {
        name.lower() for name in cleaned
    }


def test_connection_nominated_headers_removed():
    cleaned = sanitize_request_headers(
        {
            "Connection": " X-Custom, , X-Other ",
            "x-custom": "private",
            "X-OTHER": "private",
            "Accept": "application/json",
        },
        "request-1",
    )

    assert cleaned == {
        "Accept": "application/json",
        "X-Request-ID": "request-1",
    }


def test_connection_can_remove_upstream_authorization():
    cleaned = sanitize_request_headers(
        {
            "Connection": "Authorization",
            "Authorization": "Bearer upstream-token",
        },
        "request-1",
    )

    assert "Authorization" not in cleaned


# --- Forwarding and request ID protection ---


@pytest.mark.parametrize(
    "header",
    [
        "Forwarded",
        "X-Forwarded-For",
        "X-Forwarded-Host",
        "X-Forwarded-Proto",
        "X-Forwarded-Port",
        "X-Real-IP",
    ],
)
def test_untrusted_forwarding_headers_removed(header):
    cleaned = sanitize_request_headers(
        {header: "spoofed-value"},
        "request-1",
    )

    assert header.lower() not in {
        name.lower() for name in cleaned
    }


@pytest.mark.parametrize(
    "header",
    [
        "X-Request-ID",
        "x-request-id",
        "X-REQUEST-ID",
    ],
)
def test_request_id_replaced(header):
    cleaned = sanitize_request_headers(
        {header: "forged-request-id"},
        "trusted-request-id",
    )

    assert cleaned == {
        "X-Request-ID": "trusted-request-id",
    }


def test_trusted_client_host_added():
    cleaned = sanitize_request_headers(
        {"X-Forwarded-For": "spoofed-address"},
        "request-1",
        "127.0.0.1",
    )

    assert cleaned["X-Forwarded-For"] == "127.0.0.1"


def test_missing_client_host():
    cleaned = sanitize_request_headers(
        {},
        "request-1",
    )

    assert cleaned == {
        "X-Request-ID": "request-1",
    }


def test_safe_request_headers_preserved():
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "test-client",
        "X-Custom-Header": "custom-value",
    }

    cleaned = sanitize_request_headers(
        headers,
        "request-1",
    )

    for name, value in headers.items():
        assert cleaned[name] == value


def test_request_sanitization_does_not_mutate_input():
    headers = {
        "X-API-Key": RAW_KEY,
        "Accept": "application/json",
    }

    original = headers.copy()

    sanitize_request_headers(headers, "request-1")

    assert headers == original


# --- Upstream response sanitization ---


@pytest.mark.parametrize(
    "header",
    [
        "Connection",
        "Keep-Alive",
        "Proxy-Authenticate",
        "Proxy-Authorization",
        "TE",
        "Trailer",
        "Trailers",
        "Transfer-Encoding",
        "Upgrade",
    ],
)
def test_response_hop_by_hop_headers_removed(header):
    cleaned = sanitize_response_headers(
        {header: "test-value"}
    )

    assert cleaned == {}


def test_response_connection_nominated_headers_removed():
    cleaned = sanitize_response_headers(
        {
            "connection": " X-Private, , X-Other ",
            "X-Private": "private",
            "x-other": "private",
            "Content-Type": "application/json",
        }
    )

    assert cleaned == {
        "Content-Type": "application/json",
    }


def test_safe_response_headers_preserved():
    headers = {
        "Content-Type": "application/json",
        "Cache-Control": "no-cache",
        "ETag": '"test-etag"',
    }

    assert sanitize_response_headers(headers) == headers


def test_empty_response_headers():
    assert sanitize_response_headers({}) == {}


def test_response_sanitization_does_not_mutate_input():
    headers = {
        "Connection": "close",
        "Content-Type": "application/json",
    }

    original = headers.copy()

    sanitize_response_headers(headers)

    assert headers == original


# --- Upstream URL validation ---


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (
            "http://localhost:8080/",
            "http://localhost:8080",
        ),
        (
            "https://localhost:8443",
            "https://localhost:8443",
        ),
        (
            "http://demo-service-1:8001/",
            "http://demo-service-1:8001",
        ),
        (
            "http://127.0.0.1:8080/",
            "http://127.0.0.1:8080",
        ),
        (
            "http://LOCALHOST:8080/",
            "http://LOCALHOST:8080",
        ),
        (
            "http://localhost:8080/api///",
            "http://localhost:8080/api",
        ),
    ],
)
def test_allowed_upstream_urls(url, expected):
    assert validate_upstream_url(
        url,
        ALLOWED_HOSTS,
    ) == expected


@pytest.mark.parametrize(
    "url",
    [
        "ftp://localhost:8080",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "gopher://localhost",
        "ws://localhost:8080",
        "wss://localhost:8080",
        "//localhost:8080",
        "localhost:8080",
        "",
    ],
)
def test_unsupported_upstream_schemes(url):
    with pytest.raises(ValueError):
        validate_upstream_url(
            url,
            ALLOWED_HOSTS,
        )


@pytest.mark.parametrize(
    "url",
    [
        "http://",
        "https://",
        "http:///api",
        "https:///api",
    ],
)
def test_missing_upstream_hostname(url):
    with pytest.raises(ValueError):
        validate_upstream_url(
            url,
            ALLOWED_HOSTS,
        )


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com",
        "http://169.254.169.254",
        "http://localhost.example.com",
        "http://notlocalhost",
        "http://192.168.1.1",
        "http://[::1]:8080",
        "http://localhost.",
    ],
)
def test_non_allowlisted_hosts_rejected(url):
    with pytest.raises(ValueError):
        validate_upstream_url(
            url,
            ALLOWED_HOSTS,
        )


@pytest.mark.parametrize(
    "url",
    [
        "http://user@localhost:8080",
        "http://user:password@localhost:8080",
        "http://:password@localhost:8080",
        "http://user:@localhost:8080",
        "http://@localhost:8080",
        "http://:@localhost:8080",
    ],
)
def test_embedded_upstream_credentials_rejected(url):
    with pytest.raises(
        ValueError,
        match="credentials",
    ):
        validate_upstream_url(
            url,
            ALLOWED_HOSTS,
        )