"""Blue-green deploys for the ``compose`` and ``ssh-vm`` providers.

One compose project per environment holds the database, a small nginx edge proxy that owns the public port,
and two copies of the application, ``blue`` and ``green``::

    edge (PUBLIC_PORT) ──► entry-<live color> ──► backend_<color> ──► db
                    (networks blue / green)    (network internal)

* each color has its own network, on which its backend is called ``backend``, so the frontend's nginx (which
  proxies ``/api`` to ``backend:8000``) always talks to the backend of its own color;
* both backends are also on ``internal`` (the app network the sidecar stacks join) with the alias ``backend``,
  so Prometheus discovers both colors with DNS service discovery;
* a deploy starts the new version in the idle color, runs the migrations once (they must be backward
  compatible: the old color keeps serving on the same database), waits until the idle color is healthy and
  answers ``/healthz`` and ``/readyz`` through the edge's network, then switches the edge (a file in the
  edge's tmpfs and ``nginx -s reload``: no dropped connections). The old color keeps running, so a rollback
  is another switch.

The live color is kept in ``environment.config["bluegreen"]`` = ``{"live", "blue", "green", "switched_at"}``
and rendered into the env file as ``LIVE_COLOR``, ``BLUE_TAG`` and ``GREEN_TAG`` so a restart of the edge
comes back on the same color."""

from __future__ import annotations

import asyncio
import shlex
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import yaml

from sdlc_forge.core.workspace import Workspace
from sdlc_forge.db.models import Environment, Project
from sdlc_forge.services import containers, packs

if TYPE_CHECKING:
    from sdlc_forge.services.providers import ComposeProvider

COLORS = ("blue", "green")
EDGE_IMAGE = "nginxinc/nginx-unprivileged:1.27-alpine"
FILE = "compose.bluegreen.yaml"
# the edge proxy's nginx config, next to FILE (compose refuses inline config content for read-only services)
EDGE_FILE = "bluegreen-edge.conf"


def enabled(env: Environment | None) -> bool:
    return (
        env is not None
        and env.provider in ("compose", "ssh-vm")
        and (env.config or {}).get("deploy_strategy") == "blue-green"
    )


def other(color: str | None) -> str:
    return "green" if color == "blue" else "blue"


def state(env: Environment) -> dict[str, Any]:
    return dict((env.config or {}).get("bluegreen") or {})


def render_values(env: Environment, image_tag: str) -> dict[str, str]:
    """LIVE_COLOR and the image tag of each color for the env file (an undeployed color runs the live tag)."""
    st = state(env)
    live = st.get("live") or "blue"
    fallback = st.get(live) or image_tag
    return {
        "LIVE_COLOR": live,
        "BLUE_TAG": st.get("blue") or fallback,
        "GREEN_TAG": st.get("green") or fallback,
    }


def entry(project: Project) -> tuple[str, int]:
    return ("frontend", 8080) if "frontend" in containers.surfaces(project) else ("backend", 8000)


def services_of(project: Project, color: str) -> list[str]:
    comps = ["backend", "frontend"] if "frontend" in containers.surfaces(project) else ["backend"]
    return [f"{c}_{color}" for c in comps]


def edge_conf() -> str:
    # a file mounted as a compose config: no compose interpolation, so $ stays single
    return "\n".join(
        [
            "server {",
            "    listen 8080;",
            "    server_name _;",
            "    server_tokens off;",
            "    # Docker's embedded DNS, asked per request: a recreated color is found again",
            "    resolver 127.0.0.11 valid=5s ipv6=off;",
            "    include /tmp/live/upstream.conf;",
            "    location / {",
            "        proxy_pass $live_upstream;",
            "        proxy_http_version 1.1;",
            "        proxy_set_header Host $host;",
            "        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;",
            "        proxy_set_header X-Forwarded-Proto $scheme;",
            "        proxy_set_header X-Request-ID $request_id;",
            "        add_header X-Deploy-Color $live_color always;",
            "    }",
            "}",
            "",
        ]
    )


def upstream_script(color_expr: str, port: int) -> str:
    """Shell that writes the edge's live upstream; ``color_expr`` is shell text (a quoted color or
    ``"$LIVE_COLOR"``)."""
    fmt = f"set $live_upstream http://entry-%s:{port};\\nset $live_color %s;\\n"  # printf's \n
    return f"mkdir -p /tmp/live && printf '{fmt}' {color_expr} {color_expr} > /tmp/live/upstream.conf"


