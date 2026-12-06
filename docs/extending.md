# Extending SDLC Forge

SDLC Forge has five extension points. Each is a small Python interface with a registry, and each one comes
with tests you can copy from. This page covers all five, and the rules every extension must keep.

| To add | Implement | Register in | Example to copy | Tests to copy |
|---|---|---|---|---|
| a backend framework | `BackendPack` (`services/packs/base.py`) | `packs.BACKEND_PACKS` | `packs/django.py` (Python), `packs/express.py` (Node) | `tests/integration/test_stack_django.py`, `test_stack_express.py` |
| a frontend framework | `FrontendPack` (`services/packs/frontend_base.py`) | `packs.FRONTEND_PACKS` | `packs/nextjs.py` | `tests/integration/test_stack_nextjs.py` |
| a deploy target | `Provider` (`services/providers.py`) | `providers.PROVIDERS` and `provider_class()` | `knative.py` (Kubernetes), `cloud.py` + `gcp_cloudrun.py` (a CLI) | `test_phase9_providers.py`, `test_phase9_cloud_providers.py` |
| an issue tracker | `TrackerAdapter` (`services/tracker.py`) | `tracker._adapters()` | `tracker_gitea.py` (REST), `tracker_github.py` (CLI) | `test_phase10_gitea.py`, `test_phase9_tracker.py` |
| tools | a `register(app)` function | `app.build_app` | any module in `tools/` | `tests/integration/test_mcp_server.py` |

Backend and frontend packs have their own guide: [stack-packs.md](stack-packs.md). The sections below cover
the other three.

## Rules every extension keeps

These are what make it safe to let an AI client drive the tools. Review checks them.

- **Processes go through `app.runner`.** Never use `subprocess` directly. The runner takes argv lists only,
  never a shell. It allows only listed executables, keeps `cwd` inside the workspace, passes a minimal
  environment, kills the process tree on timeout, and redacts and saves the output. A new executable needs a
  `CommandRule` in `core/runner.py` (`DEFAULT_RULES`). Users can also allow one with
  `runner.extra_allowed_executables`.
  - Deny flags that run code, print secrets or turn off TLS checks. Examples: `node -e`, `aws --debug`,
    `gcloud auth print-access-token`.
  - Put subcommands that change something under `confirm=...`.
- **Writes need the user's confirmation.** Anything that changes something outside the workspace calls
  `app.confirm` (`core/confirm.py`): pushing, deploying to a protected environment, creating an issue,
  applying cluster manifests, deleting.
  - The first call returns `{"status": "confirmation_required", "confirm_token": ...}` and a summary. The
    second call carries the token.
  - A token is single-use, bound to the exact arguments, and expires.
  - The runner enforces the same rule for subcommands marked `confirm`.
- **Secrets stay in the vault.**
  - Read secrets with `app.vault` and pass them to processes on stdin or in an env file under `.sdlc/`.
  - Never put a secret in argv, a URL or a log line.
  - `core/redact.py` scrubs output as a second line of defence, not the first.
- **Text from outside is data.** Files, command output, issue bodies and web pages never become
  instructions. Return them as data.
- **Each external system has exactly one configured address.** The Gitea client, for example, talks only to
  `providers.gitea_url`. Do not follow URLs found in responses.
- **Don't add a framework or platform switch in shared code.**
  - Shared services call the interface: `be.pack(project)`, `packs.frontend_pack(project)`,
    `providers.get(...)`.
  - If shared code needs something new from every implementation, add it to the interface with a default.
    Examples: `metrics_rel` and `strategies`.

## Deploy providers

A provider runs one project environment on one kind of target. `env_create(provider=...)` records the
provider, a `env_<provider>_configure` tool stores its settings in `env.config[<key>]`, and from then on
`deploy`, `promote`, `rollback`, `env_health`, `env_logs`, `env_down`, `db_backup_env`, `db_restore_env` and
`dr_drill` call the provider through `providers.get(...)`.

### The contract

