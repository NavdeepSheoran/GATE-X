"""Unit tests for security helpers."""

import pytest

from gatex.core.security import (
    generate_api_key,
    hash_api_key,
    sanitize_request_headers,
    sanitize_response_headers,
    validate_upstream_url,
    verify_api_key,
)


def test_api_key_generation_and_verification() -> None:
    raw = generate_api_key()
    assert raw.startswith("gx_live_")
    assert len(raw) > 40
    pepper = "test-pepper"
    digest = hash_api_key(raw, pepper)
    assert digest != raw
    assert verify_api_key(raw, digest, pepper) is True
    assert verify_api_key(raw + "x", digest, pepper) is False


def test_ssrf_upstream_allowlist() -> None:
    allowed = {"localhost", "demo-service-1"}
    assert validate_upstream_url("http://localhost:8001/", allowed) == "http://localhost:8001"
    with pytest.raises(ValueError):
        validate_upstream_url("http://169.254.169.254/latest/meta-data", allowed)
    with pytest.raises(ValueError):
        validate_upstream_url("ftp://localhost:8001", allowed)


def test_header_sanitization_strips_hop_by_hop_and_untrusted_forwarding() -> None:
    raw = {
        "Host": "evil.example.com",
        "Connection": "keep-alive, x-custom-hop",
        "Keep-Alive": "timeout=5",
        "X-Custom-Hop": "secret",
        "X-Forwarded-For": "1.2.3.4",
        "Forwarded": "for=1.2.3.4",
        "Accept": "application/json",
    }
    cleaned = sanitize_request_headers(raw, request_id="req-123", client_host="10.0.0.5")
    assert "Host" not in cleaned
    assert "Connection" not in cleaned
    assert "X-Custom-Hop" not in cleaned
    assert "Forwarded" not in cleaned
    assert cleaned["X-Forwarded-For"] == "10.0.0.5"
    assert cleaned["X-Request-ID"] == "req-123"
    assert cleaned["Accept"] == "application/json"

    resp_cleaned = sanitize_response_headers(
        {"Transfer-Encoding": "chunked", "Content-Type": "application/json"}
    )
    assert "Transfer-Encoding" not in resp_cleaned
    assert resp_cleaned["Content-Type"] == "application/json"

