"""Business logic for User. Created once by SDLC Forge; this file is yours to edit."""

from __future__ import annotations

from typing import Any

from app.models.user import User
from app.services.base import CrudService


class UserService(CrudService[User]):
    model = User
    soft_delete = False
    foreign_keys = {}
    required_columns = frozenset({'email', 'full_name', 'is_active', 'role'})
    has_password = True
    many_to_many = {}

    def validate_create(self, data: dict[str, Any]) -> None:
        # Add business rules here, e.g. raise DomainValidationError('...') or ConflictError('...').
        super().validate_create(data)

    def validate_update(self, obj: User, data: dict[str, Any]) -> None:
        super().validate_update(obj, data)
