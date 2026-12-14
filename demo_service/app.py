"""Lightweight demo backend replica for GateX testing and fault injection."""

import asyncio
import os

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

INSTANCE_ID = os.getenv("INSTANCE_ID", "demo-1")

app = FastAPI(title=f"GateX Demo Service ({INSTANCE_ID})")


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "healthy", "instance": INSTANCE_ID}


@app.get("/api/demo/slow")
async def slow(delay: float = 6.0) -> dict[str, str | float]:
    await asyncio.sleep(delay)
    return {"instance": INSTANCE_ID, "delayed": delay}


@app.get("/api/demo/fail")
async def fail(status_code: int = 500) -> Response:
    return JSONResponse(
        status_code=status_code,
        content={"instance": INSTANCE_ID, "error": "injected failure"},
    )


@app.api_route(
    "/api/{path:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
)
async def echo(request: Request, path: str) -> dict:
    body = await request.body()
    return {
        "instance": INSTANCE_ID,
        "method": request.method,
        "path": f"/api/{path}",
        "query": dict(request.query_params),
        "request_id": request.headers.get("x-request-id"),
        "body": body.decode("utf-8", errors="replace") if body else None,
    }

