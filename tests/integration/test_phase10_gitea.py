"""Phase 10: the self-hosted Gitea forge (git remote, issue tracker, pull requests, Actions, registry).

The fast tests run against :class:`FakeGitea`, an in-process HTTP server speaking the slice of Gitea's REST
API SDLC Forge uses (with token checks, label ids and pagination). ``test_live_gitea_round_trip`` runs
against the real Gitea from ``deploy/local/compose.yaml`` (``scripts/forge-setup.py``) with
``SDLC_SLOW_TESTS=1``.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import urllib.request
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml
from mcp import Client

from sdlc_forge.app import App, build_app
from sdlc_forge.config import Settings, load_settings
from sdlc_forge.core.errors import SDLCError
from sdlc_forge.services import gitea
from sdlc_forge.services.tracker_gitea import GiteaAdapter, parse_issue

from .test_phase3_backend import call, fails

TOKEN = "fake-gitea-token-0123456789"
OWNER = "forge-admin"


class FakeGitea:
    """Repositories, labels (by id), issues, comments, pulls, Actions secrets and runs, in memory."""

    def __init__(self) -> None:
        self.repos: dict[str, dict[str, Any]] = {}
        self.labels: dict[str, list[dict[str, Any]]] = {}
        self.issues: dict[str, dict[int, dict[str, Any]]] = {}
        self.comments: dict[str, dict[int, list[dict[str, Any]]]] = {}
        self.pulls: dict[str, list[dict[str, Any]]] = {}
        self.secrets: dict[str, dict[str, str]] = {}
        self.calls: list[tuple[str, str]] = []
        self._ids = 100
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def next_id(self) -> int:
        self._ids += 1
        return self._ids

    def writes(self) -> list[tuple[str, str]]:
        return [c for c in self.calls if c[0] != "GET"]

    # -- helpers for tests ("someone did this on Gitea") --------------------------------------------------
    def close_issue(self, repo: str, n: int) -> None:
        self.issues[repo][n]["state"] = "closed"

    def comment(self, repo: str, n: int, author: str, body: str) -> None:
        cid = self.next_id()
        self.comments[repo].setdefault(n, []).append(
            {
                "id": cid,
                "user": {"login": author},
                "body": body,
                "html_url": f"{self.url}/{repo}/issues/{n}#c{cid}",
            }
        )

    def label_names(self, repo: str, n: int) -> list[str]:
        return sorted(lbl["name"] for lbl in self.issues[repo][n]["labels"])

    # -- the API --------------------------------------------------------------------------------------------
    def handle(self, method: str, path: str, query: dict[str, list[str]], body: Any) -> tuple[int, Any]:
        self.calls.append((method, path))
        p = path.removeprefix("/api/v1")
        if p == "/user" and method == "GET":
            return 200, {"login": OWNER, "is_admin": True}
        if p == "/user/repos" and method == "POST":
            full = f"{OWNER}/{body['name']}"
            self.repos[full] = {
                "full_name": full,
                "html_url": f"{self.url}/{full}",
                "has_issues": True,
                "private": body.get("private", True),
            }
            for d in (self.labels, self.issues, self.comments, self.secrets):
                d.setdefault(full, {} if d is not self.labels else [])  # type: ignore[attr-defined]
            self.pulls.setdefault(full, [])
            return 201, self.repos[full]
        m = re.fullmatch(r"/repos/([^/]+)/([^/]+)(/.*)?", p)
        if not m:
            return 404, {"message": "not found"}
        repo, rest = f"{m.group(1)}/{m.group(2)}", m.group(3) or ""
        if repo not in self.repos:
            return 404, {"message": "repository not found"}
        if rest == "" and method == "GET":
            return 200, self.repos[repo]
        if rest == "/labels":
            if method == "GET":
                return 200, self._page(self.labels[repo], query)
            lbl = {"id": self.next_id(), "name": body["name"], "color": body["color"]}
            self.labels[repo].append(lbl)
            return 201, lbl
        if rest == "/issues":
            if method == "GET":
                items = list(self.issues[repo].values())
                want = (query.get("labels") or [""])[0]
                if want:
                    items = [i for i in items if want in {lbl["name"] for lbl in i["labels"]}]
                return 200, self._page(items, query)
            n = len(self.issues[repo]) + 1
            self.issues[repo][n] = {
                "number": n,
                "title": body["title"],
                "body": body.get("body", ""),
                "state": "open",
                "html_url": f"{self.url}/{repo}/issues/{n}",
                "labels": [lbl for lbl in self.labels[repo] if lbl["id"] in body.get("labels", [])],
            }
            return 201, self.issues[repo][n]
        im = re.fullmatch(r"/issues/(\d+)(/.*)?", rest)
        if im:
            n, sub = int(im.group(1)), im.group(2) or ""
            issue = self.issues[repo].get(n)
            if issue is None:
                return 404, {"message": "issue not found"}
            if sub == "" and method == "GET":
                return 200, issue
            if sub == "" and method == "PATCH":
                issue.update({k: v for k, v in body.items() if k in ("title", "body", "state")})
                return 201, issue
            if sub == "/labels" and method == "POST":
                have = {lbl["id"] for lbl in issue["labels"]}
                issue["labels"] += [
                    lbl for lbl in self.labels[repo] if lbl["id"] in body["labels"] and lbl["id"] not in have
                ]
                return 200, issue["labels"]
            lm = re.fullmatch(r"/labels/(\d+)", sub)
            if lm and method == "DELETE":
                issue["labels"] = [lbl for lbl in issue["labels"] if lbl["id"] != int(lm.group(1))]
                return 204, None
            if sub == "/comments" and method == "GET":
                return 200, self._page(self.comments[repo].get(n, []), query)
        sm = re.fullmatch(r"/actions/secrets/([A-Z_]+)", rest)
        if sm and method == "PUT":
            self.secrets[repo][sm.group(1)] = body["data"]
            return 201, None
        if rest == "/pulls":
            if method == "POST":
                pr = {
                    "number": len(self.pulls[repo]) + 1,
                    "title": body["title"],
                    "state": "open",
                    "html_url": f"{self.url}/{repo}/pulls/{len(self.pulls[repo]) + 1}",
                    "head": {"ref": body["head"]},
                    "base": {"ref": body["base"]},
                    "body": body["body"],
                    "mergeable": True,
                }
                self.pulls[repo].append(pr)
                return 201, pr
            return 200, self._page(self.pulls[repo], query)
        if rest == "/actions/runs" and method == "GET":
            return 200, {"workflow_runs": [], "total_count": 0}
        return 404, {"message": f"no route {method} {rest}"}

    @staticmethod
    def _page(items: list[Any], query: dict[str, list[str]]) -> list[Any]:
        limit, page = int(query.get("limit", ["50"])[0]), int(query.get("page", ["1"])[0])
        return items[(page - 1) * limit : page * limit]

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def _do(self) -> None:
                if self.headers.get("Authorization") != f"token {TOKEN}":
                    self._send(401, {"message": "token is required"})
                    return
                size = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(size)) if size else None
                parts = urlsplit(self.path)
                status, data = fake.handle(self.command, parts.path, parse_qs(parts.query), body)
                self._send(status, data)

            def _send(self, status: int, data: Any) -> None:
                raw = b"" if data is None else json.dumps(data).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_POST = do_PATCH = do_PUT = do_DELETE = _do

        return Handler


@pytest.fixture
def fake_gitea() -> Iterator[FakeGitea]:
    fake = FakeGitea()
    yield fake
    fake.close()


@pytest.fixture
def gitea_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_gitea: FakeGitea) -> Iterator[App]:
    for var in (
        "SDLC_CONFIG",
        "SDLC_TOOLSETS",
        "SDLC_WORKSPACE_ROOT",
        "SDLC_DATABASE_URL",
        "SDLC_GITEA_TOKEN",
    ):
        monkeypatch.delenv(var, raising=False)
    token_file = tmp_path / "gitea-token"
    token_file.write_text(TOKEN + "\n")
    (tmp_path / "registry-token").write_text("registry-secret\n")
    settings: Settings = load_settings(
        workspace_root=tmp_path / "ws",
        policy={"enforce_phase_order": False},  # tools run on a project that stays in inception
        toolsets_follow_phase=False,
        providers={
            "tracker": "gitea",
            "vcs_host": "gitea",
            "gitea_url": fake_gitea.url,
            "gitea_token_file": token_file,
        },
        toolsets=[
            "core",
            "project",
            "planning",
            "testing",
            "backend",
            "vcs",
            "cicd",
            "containers",
            "tracker",
        ],
    )
    a = build_app(settings)
    yield a
    a.db.dispose()
    gitea.configure("http://localhost:3000", None)


async def _seed(c: Client, *, git: bool = False) -> str:
    slug = str((await call(c, "project_create", name="Shop", init_git=git))["slug"])
    await call(
        c,
        "story_create",
        project=slug,
        title="Checkout with saved card",
        as_a="returning customer",
        i_want="to pay with a saved card",
        so_that="checkout is quick",
        acceptance_criteria=["Given a saved card When I pay Then no card form is shown"],
        story_points=3,
        priority="must",
    )
    await call(
        c,
        "defect_create",
        project=slug,
        title="Total ignores discount",
        severity="S2",
        priority="P2",
        steps="1. add item",
        expected="10% off",
        actual="no discount",
    )
    return slug


async def _confirmed(c: Client, tool: str, **args: Any) -> Any:
    first = await call(c, tool, **args)
    assert first["status"] == "confirmation_required", first
    return await call(c, tool, confirm_token=first["confirm_token"], **args)


# ---- client rules ---------------------------------------------------------------------------------------


async def test_client_refuses_unconfirmed_writes_and_bad_paths(fake_gitea: FakeGitea, tmp_path: Path) -> None:
    token = tmp_path / "t"
    token.write_text(TOKEN)
    gitea.configure(fake_gitea.url, token)
    try:
        with pytest.raises(SDLCError, match="needs the user's confirmation"):
            await gitea.request("POST", "/user/repos", body={"name": "x"})
        with pytest.raises(SDLCError, match="invalid Gitea API path"):
            await gitea.request("GET", "/repos/../admin")
        assert (await gitea.whoami())["login"] == OWNER
        assert fake_gitea.writes() == []
        with pytest.raises(gitea.GiteaError) as err:
            await gitea.request("GET", "/repos/nobody/nothing")
        assert err.value.status == 404 and TOKEN not in str(err.value)
        # token problems are explained, never echoed
        token.write_text("wrong")
        with pytest.raises(gitea.GiteaError, match="HTTP 401") as bad:
            await gitea.whoami()
        assert "wrong" not in str(bad.value)
        gitea.configure(fake_gitea.url, tmp_path / "missing")
        with pytest.raises(SDLCError, match="cannot read the Gitea token file"):
            await gitea.whoami()
    finally:
        gitea.configure("http://localhost:3000", None)


def test_repo_names_urls_and_localhost() -> None:
    gitea.configure("http://localhost:3000", None)
    assert gitea.split_repo("forge-admin/bakery") == ("forge-admin", "bakery")
    assert gitea.split_repo("http://localhost:3000/forge-admin/bakery.git") == ("forge-admin", "bakery")
    for bad in ("bakery", "a/b/c", "../x", "https://github.com/a/b", "a/.."):
        with pytest.raises(SDLCError):
            gitea.split_repo(bad)
    assert gitea.is_gitea_url("http://localhost:3000/a/b.git") and not gitea.is_gitea_url("https://x.io/a/b")
    # localhost is dialled as 127.0.0.1 (Windows tries ::1 first), but links stay as the user knows them
    assert gitea.CONFIG.api_base == "http://127.0.0.1:3000"
    assert gitea.public_url("http://127.0.0.1:3000/a/b/issues/1") == "http://localhost:3000/a/b/issues/1"
    env = gitea.git_auth_env.__doc__ or ""
    assert "never on the command line" in env.replace("\n", " ").replace("  ", " ") or "command line" in env
    with pytest.raises(SDLCError, match="gitea_url"):
        gitea.configure("ftp://host", None)
    assert GiteaAdapter.validate_target("http://localhost:3000/o/r") == "o/r"


def test_parse_issue_maps_not_planned_label() -> None:
    issue = parse_issue(
        {
            "number": 7,
            "title": "[BUG-001] x",
            "body": "<!-- sdlc-forge:BUG-001 -->",
            "state": "closed",
            "labels": [{"name": "not-planned"}, {"name": "type:defect"}],
            "html_url": "http://localhost:3000/o/r/issues/7",
        },
        [{"id": 9, "user": {"login": "qa"}, "body": "hi", "html_url": "u"}],
    )
    assert issue.state == "closed" and issue.state_reason == "not_planned"
    assert issue.labels == ["type:defect"] and issue.item_key == "BUG-001"
    assert issue.comments[0].author == "qa" and issue.comments[0].id == "9"
    assert parse_issue({"number": 1, "state": "closed", "labels": []}).state_reason == "completed"
    assert parse_issue({"number": 1, "state": "open", "labels": []}).state_reason is None


# ---- tracker over the fake Gitea -------------------------------------------------------------------------


async def test_tracker_round_trip(gitea_app: App, fake_gitea: FakeGitea) -> None:
    repo = f"{OWNER}/shop"
    async with Client(gitea_app.server) as c:
        slug = await _seed(c)
        assert "does not exist" in await fails(c, "tracker_link", project=slug, repo=repo)
        await gitea.request("POST", "/user/repos", body={"name": "shop"}, confirmed=True)
        fake_gitea.calls.clear()
        linked = await call(c, "tracker_link", project=slug, repo=f"{fake_gitea.url}/{repo}")
        assert linked["verified"] and linked["target"] == repo

        plan = await call(c, "tracker_push", project=slug, dry_run=True)
        assert plan["counts"]["create"] == 2 and fake_gitea.writes() == []
        result = await _confirmed(c, "tracker_push", project=slug)
        assert result["errors"] == [] and len(fake_gitea.issues[repo]) == 2
        assert {"sdlc-forge", "type:story", "severity:S2"} <= {lbl["name"] for lbl in fake_gitea.labels[repo]}
        story = await call(c, "story_get", project=slug, key="STORY-001")
        bug = (await call(c, "defect_list", project=slug))[0]
        s_no, b_no = int(story["tracker_ref"]), int(bug["tracker_ref"])
        assert fake_gitea.label_names(repo, b_no) == [
            "priority:P2",
            "sdlc-forge",
            "severity:S2",
            "type:defect",
        ]
        assert "<!-- sdlc-forge:STORY-001 -->" in fake_gitea.issues[repo][s_no]["body"]

        # idempotent
        writes = len(fake_gitea.writes())
        again = await call(c, "tracker_push", project=slug)
        assert again["counts"]["unchanged"] == 2 and len(fake_gitea.writes()) == writes

        # a local change swaps the stale priority label; won't fix closes with the not-planned label
        await call(c, "defect_update", project=slug, key="BUG-001", priority="P1", status="wont_fix")
        await _confirmed(c, "tracker_push", project=slug)
        assert fake_gitea.issues[repo][b_no]["state"] == "closed"
        assert fake_gitea.label_names(repo, b_no) == [
            "not-planned",
            "priority:P1",
            "sdlc-forge",
            "severity:S2",
            "type:defect",
        ]
        assert (await call(c, "tracker_push", project=slug, dry_run=True))["changes"] == []

        # reopened locally -> the label goes away
        await call(c, "defect_update", project=slug, key="BUG-001", status="open")
        await _confirmed(c, "tracker_push", project=slug)
        assert fake_gitea.issues[repo][b_no]["state"] == "open"
        assert "not-planned" not in fake_gitea.label_names(repo, b_no)

        # Gitea side: a close and a comment come back with pull
        fake_gitea.close_issue(repo, b_no)
        fake_gitea.comment(repo, s_no, "po", "Looks good")
        pulled = await call(c, "tracker_pull", project=slug)
        assert [ch["local_after"] for ch in pulled["state_changes"]] == ["closed"]
        assert [x["body"] for x in pulled["new_comments"]] == ["Looks good"]
        assert (await call(c, "tracker_pull", project=slug))["new_comments"] == []


# ---- repository, remote, pull requests ------------------------------------------------------------------


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
async def test_forge_repo_create_remote_and_pull_request(gitea_app: App, fake_gitea: FakeGitea) -> None:
    repo = f"{OWNER}/shop"
    async with Client(gitea_app.server) as c:
        slug = await _seed(c, git=True)
        await call(c, "git_identity_set", project=slug, name="Dev", email="dev@example.com")
        made = await _confirmed(c, "forge_repo_create", project=slug)
        assert made["created"] and made["remote"] == "origin"
        assert made["clone_url"] == f"{fake_gitea.url}/{repo}.git"
        assert fake_gitea.secrets[repo] == {"REGISTRY_USER": OWNER, "REGISTRY_TOKEN": "registry-secret"}
        assert fake_gitea.repos[repo]["private"] is True
        # second call reuses the repository and keeps origin
        again = await _confirmed(c, "forge_repo_create", project=slug)
        assert again["created"] is False and again["remote"] == "origin"

        # an http remote is accepted only on the configured Gitea
        assert "configured Gitea" in await fails(
            c, "remote_add", project=slug, name="other", url="http://example.com/a/b.git"
        )

        # pull requests go to Gitea's API
        root = gitea_app.workspace.project_dir(slug)
        (root / "README.md").write_text("shop\n")
        await call(c, "commit", project=slug, message="docs: readme", paths=["README.md"])
        await call(c, "branch_create", project=slug, name="feature/STORY-001-saved-card")
        (root / "NOTES.md").write_text("saved cards\n")
        await call(c, "commit", project=slug, message="feat: saved card notes", paths=["NOTES.md"])
        pr = await _confirmed(c, "pr_create", project=slug, title="feat: saved card notes")
        assert pr["number"] == 1 and pr["url"].endswith("/pulls/1")
        sent = fake_gitea.pulls[repo][0]
        assert sent["head"]["ref"] == "feature/STORY-001-saved-card" and sent["base"]["ref"] == "main"
        assert "Refs: STORY-001" in sent["body"]
        status = await call(c, "pr_status", project=slug)
        assert status["host"] == "gitea" and status["currentBranch"]["number"] == 1


async def test_gitea_actions_pipeline(gitea_app: App) -> None:
    async with Client(gitea_app.server) as c:
        slug = str((await call(c, "project_create", name="Shop", init_git=False))["slug"])
        await call(c, "backend_scaffold", project=slug, db_engine="sqlite")
        gen = await call(c, "ci_generate", project=slug, provider="gitea-actions")
        root = gitea_app.workspace.project_dir(slug)
        assert gen["file"].endswith(".gitea/workflows/ci.yml")
        doc = yaml.safe_load((root / ".gitea/workflows/ci.yml").read_text())
        text = json.dumps(doc)
        assert "ghcr.io" not in text and "gitleaks-action" not in text and "docker/login-action" not in text
        assert (
            "secrets.REGISTRY_TOKEN" in text and "${{ env.REGISTRY }}/${{ github.repository_owner }}" in text
        )
        assert doc["jobs"]["deploy-prod"]["if"].startswith("github.event_name == 'workflow_dispatch'")
        assert all("environment" not in job for job in doc["jobs"].values())
        assert "upload-artifact@v4" not in text and "upload-artifact@v3" in text
        assert "trivy-action" not in text and "aquasec/trivy:" in text
        # the code writer adds a gitleaks config that ignores only its hash manifest
        assert r"generated\.json" in (root / ".gitleaks.toml").read_text()
        assert not (root / ".github").exists()
        assert (await call(c, "ci_validate", project=slug))["ok"]


# ---- live ----------------------------------------------------------------------------------------------


def _live_token() -> str | None:
    path = Path.home() / ".sdlc-forge" / "gitea-token"
    if not path.is_file():
        return None
    try:
        req = urllib.request.Request(
            "http://127.0.0.1:3000/api/v1/user",
            headers={"Authorization": f"token {path.read_text().strip()}"},
        )
        with urllib.request.urlopen(req, timeout=5) as r:
            return path.read_text().strip() if r.status == 200 else None
    except OSError:
        return None


@pytest.mark.skipif(
    not os.environ.get("SDLC_SLOW_TESTS") or shutil.which("git") is None,
    reason="set SDLC_SLOW_TESTS=1 (needs the local Gitea: scripts/forge-setup.py)",
)
async def test_live_gitea_round_trip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if _live_token() is None:
        pytest.skip("the local Gitea is not running or ~/.sdlc-forge/gitea-token is missing")
    for var in ("SDLC_CONFIG", "SDLC_TOOLSETS", "SDLC_WORKSPACE_ROOT", "SDLC_DATABASE_URL"):
        monkeypatch.delenv(var, raising=False)
    settings = load_settings(
        workspace_root=tmp_path / "ws",
        policy={"enforce_phase_order": False},  # tools run on a project that stays in inception
        toolsets_follow_phase=False,
        providers={
            "tracker": "gitea",
            "vcs_host": "gitea",
            "gitea_url": "http://localhost:3000",
            "gitea_token_file": Path.home() / ".sdlc-forge" / "gitea-token",
        },
        toolsets=["core", "project", "planning", "testing", "vcs", "tracker"],
    )
    app = build_app(settings)
    name = f"sdlc-test-{secrets.token_hex(3)}"
    try:
        async with Client(app.server) as c:
            slug = str((await call(c, "project_create", name=name, init_git=True))["slug"])
            await call(c, "git_identity_set", project=slug, name="Dev", email="dev@example.com")
            root = app.workspace.project_dir(slug)
            (root / "README.md").write_text("live\n")
            await call(c, "commit", project=slug, message="docs: readme", paths=["README.md"])
            made = await _confirmed(c, "forge_repo_create", project=slug, name=name)
            assert made["created"]
            pushed = await _confirmed(c, "git_push", project=slug, branch="main")
            assert any("main -> main" in line for line in pushed["output"])
            # the token never lands in the repository config
            config = (root / ".git" / "config").read_text()
            assert "extraHeader" not in config and "token" not in config.lower()
            clone = subprocess.run(
                ["git", "ls-remote", made["clone_url"]],
                capture_output=True,
                text=True,
                env={**os.environ, **gitea.git_auth_env()},
                check=False,
            )
            assert "refs/heads/main" in clone.stdout

            await call(
                c,
                "defect_create",
                project=slug,
                title="Live defect",
                severity="S3",
                steps="1",
                expected="a",
                actual="b",
            )
            await call(c, "tracker_link", project=slug, repo=f"{gitea.CONFIG.base}/{OWNER}/{name}")
            res = await _confirmed(c, "tracker_push", project=slug)
            assert res["errors"] == [] and res["applied"][0]["url"].startswith("http://localhost:3000/")
            n = res["applied"][0]["issue"]
            await gitea.request(
                "POST", f"/repos/{OWNER}/{name}/issues/{n}/comments", body={"body": "seen"}, confirmed=True
            )
            await gitea.request(
                "PATCH", f"/repos/{OWNER}/{name}/issues/{n}", body={"state": "closed"}, confirmed=True
            )
            pulled = await call(c, "tracker_pull", project=slug)
            assert pulled["state_changes"][0]["local_after"] == "closed"
            assert pulled["new_comments"][0]["body"] == "seen"
    finally:
        with contextlib.suppress(SDLCError):
            await gitea.request("DELETE", f"/repos/{OWNER}/{name}", confirmed=True)
        app.db.dispose()
        gitea.configure("http://localhost:3000", None)
