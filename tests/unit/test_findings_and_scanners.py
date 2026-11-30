from __future__ import annotations

from pathlib import Path

import pytest

from sdlc_forge.app import App
from sdlc_forge.core.errors import SDLCError
from sdlc_forge.db.models import Project
from sdlc_forge.services import findings as fnd
from sdlc_forge.services import quality, security


def _project(app: App, slug: str = "p") -> Project:
    with app.db.session() as s:
        p = Project(slug=slug, name=slug, stack={})
        s.add(p)
    app.workspace.project_dir(slug).mkdir(parents=True, exist_ok=True)
    return p


def test_severity_helpers() -> None:
    assert fnd.norm_severity("MODERATE") == "medium" and fnd.norm_severity("error") == "high"
    assert fnd.norm_severity("weird") == "medium"
    assert fnd.at_least("critical", "high") and not fnd.at_least("medium", "high")


def test_record_scan_reconciles_findings(app: App) -> None:
    p = _project(app)
    a = {"rule": "x:1", "severity": "high", "title": "A", "file": "backend/app/a.py", "line": 1}
    b = {"rule": "x:2", "severity": "low", "title": "B", "file": "backend/app/b.py", "line": 2}
    with app.db.session() as s:
        proj = s.get(Project, p.id)
        r1 = fnd.record_scan(
            s, proj, category="lint", tool="ruff", target="backend", ok=False, summary={}, findings=[a, b]
        )
        assert (r1["new"], r1["fixed"]) == (2, 0)
        r2 = fnd.record_scan(
            s, proj, category="lint", tool="ruff", target="backend", ok=False, summary={}, findings=[a]
        )
        assert (r2["new"], r2["still_open"], r2["fixed"]) == (0, 1, 1)
        r3 = fnd.record_scan(
            s, proj, category="lint", tool="ruff", target="backend", ok=False, summary={}, findings=[a, b]
        )
        assert r3["reopened"] == 1
        listing = fnd.list_findings(
            s,
            proj,
            category="quality",
            scan_category=None,
            status="open",
            min_severity="high",
            tool=None,
            limit=10,
        )
        assert listing["total"] == 1 and listing["findings"][0]["title"] == "A"
        fid = listing["findings"][0]["id"]
        with pytest.raises(SDLCError, match="reason"):
            fnd.triage(s, proj, fid, "accepted", "ok")
        assert (
            fnd.triage(s, proj, fid, "accepted", "Agreed with the client on 2026-11-30")["status"]
            == "accepted"
        )
        assert fnd.open_findings(s, proj, "lint", "high") == []


def test_secret_scan_rules(app: App, runner) -> None:  # type: ignore[no-untyped-def]
    p = _project(app, "sec")
    root = app.workspace.project_dir("sec")
    files = {
        "backend/app/config_prod.py": 'API_KEY = "sk-live_abcdefghijklmnopqrstuvwx"\n',
        "backend/app/aws.py": "key_id = 'AKIAABCDEFGHIJKLMNOP'\n",
        "backend/tests/test_login.py": 'PASSWORD = "Correct-Horse-9"\n',
        "backend/app/ok.py": 'token = response.access_token\nkind = {"password": "password"}\n'
        'SEED = "Seed-Password-123"  # pragma: allowlist secret\n',
        "frontend/src/form.ts": 'const types = { password: "password", email: "email" };\n',
        "backend/.env": "SECRET_KEY=abcdefghijklmnopqrstuvwxyz123456\n",
        "deploy/app.yaml": "db_password: s3cr3t-Value-123\n",
    }
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    import anyio

    async def go() -> dict:
        with app.db.session() as s:
            return await security.secret_scan(s, app.workspace, runner, s.get(Project, p.id))

    out = anyio.run(go)
    by_file = {(f["file"], f["severity"]) for f in out["top"]}
    assert ("backend/app/config_prod.py", "high") in by_file
    assert ("backend/app/aws.py", "high") in by_file
    assert ("deploy/app.yaml", "high") in by_file
    assert ("backend/tests/test_login.py", "low") in by_file
    assert not any(
        f["file"] in ("backend/app/ok.py", "frontend/src/form.ts", "backend/.env") for f in out["top"]
    )
    assert not out["ok"] and out["blocking"] == 3
    assert "s3cr3t" not in str(out) and "AKIA" not in str(out)


def test_type_checker_output_parsing() -> None:
    mypy_out = "app\\models\\x.py:12: error: Incompatible types  [assignment]\napp\\y.py:3:5: note: hint\n"
    m = list(quality._MYPY.finditer(mypy_out))
    assert [(x.group("file"), x.group("line"), x.group("sev"), x.group("code")) for x in m] == [
        ("app\\models\\x.py", "12", "error", "assignment"),
        ("app\\y.py", "3", "note", None),
    ]
    tsc_out = "src/App.tsx(10,5): error TS2322: Type 'string' is not assignable to type 'number'.\n"
    t = next(quality._TSC.finditer(tsc_out))
    assert (t.group("file"), t.group("line"), t.group("code")) == ("src/App.tsx", "10", "TS2322")


def test_headers_check(app: App) -> None:
    import http.server
    import threading

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Server", "nginx/1.25.3")
            self.send_header("Set-Cookie", "sid=abc; Path=/")
            self.end_headers()
            self.wfile.write(b"<!doctype html><p>hi</p>")

        def log_message(self, *args: object) -> None:
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    p = _project(app, "web")
    try:
        with app.db.session() as s:
            out = security.headers_check(
                s, s.get(Project, p.id), url=f"http://127.0.0.1:{srv.server_port}/", expect_html=False
            )
    finally:
        srv.shutdown()
    rules = {i["rule"] for i in out["issues"]}
    assert {
        "headers:x-content-type-options",
        "headers:clickjacking",
        "headers:csp",
        "headers:banner",
        "headers:cookie-flags",
        "headers:referrer-policy",
    } <= rules
    assert "headers:tls" not in rules  # localhost over HTTP is fine
    with pytest.raises(SDLCError), app.db.session() as s:
        security.headers_check(s, s.get(Project, p.id), url="file:///etc/passwd", expect_html=False)


def test_precommit_and_paths(app: App, tmp_path: Path) -> None:
    p = _project(app, "pc")
    out = quality.precommit_install(app.workspace, p)
    text = app.workspace.project_path("pc", ".pre-commit-config.yaml").read_text(encoding="utf-8")
    assert out["changed"] and "gitleaks" in text and "ruff-format" in text
