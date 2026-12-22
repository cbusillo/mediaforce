from collections.abc import Callable
from typing import Any

from fastapi import FastAPI
from fastapi.responses import JSONResponse

def register_dashboard_routes(
    app: FastAPI,
    *,
    dashboard_payload: Callable[[], dict[str, Any]],
    dashboard_scan_job_payload: Callable[[], dict[str, Any] | None],
) -> None:

    @app.get("/api/dashboard")
    def api_dashboard() -> JSONResponse:
        return JSONResponse(dashboard_payload())

    @app.get("/api/dashboard/scan-job")
    def api_dashboard_scan_job() -> JSONResponse:
        return JSONResponse(dashboard_scan_job_payload())
