"""Canary deploys on compose and ssh-vm: the new version starts in the idle color of the blue-green topology,
the edge sends it a share of the traffic (nginx ``split_clients``), and after the smoke test it is judged by
its own backend's metrics: promoted (all traffic, the old color kept for rollback) or removed.

Fast tests check the edge scripts and the judgement against a scripted ``docker compose``. With
``SDLC_SLOW_TESTS=1`` and Docker, ``test_canary_compose_promotes_and_aborts`` deploys a real app: a first
deploy, a canary promoted after analysis, and a broken canary removed while the live color keeps serving.
"""

from __future__ import annotations

import subprocess
from typing import Any

from mcp import Client

from sdlc_forge.app import App
from sdlc_forge.core.runner import RunResult
from sdlc_forge.services import bluegreen, providers
from sdlc_forge.services import environments as envs
from sdlc_forge.services.common import get_project

from .test_deploy_strategies_live import _app_project, _break, _down, _get, _touch, _why, needs_docker
from .test_phase3_backend import _design, call


def test_edge_scripts() -> None:
    split = bluegreen.split_script("green", "blue", 20, 8080)
    assert "'split_clients \"${request_id}\" $canary_color {'" in split  # literal for the shell
    assert "'    20% green;'" in split and "'    * blue;'" in split
    assert bluegreen.CANARY_FILE in split and split.endswith("nginx -t -q && nginx -s reload")
    assert "'set $live_upstream http://entry-$canary_color:8080;'" in split
    back = bluegreen.unsplit_script("blue", 8080)
    assert back.startswith(f"rm -f {bluegreen.CANARY_FILE} && ") and "entry-%s:8080" in back
    # after the reload, promotion waits until the edge answers with the promoted color only
    assert back.endswith(bluegreen.settle_script("blue")) and "'x-deploy-color: blue'" in back
    conf = bluegreen.edge_conf()
    # the split is http-level: included before the server block (no file most of the time)
    assert conf.index("include /tmp/live/http-*.conf;") < conf.index("server {")


def _res(stdout: str = "", ok: bool = True) -> RunResult:
    return RunResult(
        run_id="x", argv=[], cwd=".", exit_code=0 if ok else 1, stdout=stdout, stderr="", duration_seconds=0.0
    )


METRICS = """# HELP http_requests_total Requests
http_requests_total{method="GET",route="/healthz",status="200"} 40
http_requests_total{method="GET",route="/api/v1/orders",status="500"} %d
"""


class _Scripted:
    """Records compose calls and answers the metrics request with a given 5xx count."""

    def __init__(self, p: Any, errors: int) -> None:
        self.p, self.errors = p, errors
        self.calls: list[tuple[str, ...]] = []

    async def compose(self, *args: str, timeout: float = 900, confirmed: bool = False) -> RunResult:
        self.calls.append(args)
        if args[-1].endswith("/metrics"):
            return _res(METRICS % self.errors)
        return _res()

    async def status(self) -> list[dict[str, Any]]:
        names = ["edge", "db", *bluegreen.services_of(self.p.project, "blue")]
        names += bluegreen.services_of(self.p.project, "green")
        return [{"service": n, "state": "running", "health": "healthy"} for n in names]


