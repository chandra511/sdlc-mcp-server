"""Phase order: a tool that changes a project only runs once the project has reached that tool's phase.

The agent can see every enabled tool, but it cannot jump ahead: generating code while the project is still in
design, deploying before staging, or publishing a release before the release phase is refused with the phase
the tool belongs to and how to get there (finish the current gate, then ``lifecycle_advance``).

- Read-only tools (lists, status, validation, diagrams) run in every phase.
- Tools without a ``project`` argument (``project_create``, ``doctor``, toolset switches) are not phase-bound.
- Going back is allowed: a project in testing can still fix its design and regenerate code, because real
  projects iterate. Only moving ahead of the lifecycle is refused.
- Production is its own step: deploying, promoting or rolling back a protected environment (``prod`` by
  default) waits for the release phase.

The rule is on by default. A project can turn it off with ``policy_set require_phase_order false``, which
relaxes a control and so needs the user's confirmation and a recorded reason; the server setting
``policy.enforce_phase_order`` turns it off everywhere.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from sdlc_forge.services.common import PHASES

#: The earliest phase in which each toolset's tools that change a project may run.
TOOLSET_PHASE: dict[str, str] = {
    "core": "inception",
    "project": "inception",
    "requirements": "inception",
    "planning": "inception",
    "docs": "inception",
    "governance": "inception",
    "tracker": "inception",
    "vcs": "inception",  # the project folder is a git repository from the start
    "architecture": "design",
    "ux": "design",
    "backend": "implementation",
    "frontend": "implementation",
    "database": "implementation",
    "quality": "implementation",
    "cicd": "implementation",
    "containers": "implementation",
    "environments": "implementation",
    "security": "implementation",
    "testing": "implementation",
    "deploy": "staging",
    "release": "staging",
    "ops": "staging",
    "handover": "staging",
}

#: Tools whose phase differs from their toolset's.
TOOL_PHASE: dict[str, str] = {
    # designed with the architecture (the design -> implementation gate checks them)
    "threat_model_generate": "design",
    "threat_add": "design",
    "threat_update": "design",
    "owasp_asvs_checklist": "design",
    "slo_define": "design",
    # test design starts from the stories' acceptance criteria, before there is code
    "test_plan_generate": "design",
    "test_cases_from_story": "design",
    "acceptance_define": "design",
    "acceptance_remove": "design",
    # UAT happens on staging
    "uat_checklist": "staging",
    # local monitoring and licence checks are part of building the app
    "observability_setup": "implementation",
    "observability_up": "implementation",
    "observability_down": "implementation",
    "license_report": "implementation",
    "version_bump": "implementation",
    # environment databases hold data worth backing up only once there is a staging environment
    "db_backup_env": "staging",
    "db_restore_env": "staging",
    # publishing and hotfixes act on what is released
    "release_publish": "release",
    "release_yank": "release",
    "hotfix_start": "release",
    "hotfix_finish": "release",
}

#: Tools that act on one environment, and the argument naming it. On a protected environment they wait for
#: the release phase.
ENV_ARGS: dict[str, str] = {
    "deploy": "env",
    "rollback": "env",
    "promote": "to_env",
    "env_up": "env",
    "env_down": "env",
    "db_restore_env": "env",
}

PROTECTED_PHASE = "release"


def tool_phase(tool: str, toolset: str, args: Mapping[str, Any], protected_envs: list[str]) -> str:
    """The earliest phase in which this call may run."""
    phase = TOOL_PHASE.get(tool) or TOOLSET_PHASE.get(toolset, "inception")
    arg = ENV_ARGS.get(tool)
    if arg is not None:
        env = args.get(arg, "prod" if arg == "to_env" else None)
        if isinstance(env, str) and env in protected_envs:
            phase = max(phase, PROTECTED_PHASE, key=PHASES.index)
    return phase


def refusal(
    tool: str,
    needed: str,
    project: str,
    current: str,
    *,
    toolset: str = "",
    runnable_in_toolset: list[str] | None = None,
    failing_checks: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """A refused call, as structured data plus the message an agent reads: why, what the project's next gate
    still needs (each failing check with the tool that fixes it), and what the tool's toolset can do now."""
    nxt = PHASES[PHASES.index(current) + 1]
    checks = failing_checks or []
    runnable = runnable_in_toolset or []
    lines = [
        f"{tool} belongs to the {needed} phase, and project {project!r} is in {current}. "
        "Tools that change a project can't run ahead of its phase."
    ]
    if checks:
        lines.append(f"To finish the {current} -> {nxt} gate, fix these checks, then lifecycle_advance:")
        lines += [
            f"- {c['rule']}: {c['description']}" + (f" -> {c['fix']}" if c.get("fix") else "") for c in checks
        ]
    else:
        lines.append(f"The {current} -> {nxt} gate passes: call lifecycle_advance to move on.")
    if toolset:
        if runnable:
            lines.append(f"Tools from {toolset} that can run now: {', '.join(runnable)}.")
        else:
            lines.append(f"No tool from {toolset} that changes the project runs in {current}.")
    lines.append("Read-only tools work in any phase; phase_tools lists everything that can run now.")
    return {
        "refused": tool,
        "reason": "ahead-of-phase",
        "tool_phase": needed,
        "project": project,
        "phase": current,
        "next_gate": {"from": current, "to": nxt, "failing_checks": checks},
        "runnable_now_in_toolset": {"toolset": toolset, "tools": runnable},
        "message": "\n".join(lines),
    }


