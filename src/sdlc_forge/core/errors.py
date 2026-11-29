"""Error types. All subclass the SDK's ``ToolError`` so the message reaches the client
as a tool error (``isError: true``) instead of an opaque crash."""

from __future__ import annotations

from mcp.server.mcpserver.exceptions import ToolError


class SDLCError(ToolError):
    """Base class for expected, user-facing failures."""


class WorkspaceError(SDLCError):
    """A path is invalid or escapes the workspace."""


class PolicyError(SDLCError):
    """An action is not allowed by the server's policy."""


class CommandNotAllowedError(PolicyError):
    """A command is not on the runner allowlist."""


class ConfirmationError(SDLCError):
    """A confirmation token is missing, expired, reused, or does not match."""


class ToolsetError(SDLCError):
    """An unknown toolset was requested."""
