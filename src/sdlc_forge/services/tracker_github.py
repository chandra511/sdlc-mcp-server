"""GitHub Issues through the GitHub CLI (``gh``), run by the safe :class:`Runner`.

Reads (``repo view``, ``label list``, ``issue list``, ``issue view``) run as is. Writes (``issue create /
edit / close / reopen``, ``label create``) need ``confirmed=True``: the runner's ``gh`` rule refuses them
otherwise, and the tracker tools only pass it after the user approved the push plan. Issue bodies go to
``gh`` on stdin (``--body-file -``), never on the command line.
"""

from __future__ import annotations

import json
import re
from typing import Any, ClassVar

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.core.runner import RunResult
from sdlc_forge.services.tracker import MANAGED_LABEL, IssueDraft, RemoteComment, RemoteIssue, TrackerAdapter

_REPO = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
_GH_URL = re.compile(r"^https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$")
_ISSUE_URL = re.compile(r"/issues/(\d+)\s*$")
ENV = {"GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1", "GIT_TERMINAL_PROMPT": "0"}
VIEW_FIELDS = "number,title,body,state,stateReason,url,labels,comments"


def _ref(ref: str) -> str:
    if not ref.isdigit():
        raise SDLCError(f"not a GitHub issue number: {ref!r}")
    return ref


def _state_reason(raw: Any) -> str | None:
    text = str(raw or "").strip().lower().replace(" ", "_")
    return text or None


def parse_issue(data: dict[str, Any]) -> RemoteIssue:
    return RemoteIssue(
        ref=str(data.get("number")),
        url=data.get("url"),
        title=str(data.get("title") or ""),
        body=str(data.get("body") or ""),
        state="closed" if str(data.get("state", "")).upper() == "CLOSED" else "open",
        state_reason=_state_reason(data.get("stateReason")),
        labels=[str(lbl.get("name")) for lbl in data.get("labels") or [] if isinstance(lbl, dict)],
        comments=[
            RemoteComment(
                id=str(c.get("id") or c.get("url")),
                author=str((c.get("author") or {}).get("login") or ""),
                body=str(c.get("body") or ""),
                url=c.get("url"),
                created_at=c.get("createdAt"),
            )
            for c in data.get("comments") or []
            if isinstance(c, dict) and (c.get("id") or c.get("url"))
        ],
    )


class GitHubAdapter(TrackerAdapter):
    name: ClassVar[str] = "github"

    @staticmethod
    def validate_target(target: str) -> str:
        t = target.strip()
        m = _GH_URL.match(t)
        if m:
            t = m.group(1)
        if not _REPO.match(t) or ".." in t:
            raise SDLCError("give the GitHub repository as owner/name (or its https://github.com/... URL)")
        return t

    async def _gh(self, *args: str, write: bool = False, stdin: str | None = None) -> RunResult:
        res = await self.runner.run(
            ["gh", *args, "--repo", self.target] if args[0] != "repo" else ["gh", *args],
            cwd=self.cwd,
            timeout=120,
            env=ENV,
            confirmed=write,
            stdin=stdin.encode("utf-8") if stdin is not None else None,
        )
        if not res.ok:
            detail = (res.stderr or res.stdout).strip()[-600:]
            hint = ""
            if "auth" in detail.lower() or "gh auth login" in detail:
                hint = " (run 'gh auth login' once, or pass GH_TOKEN via runner.extra_env_passthrough)"
            raise SDLCError(f"gh {' '.join(args[:2])} failed: {detail}{hint}")
        return res

    @staticmethod
    def _json(res: RunResult) -> Any:
        try:
            return json.loads(res.stdout or "null")
        except json.JSONDecodeError as e:
            raise SDLCError(f"could not read gh output as JSON: {e}") from e

    async def check(self) -> dict[str, Any]:
        data = self._json(
            await self._gh("repo", "view", self.target, "--json", "nameWithOwner,url,hasIssuesEnabled")
        )
        if not isinstance(data, dict):
            raise SDLCError("unexpected answer from gh repo view")
        if data.get("hasIssuesEnabled") is False:
            raise SDLCError(f"{self.target} has GitHub Issues turned off (Settings -> General -> Features)")
        return {"target": data.get("nameWithOwner") or self.target, "url": data.get("url")}

    async def labels(self) -> set[str]:
        data = self._json(await self._gh("label", "list", "--limit", "1000", "--json", "name"))
        return {str(d.get("name")) for d in data or [] if isinstance(d, dict)}

    async def create_label(self, name: str, color: str, description: str) -> None:
        await self._gh("label", "create", name, "--color", color, "--description", description, write=True)

    async def list_managed(self) -> list[RemoteIssue]:
        data = self._json(
            await self._gh(
                "issue",
                "list",
                "--label",
                MANAGED_LABEL,
                "--state",
                "all",
                "--limit",
                "1000",
                "--json",
                "number,title,body,state,url,labels",
            )
        )
        return [parse_issue(d) for d in data or [] if isinstance(d, dict)]

    async def create(self, draft: IssueDraft) -> RemoteIssue:
        args = ["issue", "create", "--title", draft.title, "--body-file", "-"]
        for lbl in draft.labels:
            args += ["--label", lbl]
        res = await self._gh(*args, write=True, stdin=draft.body)
        url = (res.stdout.strip().splitlines() or [""])[-1].strip()
        m = _ISSUE_URL.search(url)
        if not m:
            raise SDLCError(f"gh issue create did not print an issue URL: {res.stdout.strip()[-200:]!r}")
        return RemoteIssue(
            ref=m.group(1), url=url, title=draft.title, body=draft.body, labels=list(draft.labels)
        )

    async def update(self, ref: str, draft: IssueDraft, remove_labels: list[str]) -> None:
        args = ["issue", "edit", _ref(ref), "--title", draft.title, "--body-file", "-"]
        for lbl in draft.labels:
            args += ["--add-label", lbl]
        for lbl in remove_labels:
            args += ["--remove-label", lbl]
        await self._gh(*args, write=True, stdin=draft.body)

    async def set_state(self, ref: str, *, closed: bool, reason: str) -> None:
        if closed:
            gh_reason = "not planned" if reason == "not_planned" else "completed"
            await self._gh("issue", "close", _ref(ref), "--reason", gh_reason, write=True)
        else:
            await self._gh("issue", "reopen", _ref(ref), write=True)

    async def fetch(self, ref: str) -> RemoteIssue:
        data = self._json(await self._gh("issue", "view", _ref(ref), "--json", VIEW_FIELDS))
        if not isinstance(data, dict):
            raise SDLCError(f"unexpected answer from gh issue view {ref}")
        return parse_issue(data)
