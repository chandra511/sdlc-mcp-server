"""Endpoints designed outside the CRUD pattern. Created by SDLC Forge as 501 stubs; this file is
yours to edit. backend_generate only refreshes the import block and appends stubs for newly
designed endpoints."""

from __future__ import annotations

import uuid  # noqa: F401
from typing import Any

from rest_framework.request import Request

from app.api.routing import Router, current_user  # noqa: F401
from app.core.errors import NotImplementedYetError

# sdlc-forge:begin imports
from app.serializers.order import OrderReadSerializer  # noqa: F401

# sdlc-forge:end imports

router = Router(tags=["Custom"])


@router.post('/api/v1/orders/{order_id}/pay', response=OrderReadSerializer, params={'order_id': 'int'}, auth=True, summary='Pay', operation_id='post_orders_by_order_id_pay')
def post_orders_by_order_id_pay(request: Request, order_id: int) -> Any:
    """Pay"""
    # TODO: implement (designed in docs/api/openapi.yaml). Keep the logic in a service.
    raise NotImplementedYetError('Not implemented yet: Pay')
