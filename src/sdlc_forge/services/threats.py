"""STRIDE threat model: threats generated from the design (components, endpoints, data) plus manual ones."""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.db.models import ApiEndpoint, Component, DataEntity, Project, Threat
from sdlc_forge.services.common import get_by_key, next_key, to_dict

STRIDE = (
    "spoofing",
    "tampering",
    "repudiation",
    "information_disclosure",
    "denial_of_service",
    "elevation_of_privilege",
)
THREAT_STATUSES = ("open", "mitigating", "mitigated", "accepted", "transferred")
HIGH_SCORE = 12

_AUTH_PATH = re.compile(r"login|token|sign-?in|auth|password", re.I)
_PUBLIC_OK = re.compile(r"auth|login|logout|register|signup|sign-up|token|password|health|ready|public", re.I)
_SENSITIVE = {
    "password": ("Store {e}.{f} only as an argon2id hash; never log or return it", 5),
    "secret": ("Encrypt {e}.{f} at rest and keep it out of logs and API responses", 5),
    "token": ("Store {e}.{f} hashed or encrypted; give it a short lifetime", 4),
    "ssn": ("Encrypt {e}.{f} at rest, mask it in the UI and logs, restrict access", 5),
    "iban": ("Encrypt {e}.{f} at rest and mask it in the UI and logs", 5),
    "card": ("Do not store card data; use a payment provider's tokens (PCI DSS)", 5),
    "phone": ("Treat {e}.{f} as personal data: minimise, mask in logs, include in data export/delete", 3),
    "email": ("Treat {e}.{f} as personal data: mask in logs, include in data export/delete", 3),
    "address": ("Treat {e}.{f} as personal data: minimise, include in data export/delete", 3),
    "birth": ("Treat {e}.{f} as personal data: minimise, include in data export/delete", 3),
}


def threat_dict(t: Threat) -> dict[str, Any]:
    d = to_dict(t)
    d["score"] = t.likelihood * t.impact
    d["level"] = "high" if d["score"] >= HIGH_SCORE else "medium" if d["score"] >= 6 else "low"
    return d


def _candidates(s: Session, project: Project) -> list[dict[str, Any]]:
    comps = list(s.scalars(select(Component).where(Component.project_id == project.id)))
    eps = list(s.scalars(select(ApiEndpoint).where(ApiEndpoint.project_id == project.id)))
    ents = list(s.scalars(select(DataEntity).where(DataEntity.project_id == project.id)))
    out: list[dict[str, Any]] = []

    def add(sig: str, cat: str, title: str, target: str, like: int, imp: int, suggestion: str) -> None:
        out.append(
            {
                "signature": sig,
                "category": cat,
                "title": title,
                "target": target,
                "likelihood": like,
                "impact": imp,
                "description": f"Suggested mitigation: {suggestion}",
            }
        )

    for ep in eps:
        route = f"{ep.method} {ep.path}"
        if not ep.auth_required and ep.method != "GET" and not _PUBLIC_OK.search(ep.path):
            add(
                f"unauth-write:{route}",
                "spoofing",
                f"Unauthenticated callers can change data via {route}",
                route,
                4,
                4,
                "require authentication, or document why this write is public and rate-limit it",
            )
        if _AUTH_PATH.search(ep.path) and ep.method == "POST":
            add(
                f"bruteforce:{route}",
                "spoofing",
                f"Credential stuffing / brute force against {route}",
                route,
                4,
                4,
                "rate limiting per IP and account, lockout after repeated failures, optional MFA, "
                "generic error messages",
            )
        if ep.auth_required and "{" in ep.path:
            add(
                f"idor:{route}",
                "elevation_of_privilege",
                f"Insecure direct object reference: another user's record via {route}",
                route,
                3,
                4,
                "check ownership/tenant of the record in the service layer for every id-based access",
            )
        if ep.roles:
            add(
                f"rbac:{route}",
                "elevation_of_privilege",
                f"Role check bypass on {route}",
                route,
                2,
                5,
                f"enforce roles {', '.join(ep.roles)} with a shared dependency and test the forbidden case",
            )
        if ep.method == "GET" and ep.response and str(ep.response).endswith(".list"):
            add(
                f"unbounded-list:{route}",
                "denial_of_service",
                f"Unbounded list queries on {route}",
                route,
                3,
                3,
                "enforce a maximum page size and indexes on filter/sort columns",
            )

    for c in comps:
        if c.kind == "frontend":
            add(
                f"xss:{c.name}",
                "tampering",
                f"Cross-site scripting (XSS) in {c.name}",
                c.name,
                3,
                4,
                "rely on framework escaping, never inject raw HTML, set a strict Content-Security-Policy",
            )
            add(
                f"csrf:{c.name}",
                "tampering",
                f"Cross-site request forgery against the API used by {c.name}",
                c.name,
                2,
                4,
                "use bearer tokens in headers (not cookies), or SameSite cookies plus CSRF tokens",
            )
        if c.kind == "database":
            add(
                f"sqli:{c.name}",
                "tampering",
                f"SQL injection reaching {c.name}",
                c.name,
                2,
                5,
                "use the ORM / bound parameters only; no string-built SQL",
            )
            add(
                f"data-at-rest:{c.name}",
                "information_disclosure",
                f"Data exposure from {c.name} or its backups",
                c.name,
                2,
                5,
                "encrypt storage and backups, least-privilege DB users, no public network access",
            )
        if c.kind in ("service", "gateway", "worker"):
            add(
                f"audit:{c.name}",
                "repudiation",
                f"No audit trail for security-relevant actions in {c.name}",
                c.name,
                3,
                3,
                "structured audit log of logins, permission changes and data deletions with user and time",
            )
            add(
                f"dos:{c.name}",
                "denial_of_service",
                f"Resource exhaustion of {c.name}",
                c.name,
                3,
                3,
                "rate limiting, request size limits, timeouts, autoscaling",
            )
            add(
                f"errors:{c.name}",
                "information_disclosure",
                f"Stack traces or internals leaked by {c.name}",
                c.name,
                3,
                2,
                "generic error responses in production; details only in logs",
            )
        if c.kind == "external":
            add(
                f"ext-creds:{c.name}",
                "spoofing",
                f"Leaked or stolen credentials for {c.name}",
                c.name,
                2,
                4,
                "keep keys in a secret store, rotate them, least-privilege scopes",
            )
            add(
                f"ext-input:{c.name}",
                "tampering",
                f"Untrusted or malformed data from {c.name}",
                c.name,
                2,
                3,
                "validate and size-limit responses; verify webhook signatures",
            )
        for r in c.relations:
            tgt = next((x for x in comps if x.name == r["to"]), None)
            crosses = tgt is not None and ({c.kind, tgt.kind} & {"person", "external", "frontend"})
            if crosses and not re.search(r"https|tls|wss", r.get("protocol", ""), re.I):
                add(
                    f"cleartext:{c.name}->{r['to']}",
                    "information_disclosure",
                    f"Unencrypted traffic {c.name} -> {r['to']}",
                    f"{c.name} -> {r['to']}",
                    3,
                    4,
                    "use TLS (HTTPS/WSS) for this connection and record the protocol on the relation",
                )

    for e in ents:
        for f in e.fields:
            for hint, (text, impact) in _SENSITIVE.items():
                if hint in f["name"].lower():
                    add(
                        f"sensitive:{e.name}.{f['name']}",
                        "information_disclosure",
                        f"Sensitive data in {e.name}.{f['name']}",
                        f"{e.name}.{f['name']}",
                        3,
                        impact,
                        text.format(e=e.name, f=f["name"]),
                    )
                    break
    return out