def allowed_now(tools: list[tuple[str, str, bool]], phase: str, protected_envs: list[str]) -> dict[str, Any]:
    """Which tools that change a project can run in ``phase``, and when the others unlock.

    ``tools`` holds (name, toolset, read_only) for every enabled tool that takes a ``project`` argument."""
    idx = PHASES.index(phase)
    now: dict[str, list[str]] = {}
    later: dict[str, list[str]] = {}
    for name, toolset, read_only in sorted(tools):
        if read_only:
            continue
        need = tool_phase(name, toolset, {}, protected_envs)
        if PHASES.index(need) <= idx:
            now.setdefault(toolset, []).append(name)
        else:
            later.setdefault(need, []).append(name)
    notes = [
        f"{t} on {', '.join(protected_envs)} waits for the {PROTECTED_PHASE} phase"
        for t in ENV_ARGS
        if any(t in names for names in now.values()) and PHASES.index(PROTECTED_PHASE) > idx
    ]
    return {
        "phase": phase,
        "can_run_now": now,
        "unlocks_later": {p: later[p] for p in PHASES if p in later},
        "notes": notes,
        "read_only_tools": "always available",
    }


#: What the agent sees in each phase when the tool list follows the project's phase
#: (``toolsets_follow_phase``). "work" toolsets show every tool that can run in the phase; "reference"
#: toolsets show only their read-only tools (during implementation the agent reads the design but does not
#: edit it). ``core`` is always on, and so is any toolset the agent enables itself with toolsets_enable.
_BUILD = ("backend", "frontend", "database", "quality", "testing", "security", "vcs")
PHASE_TOOLSETS: dict[str, dict[str, tuple[str, ...]]] = {
    "inception": {"work": ("project", "requirements", "planning", "docs"), "reference": ()},
    "requirements": {"work": ("project", "requirements", "planning", "docs"), "reference": ()},
    # the design gate also checks the threat model (security), and test design starts here (testing)
    "design": {
        "work": ("project", "requirements", "planning", "architecture", "ux", "security", "testing", "docs"),
        "reference": (),
    },
    # building: code, migrations, tests and lint; the design is reference (going back is toolsets_enable away)
    "implementation": {
        "work": (
            "project",
            "planning",
            "backend",
            "frontend",
            "database",
            "quality",
            "testing",
            "vcs",
            "docs",
        ),
        "reference": ("architecture", "ux", "security"),
    },
    # the testing -> staging gate checks API tests, the dependency audit, SAST and the migrations
    "testing": {"work": ("project", "planning", *_BUILD, "docs"), "reference": ("architecture",)},
    # the DevOps and release stages: pipelines, images, environments, deploys, UAT, operations, handover
    "staging": {
        "work": (
            "project",
            "testing",
            "security",
            "vcs",
            "cicd",
            "containers",
            "environments",
            "deploy",
            "release",
            "ops",
            "handover",
            "docs",
        ),
        "reference": ("planning", "database"),
    },
    "release": {
        "work": ("project", "environments", "deploy", "release", "ops", "handover", "docs", "governance"),
        "reference": ("testing", "security", "vcs"),
    },
    # fixes and hotfixes: the build tools again, plus releasing and running the app
    "maintenance": {
        "work": (
            "project",
            "backend",
            "frontend",
            "database",
            "testing",
            "vcs",
            "environments",
            "deploy",
            "release",
            "ops",
            "docs",
        ),
        "reference": ("planning", "quality", "security", "architecture"),
    },
}


def visible_tools(phase: str, tools: list[tuple[str, str, bool]], protected_envs: list[str]) -> set[str]:
    """The tools to show in ``phase``: (name, toolset, read_only) for every registered tool in, names out."""
    plan = PHASE_TOOLSETS[phase]
    idx = PHASES.index(phase)
    out = set()
    for name, toolset, read_only in tools:
        if toolset == "core":
            out.add(name)
        elif toolset in plan["work"]:
            if read_only or PHASES.index(tool_phase(name, toolset, {}, protected_envs)) <= idx:
                out.add(name)
        elif toolset in plan["reference"] and read_only:
            out.add(name)
    return out
