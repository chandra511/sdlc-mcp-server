"""Command line: ``sdlc-forge serve | doctor | migrate | version``."""

from __future__ import annotations

import argparse
import asyncio
import hmac
import json
import logging
import sys
from typing import Any

from sdlc_forge import __version__
from sdlc_forge.config import load_settings


def _setup_logging(level: str, log_file: str | None = None) -> None:
    # stdout carries the MCP protocol on stdio; logs go to stderr, or to a rotating file when the server runs
    # in the background (pythonw has no console).
    fmt = "%(asctime)s %(levelname)s %(name)s: %(message)s"
    if log_file:
        from logging.handlers import RotatingFileHandler
        from pathlib import Path

        Path(log_file).expanduser().parent.mkdir(parents=True, exist_ok=True)
        handler: logging.Handler = RotatingFileHandler(
            Path(log_file).expanduser(), maxBytes=5_000_000, backupCount=3, encoding="utf-8"
        )
        handler.setFormatter(logging.Formatter(fmt))
        logging.basicConfig(level=getattr(logging, level, logging.INFO), handlers=[handler])
        return
    logging.basicConfig(level=getattr(logging, level, logging.INFO), stream=sys.stderr, format=fmt)


def _bearer_guard(asgi_app: Any, token: str) -> Any:
    """ASGI middleware that requires ``Authorization: Bearer <token>`` on every HTTP request."""
    expected = f"Bearer {token}".encode()

    async def guarded(scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            headers = dict(scope.get("headers") or [])
            if not hmac.compare_digest(headers.get(b"authorization", b""), expected):
                await send(
                    {
                        "type": "http.response.start",
                        "status": 401,
                        "headers": [(b"content-type", b"application/json"), (b"www-authenticate", b"Bearer")],
                    }
                )
                await send({"type": "http.response.body", "body": b'{"error":"unauthorized"}'})
                return
        await asgi_app(scope, receive, send)

    return guarded


def cmd_serve(args: argparse.Namespace) -> int:
    overrides: dict[str, Any] = {}
    if args.transport:
        overrides["transport"] = args.transport
    if args.workspace:
        overrides["workspace_root"] = args.workspace
    settings = load_settings(args.config, **overrides)
    _setup_logging(settings.log_level, getattr(args, "log_file", None))
    from sdlc_forge.app import build_app

    app = build_app(settings)
    try:
        if settings.transport == "stdio":
            app.server.run("stdio")
        else:
            import uvicorn

            asgi = app.server.streamable_http_app(host=settings.http_host)
            if settings.http_token:
                asgi = _bearer_guard(asgi, settings.http_token)
            else:
                logging.getLogger(__name__).warning(
                    "HTTP transport without SDLC_HTTP_TOKEN: only safe on a single-user machine"
                )
            logging.getLogger(__name__).info(
                "SDLC Forge %s listening on http://%s:%s/mcp",
                __version__,
                settings.http_host,
                settings.http_port,
            )
            uvicorn.run(
                asgi,
                host=settings.http_host,
                port=settings.http_port,
                log_level="warning",
                log_config=None if getattr(args, "log_file", None) else uvicorn.config.LOGGING_CONFIG,
            )
    finally:
        app.db.dispose()
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    settings = load_settings(args.config, **({"workspace_root": args.workspace} if args.workspace else {}))
    _setup_logging("WARNING")
    from mcp import Client

    from sdlc_forge.app import build_app

    app = build_app(settings)

    async def go() -> dict[str, Any]:
        async with Client(app.server) as client:
            res = await client.call_tool("doctor", {"include_optional": True})
            return dict(res.structured_content or {})

    report = asyncio.run(go())
    app.db.dispose()
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"SDLC Forge {report['server_version']} - workspace {report['workspace_root']}")
        for c in report["checks"]:
            mark = "OK  " if c["ok"] else ("MISS" if c["required"] else "opt ")
            print(f"  [{mark}] {c['name']:<15} {c.get('version') or c.get('detail') or ''}")
        db = report["database"]
        print(f"  database revision {db['revision']} (head {db['head']})")
        print(
            "Ready." if report["ok"] else f"Missing required: {', '.join(report['missing_required']) or '-'}"
        )
    return 0 if report["ok"] else 1


def cmd_migrate(args: argparse.Namespace) -> int:
    settings = load_settings(args.config, **({"workspace_root": args.workspace} if args.workspace else {}))
    _setup_logging("INFO")
    from sdlc_forge.db.session import Database

    db = Database(settings.resolved_database_url)
    db.upgrade(args.revision)
    print(f"database at revision {db.current_revision()}")
    db.dispose()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sdlc-forge", description="SDLC Forge MCP server")
    parser.add_argument("--version", action="version", version=f"sdlc-forge {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--config", help="path to sdlc-forge.toml")
        p.add_argument("--workspace", help="override workspace_root")

    p_serve = sub.add_parser("serve", help="run the MCP server")
    common(p_serve)
    p_serve.add_argument("--transport", choices=["stdio", "streamable-http"])
    p_serve.add_argument("--log-file", help="write logs to this file (rotated) instead of stderr")
    p_serve.set_defaults(func=cmd_serve)

    p_doc = sub.add_parser("doctor", help="check host prerequisites")
    common(p_doc)
    p_doc.add_argument("--json", action="store_true")
    p_doc.set_defaults(func=cmd_doctor)

    p_mig = sub.add_parser("migrate", help="apply state-database migrations")
    common(p_mig)
    p_mig.add_argument("revision", nargs="?", default="head")
    p_mig.set_defaults(func=cmd_migrate)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
