"""Secure exception translation for administrative operations."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager

from fastapi import HTTPException, status

from gatex.admin.manager import (
    ConfigurationPublicationError,
    ConfigurationUnavailableError,
)
from gatex.db.repositories.exceptions import (
    RepositoryConflictError,
    RepositoryIntegrityError,
    RepositoryNotFoundError,
    RepositoryUnavailableError,
    RepositoryValidationError,
)

logger = logging.getLogger(__name__)


@contextmanager
def admin_error_boundary(
    operation: str,
    *,
    conflict_status: int = status.HTTP_400_BAD_REQUEST,
    validation_status: int = status.HTTP_400_BAD_REQUEST,
    not_found_status: int = status.HTTP_404_NOT_FOUND,
    write: bool = True,
) -> Iterator[None]:
    """Translate administrative failures without disclosing internal details."""

    try:
        yield

    except HTTPException:
        raise

    except ConfigurationPublicationError:
        logger.error(
            "Configuration publication failed: operation=%s",
            operation,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=(
                "Configuration publication failed. "
                "The change may already be committed. "
                "Verify configuration before retrying."
            ),
        ) from None

    except ConfigurationUnavailableError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Runtime configuration is unavailable",
        ) from None

    except RepositoryUnavailableError:
        logger.warning(
            "Configuration database unavailable: operation=%s",
            operation,
        )

        detail = "Configuration database is unavailable"

        if write:
            detail += ". The write outcome may be uncertain. Verify configuration before retrying."

        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=detail,
        ) from None

    except RepositoryIntegrityError:
        logger.error(
            "Configuration integrity failure: operation=%s",
            operation,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Configuration integrity failure",
        ) from None

    except RepositoryConflictError:
        raise HTTPException(
            status_code=conflict_status,
            detail="Configuration conflicts with an existing record",
        ) from None

    except RepositoryNotFoundError:
        raise HTTPException(
            status_code=not_found_status,
            detail="Referenced configuration record not found",
        ) from None

    except RepositoryValidationError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid configuration input",
        ) from None

    except ValueError:
        raise HTTPException(
            status_code=validation_status,
            detail="Invalid configuration input or conflict",
        ) from None

    except Exception as exc:
        logger.error(
            "Unexpected administrative failure: operation=%s type=%s",
            operation,
            type(exc).__name__,
        )

        detail = "Internal configuration error"

        if write:
            detail += ". Verify configuration before retrying."

        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=detail,
        ) from None
