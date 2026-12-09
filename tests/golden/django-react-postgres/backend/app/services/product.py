"""Business logic for Product. Created once by SDLC Forge; this file is yours to edit."""

from __future__ import annotations

from typing import Any

from app.models.product import Product
from app.services.base import CrudService


class ProductService(CrudService[Product]):
    model = Product
    soft_delete = False
    foreign_keys = {}
    required_columns = frozenset({'name', 'price'})
    has_password = False
    many_to_many = {}

    def validate_create(self, data: dict[str, Any]) -> None:
        # Add business rules here, e.g. raise DomainValidationError('...') or ConflictError('...').
        super().validate_create(data)

    def validate_update(self, obj: Product, data: dict[str, Any]) -> None:
        super().validate_update(obj, data)
