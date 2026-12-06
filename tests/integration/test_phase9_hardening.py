"""Phase 9: background jobs, DAST (ZAP report handling, guards, finding reconciliation and the gate rule),
the OWASP ASVS checklist, Alertmanager alert delivery, the stale-image deploy guard and version bumps past
an unreleased version.

Live ZAP scans and alert delivery need Docker and a running environment; they were verified on the Bakery
sample (see README). Here the scanner output and Alertmanager are stubbed.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, ClassVar

import pytest
import yaml
from mcp import Client

from sdlc_forge.app import App
from sdlc_forge.core.errors import SDLCError
from sdlc_forge.db.models import Build
from sdlc_forge.services import dast, ops
from sdlc_forge.services import deploy as dp
from sdlc_forge.services import findings as fnd
from sdlc_forge.services import gate_evidence as ev
from sdlc_forge.services import release as rel
from sdlc_forge.services.common import get_project

from .test_phase3_backend import _design, call, fails

# ---- background jobs -----------------------------------------------------------------------------


async def test_jobs_run_validate_audit_and_cancel(app: App) -> None:
    started = asyncio.Event()

    @app.toolsets.tool("core")
    async def slow_probe(seconds: int) -> dict[str, Any]:
        """test tool"""
        started.set()
        await asyncio.sleep(seconds)
        return {"slept": seconds}

    async with Client(app.server) as c:
        j = await call(
            c, "job_start", tool_name="project_create", arguments={"name": "Job Demo", "init_git": False}
        )
        assert j["status"] == "running"
        done = await call(c, "job_status", job_id=j["job_id"], wait_seconds=30)
        assert done["status"] == "succeeded" and done["result"]["slug"] == "job-demo"

        bad = await call(c, "job_start", tool_name="project_create", arguments={"nam": 1})
        bad = await call(c, "job_status", job_id=bad["job_id"], wait_seconds=30)
        assert bad["status"] == "failed" and "validation error" in bad["error"]

        assert "no enabled tool" in await fails(c, "job_start", tool_name="nope")
        assert "cannot run as a background job" in await fails(c, "job_start", tool_name="job_list")

        long = await call(c, "job_start", tool_name="slow_probe", arguments={"seconds": 60})
        await asyncio.wait_for(started.wait(), 10)
        cancelled = await call(c, "job_cancel", job_id=long["job_id"])
        assert cancelled["status"] == "cancelled"
        listing = await call(c, "job_list")
        assert {x["status"] for x in listing} == {"succeeded", "failed", "cancelled"}
        assert "no job" in await fails(c, "job_status", job_id="missing")

    actors = {(e["tool"], e["actor"]) for e in app.audit.query(limit=50)}
    assert ("project_create", "background-job") in actors


# ---- DAST ----------------------------------------------------------------------------------------

ZAP_REPORT = {
    "site": [
        {
            "@name": "http://frontend:8080",
            "alerts": [
                {
                    "pluginid": "10038",
                    "name": "Content Security Policy (CSP) Header Not Set",
                    "riskcode": "2",
                    "cweid": "693",
                    "instances": [{"uri": "http://frontend:8080/"}, {"uri": "http://frontend:8080/x"}],
                    "solution": "<p>Set the <b>header</b>.</p>",
                },
                {
                    "pluginid": "40018",
                    "name": "SQL Injection",
                    "riskcode": "3",
                    "cweid": "89",
                    "instances": [{"uri": "http://backend:8000/api/v1/orders?q=1"}],
                },
                {
                    "pluginid": "10116",
                    "name": "ZAP is Out of Date",
                    "riskcode": "1",
                    "cweid": "1104",
                    "instances": [{"uri": "http://frontend:8080/"}],
                },
                {"pluginid": "10049", "name": "Storable", "riskcode": "0", "cweid": "-1", "instances": []},
            ],
        }
    ]
}


def test_parse_zap_report() -> None:
    items = dast.parse_report(ZAP_REPORT)
    assert [i["title"] for i in items] == [
        "Content Security Policy (CSP) Header Not Set",
        "SQL Injection",
        "Storable",
    ]
    csp, sqli, info = items
    assert csp["severity"] == "medium" and csp["instances"] == 2 and csp["advisory"] == "CWE-693"
    assert "<" not in csp["solution"] and "header" in csp["solution"]
    assert sqli["severity"] == "high" and sqli["file"] == "/api/v1/orders" and sqli["rule"] == "zap:40018"
    assert info["severity"] == "info" and info["advisory"] is None


async def test_dast_guards_reconciliation_and_gate(app: App) -> None:
    async with Client(app.server) as c:
        slug = await _design(c)
        assert "max_minutes" in await fails(c, "dast_scan", project=slug, max_minutes=0)
        assert "protected" in await fails(c, "dast_scan", project=slug, env="prod", mode="api")
        with app.db.session() as s:
            p = get_project(s, slug)
            ok, evidence = ev.dast_clean(s, p)
            assert not ok and "dast_scan" in evidence["detail"]
            items = [
                {k: v for k, v in i.items() if k in ("rule", "severity", "title", "file", "advisory")}
                for i in dast.parse_report(ZAP_REPORT)
                if i["severity"] != "info"
            ]
            first = fnd.record_scan(
                s,
                p,
                category="dast",
                tool="zap-baseline:staging",
                target="",
                ok=False,
                summary={},
                findings=items,
            )
            assert first["new"] == 2
            assert not ev.dast_clean(s, p)[0]  # an open high finding blocks staging -> release
            # another mode or environment never closes these
            other = fnd.record_scan(
                s, p, category="dast", tool="zap-api:staging", target="", ok=True, summary={}, findings=[]
            )
            assert other["fixed"] == 0
            again = fnd.record_scan(
                s,
                p,
                category="dast",
                tool="zap-baseline:staging",
                target="",
                ok=True,
                summary={},
                findings=items[:1],
            )
            assert again["fixed"] == 1 and again["still_open"] == 1
            assert ev.dast_clean(s, p)[0]
        gates = await call(c, "lifecycle_gates", project=slug)
        rules = [
            r["rule"] for g in gates["gates"] if g["transition"] == "staging -> release" for r in g["rules"]
        ]
        assert "dast-clean" in rules
        gate = await call(
            c, "policy_set", project=slug, key="require_dast", value="false", reason="no web UI"
        )
        assert gate["status"] == "confirmation_required"  # relaxing a gate


async def test_owasp_asvs_checklist(app: App) -> None:
    async with Client(app.server) as c:
        slug = await _design(c)
        l1 = await call(c, "owasp_asvs_checklist", project=slug, level=1)
        l2 = await call(c, "owasp_asvs_checklist", project=slug, level=2)
        assert l1["framework"] == "asvs-l1" and l1["pass"] + l1["fail"] + l1["manual"] == 18
        assert l2["pass"] + l2["fail"] + l2["manual"] == 24
        assert any("V13.1" in f and "dast_scan" in f for f in l1["failing"])
        text = (app.workspace.root / l1["file"]).read_text(encoding="utf-8")
        assert text.startswith("# OWASP ASVS 4.0 Level 1 readiness")


def test_nginx_locations_keep_security_headers() -> None:
    from importlib.resources import files

    conf = (files("sdlc_forge") / "templates" / "frontend-react-vite" / "nginx.conf").read_text(
        encoding="utf-8"
    )
    blocks = conf.split("location ")
    for block in blocks[1:]:
        if "add_header" in block.split("}")[0]:
            body = block.split("}")[0]
            for h in (
                "Content-Security-Policy",
                "X-Frame-Options",
                "X-Content-Type-Options",
                "Permissions-Policy",
            ):
                assert h in body, f"location {block.split('{')[0].strip()} drops {h}"
    assert "form-action 'self'" in conf and "Cross-Origin-Embedder-Policy" in conf


# ---- alert delivery ------------------------------------------------------------------------------


def test_alertmanager_config_shapes() -> None:
    cfg = ops.alertmanager_config(
        [
            {"name": "hook", "kind": "webhook"},
            {"name": "ops", "kind": "slack", "channel": "#ops"},
            {
                "name": "mail",
                "kind": "email",
                "email_to": "a@x.test",
                "email_from": "b@x.test",
                "smarthost": "smtp.x.test:587",
                "username": "b",
            },
        ]
    )
    r = cfg["receivers"][0]
    assert cfg["route"]["receiver"] == "default" and r["name"] == "default"
    assert r["webhook_configs"][0]["url_file"].endswith("/hook.url")
    assert (
        r["slack_configs"][0]["api_url_file"].endswith("/ops.url")
        and r["slack_configs"][0]["channel"] == "#ops"
    )
    assert r["email_configs"][0]["auth_password_file"].endswith("/mail.password")
    assert ops.alertmanager_config([])["receivers"] == [{"name": "default"}]


class _StubAlertmanager(BaseHTTPRequestHandler):
    alerts: ClassVar[list[Any]] = []

    def do_POST(self) -> None:
        n = int(self.headers.get("Content-Length") or 0)
        if self.path == "/api/v2/alerts":
            type(self).alerts += json.loads(self.rfile.read(n))
        self.send_response(200)
        self.end_headers()

    def do_GET(self) -> None:
        body = json.dumps(type(self).alerts).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: Any) -> None:
        pass


async def test_alert_receivers_secrets_and_test_alert(app: App) -> None:
    async with Client(app.server) as c:
        slug = await _design(c)
        root = app.workspace.project_dir(slug)
        (root / "backend/app/core").mkdir(parents=True, exist_ok=True)
        (root / "backend/app/core/metrics.py").write_text("# stub\n", encoding="utf-8")
        out = await call(c, "observability_setup", project=slug, env="prod")
        assert out["alertmanager_url"] == "http://127.0.0.1:9192"
        compose = yaml.safe_load(
            (root / "deploy/compose.observability.prod.yaml").read_text(encoding="utf-8")
        )
        assert "alertmanager" in compose["services"]
        assert "${ENVIRONMENT:?}" in compose["services"]["alertmanager"]["volumes"][0]
        prom = yaml.safe_load(
            (root / "deploy/observability/prometheus/prod/prometheus.yml").read_text(encoding="utf-8")
        )
        assert prom["alerting"]["alertmanagers"][0]["static_configs"][0]["targets"] == ["alertmanager:9093"]

        assert "http(s) URL" in await fails(
            c, "alert_receiver_add", project=slug, name="hook", kind="webhook", url="ftp://x"
        )
        assert "#ops-alerts" in await fails(
            c,
            "alert_receiver_add",
            project=slug,
            name="chat",
            kind="slack",
            url="https://hooks.slack.test/T0/B0/xyz",
        )
        assert "smarthost" in await fails(c, "alert_receiver_add", project=slug, name="mail", kind="email")
        hook_url = "https://hooks.example.test/alerts/s3cr3t-path-token"
        added = await call(
            c, "alert_receiver_add", project=slug, name="ops-hook", kind="webhook", url=hook_url
        )
        assert added["reloaded"] is False  # nothing running yet; applied on observability_up
        assert hook_url not in json.dumps(added)
        assert hook_url not in json.dumps(await call(c, "alert_receiver_list", project=slug, env="prod"))
        am = (root / "deploy/observability/alertmanager/prod/alertmanager.yml").read_text(encoding="utf-8")
        assert "url_file: /etc/alertmanager/secrets/ops-hook.url" in am and hook_url not in am
        secrets = await call(c, "secret_list", project=slug, env="prod")
        assert "ALERT_OPS_HOOK_URL" in [x["name"] for x in secrets]
        audit = json.dumps(app.audit.query(tool="alert_receiver_add", limit=10))
        assert hook_url not in audit

        with app.db.session() as s:
            n = ops.render_alert_secrets(s, app.vault, app.workspace, get_project(s, slug), "prod")
        assert n == 1
        sec_file = root / "deploy/observability/alertmanager/prod/secrets/ops-hook.url"
        assert sec_file.read_text(encoding="utf-8") == hook_url
        assert "deploy/observability/alertmanager/*/secrets/" in (root / ".gitignore").read_text(
            encoding="utf-8"
        )
        pkg = await call(c, "handover_package", project=slug)
        import zipfile

        with zipfile.ZipFile(app.workspace.root / pkg["zip"]) as z:
            assert not [n for n in z.namelist() if "/secrets/" in n]
            assert hook_url.encode() not in b"".join(z.read(n) for n in z.namelist())

        # a stub Alertmanager receives the test alert
        server = HTTPServer(("127.0.0.1", 0), _StubAlertmanager)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            data = ops.load(app.workspace, get_project_from(app, slug))
            data["observability"]["prod"]["alertmanager_url"] = f"http://127.0.0.1:{server.server_port}"
            ops.save(app.workspace, get_project_from(app, slug), data)
            res = await call(c, "alert_test", project=slug, env="prod")
            assert (
                res["accepted"] and res["active_in_alertmanager"] and res["routed_to"] == ["webhook:ops-hook"]
            )
            assert _StubAlertmanager.alerts[0]["labels"]["alertname"] == "SDLCForgeTestAlert"
        finally:
            server.shutdown()
        removed = await call(c, "alert_receiver_remove", project=slug, name="ops-hook", env="prod")
        assert removed["removed"] == "ops-hook" and not sec_file.exists()
        assert "ALERT_OPS_HOOK_URL" not in [
            x["name"] for x in await call(c, "secret_list", project=slug, env="prod")
        ]


def get_project_from(app: App, slug: str) -> Any:
    with app.db.session() as s:
        return get_project(s, slug)


# ---- build once per version, and version bumps ---------------------------------------------------


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.test", "-c", "commit.gpgsign=false", *args],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


async def test_stale_images_are_not_redeployed_and_bump_moves_past_unreleased(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with Client(app.server) as c:
        slug = (await call(c, "project_create", name="Stale Demo", init_git=False))["slug"]
    root = app.workspace.project_dir(slug)
    (root / "backend").mkdir()
    (root / "backend" / "main.py").write_text("v = 1\n", encoding="utf-8")
    _git(root, "init", "-q", "-b", "main")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "feat: first")
    _git(root, "tag", "v0.1.0")
    built_sha = _git(root, "rev-parse", "HEAD")

    async def fake_image_id(*_: Any) -> str:
        return "sha256:abc"

    monkeypatch.setattr(dp, "_image_id", fake_image_id)
    monkeypatch.setattr(dp.containers, "surfaces", lambda p: ["backend"])
    with app.db.session() as s:
        p = get_project(s, slug)
        s.add(
            Build(
                project_id=p.id,
                component="backend",
                version=p.version,
                status="built",
                image=f"local/{slug}-backend:{p.version}",
                image_id="sha256:abc",
                commit_sha=built_sha,
            )
        )
        s.flush()
        same = await dp.ensure_images(s, app.workspace, app.runner, p, p.version)
        assert same["backend"]["built"] is False  # unchanged source: reuse
        (root / "README.md").write_text("docs only\n", encoding="utf-8")
        _git(root, "add", "-A")
        _git(root, "commit", "-q", "-m", "docs: readme")
        assert (await dp.ensure_images(s, app.workspace, app.runner, p, p.version))["backend"][
            "built"
        ] is False
        (root / "backend" / "main.py").write_text("v = 2\n", encoding="utf-8")
        _git(root, "add", "-A")
        _git(root, "commit", "-q", "-m", "fix: change")
        with pytest.raises(SDLCError, match=r"changed since 0\.1\.0 was built"):
            await dp.ensure_images(s, app.workspace, app.runner, p, p.version)
        # promotions ship the tested image ids regardless of HEAD
        promoted = await dp.ensure_images(s, app.workspace, app.runner, p, p.version, check_source=False)
        assert promoted["backend"]["image_id"] == "sha256:abc"
        # an older version (rollback) is not checked against today's source
        p.version = "0.1.1"
        assert (await dp.ensure_images(s, app.workspace, app.runner, p, "0.1.0"))["backend"]["built"] is False

        # 0.1.1 was never tagged: the next patch moves past it instead of proposing 0.1.1 again
        out = await rel.version_bump(s, app.workspace, app.runner, p, kind="patch")
        assert out["last_tag"] == "v0.1.0" and out["to"] == "0.1.2"
