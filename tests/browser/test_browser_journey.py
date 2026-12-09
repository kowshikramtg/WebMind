"""The shipped widget in a real browser against a live WebMind server.

Starts WebMind (demo content, a deliberately slow streaming model) on a free port, serves host pages that embed
``/v1/widget.js`` for four visitors, and runs ``sdk/react/e2e/journey.mjs`` (headless Chrome over the DevTools
Protocol). The script checks what is rendered: streaming, citations, search, history, Stop, an anonymous visitor,
another user, and a user who lost access.

Needs Node >= 22 and Chrome/Edge. Without them it skips locally; with ``WEBMIND_REQUIRE_BROWSER=1`` (CI) it fails.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import socket
import subprocess  # noqa: S404
import threading
import time
import urllib.request
from pathlib import Path

import pytest
from fastapi.responses import HTMLResponse, JSONResponse

from tests.conftest import JWT_SECRET, demo_config_dict
from tests.integration.test_orchestration_engines import ScriptedLLM
from webmind.api.app import create_app
from webmind.core.config import config_from_dict
from webmind.runtime import WebMindRuntime
from webmind.security.identity import issue_token

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "sdk" / "react" / "e2e" / "journey.mjs"
STRICT = os.environ.get("WEBMIND_REQUIRE_BROWSER") == "1"

PAGES = {  # path -> (token url or None)
    "alice": ("/token/alice", None),
    "bob": ("/token/bob", None),
    "anon": (None, None),
    "alice-demoted": ("/token/alice-demoted", None),
}
TOKENS = {
    "alice": dict(user_id="alice", roles=["employee"]),
    "bob": dict(user_id="bob", roles=["employee"]),
    "alice-demoted": dict(user_id="alice", roles=["public"]),  # the same person after losing the staff role
}


class SlowLLM(ScriptedLLM):
    """Streams its answer in pieces so a browser can watch it grow and press Stop."""

    async def stream(self, messages, *, temperature=None, max_tokens=None):
        for piece in ("Full-time staff ", "accrue 26 days ", "of annual leave ", "per year ", "[1]."):
            await asyncio.sleep(0.45)
            yield piece


def host_page(token_url: str | None) -> str:
    attr = f' data-token-url="{token_url}"' if token_url else ""
    return (
        "<!doctype html><html><head><meta charset='utf-8'><title>Host</title></head><body>"
        f"<h1>Host application</h1><script src='/v1/widget.js' data-open='true'{attr} defer></script></body></html>"
    )


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def node_ok() -> str | None:
    node = shutil.which("node")
    if not node:
        return None
    major = subprocess.run([node, "--version"], capture_output=True, text=True, check=False).stdout.strip()  # noqa: S603
    return node if major.startswith("v") and int(major[1:].split(".")[0]) >= 22 else None


@pytest.fixture
def live_server(demo_dir):
    import uvicorn

    port = free_port()
    holder: dict = {}

    async def serve() -> None:
        cfg = config_from_dict(demo_config_dict(demo_dir), base_dir=demo_dir)
        plan = {
            "intent": "document_qa",
            "calls": [{"tool": "search_documents", "arguments": {"query": "leave policy staff"}}],
        }
        rt = WebMindRuntime(cfg, llm=SlowLLM(plan=plan))
        await rt.initialize()
        await rt.sync()
        app = create_app(runtime=rt)

        @app.get("/p/{who}", include_in_schema=False)
        async def page(who: str):
            return HTMLResponse(host_page(PAGES[who][0]))

        @app.get("/token/{who}", include_in_schema=False)
        async def token(who: str):
            return JSONResponse({"token": issue_token(JWT_SECRET, **TOKENS[who])})

        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
        holder["server"] = server
        await server.serve()
        await rt.close()

    thread = threading.Thread(target=lambda: asyncio.run(serve()), daemon=True)
    thread.start()
    deadline = time.time() + 60
    while time.time() < deadline:
        try:
            if urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/health", timeout=1).status == 200:  # noqa: S310
                break
        except OSError:
            time.sleep(0.3)
    else:
        pytest.fail("the live server did not start")
    yield f"http://127.0.0.1:{port}"
    holder["server"].should_exit = True
    thread.join(timeout=20)


def test_widget_journey_in_a_real_browser(live_server, tmp_path):
    node = node_ok()
    if node is None:
        (pytest.fail if STRICT else pytest.skip)("Node >= 22 is required for the browser journey")
    shots = tmp_path / "shots"
    proc = subprocess.run(  # noqa: S603
        [node, str(SCRIPT), "--base", live_server, "--out", str(shots), "--timeout", "60"],
        capture_output=True,
        text=True,
        timeout=420,
        check=False,
    )
    print(proc.stdout)
    if proc.returncode == 3:
        (pytest.fail if STRICT else pytest.skip)("no Chrome or Edge found (set CHROME_PATH)")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "FAIL" not in proc.stdout
    assert any(shots.glob("*.png"))
