"""Shared async HTTPX proxy client with streaming, timeouts, and SSRF protections."""

import httpx

from gatex.core.exceptions import BadGatewayError, GatewayTimeoutError
from gatex.core.security import sanitize_request_headers, sanitize_response_headers


class ProxyClient:
    """Forwards HTTP requests to selected upstreams using a shared AsyncClient pool."""

    def __init__(self, http_client: httpx.AsyncClient) -> None:
        self._client = http_client

    async def forward(
        self,
        method: str,
        target_url: str,
        query_string: str,
        headers: dict[str, str],
        body: bytes,
        timeout_seconds: float,
        request_id: str,
        client_host: str | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        full_url = f"{target_url}?{query_string}" if query_string else target_url
        outbound_headers = sanitize_request_headers(
            headers=headers,
            request_id=request_id,
            client_host=client_host,
        )

        try:
            response = await self._client.request(
                method=method,
                url=full_url,
                headers=outbound_headers,
                content=body,
                timeout=timeout_seconds,
            )
        except httpx.TimeoutException as exc:
            raise GatewayTimeoutError(
                f"Upstream timed out after {timeout_seconds}s"
            ) from exc
        except httpx.HTTPError as exc:
            raise BadGatewayError(f"Upstream connection/protocol error: {exc}") from exc

        cleaned_headers = sanitize_response_headers(dict(response.headers))
        cleaned_headers["X-Request-ID"] = request_id
        return response.status_code, cleaned_headers, response.content