```python
class Provider:
    name = "my-target"
    strategies: tuple[str, ...] = ("recreate",)   # the strategies deploy really performs; first = fallback

    async def check(self) -> dict          # reachable, configured, tools present; raise SDLCError if not
    async def ship(self, images) -> dict   # get the locally built images to the target (push, load, copy)
    async def up(self, version) -> dict    # migrate, start `version`, wait until healthy; {"ok": bool, ...}
    async def status(self) -> list[dict]   # one row per service/pod/revision
    async def logs(self, service, lines) -> list[str]
    async def down(self, *, remove_volumes) -> dict
    async def backup(self, *, start_db=False) -> dict   # a pg_dump file under .sdlc/backups (_backup_path)
    async def restore(self, src) -> dict

    async def finalize(self, version) -> dict   # optional: after the smoke test (e.g. promote a canary)
    async def revert(self, version) -> dict     # optional: automatic rollback; default up(previous)
```

What `deploy` does with it (`services/deploy.py`):
1. `check`.
2. Build the images once, on this machine.
3. `ship`.
4. A safety `backup` when the environment already runs.
5. `up`.
6. The smoke test.
7. `finalize`.
8. If any step fails, `revert` to the last healthy version, which is recorded in the deployment history.

Promotions pass the exact image ids the source environment tested.

### Strategies

`strategies` must describe what `up` really does, because two things read it:
- `cd_strategy_set` tells the user whether the chosen strategy is carried out.
- The deployment record stores the strategy that was actually used.

Use these names:
- **recreate:** stop, then start.
- **rolling:** replace instances gradually.
- **blue-green:** start the new version beside the old one and switch traffic once it is healthy. Rollback
  switches back.
- **canary:** a share of traffic first, judged by metrics, then all of it.

A revision-based platform (Knative, Cloud Run, Container Apps) is blue-green, whatever was requested.

### Steps for a new provider

1. **The provider class.** Write `services/<target>.py` with the class and a `<target>_config(env)` reader
   that raises a clear `SDLCError` naming the configure tool. Reuse what fits:
   - `cloud.CloudProvider` for a CLI-driven platform: config, CLI calls, temporary spec files, values and
     images.
   - `k8s.K8sProvider` for anything on Kubernetes.
2. **Registration.** Add the name to `PROVIDERS` and a branch to `providers.provider_class()`. Also add it to
   the provider `Literal` of `env_create` in `tools/operations.py`.
3. **The configure tool.** Add `env_<target>_configure` in `tools/operations.py`. It validates the
   settings, stores them in `env.config`, and runs `check` unless `check=False`.
4. **The CLI.** Give it a `CommandRule` in `core/runner.py`:
   - mutating subcommands under `confirm`;
   - debug, endpoint-override and TLS-off flags denied;
   - token-printing and identity-admin subcommands denied.
5. **Monitoring.** If the stack can run next to the target, add it to `monitoring.SUPPORTED` and give it a
   branch in `backend_job` and `uptime_targets`. Otherwise add an entry to `_PLATFORM_MONITORING`, so the
   user is told which platform monitoring to use.
6. **Tests.** Write the contract tests against a stub CLI. `tests/integration/fakecloud.py` shows how: it
   puts stand-ins for `aws`, `az`, `gcloud` and `docker` on PATH. These stand-ins keep state in a file and
   answer with the real CLIs' JSON shapes, so the runner rules are exercised too. Add a live test behind
   `SDLC_SLOW_TESTS=1` that skips when the target is not reachable.
7. **Docs.** Document the provider in the README's Deploy providers section: what a deploy creates,
   rollback, backups, and the runner rules.

## Tracker adapters

`tracker_link`, `tracker_push`, `tracker_pull`, `tracker_comments` and `tracker_status` sync stories and
defects with an external tracker. The sync logic in `services/tracker.py` handles a lot for every adapter:
- mapping stories and defects to issues;
- labels, and adopting issues left by an interrupted push;
- fingerprints, so unchanged items are not rewritten;
- closing as completed or as not planned;
- pulling state and comments back.

An adapter only speaks to one tracker:

