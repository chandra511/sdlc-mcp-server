"""Phase 8: observability, SLOs, incidents, backups, DR drills, docs, handover and governance.

The fast tests cover the generated monitoring stack, SLO maths (against a stubbed Prometheus), incidents
and postmortems, backup scheduling, documentation, the handover package (and that it never carries
secrets), policy overrides, compliance checklists, audit export and the release -> maintenance gate. With
SDLC_SLOW_TESTS=1 and a running Docker engine, ``test_dr_drill_restores_a_real_dump`` restores a real
pg_dump into a scratch container.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
import zipfile
from pathlib import Path
from typing import Any

import pytest
import yaml
from mcp import Client

from sdlc_forge.app import App
from sdlc_forge.core.errors import SDLCError
from sdlc_forge.services import gate_evidence as ev
from sdlc_forge.services import handover as ho
from sdlc_forge.services import ops
from sdlc_forge.services.common import get_project
from sdlc_forge.services.projects import SENSITIVE_IGNORES, ensure_ignored

from .test_phase3_backend import _design, call, fails
from .test_phase6_delivery import _docker_running


def _root(app: App, slug: str) -> Path:
    return app.workspace.project_dir(slug)


def _fake_metrics_module(app: App, slug: str) -> None:
    f = _root(app, slug) / "backend" / "app" / "core" / "metrics.py"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("# stub\n", encoding="utf-8")


# ---- unit-level ---------------------------------------------------------------------------------------


def test_license_classification() -> None:
    assert ho.classify("MIT") == "permissive"
    assert ho.classify("Apache Software License; BSD License") == "permissive"
    assert ho.classify("GPL-3.0-only") == "strong-copyleft"
    assert ho.classify("GNU Affero General Public License v3") == "strong-copyleft"
    assert ho.classify("LGPL-2.1-or-later") == "weak-copyleft"
    assert ho.classify("MPL-2.0") == "weak-copyleft"
    assert ho.classify("UNKNOWN") == "unknown"


def test_ensure_ignored_is_idempotent(tmp_path: Path) -> None:
    (tmp_path / ".gitignore").write_text("node_modules/", encoding="utf-8")  # no trailing newline
    assert ensure_ignored(tmp_path) == list(SENSITIVE_IGNORES)
    assert ensure_ignored(tmp_path) == []
    lines = (tmp_path / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "node_modules/" in lines and ".sdlc/backups/" in lines and "*.dump" in lines


def test_slo_queries_and_alert_rules() -> None:
    good, total = ops._slo_queries({"kind": "latency", "threshold_ms": 250, "objective": 95.0}, "1h")
    assert 'le="0.25"' in good and "http_request_duration_seconds_count" in total
    good, total = ops._slo_queries(
        {"kind": "availability", "objective": 99.5, "route": "/api/v1/orders"}, "5m"
    )
    assert 'status=~"5.."' in good and 'route="/api/v1/orders"' in total

    class P:
        name, slug = "Demo", "demo"

    rules = ops._alert_rules(P(), ops.DEFAULT_SLOS)["groups"][0]["rules"]  # type: ignore[arg-type]
    names = [r["alert"] for r in rules]
    assert names[:2] == ["BackendDown", "HighErrorRate"]
    burn = next(r for r in rules if r["alert"] == "SLOFastBurn_availability")
    assert "0.072000" in burn["expr"]  # 14.4 x (1 - 0.995)


# ---- observability -------------------------------------------------------------------------------------


async def test_observability_setup_generates_stack(app: App) -> None:
    async with Client(app.server) as c:
        slug = await _design(c)
        assert "backend_generate" in await fails(c, "observability_setup", project=slug, env="prod")
        _fake_metrics_module(app, slug)
        assert "compose environments" in await fails(c, "observability_setup", project=slug, env="dev")
        assert "threshold_ms must match a histogram bucket" in await fails(
            c, "slo_define", project=slug, name="fast", kind="latency", objective=99, threshold_ms=300
        )
        await call(
            c,
            "slo_define",
            project=slug,
            name="Checkout fast",
            kind="latency",
            objective=99,
            threshold_ms=250,
            route="/api/v1/orders",
        )
        out = await call(c, "observability_setup", project=slug, env="prod")
        assert (
            out["prometheus_url"] == "http://127.0.0.1:9092" and out["grafana_url"] == "http://127.0.0.1:3002"
        )
        assert "generated" in out["grafana_admin_password"]
        root = _root(app, slug) / "deploy"
        prom = yaml.safe_load(
            (root / "observability/prometheus/prod/prometheus.yml").read_text(encoding="utf-8")
        )
        # DNS discovery finds every backend container (both colors under blue-green)
        assert prom["scrape_configs"][0]["dns_sd_configs"][0]["names"] == ["backend"]
        uptime = next(j for j in prom["scrape_configs"] if j["job_name"] == "uptime")
        assert uptime["relabel_configs"][-1]["replacement"] == "blackbox:9115"
        targets = {g["labels"]["env"]: g["targets"] for g in uptime["static_configs"]}
        assert targets["prod"][1].endswith("/healthz") and "host.docker.internal" in targets["prod"][0]
        alerts = yaml.safe_load(
            (root / "observability/prometheus/prod/alerts.yml").read_text(encoding="utf-8")
        )
        rules = alerts["groups"][0]["rules"]
        assert any(r["alert"] == "SLOFastBurn_checkout_fast" for r in rules)
        assert any(r["alert"] == "UptimeProbeFailed" for r in rules)
        box = yaml.safe_load((root / "observability/blackbox/blackbox.yml").read_text(encoding="utf-8"))
        assert box["modules"]["http_2xx"]["prober"] == "http"
        dash = json.loads(
            (root / "observability/grafana/dashboards/service-red.json").read_text(encoding="utf-8")
        )
        assert len(dash["panels"]) == 6  # RED + uptime
        compose = yaml.safe_load((root / "compose.observability.prod.yaml").read_text(encoding="utf-8"))
        assert "blackbox" in compose["services"]
        assert compose["networks"]["app"]["external"] is True
        assert "APP_NETWORK" in compose["networks"]["app"]["name"]
        assert all(
            p.startswith("127.0.0.1:") for svc in compose["services"].values() for p in svc.get("ports", [])
        )
        secrets = await call(c, "secret_list", project=slug, env="prod")
        assert "GRAFANA_ADMIN_PASSWORD" in [x["name"] for x in secrets]
        # the rendered env file names the app network for the sidecar stacks
        with app.db.session() as s:
            from sdlc_forge.services import environments as envs

            envs.secrets_bootstrap(s, app.vault, get_project(s, slug), "prod")
            envs.render(s, app.vault, app.workspace, get_project(s, slug), "prod")
        env_text = (root / "env" / "prod.env").read_text(encoding="utf-8")
        assert f"APP_NETWORK={slug}-prod_internal" in env_text


async def test_slo_report_maths(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    async with Client(app.server) as c:
        slug = await _design(c)
        _fake_metrics_module(app, slug)
        await call(c, "observability_setup", project=slug, env="prod")

        def fake_scalar(base: str, q: str) -> float | None:
            if "_bucket" in q:
                return 940.0  # 94% under the threshold
            if q.startswith("(sum(increase(http_requests_total"):
                return 998.0  # good requests
            return 1000.0  # total

        monkeypatch.setattr(ops, "_scalar", fake_scalar)
        rep = await call(c, "slo_report", project=slug, env="prod")
        by = {r["slo"]: r for r in rep["slos"]}
        assert by["availability"]["actual"] == 99.8 and by["availability"]["met"]
        assert by["availability"]["error_budget_remaining_pct"] == 60.0  # 2 of 5 allowed failures used
        assert (
            by["latency-p95"]["status"] == "breached"
            and by["latency-p95"]["error_budget_remaining_pct"] == 0.0
        )
        assert rep["all_met"] is False

        monkeypatch.setattr(ops, "_scalar", lambda base, q: None)
        rep = await call(c, "slo_report", project=slug, env="prod")
        assert {r["status"] for r in rep["slos"]} == {"no_data"}
        assert "observability_setup" in await fails(c, "metrics_snapshot", project=slug, env="staging")


# ---- incidents and backups ---------------------------------------------------------------------------------


async def test_incident_lifecycle_and_postmortem(app: App) -> None:
    async with Client(app.server) as c:
        slug = (await call(c, "project_create", name="Inc Demo", init_git=False))["slug"]
        inc = await call(
            c,
            "incident_open",
            project=slug,
            title="Orders failing",
            severity="S1",
            impact="All checkouts returned 500 for 12 minutes.",
        )
        assert inc["key"] == "INC-001" and inc["status"] == "open"
        assert "not resolved yet" in await fails(c, "postmortem_generate", project=slug, key="INC-001")
        await call(
            c,
            "incident_update",
            project=slug,
            key="inc-001",
            note="Feature flag off",
            status="mitigated",
            severity="S2",
        )
        assert "root cause" in await fails(
            c, "incident_resolve", project=slug, key="INC-001", root_cause="bug", resolution="fixed"
        )
        res = await call(
            c,
            "incident_resolve",
            project=slug,
            key="INC-001",
            root_cause="An unhandled None in the payment adapter after a provider API change.",
            resolution="Hotfix 1.0.1 deployed.",
            actions=["Contract test for the provider API"],
        )
        assert res["status"] == "resolved" and res["severity"] == "S2" and "minutes_to_resolve" in res
        assert [t["event"] for t in res["timeline"]] == ["opened", "mitigated", "resolved"]
        assert "is resolved" in await fails(c, "incident_update", project=slug, key="INC-001", note="late")
        pm = await call(c, "postmortem_generate", project=slug, key="INC-001")
        text = (app.workspace.root / pm["file"]).read_text(encoding="utf-8")
        assert "Blameless" in text and "Contract test for the provider API" in text and "S1 -> S2" in text
        assert [i["key"] for i in await call(c, "incident_list", project=slug, status="resolved")] == [
            "INC-001"
        ]


async def test_backup_schedule_compose(app: App) -> None:
    async with Client(app.server) as c:
        slug = (await call(c, "project_create", name="Bk Demo", init_git=False))["slug"]
        assert "interval_hours" in await fails(
            c, "backup_schedule", project=slug, env="prod", interval_hours=0
        )
        out = await call(c, "backup_schedule", project=slug, env="prod", interval_hours=6, keep_days=7)
        assert out["rpo_hours"] == 6
        doc = yaml.safe_load((app.workspace.root / out["file"]).read_text(encoding="utf-8"))
        svc = doc["services"]["backup"]
        assert svc["environment"]["INTERVAL_SECONDS"] == "21600" and svc["environment"]["KEEP_DAYS"] == "7"
        assert "$${ENVIRONMENT}" in svc["entrypoint"][2]  # escaped for compose, expanded by the shell
        assert svc["volumes"] == ["../.sdlc/backups:/backups"]
        gi = (_root(app, slug) / ".gitignore").read_text(encoding="utf-8")
        assert ".sdlc/backups/" in gi and "*.dump" in gi
        assert "no prod backup" in await fails(c, "dr_drill", project=slug, env="prod")


# ---- docs, handover, governance ------------------------------------------------------------


async def test_docs_handover_and_secrets_never_packaged(app: App) -> None:
    async with Client(app.server) as c:
        slug = await _design(c)
        await call(
            c,
            "stakeholder_add",
            project=slug,
            name="Dana",
            role="client",
            raci="A",
            contact="dana@example.com",
        )
        out = await call(c, "docs_generate", project=slug)
        kinds = {w["kind"] for w in out["written"]}
        assert kinds == set(ho.DOC_KINDS)
        root = _root(app, slug)
        manual = (root / "docs" / "user_manual.md").read_text(encoding="utf-8")
        assert "### Order" in manual and "password hash" not in manual
        html = (root / "docs" / "api" / "index.html").read_text(encoding="utf-8")
        assert "Redoc.init(" in html and "</script>" in html
        assert json.loads((root / "docs" / "api" / "openapi.json").read_text(encoding="utf-8"))["paths"]
        assert "Dana" in (root / "README.md").read_text(encoding="utf-8")
        await call(c, "training_material", project=slug)

        # plant things that must never leave in a handover package
        (root / "deploy" / "env").mkdir(parents=True, exist_ok=True)
        (root / "deploy" / "env" / "prod.env").write_text("POSTGRES_PASSWORD=supersecret\n", encoding="utf-8")
        (root / "deploy" / "env" / "prod.env.example").write_text("POSTGRES_PASSWORD=\n", encoding="utf-8")
        (root / "docs" / "dump.dump").write_text("data", encoding="utf-8")
        pkg = await call(c, "handover_package", project=slug)
        assert "docs/architecture/README.md" in pkg["missing"] and pkg["uat_signed_off"] is False
        with zipfile.ZipFile(app.workspace.root / pkg["zip"]) as z:
            names = z.namelist()
            blob = b"".join(z.read(n) for n in names)
        assert f"{slug}-0.1.0/HANDOVER.md" in names and f"{slug}-0.1.0/SHA256SUMS" in names
        assert f"{slug}-0.1.0/deploy/env/prod.env.example" in names
        assert not any(n.endswith((".env", ".dump")) for n in names)
        assert b"supersecret" not in blob
        checklist = next(n for n in names if n.endswith("environment-checklist.md"))
        assert checklist
        with app.db.session() as s:
            ok, evidence = ev.handover_ready(s, get_project(s, slug))
        assert not ok and evidence["missing"]


async def test_policy_overrides_and_confirmation(app: App) -> None:
    async with Client(app.server) as c:
        slug = (await call(c, "project_create", name="Pol Demo", init_git=False))["slug"]
        pol = await call(c, "policy_get", project=slug)
        assert pol["effective"]["coverage_min"] == 80 and pol["effective"]["require_dr_drill"] is True
        # strengthening goes through directly
        out = await call(
            c, "policy_set", project=slug, key="coverage_min", value="90", reason="client contract"
        )
        assert out["to"] == 90
        # relaxing needs a confirmation token
        gate = await call(c, "policy_set", project=slug, key="require_dr_drill", value="false", reason="demo")
        assert gate["status"] == "confirmation_required"
        done = await call(
            c,
            "policy_set",
            project=slug,
            key="require_dr_drill",
            value="false",
            reason="demo",
            confirm_token=gate["confirm_token"],
        )
        assert done["effective"]["require_dr_drill"] is False
        assert "0-100" in await fails(
            c, "policy_set", project=slug, key="coverage_min", value="200", reason="x"
        )
        with app.db.session() as s:
            p = get_project(s, slug)
            assert ev.project_policy(p)["coverage_min"] == 90
            ok, evidence = ev.coverage(s, p)
            assert not ok and evidence["minimum"] == 90
            assert ev.dr_drill_recent(s, p)[0] is True  # not required any more
        history = json.loads((_root(app, slug) / ".sdlc" / "policy.json").read_text(encoding="utf-8"))[
            "_history"
        ]
        assert [h["key"] for h in history] == ["coverage_min", "require_dr_drill"]


async def test_compliance_and_audit_export(app: App) -> None:
    async with Client(app.server) as c:
        slug = await _design(c)
        for fw in ("gdpr", "soc2-lite", "iso27001-lite"):
            out = await call(c, "compliance_checklist", project=slug, framework=fw)
            assert out["pass"] + out["fail"] + out["manual"] >= 13
            assert (app.workspace.root / out["file"]).is_file()
        gdpr = (app.workspace.root / f"{slug}/docs/compliance/gdpr.md").read_text(encoding="utf-8")
        assert "email" in gdpr  # personal data detected in the User entity
        exp = await call(c, "audit_export", project=slug, format="csv")
        assert exp["events"] > 3 and exp["outcomes"].get("ok")
        text = (app.workspace.root / exp["file"]).read_text(encoding="utf-8")
        assert text.startswith("occurred_at,") and "compliance_checklist" in text
        jl = await call(c, "audit_export", project=slug, format="jsonl", only_tool="compliance_checklist")
        assert jl["events"] == 3


async def test_release_to_maintenance_gate(app: App) -> None:
    async with Client(app.server) as c:
        slug = (await call(c, "project_create", name="Gate Demo", init_git=False))["slug"]
        with app.db.session() as s:
            p = get_project(s, slug)
            results = {
                r: ev_fn(s, p)[0]
                for r, ev_fn in (
                    ("monitoring", ev.monitoring_configured),
                    ("backups", ev.backups_configured),
                    ("drill", ev.dr_drill_recent),
                    ("handover", ev.handover_ready),
                    ("incidents", ev.no_open_major_incidents),
                )
            }
        assert results == {
            "monitoring": False,
            "backups": False,
            "drill": False,
            "handover": False,
            "incidents": True,
        }
        await call(c, "incident_open", project=slug, title="Down", severity="S1", impact="Outage")
        data: dict[str, Any] = {
            "observability": {"prod": {"prometheus_url": "x", "grafana_url": "y"}},
            "backups": {"prod": {"interval_hours": 24, "keep_days": 7}},
            "dr_drills": [{"at": "2020-01-01T00:00:00+00:00", "ok": True, "rto_seconds": 3, "rpo_hours": 1}],
            "handover": {"version": "0.1.0", "uat_signed_off": True, "missing": [], "zip": "z"},
            "slos": [],
        }
        (_root(app, slug) / ".sdlc").mkdir(exist_ok=True)
        (_root(app, slug) / ".sdlc" / "ops.json").write_text(json.dumps(data), encoding="utf-8")
        with app.db.session() as s:
            p = get_project(s, slug)
            assert ev.monitoring_configured(s, p)[0] and ev.backups_configured(s, p)[0]
            assert ev.handover_ready(s, p)[0]
            ok, evidence = ev.dr_drill_recent(s, p)
            assert not ok and evidence["age_days"] > 30  # too old
            assert not ev.no_open_major_incidents(s, p)[0]
        gates = await call(c, "lifecycle_gates", project=slug)
        rules = [
            r["rule"]
            for g in gates["gates"]
            if g["transition"] == "release -> maintenance"
            for r in g["rules"]
        ]
        assert "handover-ready" in rules and "not-yet-automated" not in rules


async def test_maintenance_report_without_monitoring(app: App) -> None:
    async with Client(app.server) as c:
        slug = (await call(c, "project_create", name="Rep Demo", init_git=False))["slug"]
        await call(c, "incident_open", project=slug, title="Slow", severity="S3", impact="Some slowness")
        out = await call(c, "maintenance_report", project=slug, include_dependencies=False)
        text = (app.workspace.root / out["file"]).read_text(encoding="utf-8")
        assert out["open_incidents"] == 1 and "INC-001" in text and "No environment has monitoring" in text


# ---- slow: a real restore drill ------------------------------------------------------------


@pytest.mark.skipif(
    os.environ.get("SDLC_SLOW_TESTS") != "1" or not _docker_running(),
    reason="needs SDLC_SLOW_TESTS=1 and a running Docker engine",
)
async def test_dr_drill_restores_a_real_dump(app: App) -> None:
    async with Client(app.server, read_timeout_seconds=600) as c:
        slug = (await call(c, "project_create", name="Drill Demo", init_git=False))["slug"]
        user = slug.replace("-", "_")
        name = f"sdlc-forge-test-src-{int(time.time())}"
        backups = _root(app, slug) / ".sdlc" / "backups"
        backups.mkdir(parents=True)
        try:
            subprocess.run(
                [
                    "docker",
                    "run",
                    "-d",
                    "--name",
                    name,
                    "-e",
                    "POSTGRES_HOST_AUTH_METHOD=trust",
                    "-e",
                    f"POSTGRES_USER={user}",
                    "-e",
                    f"POSTGRES_DB={user}",
                    ops.POSTGRES_IMAGE,
                ],
                check=True,
                capture_output=True,
            )
            for _ in range(60):
                if (
                    subprocess.run(
                        ["docker", "exec", name, "pg_isready", "-h", "127.0.0.1", "-U", user],
                        capture_output=True,
                    ).returncode
                    == 0
                ):
                    break
                time.sleep(1)
            sql = (
                "create table alembic_version (version_num varchar(32) primary key);"
                "insert into alembic_version values ('abc123');"
                "create table items (id serial primary key, label text);"
                "insert into items (label) select 'x' || g from generate_series(1, 25) g;"
            )
            subprocess.run(
                ["docker", "exec", name, "psql", "-U", user, "-d", user, "-c", sql],
                check=True,
                capture_output=True,
            )
            subprocess.run(
                ["docker", "exec", name, "pg_dump", "-U", user, "-d", user, "-Fc", "-f", "/tmp/x.dump"],
                check=True,
                capture_output=True,
            )
            subprocess.run(
                ["docker", "cp", f"{name}:/tmp/x.dump", str(backups / "prod-20260101-000000.dump")],
                check=True,
                capture_output=True,
            )
        finally:
            subprocess.run(["docker", "rm", "-f", name], capture_output=True)
        with pytest.raises(SDLCError):
            ops._compose_env("dev")
        out = await call(c, "dr_drill", project=slug, env="prod")
        assert out["ok"], out
        assert out["alembic_version"] == "abc123" and out["tables"]["items"] == 25
        assert out["live_compared"] is False  # no running environment to compare with
        leftovers = subprocess.run(
            ["docker", "ps", "-aq", "--filter", "label=sdlc-forge.dr-drill=1"], capture_output=True, text=True
        ).stdout.strip()
        assert leftovers == ""
        assert ops.load(app.workspace, get_project_from(app, slug))["dr_drills"][-1]["ok"] is True


def get_project_from(app: App, slug: str) -> Any:
    with app.db.session() as s:
        return get_project(s, slug)
