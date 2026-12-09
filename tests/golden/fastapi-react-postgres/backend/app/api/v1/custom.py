"""Endpoints designed outside the CRUD pattern. Created by SDLC Forge as 501 stubs; this file is
yours to edit. backend_generate only refreshes the import block and appends stubs for newly
designed endpoints."""

from __future__ import annotations

import uuid  # noqa: F401
from typing import Any

from fastapi import APIRouter, Depends, HTTPException  # noqa: F401

from app.api.deps import DbSession, get_current_user, require_roles  # noqa: F401
# sdlc-forge:begin imports
from app.schemas.order import OrderRead  # noqa: F401

# sdlc-forge:end imports

router = APIRouter(tags=["Custom"])


@router.post('/api/v1/orders/{order_id}/pay', status_code=201, response_model=OrderRead, dependencies=[Depends(get_current_user)], summary='Pay', operation_id='post_orders_by_order_id_pay')
def post_orders_by_order_id_pay(order_id: int, db: DbSession) -> Any:
    """Pay"""
    # TODO: implement (designed in docs/api/openapi.yaml). Keep the logic in a service.
    raise HTTPException(status_code=501, detail='Not implemented yet: Pay')
