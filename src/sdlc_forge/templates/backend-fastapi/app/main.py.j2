"""Application factory: middleware (request ids, access logs, security headers, CORS), errors, routes."""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Awaitable, Callable

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware

from app.api.router import api_router
from app.core.config import get_settings
from app.core.errors import register_error_handlers
from app.core.logging import configure_logging, request_id_var
from app.core.metrics import IN_PROGRESS, observe
from app.core.metrics import router as metrics_router

access_log = logging.getLogger("app.access")


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings.log_level)
    app = FastAPI(
        title=f"{settings.app_name} API",
        version=settings.version,
        openapi_url="/openapi.json",
        docs_url="/docs" if settings.is_dev else None,
        redoc_url=None,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-Request-ID"],
    )

    @app.middleware("http")
    async def request_context(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        rid = request.headers.get("X-Request-ID") or uuid.uuid4().hex
        token = request_id_var.set(rid)
        start = time.perf_counter()
        IN_PROGRESS.inc()
        try:
            response = await call_next(request)
        finally:
            IN_PROGRESS.dec()
            request_id_var.reset(token)
        elapsed = time.perf_counter() - start
        observe(request, response.status_code, elapsed)
        duration = round(elapsed * 1000, 1)
        response.headers["X-Request-ID"] = rid
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
        if not settings.is_dev:
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        access_log.info(
            "request",
            extra={"method": request.method, "path": request.url.path, "status": response.status_code,
                   "duration_ms": duration},
        )
        return response

    register_error_handlers(app)
    app.include_router(api_router)
    app.include_router(metrics_router)
    return app


app = create_app()
