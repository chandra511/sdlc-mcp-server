"""Liveness and readiness probes, and the Prometheus metrics endpoint."""

from __future__ import annotations

from typing import Any

from django.db import connection
from django.http import HttpResponse
from drf_spectacular.types import OpenApiTypes
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from rest_framework.request import Request
from rest_framework.response import Response

from app.api.routing import Router

router = Router(tags=["Health"])


@router.get("/healthz", summary="Liveness probe", operation_id="get_healthz")
def healthz(request: Request) -> Any:
    return {"status": "ok"}


@router.get("/readyz", summary="Readiness probe (checks the database)", operation_id="get_readyz")
def readyz(request: Request) -> Any:
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
    except Exception:
        return Response({"status": "unavailable", "database": "down"}, status=503)
    return {"status": "ok", "database": "up"}


@router.get("/metrics", summary="Prometheus metrics", operation_id="get_metrics", response=OpenApiTypes.STR)
def metrics(request: Request) -> HttpResponse:
    return HttpResponse(generate_latest(), content_type=CONTENT_TYPE_LATEST)