async def test_canary_judged_by_its_metrics(app: App) -> None:
    async with Client(app.server) as c:
        slug = await _design(c)
        await call(c, "backend_scaffold", project=slug, db_engine="sqlite")
        await call(c, "compose_generate", project=slug)
        await call(c, "secrets_bootstrap", project=slug, env="staging")
        out = await call(
            c, "cd_strategy_set", project=slug, env="staging", strategy="canary", canary_weight=30
        )
        assert out["carried_out"] and out["canary"]["weight"] == 30
    with app.db.session() as s:
        p = get_project(s, slug)
        env = envs.get_env(s, p, "staging")
        assert bluegreen.enabled(env) and bluegreen.is_canary(env)
        prov = providers.get(s, app.vault, app.workspace, app.runner, p, env)
        assert isinstance(prov, providers.ComposeProvider) and prov.effective_strategy("canary") == "canary"
        canary_state = {"live": "blue", "blue": "1.0.0", "green": "1.1.0", "canary": "green"}
        canary_state |= {"canary_version": "1.1.0", "phase": "canary"}

        async def judged(errors: int) -> tuple[dict[str, Any], _Scripted]:
            env.config = {**env.config, "bluegreen": dict(canary_state)}
            fake = _Scripted(prov, errors)
            prov.compose = fake.compose  # type: ignore[method-assign]
            prov.status = fake.status  # type: ignore[method-assign]
            return await prov.finalize("1.1.0"), fake

        # 1 error in 41 requests: under 5% -> promoted, all traffic to green, blue kept for rollback
        good, fake = await judged(1)
        assert good["ok"] and good["promoted"] == "1.1.0" and good["kept_for_rollback"] == "blue", good
        assert good["analysis"]["requests"] == 41 and good["analysis"]["errors_5xx"] == 1
        edge_scripts = [a[-1] for a in fake.calls if a[:3] == ("exec", "-T", "edge") and a[3] == "sh"]
        assert edge_scripts and edge_scripts[-1].startswith(f"rm -f {bluegreen.CANARY_FILE}")
        st = bluegreen.state(env)
        assert st["live"] == "green" and st["phase"] == "stable" and st["canary"] is None

        # 10 errors in 50: over the limit -> not promoted, the state still says canary (revert removes it)
        bad, fake = await judged(10)
        assert not bad["ok"] and bad["reason"] == "canary analysis failed"
        assert bad["analysis"]["error_ratio"] == 0.2 and bluegreen.state(env)["live"] == "blue"

        # revert drops the canary: traffic back to blue, the green services removed
        env.config = {**env.config, "bluegreen": dict(canary_state)}
        back = await prov.revert("1.0.0")
        assert back["healthy"] and "blue untouched" in back["canary"]["note"]
        removed = [a for a in fake.calls if a[:3] == ("rm", "-s", "-f")]
        assert removed and set(removed[-1][3:]) == set(bluegreen.services_of(p, "green"))
        st = bluegreen.state(env)
        assert st["live"] == "blue" and st["green"] is None and st["phase"] == "stable"

        # not a canary deploy (the version was deployed like blue-green): nothing to judge
        env.config = {**env.config, "bluegreen": {"live": "blue", "blue": "1.0.0"}}
        assert (await prov.finalize("1.0.0")).get("skipped")


@needs_docker
async def test_canary_compose_promotes_and_aborts(app: App) -> None:
    async with Client(app.server, read_timeout_seconds=3600) as c:
        slug = await _app_project(c)
        await call(c, "compose_generate", project=slug)
        await call(c, "config_set", project=slug, env="staging", key="PUBLIC_PORT", value="18183")
        await call(c, "secrets_bootstrap", project=slug, env="staging")
        await call(c, "cd_strategy_set", project=slug, env="staging", strategy="canary", canary_weight=50)
        await _down(c, slug, "staging")
        url = "http://127.0.0.1:18183"
        try:
            first = await call(c, "deploy", project=slug, env="staging")
            assert first["ok"], _why(first)  # nothing live yet: deployed like blue-green
            assert first["deployment"]["strategy"] == "canary"
            assert _get(url + "/healthz")[1].get("X-Deploy-Color") == "blue"

            _touch(app, slug, 1)
            second = await call(c, "deploy", project=slug, env="staging", version="0.1.1")
            assert second["ok"], _why(second)
            start = next(st for st in second["deployment"]["steps"] if st["step"] == "start")
            assert start["canary"]["phase"] == "canary" and start["canary"]["traffic_share_percent"] == 50
            promote = next(st for st in second["deployment"]["steps"] if st["step"] == "promote")
            assert promote["promoted"] == "0.1.1" and promote["analysis"]["requests"] > 0, promote
            assert promote["analysis"]["error_ratio"] <= 0.05 and promote["kept_for_rollback"] == "blue"
            colors = {_get(url + "/healthz")[1].get("X-Deploy-Color") for _ in range(10)}
            edge = subprocess.run(
                ["docker", "exec", f"{slug}-staging-edge-1", "sh", "-c", "ls /tmp/live; cat /tmp/live/*"],
                capture_output=True,
                text=True,
            )
            assert colors == {"green"}, (colors, edge.stdout, edge.stderr, promote)  # no split any more

            _break(app, slug)
            broken = await call(c, "deploy", project=slug, env="staging", version="0.1.2")
            assert not broken["ok"] and broken["deployment"]["status"] == "rolled_back", broken
            assert broken["rollback"]["to_version"] == "0.1.1" and broken["rollback"]["healthy"], broken
            code, headers = _get(url + "/healthz")
            assert code == 200 and headers.get("X-Deploy-Color") == "green"  # the live color kept serving
            health = await call(c, "env_health", project=slug, env="staging")
            running = {x["service"] for x in health["services"] if x["state"] == "running"}
            assert "backend_green" in running and "backend_blue" not in running, running
        finally:
            await _down(c, slug, "staging")
