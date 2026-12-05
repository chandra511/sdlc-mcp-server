"""Gitea issues (self-hosted, open source) through its REST API (:mod:`sdlc_forge.services.gitea`).

Gitea differs from GitHub in two ways the adapter hides:

* labels are attached by id, so the adapter keeps a name -> id map (refreshed when a label is created);
* an issue has no "closed as not planned" reason. Closing as not planned adds the label ``not-planned``
  (and reopening removes it); ``fetch`` reports that label as ``state_reason="not_planned"`` and leaves it
  out of the label list, so it never looks like drift to a push.

Writes go through :func:`gitea.request` with ``confirmed=True``, which the tracker tools only reach after the
user approved the push plan.
"""

from __future__ import annotations

from typing import Any, ClassVar

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.services import gitea
from sdlc_forge.services.tracker import MANAGED_LABEL, IssueDraft, RemoteComment, RemoteIssue, TrackerAdapter

NOT_PLANNED = "not-planned"


def _ref(ref: str) -> str:
    if not ref.isdigit():
        raise SDLCError(f"not a Gitea issue number: {ref!r}")
    return ref


def parse_issue(data: dict[str, Any], comments: list[dict[str, Any]] | None = None) -> RemoteIssue:
    labels = [str(lbl.get("name")) for lbl in data.get("labels") or [] if isinstance(lbl, dict)]
    closed = str(data.get("state", "")).lower() == "closed"
    reason: str | None = None
    if closed:
        reason = "not_planned" if NOT_PLANNED in labels else "completed"
    return RemoteIssue(
        ref=str(data.get("number")),
        url=gitea.public_url(data.get("html_url")),
        title=str(data.get("title") or ""),
        body=str(data.get("body") or ""),
        state="closed" if closed else "open",
        state_reason=reason,
        labels=[lbl for lbl in labels if lbl != NOT_PLANNED],
        comments=[
            RemoteComment(
                id=str(c.get("id")),
                author=str((c.get("user") or {}).get("login") or ""),
                body=str(c.get("body") or ""),
                url=gitea.public_url(c.get("html_url")),
                created_at=c.get("created_at"),
            )
            for c in comments or []
            if isinstance(c, dict) and c.get("id") is not None
        ],
    )


class GiteaAdapter(TrackerAdapter):
    name: ClassVar[str] = "gitea"

    @staticmethod
    def validate_target(target: str) -> str:
        owner, repo = gitea.split_repo(target)
        return f"{owner}/{repo}"

    @property
    def _repo(self) -> str:
        owner, repo = self.target.split("/")
        return gitea._quote(owner, repo)

    async def _label_ids(self, refresh: bool = False) -> dict[str, int]:
        cached: dict[str, int] | None = getattr(self, "_ids", None)
        if cached is None or refresh:
            data = await gitea.paged(f"/repos/{self._repo}/labels")
            cached = {str(d["name"]): int(d["id"]) for d in data if isinstance(d, dict) and "id" in d}
            self._ids = cached
        return cached

    async def _ids_for(self, names: list[str] | tuple[str, ...]) -> list[int]:
        ids = await self._label_ids()
        missing = [n for n in names if n not in ids]
        if missing:
            ids = await self._label_ids(refresh=True)
            missing = [n for n in names if n not in ids]
            if missing:
                raise SDLCError(f"labels missing on {self.target}: {', '.join(missing)}")
        return [ids[n] for n in names]

    async def check(self) -> dict[str, Any]:
        owner, repo = self.target.split("/")
        data = await gitea.repo(owner, repo)
        if data is None:
            raise SDLCError(
                f"{self.target} does not exist on {gitea.CONFIG.base} (create it: forge_repo_create)"
            )
        if data.get("has_issues") is False:
            raise SDLCError(f"{self.target} has issues turned off (Settings -> Repository -> Issues)")
        return {"target": data.get("full_name") or self.target, "url": data.get("html_url")}

    async def labels(self) -> set[str]:
        return set(await self._label_ids(refresh=True))

    async def create_label(self, name: str, color: str, description: str) -> None:
        await gitea.request(
            "POST",
            f"/repos/{self._repo}/labels",
            body={"name": name, "color": f"#{color}", "description": description},
            confirmed=True,
        )
        await self._label_ids(refresh=True)

    async def list_managed(self) -> list[RemoteIssue]:
        data = await gitea.paged(
            f"/repos/{self._repo}/issues", {"state": "all", "type": "issues", "labels": MANAGED_LABEL}
        )
        return [parse_issue(d) for d in data if isinstance(d, dict)]

    async def create(self, draft: IssueDraft) -> RemoteIssue:
        data = await gitea.request(
            "POST",
            f"/repos/{self._repo}/issues",
            body={"title": draft.title, "body": draft.body, "labels": await self._ids_for(draft.labels)},
            confirmed=True,
        )
        return RemoteIssue(
            ref=str(data["number"]),
            url=gitea.public_url(data.get("html_url")),
            title=draft.title,
            body=draft.body,
            labels=list(draft.labels),
        )

    async def update(self, ref: str, draft: IssueDraft, remove_labels: list[str]) -> None:
        n = _ref(ref)
        await gitea.request(
            "PATCH",
            f"/repos/{self._repo}/issues/{n}",
            body={"title": draft.title, "body": draft.body},
            confirmed=True,
        )
        if draft.labels:
            await gitea.request(
                "POST",
                f"/repos/{self._repo}/issues/{n}/labels",
                body={"labels": await self._ids_for(draft.labels)},
                confirmed=True,
            )
        ids = await self._label_ids()
        for name in remove_labels:
            if name in ids:
                await self._remove_label(n, ids[name])

    async def _remove_label(self, n: str, label_id: int) -> None:
        try:
            await gitea.request("DELETE", f"/repos/{self._repo}/issues/{n}/labels/{label_id}", confirmed=True)
        except gitea.GiteaError as e:
            if e.status != 404:
                raise

    async def set_state(self, ref: str, *, closed: bool, reason: str) -> None:
        n = _ref(ref)
        if closed and reason == "not_planned":
            if NOT_PLANNED not in await self._label_ids():
                await self.create_label(NOT_PLANNED, "cccccc", "Closed without being done (SDLC Forge)")
            await gitea.request(
                "POST",
                f"/repos/{self._repo}/issues/{n}/labels",
                body={"labels": await self._ids_for([NOT_PLANNED])},
                confirmed=True,
            )
        elif not closed:
            ids = await self._label_ids()
            if NOT_PLANNED in ids:
                await self._remove_label(n, ids[NOT_PLANNED])
        await gitea.request(
            "PATCH",
            f"/repos/{self._repo}/issues/{n}",
            body={"state": "closed" if closed else "open"},
            confirmed=True,
        )

    async def fetch(self, ref: str) -> RemoteIssue:
        n = _ref(ref)
        data = await gitea.request("GET", f"/repos/{self._repo}/issues/{n}")
        comments = await gitea.paged(f"/repos/{self._repo}/issues/{n}/comments")
        if not isinstance(data, dict):
            raise SDLCError(f"unexpected answer from Gitea for issue {ref}")
        return parse_issue(data, comments)
