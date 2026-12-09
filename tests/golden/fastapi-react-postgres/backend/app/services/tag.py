"""Business logic for Tag. Created once by SDLC Forge; this file is yours to edit."""

from __future__ import annotations

from typing import Any

from app.models.tag import Tag
from app.services.base import CrudService


class TagService(CrudService[Tag]):
    model = Tag
    soft_delete = False
    foreign_keys = {}
    required_columns = frozenset({'label'})
    has_password = False

    def validate_create(self, data: dict[str, Any]) -> None:
        # Add business rules here, e.g. raise DomainValidationError('...') or ConflictError('...').
        super().validate_create(data)

    def validate_update(self, obj: Tag, data: dict[str, Any]) -> None:
        super().validate_update(obj, data)
