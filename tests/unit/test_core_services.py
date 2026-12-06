from __future__ import annotations

import time
from pathlib import Path

import pytest
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext

from sdlc_forge.config import load_settings
from sdlc_forge.core.confirm import ConfirmationService
from sdlc_forge.core.errors import ConfirmationError
from sdlc_forge.core.ids import new_ulid
from sdlc_forge.core.redact import REDACTED, Redactor
from sdlc_forge.db.base import Base
from sdlc_forge.db.session import Database

# ---- ids -----------------------------------------------------------------


def test_ulid_shape_and_order() -> None:
    a = new_ulid(1_000)
    b = new_ulid(2_000)
    assert len(a) == 26 and a < b
    assert len({new_ulid() for _ in range(1000)}) == 1000


# ---- redaction -------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "AKIAABCDEFGHIJKLMNOP",
        "ghp_" + "a" * 36,
        "Authorization: Bearer abcdefghijklmnopqrstuvwxyz",
        "postgresql://app:s3cretpass@db:5432/app",
        "DB_PASSWORD=hunter22",
        '"api_key": "abcd1234efgh"',
        "-----BEGIN RSA PRIVATE KEY-----\nMIIE\n-----END RSA PRIVATE KEY-----",
    ],
)
def test_redactor_patterns(text: str) -> None:
    out = Redactor().text(text)
    assert REDACTED in out
    for secret in ("hunter22", "s3cretpass", "abcd1234efgh", "MIIE", "AKIAABCDEFGHIJKLMNOP"):
        assert secret not in out


def test_redactor_known_values_and_dicts() -> None:
    r = Redactor()
    r.register(["my-very-own-value"])
    assert r.text("x my-very-own-value y") == f"x {REDACTED} y"
    data = r.data({"password": "p", "nested": [{"token": "t123"}], "name": "ok", "empty_secret": ""})
    assert data == {"password": REDACTED, "nested": [{"token": REDACTED}], "name": "ok", "empty_secret": ""}


# ---- confirmations ---------------------------------------------------------


def test_confirmation_single_use_and_bound_to_params() -> None:
    svc = ConfirmationService(ttl_seconds=60)
    req = svc.request("deploy", {"env": "staging"}, "Deploy to staging")
    with pytest.raises(ConfirmationError, match="different"):
        svc.consume(req.confirm_token, "deploy", {"env": "prod"})
    # A rejected token is spent too: it cannot be retried with other args.
    with pytest.raises(ConfirmationError, match="unknown"):
        svc.consume(req.confirm_token, "deploy", {"env": "staging"})

    req2 = svc.request("deploy", {"env": "staging"}, "Deploy to staging")
    svc.consume(req2.confirm_token, "deploy", {"env": "staging"})
    with pytest.raises(ConfirmationError):
        svc.consume(req2.confirm_token, "deploy", {"env": "staging"})


def test_confirmation_expiry_and_forgery() -> None:
    svc = ConfirmationService(ttl_seconds=0)
    req = svc.request("x", {}, "x")
    time.sleep(0.01)
    with pytest.raises(ConfirmationError, match="expired"):
        svc.consume(req.confirm_token, "x", {})
    with pytest.raises(ConfirmationError, match="invalid"):
        svc.consume("cf_forged.0000000000000000", "x", {})


def test_is_required() -> None:
    svc = ConfirmationService(required_actions=["deploy:prod", "git_push"])
    assert svc.is_required("deploy", "prod") and svc.is_required("git_push")
    assert not svc.is_required("deploy", "staging")


# ---- config ----------------------------------------------------------------


def test_config_from_toml_and_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = tmp_path / "sdlc-forge.toml"
    cfg.write_text(
        f"""
[server]
workspace_root = "{(tmp_path / "w").as_posix()}"
toolsets = ["project"]
http_port = 9000

[policy]
coverage_min = 90
""",
        encoding="utf-8",
    )
    monkeypatch.delenv("SDLC_CONFIG", raising=False)
    monkeypatch.setenv("SDLC_HTTP_PORT", "9100")
    s = load_settings(cfg)
    assert s.workspace_root == (tmp_path / "w").resolve()
    assert s.toolsets == ["core", "project"]  # core is always added
    assert s.policy.coverage_min == 90
    assert s.http_port == 9100  # env beats file
    assert s.config_file == cfg.resolve()
    assert s.resolved_database_url.endswith("/w/.sdlc/state.db")


