"""Platform capabilities for filesystem tests.

A test that needs a privilege this machine lacks (symbolic links, junctions) skips locally. With
``WEBMIND_REQUIRE_PLATFORM_TESTS=1`` (set in CI) it fails instead, so important coverage cannot disappear silently."""

from __future__ import annotations

import os
import shutil
import subprocess  # noqa: S404
from pathlib import Path

import pytest

STRICT = os.environ.get("WEBMIND_REQUIRE_PLATFORM_TESTS") == "1"
CMD = shutil.which("cmd") or "cmd"


def unavailable(why: str) -> None:
    if STRICT:
        pytest.fail(f"required platform capability is missing: {why}")
    pytest.skip(why)


def symlink(link: Path, target: Path) -> None:
    try:
        os.symlink(target, link, target_is_directory=target.is_dir())
    except (OSError, NotImplementedError):
        unavailable("this account cannot create symbolic links")


def junction(link: Path, target: Path) -> None:
    done = subprocess.run(  # noqa: S603
        [CMD, "/c", "mklink", "/J", str(link), str(target)], capture_output=True, text=True, check=False
    )
    if done.returncode != 0:
        unavailable("cannot create a junction here")
