"""Verify secure administrative failure handling."""

import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from fastapi import HTTPException

from gatex.admin.errors import admin_error_boundary
from gatex.admin.manager import (
    ConfigurationPublicationError,
    ConfigurationUnavailableError,
)
from gatex.config import Settings
from gatex.db.repositories.exceptions import (
    ConfigurationVersionError,
    RepositoryConflictError,
    RepositoryIntegrityError,
    RepositoryNotFoundError,
    RepositoryUnavailableError,
    RepositoryValidationError,
)
from gatex.main import create_app

ADMIN_TOKEN = "failure-test-admin-token"
KEY_PEPPER = "failure-test-pepper"

HEADERS = {"X-Admin-Token": ADMIN_TOKEN}

SENSITIVE_DETAIL = (
    "postgresql://private-user:private-password@internal-db/gatex "
    "SELECT key_hash FROM api_keys "
    "gx_live_private_credential"
)

OPERATIONS = [
    (
        "POST",
        "/admin/services",
        "create_service",
        {"name": "failure-service"},
    ),
    (
        "GET",
        "/admin/services",
        "list_services",
        None,
    ),
    (
        "PATCH",
        "/admin/services/svc_test",
        "update_service",
        {"name": "updated-service"},
    ),
    (
        "DELETE",
        "/admin/services/svc_test",
        "delete_service",
        None,
    ),
    (
        "POST",
        "/admin/routes",
        "create_route",
        {
            "service_id": "svc_test",
            "path_prefix": "/api/failure",
            "methods": ["GET"],
        },
    ),
    (
        "POST",
        "/admin/upstreams",
        "create_upstream",
        {
            "service_id": "svc_test",
            "url": "http://localhost:8080",
        },
    ),
    (
        "POST",
        "/admin/api-keys",
        "create_api_key",
        {
            "name": "failure-key",
            "scopes": ["read"],
        },
    ),
    (
        "DELETE",
        "/admin/api-keys/key_test",
        "revoke_api_key",
        None,
    ),
]


@pytest_asyncio.fixture
async def gateway():
    """Construct an isolated gateway with an injectable backend."""

    settings = Settings(
        database_enabled=False,
        admin_token=ADMIN_TOKEN,
        key_pepper=KEY_PEPPER,
        allowed_upstream_hosts="localhost,127.0.0.1",
    )

    app = create_app(
        settings=settings,
        enable_health_probes=False,
    )

    backend = AsyncMock()

    app.state.configuration_backend = backend

    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test-gateway",
    ) as client:
        yield app, client, backend


def assert_no_sensitive_details(response):
    """Reject accidental disclosure of internal information."""

    for sensitive in (
        SENSITIVE_DETAIL,
        "private-user",
        "private-password",
        "internal-db",
        "SELECT key_hash",
        "gx_live_private_credential",
        "Traceback",
    ):
        assert sensitive not in response.text


@pytest.mark.parametrize(
    "exception_type,expected_status",
    [
        (RepositoryUnavailableError, 503),
        (ConfigurationUnavailableError, 503),
        (ConfigurationPublicationError, 503),
        (RepositoryIntegrityError, 500),
        (ConfigurationVersionError, 500),
        (RuntimeError, 500),
    ],
)
@pytest.mark.parametrize(
    "method,path,operation,payload",
    OPERATIONS,
)
async def test_backend_failure_is_sanitized(
    gateway,
    exception_type,
    expected_status,
    method,
    path,
    operation,
    payload,
    caplog,
):
    _, client, backend = gateway

    operation_mock = getattr(backend, operation)

    operation_mock.side_effect = exception_type(SENSITIVE_DETAIL)

    response = await client.request(
        method,
        path,
        headers=HEADERS,
        json=payload,
    )

    assert response.status_code == expected_status
    assert isinstance(response.json()["detail"], str)

    assert_no_sensitive_details(response)

    assert SENSITIVE_DETAIL not in caplog.text
    assert "private-password" not in caplog.text
    assert "gx_live_private_credential" not in caplog.text

    operation_mock.assert_awaited_once()


