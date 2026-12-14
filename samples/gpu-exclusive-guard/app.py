"""Minimal FastAPI sample demonstrating GPU/VRAM exclusive guard with 409 Conflict."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import sys
import time
from typing import Any
import uuid

from fastapi import Body, FastAPI
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from guard import GpuExclusiveGuard, ResourceBusyError  # noqa: E402


class JobRequest(BaseModel):
    """Payload for dummy inference or training workloads."""

    duration_ms: int | None = Field(default=None, ge=10, le=10000)
    fail: bool = Field(default=False)
    request_id: str | None = Field(default=None, max_length=64)


def _now_iso_ms() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def create_app(guard: GpuExclusiveGuard | None = None) -> FastAPI:
    """Build FastAPI app wired to a GpuExclusiveGuard instance."""
    active_guard = guard if guard is not None else GpuExclusiveGuard()
    api = FastAPI(title="GPU Exclusive Guard Sample", version="1.0.0")
    demo_path = _HERE / "demo.html"

    def _serve_demo() -> HTMLResponse:
        if not demo_path.is_file():
            return HTMLResponse(
                content="<h1>demo.html not found</h1>",
                status_code=404,
            )
        return HTMLResponse(content=demo_path.read_text(encoding="utf-8"))

    def _run_exclusive_job(mode: str, default_duration_ms: int, req: JobRequest | None) -> JSONResponse:
        payload = req or JobRequest()
        duration_ms = payload.duration_ms if payload.duration_ms is not None else default_duration_ms
        req_id = payload.request_id or f"req-{uuid.uuid4().hex[:8]}"
        headers = {"X-Request-Id": req_id}

        try:
            with active_guard.hold(mode, request_id=req_id) as lease:
                time.sleep(duration_ms / 1000.0)
                if payload.fail:
                    raise RuntimeError("Simulated job failure for lock-release test")
                hold_ms = round((time.monotonic() - lease.started_monotonic) * 1000.0, 2)
                return JSONResponse(
                    status_code=200,
                    content={
                        "status": "ok",
                        "mode": mode,
                        "run_id": lease.run_id,
                        "request_id": req_id,
                        "hold_ms": hold_ms,
                        "timestamp": _now_iso_ms(),
                    },
                    headers=headers,
                )
        except ResourceBusyError as exc:
            return JSONResponse(
                status_code=409,
                content={
                    "status": "conflict",
                    **exc.to_dict(),
                    "request_id": req_id,
                    "timestamp": _now_iso_ms(),
                },
                headers=headers,
            )
        except RuntimeError as exc:
            snap = active_guard.snapshot()
            return JSONResponse(
                status_code=500,
                content={
                    "status": "error_released",
                    "mode": mode,
                    "request_id": req_id,
                    "detail": str(exc),
                    "locked": snap["locked"],
                    "timestamp": _now_iso_ms(),
                },
                headers=headers,
            )

    @api.get("/", response_class=HTMLResponse)
    def get_root() -> HTMLResponse:
        return _serve_demo()

    @api.get("/demo", response_class=HTMLResponse)
    def get_demo() -> HTMLResponse:
        return _serve_demo()

    @api.get("/api/status")
    def get_status() -> dict[str, Any]:
        return active_guard.snapshot()

    @api.post("/api/jobs/inference")
    def post_inference_job(req: JobRequest | None = Body(default=None)) -> JSONResponse:
        return _run_exclusive_job("inference", 800, req)

    @api.post("/api/jobs/training")
    def post_training_job(req: JobRequest | None = Body(default=None)) -> JSONResponse:
        return _run_exclusive_job("training", 1600, req)

    @api.post("/api/reset")
    def post_reset() -> JSONResponse:
        try:
            snap = active_guard.reset()
            return JSONResponse(status_code=200, content=snap)
        except ResourceBusyError as exc:
            return JSONResponse(
                status_code=409,
                content={
                    "status": "conflict",
                    **exc.to_dict(),
                    "timestamp": _now_iso_ms(),
                },
            )

    return api


app = create_app()

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=8000)
