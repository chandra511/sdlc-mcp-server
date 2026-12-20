"""Server configuration.

Precedence (highest first): explicit init kwargs, ``SDLC_*`` environment variables,
the TOML config file (``--config`` or ``SDLC_CONFIG``), then the defaults below.
Nested sections use ``__`` in env vars, e.g. ``SDLC_POLICY__COVERAGE_MIN=90``.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    TomlConfigSettingsSource,
)

DEFAULT_TOOLSETS = [
    "core",
    "project",
    "requirements",
    "planning",
    "architecture",
    "ux",
    "backend",
    "frontend",
    "database",
    "quality",
    "testing",
    "security",
    "vcs",
    "cicd",
    "containers",
    "environments",
    "deploy",
    "release",
    "ops",
    "docs",
    "handover",
    "governance",
]


class PolicySettings(BaseModel):
    protected_envs: list[str] = Field(default_factory=lambda: ["prod"])
    coverage_min: int = 80
    block_on_severity: Literal["low", "medium", "high", "critical"] = "high"
    # Actions (``<tool>`` or ``<tool>:<qualifier>``) that always need a confirm token.
    require_confirmation: list[str] = Field(
        default_factory=lambda: ["deploy:prod", "git_push", "db_downgrade", "release_publish"]
    )
    confirmation_ttl_seconds: int = 300
    # Tools that change a project run only once it has reached their phase (services/phase_guard.py).
    # A project can opt out with policy_set require_phase_order false (needs confirmation).
    enforce_phase_order: bool = True


class RunnerSettings(BaseModel):
    default_timeout_seconds: float = 600.0
    max_timeout_seconds: float = 3600.0
    max_output_bytes: int = 64_000
    max_concurrent_processes: int = 4
    # Extra executables allowed on top of the built-in allowlist.
    extra_allowed_executables: list[str] = Field(default_factory=list)
    # Extra environment variable names passed through to child processes.
    extra_env_passthrough: list[str] = Field(default_factory=list)


class ProviderSettings(BaseModel):
    deploy: str = "compose"
    # "github" (gh CLI), "gitea" (self-hosted Gitea REST API) or "none"
    vcs_host: str = "none"
    # "internal" (sync off), "github" or "gitea"
    tracker: str = "internal"
    # Self-hosted Gitea (deploy/local/compose.yaml): git remote, issues, pull requests, Actions, registry.
    gitea_url: str = "http://localhost:3000"
    # File holding a Gitea API token (scripts/forge-setup.py writes ~/.sdlc-forge/gitea-token). The token
    # itself is never stored in the config file or the state database.
    gitea_token_file: Path | None = None


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="SDLC_",
        env_nested_delimiter="__",
        extra="ignore",
    )

    workspace_root: Path = Field(default_factory=lambda: Path.cwd() / "workspace")
    database_url: str | None = None
    transport: Literal["stdio", "streamable-http"] = "stdio"
    http_host: str = "127.0.0.1"
    http_port: int = 8765
    http_token: str | None = None
    # A file holding the bearer token (scripts/service.py writes ~/.sdlc-forge/http-token), so the token is
    # not stored in the config file itself. Used when http_token is not set.
    http_token_file: Path | None = None
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    toolsets: list[str] = Field(default_factory=lambda: list(DEFAULT_TOOLSETS))
    # List the tools for the phase of the project the agent is working on (services/phase_guard.py
    # PHASE_TOOLSETS), and switch when it moves on. ``toolsets`` applies only when this is off.
    toolsets_follow_phase: bool = True

    policy: PolicySettings = Field(default_factory=PolicySettings)
    runner: RunnerSettings = Field(default_factory=RunnerSettings)
    providers: ProviderSettings = Field(default_factory=ProviderSettings)

    # Set by ``load_settings`` so other code can report where config came from.
    config_file: Path | None = None

    @field_validator("toolsets", mode="before")
    @classmethod
    def _split_toolsets(cls, v: Any) -> Any:
        if isinstance(v, str):
            return [t.strip() for t in v.split(",") if t.strip()]
        return v

    @model_validator(mode="after")
    def _finalize(self) -> Settings:
        self.workspace_root = self.workspace_root.expanduser().resolve()
        if "core" not in self.toolsets:
            self.toolsets.insert(0, "core")
        if not self.http_token and self.http_token_file is not None:
            try:
                self.http_token = (
                    self.http_token_file.expanduser().read_text(encoding="utf-8").strip() or None
                )
            except OSError as e:
                raise ValueError(f"cannot read http_token_file {self.http_token_file}: {e.strerror}") from e
        remote = self.http_host not in {"127.0.0.1", "localhost", "::1"}
        if self.transport == "streamable-http" and remote and not self.http_token:
            raise ValueError("http_token is required when the HTTP transport listens beyond localhost")
        return self

    @property
    def state_dir(self) -> Path:
        return self.workspace_root / ".sdlc"

    @property
    def logs_dir(self) -> Path:
        return self.state_dir / "logs"

    @property
    def resolved_database_url(self) -> str:
        if self.database_url:
            return self.database_url
        return f"sqlite:///{(self.state_dir / 'state.db').as_posix()}"

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        sources: list[PydanticBaseSettingsSource] = [init_settings, env_settings]
        config_path = os.environ.get("SDLC_CONFIG")
        if config_path:
            sources.append(_SectionedToml(settings_cls, Path(config_path)))
        return tuple(sources)


class _SectionedToml(TomlConfigSettingsSource):
    """Reads the TOML file, flattening the ``[server]`` table into top-level keys."""

    def __init__(self, settings_cls: type[BaseSettings], path: Path) -> None:
        super().__init__(settings_cls, toml_file=path)
        data = dict(self.toml_data)
        server = data.pop("server", None)
        if isinstance(server, dict):
            data = {**server, **data}
        self.toml_data = data
        self.init_kwargs = data


def load_settings(config_file: str | Path | None = None, **overrides: Any) -> Settings:
    """Build settings, optionally from a TOML file (sets ``SDLC_CONFIG`` for the source)."""
    previous = os.environ.get("SDLC_CONFIG")
    try:
        if config_file is not None:
            path = Path(config_file).expanduser().resolve()
            if not path.is_file():
                raise FileNotFoundError(f"config file not found: {path}")
            os.environ["SDLC_CONFIG"] = str(path)
        settings = Settings(**overrides)
        cfg = os.environ.get("SDLC_CONFIG")
        settings.config_file = Path(cfg) if cfg else None
        return settings
    finally:
        if config_file is not None:
            if previous is None:
                os.environ.pop("SDLC_CONFIG", None)
            else:
                os.environ["SDLC_CONFIG"] = previous
