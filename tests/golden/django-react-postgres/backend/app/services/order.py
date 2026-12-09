"""Business logic for Order. Created once by SDLC Forge; this file is yours to edit."""

from __future__ import annotations

from typing import Any

from app.models.order import Order
from app.models.product import Product
from app.models.user import User
from app.services.base import CrudService


class OrderService(CrudService[Order]):
    model = Order
    soft_delete = True
    foreign_keys = {'customer_id': User, 'product_id': Product}
    required_columns = frozenset({'customer_id', 'product_id', 'quantity', 'status'})
    has_password = False
    many_to_many = {}

    def validate_create(self, data: dict[str, Any]) -> None:
        # Add business rules here, e.g. raise DomainValidationError('...') or ConflictError('...').
        super().validate_create(data)

    def validate_update(self, obj: Order, data: dict[str, Any]) -> None:
        super().validate_update(obj, data)