def generate(s: Session, project: Project) -> dict[str, Any]:
    existing = {
        t.signature for t in s.scalars(select(Threat).where(Threat.project_id == project.id)) if t.signature
    }
    created, skipped = [], 0
    for c in _candidates(s, project):
        if c["signature"] in existing:
            skipped += 1
            continue
        t = Threat(
            project_id=project.id,
            key=next_key(s, project, "THREAT"),
            source="generated",
            status="open",
            mitigation="",
            **c,
        )
        s.add(t)
        s.flush()
        created.append(threat_dict(t))
    if not created and not existing:
        raise SDLCError("nothing to analyse yet: add components, endpoints or entities first")
    return {
        "created": created,
        "already_present": skipped,
        "next_step": "Review each threat: set a concrete mitigation and status (mitigating / mitigated / "
        "accepted) with threat_update. High threats (score >= 12) must not stay open.",
    }


def add(
    s: Session,
    project: Project,
    *,
    category: str,
    title: str,
    description: str,
    target: str | None,
    likelihood: int,
    impact: int,
    mitigation: str,
) -> dict[str, Any]:
    if category not in STRIDE:
        raise SDLCError(f"category must be one of {', '.join(STRIDE)}")
    for name, v in (("likelihood", likelihood), ("impact", impact)):
        if not 1 <= v <= 5:
            raise SDLCError(f"{name} must be 1-5")
    t = Threat(
        project_id=project.id,
        key=next_key(s, project, "THREAT"),
        category=category,
        title=title.strip(),
        description=description,
        target=target,
        likelihood=likelihood,
        impact=impact,
        mitigation=mitigation,
        status="mitigating" if mitigation else "open",
        source="manual",
    )
    s.add(t)
    s.flush()
    return threat_dict(t)


def update(s: Session, project: Project, key: str, changes: dict[str, Any]) -> dict[str, Any]:
    t = get_by_key(s, Threat, project, key)
    allowed = {"status", "mitigation", "likelihood", "impact", "title", "description", "category", "target"}
    unknown = set(changes) - allowed
    if unknown:
        raise SDLCError(f"cannot update field(s): {', '.join(sorted(unknown))}")
    if "status" in changes and changes["status"] not in THREAT_STATUSES:
        raise SDLCError(f"status must be one of {', '.join(THREAT_STATUSES)}")
    if "category" in changes and changes["category"] not in STRIDE:
        raise SDLCError(f"category must be one of {', '.join(STRIDE)}")
    for name in ("likelihood", "impact"):
        if name in changes and not 1 <= changes[name] <= 5:
            raise SDLCError(f"{name} must be 1-5")
    new_status = changes.get("status", t.status)
    new_mitigation = changes.get("mitigation", t.mitigation)
    if new_status in ("mitigating", "mitigated", "accepted", "transferred") and not new_mitigation.strip():
        raise SDLCError(
            f"status {new_status!r} needs a mitigation (or, for 'accepted', the reason it is accepted)"
        )
    for k, v in changes.items():
        setattr(t, k, v)
    s.flush()
    return threat_dict(t)


def list_threats(
    s: Session, project: Project, *, status: str | None, category: str | None, min_score: int
) -> list[dict[str, Any]]:
    stmt = select(Threat).where(Threat.project_id == project.id)
    if status:
        stmt = stmt.where(Threat.status == status)
    if category:
        stmt = stmt.where(Threat.category == category)
    rows = [threat_dict(t) for t in s.scalars(stmt) if t.likelihood * t.impact >= min_score]
    return sorted(rows, key=lambda d: (-d["score"], d["key"]))


def open_high(s: Session, project: Project) -> list[str]:
    return sorted(
        t.key
        for t in s.scalars(select(Threat).where(Threat.project_id == project.id, Threat.status == "open"))
        if t.likelihood * t.impact >= HIGH_SCORE
    )
