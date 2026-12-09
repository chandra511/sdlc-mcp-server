"""The Django app that holds every generated model, route and migration."""

from __future__ import annotations

from django.apps import AppConfig


class ApiConfig(AppConfig):
    name = "app"
    label = "app"
    verbose_name = "Bakery"

    def ready(self) -> None:
        from django.conf import settings

        from app.core.logging import configure_logging

        configure_logging(settings.LOG_LEVEL)
        import app.api.schema  # noqa: F401 - registers the bearer auth scheme with drf-spectacular
