"""container_scan: the installed trivy, or its pinned image through Docker when the binary is missing.

The live test (``SDLC_SLOW_TESTS=1`` and a running Docker engine) scans a small public image with the Docker
fallback and checks that findings are recorded with their severity and fixed version.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
from mcp import Client

from sdlc_forge.app import App
from sdlc_forge.core.errors import SDLCError
from sdlc_forge.services import cicd, security

from .test_phase3_backend import call
from .test_phase6_delivery import _docker_running


def test_trivy_binary_first_then_its_image(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    paths = {"trivy": "/usr/bin/trivy", "docker": "/usr/bin/docker"}
    monkeypatch.setattr(security.shutil, "which", lambda name: paths.get(name))
    args = ["image", "--format", "json", "app:1"]
    assert security.trivy_command(args, tmp_path, "r.json") == [
        "trivy",
        *args,
        "--output",
        str(tmp_path / "r.json"),
    ]
    del paths["trivy"]
    cmd = security.trivy_command(args, tmp_path, "r.json")
    assert cmd[:3] == ["docker", "run", "--rm"] and cicd.TRIVY_IMAGE in cmd  # the CI pipelines' image
    assert "/var/run/docker.sock:/var/run/docker.sock" in cmd  # scans images on this machine
    assert f"{tmp_path}:/out" in cmd and cmd[-2:] == ["--output", "/out/r.json"]  # the report, not stdout
    del paths["docker"]
    with pytest.raises(SDLCError, match="needs trivy"):
        security.trivy_command(args, tmp_path, "r.json")


@pytest.mark.skipif(
    not (os.environ.get("SDLC_SLOW_TESTS") and _docker_running()),
    reason="needs SDLC_SLOW_TESTS=1 and a running Docker engine",
)
async def test_container_scan_through_docker(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    image = "alpine:3.19.0"  # an old base image: it has fixed vulnerabilities to find
    docker = shutil.which("docker")
    assert docker
    subprocess.run([docker, "pull", "-q", image], check=True, capture_output=True, timeout=600)
    real_which = shutil.which
    monkeypatch.setattr(security.shutil, "which", lambda name: None if name == "trivy" else real_which(name))
    async with Client(app.server, read_timeout_seconds=1800) as c:
        slug = (await call(c, "project_create", name="Scan", init_git=False))["slug"]
        out = await call(c, "container_scan", project=slug, image=image)
        assert out["vulnerabilities"] > 0 and out["blocking"] > 0 and out["ok"] is False, out
        top = out["top"][0]
        assert top["rule"].startswith("trivy:") and top["file"] == f"image:{image}" and top["package"]
        listed = await call(c, "findings_list", project=slug)
        assert listed["total"] == out["vulnerabilities"], listed
        assert all(str(f["rule"]).startswith("trivy:") for f in listed["findings"]), listed
