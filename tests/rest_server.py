"""A controlled local REST API for connector tests: auth, every pagination style, OAuth tokens, redirects, fault
injection (status codes, delays, malformed bodies) and a log of every request received."""

from __future__ import annotations

import json
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit


@dataclass
class Req:
    method: str
    path: str
    query: dict[str, list[str]]
    headers: dict[str, str]
    body: bytes = b""

    def q(self, name: str, default: str | None = None) -> str | None:
        values = self.query.get(name)
        return values[0] if values else default


def record(i: int, **extra: Any) -> dict[str, Any]:
    return {
        "id": i,
        "title": f"Article {i}",
        "body": f"Body of article {i}.",
        "team": "support" if (i if isinstance(i, int) else 1) % 2 else "hr",
        "readers": [],
        "updated_at": f"2026-12-01T{10 + ((i if isinstance(i, int) else 0) % 10):02d}:00:00Z",
        **extra,
    }


@dataclass
class Api:
    """Behaviour of the server; mutate between requests/syncs. ``records`` are served under /v1/items."""

    records: list[dict[str, Any]] = field(default_factory=lambda: [record(i) for i in range(1, 8)])
    mode: str = "page"  # page | offset | cursor | link | linkbody | none | ignore (ignores paging params)
    page_size: int = 3
    auth: str | None = (
        None  # None | bearer:<token> | key:<header>:<value> | keyq:<param>:<value> | basic:<u>:<p> | oauth
    )
    faults: deque = field(default_factory=deque)  # (status, headers, body) consumed by the next /v1/items requests
    delay: float = 0.0
    raw_body: bytes | None = None  # served instead of JSON (malformed responses)
    content_type: str = "application/json"
    other_server: str = ""  # for /redirect-other
    log: list[Req] = field(default_factory=list)
    tokens: dict[str, float] = field(default_factory=dict)
    token_requests: int = 0
    token_fail: bool = False
    token_ttl: int = 3600
    wrap: str = "data"  # key holding the list in the body ('' = bare list)
    lock: threading.Lock = field(default_factory=threading.Lock)

    # -- helpers --------------------------------------------------------------------------------------------
    def authorized(self, req: Req) -> bool:
        a = self.auth
        if a is None:
            return True
        kind, _, rest = a.partition(":")
        h = req.headers
        if kind == "bearer":
            return h.get("authorization") == f"Bearer {rest}"
        if kind == "key":
            name, _, value = rest.partition(":")
            return h.get(name.lower()) == value
        if kind == "keyq":
            name, _, value = rest.partition(":")
            return req.q(name) == value
        if kind == "basic":
            import base64

            user, _, pw = rest.partition(":")
            return h.get("authorization") == "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()
        if kind == "oauth":
            token = h.get("authorization", "").removeprefix("Bearer ")
            return self.tokens.get(token, 0) > time.time()
        return False

    def visible(self, req: Req) -> list[dict[str, Any]]:
        items = list(self.records)
        since = req.q("updated_since")
        if since:
            items = [r for r in items if r["updated_at"] >= since]
        return items

    def body_for(self, items: list[dict[str, Any]], extra: dict[str, Any] | None = None) -> Any:
        if not self.wrap:
            return items
        return {self.wrap: items, **(extra or {})}

    def list_response(self, req: Req, base: str) -> tuple[int, dict[str, str], Any]:
        items = self.visible(req)
        size = int(req.q("per_page") or req.q("limit") or self.page_size)
        headers: dict[str, str] = {}
        if self.mode == "none":
            return 200, headers, self.body_for(items)
        if self.mode == "ignore":  # a broken API that ignores the paging parameters
            return 200, headers, self.body_for(items[:size])
        if self.mode == "page":
            page = int(req.q("page", "1") or 1)
            return 200, headers, self.body_for(items[(page - 1) * size : page * size], {"total": len(items)})
        if self.mode == "offset":
            off = int(req.q("offset", "0") or 0)
            return 200, headers, self.body_for(items[off : off + size], {"total": len(items)})
        if self.mode == "cursor":
            start = int(req.q("cursor", "0") or 0)
            nxt = start + size
            more = nxt < len(items)
            return 200, headers, self.body_for(items[start:nxt], {"next": str(nxt) if more else None})
        if self.mode == "cursor_loop":  # always returns the same cursor
            return 200, headers, self.body_for(items[:size], {"next": "stuck"})
        page = int(req.q("page", "1") or 1)
        chunk = items[(page - 1) * size : page * size]
        more = page * size < len(items)
        next_url = f"{base}/v1/items?page={page + 1}" + (
            f"&updated_since={req.q('updated_since')}" if req.q("updated_since") else ""
        )
        if self.mode == "link":
            if more:
                headers["Link"] = f'<{next_url}>; rel="next", <{base}/v1/items?page=1>; rel="first"'
            return 200, headers, self.body_for(chunk)
        if self.mode == "linkbody":
            return 200, headers, self.body_for(chunk, {"links": {"next": next_url if more else None}})
        if self.mode == "link_other":  # points at another host
            headers["Link"] = f'<{self.other_server}/v1/items?page=2>; rel="next"'
            return 200, headers, self.body_for(chunk)
        if self.mode == "link_private":  # points at the metadata service
            headers["Link"] = '<http://169.254.169.254/latest/meta-data>; rel="next"'
            return 200, headers, self.body_for(chunk)
        return 500, headers, {"error": "unknown mode"}


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:  # clients that time out reset the socket
        return


