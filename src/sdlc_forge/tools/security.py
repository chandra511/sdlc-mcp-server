"""Security toolset: STRIDE threat modelling, scanners, SBOM, headers and DAST."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.services import dast, threats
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
        """Run a STRIDE analysis over the design (components, relations, endpoints, data fields) and add the
        threats found, with suggested mitigations in the description. Safe to re-run: threats already found
        are skipped. Each new threat starts 'open'; review it with threat_update."""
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


def register_scans(app: App) -> None:
    """Phase 5 security scans."""
    from sdlc_forge.services import security as sec

    ts = app.toolsets
    threshold = app.settings.policy.block_on_severity

    @ts.tool("security", title="Static analysis (SAST)")
    async def sast_scan(project: str) -> dict[str, Any]:
        """Static security analysis: the backend pack's tool (bandit for Python, ESLint with
        eslint-plugin-security for Node) and ESLint with eslint-plugin-security over the frontend (plus rules
        against eval, new Function, javascript: URLs and dangerouslySetInnerHTML). Issues are stored as
        security findings; high or critical ones block the testing -> staging gate."""
        with app.db.session() as s:
            return await sec.sast(s, app.workspace, app.runner, get_project(s, project))

    @ts.tool("security", title="Audit dependencies")
    async def dependency_audit(
        project: str, target: Literal["all", "backend", "frontend"] = "all"
    ) -> dict[str, Any]:
        """Check installed Python packages (pip-audit) and npm packages (npm audit) against vulnerability
        databases. Vulnerabilities at or above the policy threshold block the testing -> staging gate unless
        triaged. Needs internet access."""
        with app.db.session() as s:
            return await sec.dependency_audit(
                s, app.workspace, app.runner, get_project(s, project), target=target, threshold=threshold
            )

    @ts.tool("security", title="Scan for secrets")
    async def secret_scan(project: str) -> dict[str, Any]:
        """Scan the project files for private keys, tokens, hard-coded credentials and env files that git
        would commit. Matched values are never returned. Findings outside test code block the testing ->
        staging gate."""
        with app.db.session() as s:
            return await sec.secret_scan(s, app.workspace, app.runner, get_project(s, project))

    @ts.tool("security", title="Generate SBOMs")
    async def sbom_generate(project: str) -> dict[str, Any]:
        """Write CycloneDX 1.5 software bills of materials to sbom/backend.cdx.json and sbom/frontend.cdx.json
        from the installed packages (with package URLs, scopes and licences where known)."""
        with app.db.session() as s:
            return await sec.sbom(s, app.workspace, app.runner, get_project(s, project))

    @ts.tool("security", title="Check HTTP security headers", read_only=True)
    def security_headers_check(project: str, url: str, expect_html: bool = False) -> dict[str, Any]:
        """Fetch a URL of the running app and check CSP, HSTS, nosniff, framing, referrer policy, TLS, version
        banners and cookie flags. Only check systems you are allowed to test."""
        with app.db.session() as s:
            return sec.headers_check(s, get_project(s, project), url=url, expect_html=expect_html)

    @ts.tool("security", title="Scan a container image")
    async def container_scan(project: str, image: str) -> dict[str, Any]:
        """Scan a built image for vulnerable OS and language packages with trivy: the installed binary, or
        its pinned image run through Docker. Findings at or above the policy's severity block."""
        with app.db.session() as s:
            return await sec.container_scan(
                s, app.workspace, app.runner, get_project(s, project), image=image, threshold=threshold
            )

    @ts.tool("security", title="OWASP ASVS checklist")
    def owasp_asvs_checklist(project: str, level: Literal[1, 2] = 1) -> dict[str, Any]:
        """Score the app against OWASP ASVS 4.0 level 1 or 2 controls from recorded evidence (code, scans,
        DAST, threat model, monitoring) and write docs/compliance/asvs-l<level>.md. Manual items need a
        reviewer."""
        from sdlc_forge.services import governance

        with app.db.session() as s:
            return governance.compliance_checklist(
                s, app.workspace, get_project(s, project), f"asvs-l{level}"
            )

    @ts.tool("security", title="Dynamic scan (DAST)", open_world=True)
    async def dast_scan(
        project: str,
        env: str = "staging",
        mode: Literal["baseline", "api"] = "baseline",
        max_minutes: int = 3,
    ) -> dict[str, Any]:
        """OWASP ZAP scan of a running compose environment, from a container on the environment's own network.
        baseline: spider the app and report passive issues (headers, cookies, information leaks; no attacks).
        api: import the backend's OpenAPI document and run active attacks against every operation; refused on
        protected environments. Findings are recorded and feed the staging -> release gate. Takes minutes:
        consider job_start."""
        if not 1 <= max_minutes <= 30:
            raise SDLCError("max_minutes is 1-30")
        with app.db.session() as s:
            return await dast.scan(
                s,
                app.vault,
                app.workspace,
                app.runner,
                get_project(s, project),
                env,
                mode=mode,
                max_minutes=max_minutes,
            )