def compose_doc(project: Project) -> dict[str, Any]:
    slug = project.slug
    comp, port = entry(project)
    has_frontend = comp == "frontend"
    hardening = {"security_opt": ["no-new-privileges:true"], "cap_drop": ["ALL"], "read_only": True}
    backend_env = {
        "ENVIRONMENT": "${ENVIRONMENT:?set ENVIRONMENT}",
        "DATABASE_URL": "postgresql+psycopg://${POSTGRES_USER}:${POSTGRES_PASSWORD}@db:5432/${POSTGRES_DB}",
        "SECRET_KEY": "${SECRET_KEY:?set SECRET_KEY}",
        "CORS_ORIGINS": "${CORS_ORIGINS:-[]}",
        "LOG_LEVEL": "${LOG_LEVEL:-INFO}",
    }
    image = "${REGISTRY:-local}/" + slug + "-COMPONENT:TAG"
    services: dict[str, Any] = {
        "db": {
            "image": "postgres:16-alpine",
            "environment": {
                "POSTGRES_USER": "${POSTGRES_USER:?set POSTGRES_USER}",
                "POSTGRES_PASSWORD": "${POSTGRES_PASSWORD:?set POSTGRES_PASSWORD}",
                "POSTGRES_DB": "${POSTGRES_DB:?set POSTGRES_DB}",
            },
            "volumes": ["db-data:/var/lib/postgresql/data"],
            "healthcheck": {
                "test": ["CMD-SHELL", "pg_isready -U $${POSTGRES_USER} -d $${POSTGRES_DB}"],
                "interval": "5s",
                "timeout": "3s",
                "retries": 20,
            },
            "restart": "unless-stopped",
            "networks": ["internal"],
        },
        # run once per deploy (docker compose run --rm migrate) with the new version, before its color starts
        "migrate": {
            "image": image.replace("COMPONENT", "backend").replace("TAG", "${IMAGE_TAG:?}"),
            "profiles": ["jobs"],
            "command": packs.backend_pack(project).container_migrate,
            "environment": backend_env,
            "depends_on": {"db": {"condition": "service_healthy"}},
            "restart": "no",
            "networks": ["internal"],
            **hardening,
        },
    }
    for color in COLORS:
        tag = "${" + color.upper() + "_TAG:?}"
        services[f"backend_{color}"] = {
            "image": image.replace("COMPONENT", "backend").replace("TAG", tag),
            "environment": backend_env,
            "depends_on": {"db": {"condition": "service_healthy"}},
            "tmpfs": ["/tmp"],  # noqa: S108 - a tmpfs mount inside the container
            "restart": "unless-stopped",
            "networks": {
                "internal": {"aliases": ["backend"]},
                color: {"aliases": ["backend"] + ([] if has_frontend else [f"entry-{color}"])},
            },
            **hardening,
        }
        if has_frontend:
            services[f"frontend_{color}"] = {
                "image": image.replace("COMPONENT", "frontend").replace("TAG", tag),
                "depends_on": {f"backend_{color}": {"condition": "service_healthy"}},
                "tmpfs": ["/tmp"],  # noqa: S108 - a tmpfs mount inside the container
                "restart": "unless-stopped",
                "networks": {color: {"aliases": [f"entry-{color}"]}},
                **hardening,
            }
    # compose interpolates $: $$ keeps it for the shell (LIVE_COLOR comes from the container environment)
    start = upstream_script('"$LIVE_COLOR"', port).replace("$", "$$")
    services["edge"] = {
        "image": EDGE_IMAGE,
        "entrypoint": ["sh", "-c", f"{start} && exec nginx -g 'daemon off;'"],
        "environment": {"LIVE_COLOR": "${LIVE_COLOR:-blue}"},
        "configs": [{"source": "edge", "target": "/etc/nginx/conf.d/default.conf"}],
        "ports": ["${PUBLIC_BIND:-127.0.0.1}:${PUBLIC_PORT:-8080}:8080"],
        "tmpfs": ["/tmp"],  # noqa: S108 - a tmpfs mount inside the container
        "restart": "unless-stopped",
        "networks": list(COLORS),
        "healthcheck": {
            "test": ["CMD-SHELL", "test -s /tmp/live/upstream.conf"],
            "interval": "10s",
            "timeout": "3s",
            "retries": 3,
        },
        **hardening,
    }
    return {
        "name": "${COMPOSE_PROJECT_NAME:-" + slug + "}",
        "services": services,
        "configs": {"edge": {"file": f"./{EDGE_FILE}"}},
        "volumes": {"db-data": {}},
        "networks": {"internal": {}, "blue": {}, "green": {}},
    }


def generate(workspace: Workspace, project: Project) -> str:
    path = workspace.project_path(project.slug, f"deploy/{FILE}")
    head = (
        "# Generated by SDLC Forge for the blue-green strategy (cd_strategy_set), on each deploy.\n"
        "# edge owns the public port and proxies to the live color; the other color keeps running for an\n"
        "# instant rollback.\n"
    )
    workspace.write_text(path, head + yaml.safe_dump(compose_doc(project), sort_keys=False, width=1000))
    workspace.write_text(workspace.project_path(project.slug, f"deploy/{EDGE_FILE}"), edge_conf())
    return workspace.relative(path)


# ---- the rollout ------------------------------------------------------------------------------------------


def _save(env: Environment, st: dict[str, Any]) -> None:
    env.config = {**(env.config or {}), "bluegreen": st}


def _running(ps: list[dict[str, Any]], names: list[str]) -> bool:
    by = {x["service"]: x for x in ps}
    return all(
        n in by and by[n]["state"] == "running" and by[n]["health"] in (None, "", "healthy") for n in names
    )


