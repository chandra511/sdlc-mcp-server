"""Jinja2 rendering of packaged templates (``sdlc_forge/templates``)."""

from __future__ import annotations

from typing import Any

from jinja2 import Environment, PackageLoader, StrictUndefined, select_autoescape


def _md_cell(value: Any) -> str:
    """Make a value safe inside a Markdown table cell."""
    text = "" if value is None else str(value)
    return text.replace("|", "\\|").replace("\r", " ").replace("\n", "<br>")


def _mermaid_text(value: Any) -> str:
    return str(value or "").replace(":", " -").replace("#", "").replace(";", ",").replace("\n", " ")


_env = Environment(
    loader=PackageLoader("sdlc_forge", "templates"),
    autoescape=select_autoescape(enabled_extensions=("html",), default_for_string=False),
    undefined=StrictUndefined,
    trim_blocks=True,
    lstrip_blocks=True,
    keep_trailing_newline=True,
)
_env.filters["cell"] = _md_cell
_env.filters["mermaid"] = _mermaid_text


def render(template: str, /, **context: Any) -> str:
    return _env.get_template(template).render(**context)