def test_config_requires_token_for_remote_http(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="http_token"):
        load_settings(workspace_root=tmp_path, transport="streamable-http", http_host="0.0.0.0")


def test_http_token_can_come_from_a_file(tmp_path: Path) -> None:
    token = tmp_path / "http-token"
    token.write_text("s3cret-token\n")
    s = load_settings(
        workspace_root=tmp_path, transport="streamable-http", http_host="0.0.0.0", http_token_file=token
    )
    assert s.http_token == "s3cret-token"
    with pytest.raises(ValueError, match="cannot read http_token_file"):
        load_settings(workspace_root=tmp_path, http_token_file=tmp_path / "missing")


def test_serve_log_file_and_bearer_guard(tmp_path: Path) -> None:
    import asyncio
    import logging

    from sdlc_forge import cli

    root = logging.getLogger()
    saved = root.handlers[:]
    try:
        root.handlers.clear()
        log = tmp_path / "logs" / "service.log"
        cli._setup_logging("INFO", str(log))
        logging.getLogger("sdlc_forge.test").info("hello service")
        for h in root.handlers:
            h.flush()
        assert "hello service" in log.read_text(encoding="utf-8")
    finally:
        for h in root.handlers:
            h.close()
        root.handlers[:] = saved

    seen: list[int] = []

    async def inner(scope: dict[str, object], receive: object, send: object) -> None:
        seen.append(1)

    guarded = cli._bearer_guard(inner, "tok")
    sent: list[dict[str, object]] = []

    async def send(msg: dict[str, object]) -> None:
        sent.append(msg)

    asyncio.run(guarded({"type": "http", "headers": [(b"authorization", b"Bearer nope")]}, None, send))
    assert sent[0]["status"] == 401 and seen == []
    asyncio.run(guarded({"type": "http", "headers": [(b"authorization", b"Bearer tok")]}, None, send))
    assert seen == [1]


def test_missing_config_file(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_settings(tmp_path / "nope.toml")


# ---- database --------------------------------------------------------------


def test_migrations_match_models(tmp_path: Path) -> None:
    db = Database(f"sqlite:///{(tmp_path / 's.db').as_posix()}")
    db.upgrade()
    assert db.current_revision() == db.head_revision() is not None
    with db.engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    assert diff == [], f"models and migrations differ: {diff}"
    db.upgrade()  # idempotent
    db.dispose()


def test_upgrade_keeps_existing_rows(tmp_path: Path) -> None:
    """Upgrading a Phase 1 database that already has requirements must not fail or lose them."""
    from sqlalchemy import text

    db = Database(f"sqlite:///{(tmp_path / 'old.db').as_posix()}")
    db.upgrade("0002_lifecycle")
    with db.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO projects (id, slug, name, description, vision, methodology, phase, stack, "
                "version, archived, created_at, updated_at) VALUES ('P1', 'p', 'P', '', '', 'scrum', "
                "'design', '{}', '0.1.0', 0, '2026-01-01', '2026-01-01')"
            )
        )
        conn.execute(
            text(
                "INSERT INTO requirements (id, project_id, key, type, title, description, priority, status, "
                "acceptance_criteria, rationale, created_at, updated_at) VALUES ('R1', 'P1', 'REQ-001', "
                "'functional', 'T', '', 'must', 'draft', '[]', '', '2026-01-01', '2026-01-01')"
            )
        )
    db.upgrade()
    assert db.current_revision() == db.head_revision()
    with db.engine.connect() as conn:
        row = conn.execute(text("SELECT key, design_measures FROM requirements")).one()
    assert row[0] == "REQ-001" and row[1] == "[]"
    db.dispose()


# ---- ports -------------------------------------------------------------------


def test_test_backends_and_dev_servers_avoid_the_service_ports() -> None:
    """A backend started for a smoke/acceptance run takes a free port, never SDLC Forge's own 8765; the
    Next.js dev server stays off 3000, where the local Gitea listens."""
    import socket

    from sdlc_forge.config import Settings
    from sdlc_forge.services import packs
    from sdlc_forge.services.testing import free_port

    port = free_port()
    assert 1024 <= port <= 65535 and port != Settings.model_fields["http_port"].default
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", port))  # still free right after
    assert packs.FRONTEND_PACKS["nextjs"].dev_port not in (3000, 8765)