async def _wait(p: ComposeProvider, names: list[str], timeout: float = 180) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last: list[dict[str, Any]] = []
    while time.monotonic() < deadline:
        last = await p.status()
        mine = [x for x in last if x["service"] in names]
        dead = [x for x in mine if x["state"] in ("exited", "dead", "restarting")]
        if dead:
            return {"healthy": False, "services": last, "reason": f"{dead[0]['service']} stopped"}
        if len(mine) == len(names) and _running(mine, names):
            return {"healthy": True, "services": last}
        await asyncio.sleep(3)
    reason = f"{', '.join(names)} not healthy within {timeout:.0f}s"
    return {"healthy": False, "services": last, "reason": reason}


async def probe(p: ComposeProvider, color: str) -> dict[str, Any]:
    """GET /healthz and /readyz of a color from inside the edge container (the color is not public yet)."""
    _, port = entry(p.project)
    out: dict[str, Any] = {}
    for path in ("/healthz", "/readyz"):
        res = await p.compose(
            "exec",
            "-T",
            "edge",
            "wget",
            "-q",
            "-O",
            "-",
            "-T",
            "5",
            f"http://entry-{color}:{port}{path}",
            timeout=60,
        )
        out[path] = res.ok
    return {"ok": all(out.values()), "checks": out}


async def switch(p: ComposeProvider, color: str) -> dict[str, Any]:
    _, port = entry(p.project)
    script = upstream_script(shlex.quote(color), port) + " && nginx -t -q && nginx -s reload"
    res = await p.compose("exec", "-T", "edge", "sh", "-c", script, timeout=60)
    return {"ok": res.ok, **({} if res.ok else {"error": (res.stderr or res.stdout).strip()[-300:]})}


async def up(p: ComposeProvider, version: str) -> dict[str, Any]:
    env, project = p.env, p.project
    st = state(env)
    live = st.get("live")
    ps = await p.status()
    edge_up = _running(ps, ["edge"])
    # instant paths: the version already runs in a healthy color (rollback, redeploy)
    for color in [c for c in (live, other(live)) if c]:
        if st.get(color) == version and edge_up and _running(ps, services_of(project, color)):
            if color == live:
                return {"healthy": True, "services": ps, "bluegreen": {**st, "note": "already live"}}
            if not (await probe(p, color))["ok"]:
                continue
            sw = await switch(p, color)
            if sw["ok"]:
                st.update(live=color, previous=live, switched_at=_now())
                _save(env, st)
                await p._render(version)
                info = {**st, "switched": f"{live} -> {color}"}
                return {"healthy": True, "services": ps, "bluegreen": info}
    idle = other(live) if live else "blue"
    first = live is None
    st[idle] = version
    if first:
        st["live"] = idle  # nothing serves yet: the edge starts on the color being deployed
    _save(env, st)
    await p._render(version)
    base = ["up", "-d", "--no-build"]
    # --wait: the migration job below runs with --no-deps, so the database must already accept connections
    keep = ["--remove-orphans"] if first else ["--no-recreate"]
    core = await p.compose(*base, *keep, "--wait", "db", "edge", timeout=300)
    if not core.ok:
        return {"healthy": False, "reason": "starting db and edge failed", "output_tail": _tail(core)}
    mig = await p.compose("run", "--rm", "--no-deps", "migrate", timeout=900)
    if not mig.ok:
        return {"healthy": False, "reason": "migration job failed", "output_tail": _tail(mig), "services": ps}
    names = services_of(project, idle)
    started = await p.compose(*base, "--no-deps", "--force-recreate", *names)
    health = (
        await _wait(p, names)
        if started.ok
        else {"healthy": False, "reason": f"starting {idle} failed", "output_tail": _tail(started)}
    )
    checks = await probe(p, idle) if health["healthy"] else {"ok": False}
    if not (health["healthy"] and checks["ok"]):
        logs = await p.logs(None, 40)
        # the idle color never took traffic: remove it so the environment is back to just the live color
        await p.compose("rm", "-s", "-f", *names, timeout=180)
        st[idle] = None
        if first:
            st["live"] = None
        _save(env, st)
        return {
            **health,
            "healthy": False,
            "reason": health.get("reason") or f"{idle} did not answer /healthz and /readyz",
            "output_tail": logs[-30:],
            "bluegreen": {"idle": idle, "probe": checks.get("checks"), "live": live},
        }
    if not first:
        sw = await switch(p, idle)
        if not sw["ok"]:
            return {"healthy": False, "reason": f"switching the edge to {idle} failed: {sw.get('error')}"}
    st.update(live=idle, previous=live, switched_at=_now())
    _save(env, st)
    await p._render(version)  # LIVE_COLOR in the env file follows the switch
    return {
        "healthy": True,
        "services": await p.status(),
        "bluegreen": {**st, "switched": f"{live or '-'} -> {idle}", "kept_for_rollback": live},
    }


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _tail(res: Any) -> list[str]:
    text: str = res.stdout + res.stderr
    return text.strip().splitlines()[-15:]