def make_handler(api: Api) -> type[BaseHTTPRequestHandler]:
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a: Any) -> None:  # silence
            return

        def _reply(self, status: int, headers: dict[str, str], body: Any, ctype: str | None = None) -> None:
            raw = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", ctype or api.content_type)
            self.send_header("Content-Length", str(len(raw)))
            for k, v in headers.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def _handle(self) -> None:
            u = urlsplit(self.path)
            length = int(self.headers.get("Content-Length") or 0)
            req = Req(
                self.command,
                u.path,
                parse_qs(u.query),
                {k.lower(): v for k, v in self.headers.items()},
                self.rfile.read(length) if length else b"",
            )
            with api.lock:
                api.log.append(req)
            base = f"http://{self.headers.get('Host')}"
            if u.path == "/oauth/token":
                form = parse_qs(req.body.decode())
                api.token_requests += 1
                basic_ok = req.headers.get("authorization", "").startswith("Basic ")
                if api.token_fail or not (basic_ok or form.get("client_secret") == ["s3cret-client"]):
                    return self._reply(401, {}, {"error": "invalid_client"})
                token = f"tok-{api.token_requests}"
                api.tokens[token] = time.time() + api.token_ttl
                return self._reply(
                    200, {}, {"access_token": token, "token_type": "Bearer", "expires_in": api.token_ttl}
                )
            if u.path == "/redirect-same":
                return self._reply(302, {"Location": "/v1/items"}, b"")
            if u.path == "/redirect-other":
                return self._reply(302, {"Location": f"{api.other_server}/v1/items"}, b"")
            if u.path == "/redirect-loop":
                return self._reply(302, {"Location": "/redirect-loop"}, b"")
            if not u.path.startswith("/v1/items"):
                return self._reply(404, {}, {"error": "not found"})
            if not api.authorized(req):
                return self._reply(401, {}, {"error": "unauthorized"})
            if api.delay:
                time.sleep(api.delay)
            if u.path == "/v1/items" or u.path == "/v1/items/":
                if api.faults:
                    status, headers, body = api.faults.popleft()
                    return self._reply(status, headers, body if body is not None else {"error": "fault"})
                if api.raw_body is not None:
                    return self._reply(200, {}, api.raw_body)
                status, headers, body = api.list_response(req, base)
                return self._reply(status, headers, body)
            key = u.path.removeprefix("/v1/items/")
            for r in api.records:
                if str(r["id"]) == key:
                    return self._reply(200, {}, r)
            return self._reply(404, {}, {"error": "no such item"})

        do_GET = do_POST = _handle  # noqa: N815

    return H


class ApiServer:
    def __init__(self, api: Api | None = None) -> None:
        self.api = api or Api()
        self._server = _Server(("127.0.0.1", 0), make_handler(self.api))
        self.port = self._server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> ApiServer:
        self._thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)
