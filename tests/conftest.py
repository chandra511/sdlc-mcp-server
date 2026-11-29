from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from sdlc_forge.app import App, build_app
from sdlc_forge.config import Settings, load_settings
from sdlc_forge.core.redact import Redactor
from sdlc_forge.core.runner import Runner
from sdlc_forge.core.workspace import Workspace


@pytest.fixture
def settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    for var in ("SDLC_CONFIG", "SDLC_TOOLSETS", "SDLC_WORKSPACE_ROOT", "SDLC_DATABASE_URL"):
        monkeypatch.delenv(var, raising=False)
    return load_settings(workspace_root=tmp_path / "ws")


@pytest.fixture
def workspace(settings: Settings) -> Workspace:
    ws = Workspace(settings.workspace_root)
    ws.ensure()
    return ws


@pytest.fixture
def runner(settings: Settings, workspace: Workspace) -> Runner:
    return Runner(workspace, settings.runner, Redactor(), settings.logs_dir)


@pytest.fixture
def app(settings: Settings) -> Iterator[App]:
    a = build_app(settings)
    yield a
    a.db.dispose()