@pytest.mark.parametrize(
    "exception_type,expected_status",
    [
        (RepositoryConflictError, 409),
        (RepositoryValidationError, 400),
        (RepositoryNotFoundError, 404),
        (ValueError, 409),
    ],
)
async def test_service_error_mapping(
    gateway,
    exception_type,
    expected_status,
):
    _, client, backend = gateway

    backend.create_service.side_effect = exception_type(SENSITIVE_DETAIL)

    response = await client.post(
        "/admin/services",
        headers=HEADERS,
        json={"name": "failure-service"},
    )

    assert response.status_code == expected_status

    assert_no_sensitive_details(response)

    backend.create_service.assert_awaited_once()


@pytest.mark.parametrize(
    "operation,path,payload",
    [
        (
            "create_route",
            "/admin/routes",
            {
                "service_id": "svc_missing",
                "path_prefix": "/missing",
                "methods": ["GET"],
            },
        ),
        (
            "create_upstream",
            "/admin/upstreams",
            {
                "service_id": "svc_missing",
                "url": "http://localhost:8080",
            },
        ),
    ],
)
@pytest.mark.parametrize(
    "exception_type",
    [
        RepositoryNotFoundError,
        RepositoryConflictError,
        RepositoryValidationError,
    ],
)
async def test_dependent_configuration_error_mapping(
    gateway,
    operation,
    path,
    payload,
    exception_type,
):
    _, client, backend = gateway

    operation_mock = getattr(backend, operation)

    operation_mock.side_effect = exception_type(SENSITIVE_DETAIL)

    response = await client.post(
        path,
        headers=HEADERS,
        json=payload,
    )

    assert response.status_code == 400

    assert_no_sensitive_details(response)

    operation_mock.assert_awaited_once()


async def test_unavailable_write_warns_about_uncertain_outcome(
    gateway,
):
    _, client, backend = gateway

    backend.create_service.side_effect = RepositoryUnavailableError(SENSITIVE_DETAIL)

    response = await client.post(
        "/admin/services",
        headers=HEADERS,
        json={"name": "uncertain-service"},
    )

    assert response.status_code == 503

    detail = response.json()["detail"]

    assert "write outcome may be uncertain" in detail
    assert "Verify configuration before retrying" in detail

    backend.create_service.assert_awaited_once()


async def test_unavailable_read_has_no_write_warning(gateway):
    _, client, backend = gateway

    backend.list_services.side_effect = RepositoryUnavailableError(SENSITIVE_DETAIL)

    response = await client.get(
        "/admin/services",
        headers=HEADERS,
    )

    assert response.status_code == 503

    assert response.json()["detail"] == ("Configuration database is unavailable")

    backend.list_services.assert_awaited_once()


async def test_publication_failure_warns_about_committed_write(
    gateway,
):
    _, client, backend = gateway

    backend.create_api_key.side_effect = ConfigurationPublicationError(SENSITIVE_DETAIL)

    response = await client.post(
        "/admin/api-keys",
        headers=HEADERS,
        json={"name": "uncertain-key"},
    )

    assert response.status_code == 503

    detail = response.json()["detail"]

    assert "may already be committed" in detail
    assert "Verify configuration before retrying" in detail

    assert "api_key" not in response.json()

    assert_no_sensitive_details(response)

    backend.create_api_key.assert_awaited_once()


async def test_unauthorized_request_never_executes_backend(
    gateway,
):
    _, client, backend = gateway

    backend.create_service.side_effect = RepositoryUnavailableError(SENSITIVE_DETAIL)

    response = await client.post(
        "/admin/services",
        headers={"X-Admin-Token": "invalid-token"},
        json={"name": "unauthorized-service"},
    )

    assert response.status_code == 401

    backend.create_service.assert_not_awaited()

    assert_no_sensitive_details(response)


async def test_cancelled_backend_operation_propagates(gateway):
    _, client, backend = gateway

    backend.create_service.side_effect = asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await client.post(
            "/admin/services",
            headers=HEADERS,
            json={"name": "cancelled-service"},
        )

    backend.create_service.assert_awaited_once()


def test_error_boundary_preserves_http_exception():
    original = HTTPException(
        status_code=404,
        detail="Service not found",
    )

    with pytest.raises(HTTPException) as caught, admin_error_boundary("test_operation"):
        raise original

    assert caught.value is original


def test_error_boundary_preserves_cancellation():
    with pytest.raises(asyncio.CancelledError), admin_error_boundary("test_operation"):
        raise asyncio.CancelledError()


def test_error_boundary_success():
    completed = False

    with admin_error_boundary("test_operation"):
        completed = True

    assert completed
