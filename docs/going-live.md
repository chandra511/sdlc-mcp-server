# Going live: SDLC Forge as a local service with a self-hosted forge

Everything here is free and open source and runs on one machine: no accounts or subscriptions.

| Piece | What it is | Where |
|---|---|---|
| SDLC Forge | the MCP server, over HTTP with a bearer token | `http://127.0.0.1:8765/mcp` |
| Gitea 1.27 | git remote, issues, pull requests, Actions, container registry | `http://localhost:3000` |
| act_runner 0.6 | runs Gitea Actions jobs in Docker | (no UI) |

Secrets never go into the repository. They live in `~/.sdlc-forge/`:

| File | Used for |
|---|---|
| `forge.env` | Gitea's secret key, internal token and runner registration token (compose variables) |
| `forge-admin.txt` | the Gitea admin login for the web UI |
| `gitea-token` | the API token SDLC Forge uses (`providers.gitea_token_file`) |
| `registry-token` | a package-only token: `docker login localhost:3000` and the CI secret `REGISTRY_TOKEN` |
| `http-token` | the bearer token MCP clients send to SDLC Forge |
| `sdlc-forge.toml` | the service's configuration |
| `logs/service.log` | the service's log (rotated) |

## 1. Start the forge

Requires Docker (Docker Desktop on Windows).

```powershell
.venv\Scripts\python scripts\forge-setup.py
```

The script creates the secrets, starts `deploy/local/compose.yaml` (both containers restart with Docker), creates
the admin user, an API token and a registry token, and logs Docker in to the registry. Re-running it is safe.

Design notes:
- Gitea listens on `127.0.0.1` only. Its public URL is `http://localhost:3000`, and the runner and its job
  containers use the Docker host network, so clone URLs, links and image names are the same on this machine and
  in CI.
- Jobs run in `ghcr.io/catthehacker/ubuntu:act-24.04`, an open-source image close to GitHub's runners (Docker
  CLI, Node, Python). The Docker socket is mounted into job containers so CI can build images; only run
  workflows from repositories you trust.
- Registration is disabled and signing in is required to view anything.

## 2. Use it from SDLC Forge

```toml
[providers]
vcs_host = "gitea"
tracker = "gitea"
gitea_url = "http://localhost:3000"
gitea_token_file = "~/.sdlc-forge/gitea-token"
```

| Step | Tool |
|---|---|
| create the repository and set `origin` (and the CI registry secrets) | `forge_repo_create` |
| push (token passed through the environment, never stored in `.git/config`) | `git_push` |
| pipeline for Gitea Actions (`.gitea/workflows/ci.yml`) | `ci_generate provider="gitea-actions"` |
| pull requests and recent CI runs | `pr_create`, `pr_status` |
| issues: push stories/defects, pull state changes and comments | `tracker_link`, `tracker_push`, `tracker_pull` |
| images to the Gitea registry | `image_build registry="localhost:3000/forge-admin"`, `image_push` |

Every write to Gitea needs the user's confirmation, as it does for GitHub.

The Gitea pipeline is the GitHub Actions pipeline with these changes:
- images go to the Gitea registry on the same host;
- gitleaks runs as a binary;
- artifacts use `upload-artifact@v3`;
- production deploys run only from a manual run on `main` (Actions -> CI/CD -> Run workflow), because Gitea has
  no protected environments.

## 3. Run SDLC Forge as a service

Windows (Task Scheduler, no admin rights needed):

```powershell
.venv\Scripts\python scripts\service.py install    # config, token, task; starts it
.venv\Scripts\python scripts\service.py status     # task state, endpoint, tool count with the token
.venv\Scripts\python scripts\service.py restart    # after editing ~/.sdlc-forge/sdlc-forge.toml
.venv\Scripts\python scripts\service.py uninstall  # removes the task, keeps data
```

The task starts at logon, restarts within a minute if the server stops, and runs `pythonw -m sdlc_forge serve`
with the HTTP transport on `127.0.0.1:8765`. Every request needs `Authorization: Bearer <http-token>`.

Linux (systemd user service), the equivalent:

```ini
# ~/.config/systemd/user/sdlc-forge.service
[Unit]
Description=SDLC Forge MCP server
After=network-online.target docker.service

[Service]
ExecStart=%h/sdlc-mcp-server/.venv/bin/python -m sdlc_forge serve --config %h/.sdlc-forge/sdlc-forge.toml --log-file %h/.sdlc-forge/logs/service.log
Restart=always
RestartSec=10

[Install]
WantedBy=default.target
```

```bash
systemctl --user daemon-reload && systemctl --user enable --now sdlc-forge
loginctl enable-linger "$USER"   # keep it running without an open session
```

## 4. Connect an MCP client

```powershell
.venv\Scripts\python scripts\service.py mcp-json D:\path\to\your\projects
```

This writes a project-scoped `.mcp.json` with the endpoint and token. Clients that support project-scoped
servers ask you to approve `sdlc-forge` the first time they load that folder. Keep the file out of git (it
holds the token). Any other client connects over Streamable HTTP to `http://127.0.0.1:8765/mcp` with the
header `Authorization: Bearer <token>`.

## Reaching it from other machines

Out of the box both services listen on localhost only. To serve a team, put them behind a reverse proxy with TLS
(for example Caddy), set `http_host = "0.0.0.0"` (SDLC Forge then refuses to start without a token), and change
Gitea's `ROOT_URL` to its public name.
