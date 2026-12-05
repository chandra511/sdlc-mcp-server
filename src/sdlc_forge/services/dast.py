"""Dynamic application security testing with OWASP ZAP, run in Docker on the environment's own network.

``baseline`` spiders the app and reports passive findings (headers, cookies, information leaks) without
attacking it. ``api`` imports the backend's OpenAPI document and runs ZAP's API scan, which sends active
attack payloads: only use it on environments you own (staging), never on production data."""

from __future__ import annotations

import json
import time
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy.orm import Session

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.core.runner import Runner
from sdlc_forge.core.vault import Vault
from sdlc_forge.core.workspace import Workspace
from sdlc_forge.db.models import Project
from sdlc_forge.services import environments as envs
from sdlc_forge.services import findings as fnd
from sdlc_forge.services import packs
from sdlc_forge.services.projects import ensure_ignored

ZAP_IMAGE = "zaproxy/zap-stable:2.16.1"
RISK = {"3": "high", "2": "medium", "1": "low", "0": "info"}
# scanner housekeeping, not findings about the app: "ZAP is out of date"
IGNORED_PLUGINS = {"10116"}


def parse_report(doc: dict[str, Any]) -> list[dict[str, Any]]:
    """ZAP's JSON report -> normalised findings (one per alert type, with its instance count)."""
    out: list[dict[str, Any]] = []
    for site in doc.get("site") or []:
        for a in site.get("alerts") or []:
            if str(a.get("pluginid")) in IGNORED_PLUGINS:
                continue
            instances = a.get("instances") or []
            first = instances[0] if instances else {}
            path = urlsplit(str(first.get("uri") or site.get("@name") or "")).path or "/"
            cwe = str(a.get("cweid") or "")
            out.append(
                {
                    "rule": f"zap:{a.get('pluginid') or a.get('alertRef') or 'unknown'}",
                    "severity": RISK.get(str(a.get("riskcode")), "info"),
                    "title": str(a.get("name") or a.get("alert") or "ZAP alert"),
                    "file": path,
                    "advisory": f"CWE-{cwe}" if cwe and cwe not in ("0", "-1") else None,
                    "instances": len(instances) or int(a.get("count") or 0),
                    "solution": _strip_html(str(a.get("solution") or ""))[:400],
                    "confidence": a.get("confidence"),
                }
            )
    return out


def _strip_html(text: str) -> str:
    import re

    return re.sub(r"<[^>]+>", " ", text).replace("  ", " ").strip()


async def scan(
    s: Session,
    vault: Vault,
    workspace: Workspace,
    runner: Runner,
    project: Project,
    env_name: str,
    *,
    mode: str,
    max_minutes: int,
) -> dict[str, Any]:
    if mode not in ("baseline", "api"):
        raise SDLCError("mode is baseline (passive) or api (active scan driven by the OpenAPI document)")
    env = envs.get_env(s, project, env_name)
    if env.provider != "compose":
        raise SDLCError(
            f"dast_scan runs ZAP on the app's local Docker network; {env_name} uses {env.provider}"
        )
    if mode == "api" and env.protected:
        raise SDLCError(
            f"{env_name} is protected: the api mode sends attack payloads; run it against staging instead"
        )
    envs.render(s, vault, workspace, project, env_name)
    services = {x["service"]: x for x in await envs.ps(runner, workspace, project, env_name)}
    if services.get("backend", {}).get("state") != "running":
        raise SDLCError(f"{env_name} is not running; deploy it (or env_up) before a DAST scan")
    if mode == "api":
        target, script = "http://backend:8000/openapi.json", ["zap-api-scan.py", "-f", "openapi"]
    else:
        frontend = services.get("frontend", {}).get("state") == "running"
        port = packs.frontend_pack(project).container_port
        target = f"http://frontend:{port}" if frontend else "http://backend:8000"
        script = ["zap-baseline.py", "-m", str(max_minutes)]
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    out_dir = workspace.project_path(project.slug, f".sdlc/reports/dast/{env_name}-{mode}-{stamp}")
    out_dir.mkdir(parents=True, exist_ok=True)
    ensure_ignored(workspace.project_dir(project.slug))  # reports can quote response data
    out_dir.chmod(0o777)  # the ZAP container writes its reports as an unprivileged user
    network = f"{project.slug}-{env_name}_internal"
    res = await runner.run(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            network,
            "-v",
            f"{out_dir}:/zap/wrk:rw",
            "--security-opt",
            "no-new-privileges:true",
            ZAP_IMAGE,
            *script,
            "-t",
            target,
            "-J",
            "zap.json",
            "-r",
            "zap.html",
            "-I",
        ],
        cwd=workspace.project_dir(project.slug),
        timeout=max_minutes * 60 + 900,
    )
    report = out_dir / "zap.json"
    if not report.is_file():
        tail = (res.stderr or res.stdout).strip().splitlines()[-8:]
        raise SDLCError(f"ZAP produced no report (exit {res.exit_code}): {' | '.join(tail)[-600:]}")
    items = parse_report(json.loads(report.read_text(encoding="utf-8")))
    counts = {sev: sum(1 for i in items if i["severity"] == sev) for sev in ("high", "medium", "low", "info")}
    rec = fnd.record_scan(
        s,
        project,
        category="dast",
        # one finding set per mode and environment, so a scan only closes findings it could have seen again
        tool=f"zap-{mode}:{env_name}",
        target="",
        ok=counts["high"] == 0,
        summary={"mode": mode, "target": target, "env": env_name, **counts},
        findings=[
            {k: v for k, v in i.items() if k in ("rule", "severity", "title", "file", "advisory")}
            for i in items
            if i["severity"] != "info"
        ],
    )
    return {
        "ok": counts["high"] == 0,
        "env": env_name,
        "mode": mode,
        "target": target,
        "counts": counts,
        "alerts": [
            {k: i[k] for k in ("severity", "title", "file", "instances", "advisory", "solution")}
            for i in sorted(items, key=lambda i: fnd.RANK.get(i["severity"], 0), reverse=True)
            if i["severity"] != "info"
        ][:40],
        "report_html": workspace.relative(out_dir / "zap.html"),
        "report_json": workspace.relative(report),
        **rec,
    }
