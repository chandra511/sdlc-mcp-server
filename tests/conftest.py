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
    s = load_settings(workspace_root=tmp_path / "ws")
    # Most tests exercise one tool on a project that stays in "inception"; the phase-order rule itself, and
    # a delivery that walks the phases with it on, are tested in test_phase_order.py.
    s.policy.enforce_phase_order = False
    s.toolsets_follow_phase = False  # every tool listed; following the phase is tested there too
    return s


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
