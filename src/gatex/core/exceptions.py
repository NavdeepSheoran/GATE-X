"""Structured gateway exceptions mapped to HTTP status codes."""


class GatewayError(Exception):
    """Base exception for all gateway-level HTTP errors."""

    def __init__(
        self,
        status_code: int,
        detail: str,
        error_code: str = "gateway_error",
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail
        self.error_code = error_code
        self.headers = headers or {}


class UnauthorizedError(GatewayError):
    def __init__(self, detail: str = "Missing or invalid API key") -> None:
        super().__init__(401, detail, "unauthorized")


class ForbiddenError(GatewayError):
    def __init__(self, detail: str = "Insufficient scope") -> None:
        super().__init__(403, detail, "forbidden")


class RouteNotFoundError(GatewayError):
    def __init__(self, detail: str = "No matching route found") -> None:
        super().__init__(404, detail, "route_not_found")


class PayloadTooLargeError(GatewayError):
    def __init__(self, detail: str = "Request body exceeds maximum allowed size") -> None:
        super().__init__(413, detail, "payload_too_large")


class RateLimitExceededError(GatewayError):
    def __init__(self, retry_after: int) -> None:
        super().__init__(
            429,
            "Rate limit exceeded",
            "rate_limit_exceeded",
            headers={"Retry-After": str(max(1, retry_after))},
        )


class BadGatewayError(GatewayError):
    def __init__(self, detail: str = "Upstream connection or protocol failure") -> None:
        super().__init__(502, detail, "bad_gateway")


class ServiceUnavailableError(GatewayError):
    def __init__(self, detail: str = "No healthy upstream available") -> None:
        super().__init__(503, detail, "service_unavailable")


class GatewayTimeoutError(GatewayError):
    def __init__(self, detail: str = "Upstream request timed out") -> None:
        super().__init__(504, detail, "gateway_timeout")