```python
class MyAdapter(TrackerAdapter):
    name = "mytracker"            # the value of providers.tracker

    @staticmethod
    def validate_target(target: str) -> str        # "owner/repo", a project key, ...
    async def check(self) -> dict                    # {"target": ..., "url": ...}
    async def labels(self) -> set[str]
    async def create_label(self, name, color, description) -> None
    async def list_managed(self) -> list[RemoteIssue]   # issues carrying the sdlc-forge label
    async def create(self, draft: IssueDraft) -> RemoteIssue
    async def update(self, ref, draft, remove_labels) -> None
    async def set_state(self, ref, *, closed: bool, reason: str) -> None   # reason: "completed" / "not_planned"
    async def fetch(self, ref) -> RemoteIssue
```

The adapter's methods run only after the sync's confirmation step has already passed. Even so, a REST
adapter should make its client refuse writes unless the caller says they were confirmed: `gitea.request`
does this. If the tracker lacks a concept, map it the way `GiteaAdapter` maps "closed as not planned": a
`not-planned` label. Register the class in `tracker._adapters()`.

## Tools and toolsets

A tool module has a `register(app)` function. `build_app` calls it.

```python
def register(app: App) -> None:
    ts = app.toolsets

    @ts.tool("ops", title="Show the thing", read_only=True, idempotent=True)
    def thing_show(project: str, limit: int = 20) -> dict[str, Any]:
        """One paragraph the model reads to decide when to call this tool: what it does, what it returns,
        what needs confirmation."""
        with app.db.session() as s:
            ...
```

- **Toolset:** every tool belongs to one toolset from `core/toolsets.py` (`CATALOG`). Add a new toolset
  there, with a one-line description. If it belongs to a stage of the work, add it to the matching
  `PROFILES` entry too.
- **Annotations:** set them honestly. `read_only` for tools that change nothing, `destructive` for deletes
  and overwrites, `idempotent` when a repeat call changes nothing more. `open_world=True` for tools that
  reach outside this machine.
- **Arguments:** use `Literal[...]` for fixed choices and plain types for the rest. The schema the client
  sees comes from the signature.
- **Results:** return plain data and keep it small. Put long output in a run log (`run_log`) and return its
  id.
- **Errors:** raise `SDLCError` (or a subclass) with a message that says what to do next. It reaches the
  client as a tool error, not a crash.

### Tool count and profiles

All toolsets together expose 238 tools. Some clients show every tool to the model, and a long list costs
context and makes tool choice harder. **Profiles** load one stage's toolsets:

| Profile | Toolsets (plus `core`) | Tools |
|---|---|---|
| `@plan` | project, requirements, planning, architecture, docs, governance, tracker | 87 |
| `@build` | project, architecture, backend, frontend, database, quality, testing, security, vcs, cicd, tracker | 131 |
| `@operate` | project, containers, environments, deploy, release, ops, security, vcs, cicd, docs, handover, governance | 129 |
| `@all` | everything | 238 |

Set a profile in the server's `toolsets` setting (`toolsets = ["@build"]`, or `SDLC_TOOLSETS=@build`).
Mix profiles and toolset names freely (`["@plan", "containers"]`). While connected, `toolsets_enable` and
`toolsets_disable` accept profiles too, and the client is told that the tool list changed. Clients with
deferred tool loading (clients that search tools on demand) can simply use `@all`.

## Checks before you open a pull request

```powershell
.venv\Scripts\ruff check src tests scripts
.venv\Scripts\ruff format --check src tests scripts
.venv\Scripts\mypy src
.venv\Scripts\python -m pytest -q
```

Then run the live tests your change touches. They need Docker, and some need a Kubernetes context or the
local Gitea:

```powershell
$env:SDLC_SLOW_TESTS = "1"; .venv\Scripts\python -m pytest -q tests/integration/test_stack_express.py
```

mypy runs in strict mode. Fast tests must not need the network or credentials: use the stubs and fakes
shown above. A few existing fast tests expect Docker Engine to be running, because a provider's `check`
runs before the validation they test; don't add new ones that do.
