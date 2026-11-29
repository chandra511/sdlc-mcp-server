"""Security toolset (Phase 2 part): STRIDE threat modelling. Scanners arrive in Phase 5."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from sdlc_forge.services import threats
from sdlc_forge.services.common import get_project

if TYPE_CHECKING:
    from sdlc_forge.app import App

Stride = Literal[
    "spoofing",
    "tampering",
    "repudiation",
    "information_disclosure",
    "denial_of_service",
    "elevation_of_privilege",
]
ThreatStatus = Literal["open", "mitigating", "mitigated", "accepted", "transferred"]


def register(app: App) -> None:
    ts = app.toolsets

    @ts.tool("security", title="Generate the threat model")
    def threat_model_generate(project: str) -> dict[str, Any]:
        """Run a STRIDE analysis over the design (components, relations, endpoints, data fields) and add
        the threats found, with suggested mitigations in the description. Safe to re-run: threats already
        found are skipped. Each new threat starts 'open'; review it with threat_update."""
        with app.db.session() as s:
            return threats.generate(s, get_project(s, project))

    @ts.tool("security", title="Add a threat")
    def threat_add(
        project: str,
        category: Stride,
        title: str,
        likelihood: int = 3,
        impact: int = 3,
        description: str = "",
        target: str | None = None,
        mitigation: str = "",
    ) -> dict[str, Any]:
        """Add a threat by hand. likelihood and impact are 1-5; score = likelihood x impact."""
        with app.db.session() as s:
            return threats.add(
                s,
                get_project(s, project),
                category=category,
                title=title,
                description=description,
                target=target,
                likelihood=likelihood,
                impact=impact,
                mitigation=mitigation,
            )

    @ts.tool("security", title="Update a threat", idempotent=True)
    def threat_update(
        project: str,
        key: str,
        status: ThreatStatus | None = None,
        mitigation: str | None = None,
        likelihood: int | None = None,
        impact: int | None = None,
        title: str | None = None,
        description: str | None = None,
        target: str | None = None,
    ) -> dict[str, Any]:
        """Record the mitigation and status of a threat: 'mitigating' (planned), 'mitigated' (done),
        'accepted' (risk accepted; put the reason in mitigation; the user's call), or 'transferred'."""
        changes = {
            k: v
            for k, v in {
                "status": status,
                "mitigation": mitigation,
                "likelihood": likelihood,
                "impact": impact,
                "title": title,
                "description": description,
                "target": target,
            }.items()
            if v is not None
        }
        with app.db.session() as s:
            return threats.update(s, get_project(s, project), key, changes)

    @ts.tool("security", title="List threats", read_only=True, idempotent=True)
    def threat_list(
        project: str, status: ThreatStatus | None = None, category: Stride | None = None, min_score: int = 0
    ) -> list[dict[str, Any]]:
        """Threats sorted by score, highest first."""
        with app.db.session() as s:
            return threats.list_threats(
                s,
                get_project(s, project, allow_archived=True),
                status=status,
                category=category,
                min_score=min_score,
            )
