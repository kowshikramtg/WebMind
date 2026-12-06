"""A controlled local helpdesk API for tests (stdlib only): API-key auth, cursor pagination, `queue` and
`updated_since` filters, ticket detail, deletions, request log and failure injection."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

API_KEY = "hd-key-8c41f0a9d2"


def ticket(i: int, **extra: object) -> dict:
    return {
        "id": f"T-{i}",
        "subject": f"Ticket {i}: printer problem" if i % 2 else f"Ticket {i}: VPN access",
        "description": f"Description of ticket {i}.",
        "status": "open",
        "queue": "it" if i % 2 else "hr",
        "requester": f"user{i}@example.com",
        "watchers": [],
        "comments": [f"First comment on {i}"],
        "updated_at": f"2026-03-{i:02d}T10:00:00Z",
        "url": f"https://helpdesk.example.com/tickets/T-{i}",
        **extra,
    }


class Provider:
    def __init__(self) -> None:
        self.tickets: list[dict] = [ticket(i) for i in range(1, 8)]
        self.page_size = 3
        self.fail = False
        self.requests: list[tuple[str, dict[str, str]]] = []
        provider = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                return

            def _send(self, status: int, body: object) -> None:
                raw = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:  # noqa: N802
                url = urlsplit(self.path)
                query = parse_qs(url.query)
                provider.requests.append((self.path, {k.lower(): v for k, v in self.headers.items()}))
                if provider.fail:
                    return self._send(503, {"error": "unavailable"})
                if self.headers.get("X-Api-Key") != API_KEY:
                    return self._send(401, {"error": "bad key"})
                if url.path == "/api/tickets":
                    items = list(provider.tickets)
                    if "queue" in query:
                        items = [t for t in items if t["queue"] in query["queue"]]
                    if "updated_since" in query:
                        items = [t for t in items if t["updated_at"] >= query["updated_since"][0]]
                    size = min(int(query.get("limit", ["50"])[0]), provider.page_size)
                    start = int(query.get("page_token", ["0"])[0])
                    more = start + size < len(items)
                    return self._send(
                        200,
                        {
                            "tickets": items[start : start + size],
                            "next_page_token": str(start + size) if more else None,
                        },
                    )
                if url.path.startswith("/api/tickets/"):
                    wanted = url.path.removeprefix("/api/tickets/")
                    for t in provider.tickets:
                        if t["id"] == wanted:
                            return self._send(200, t)
                self._send(404, {"error": "no such ticket"})

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> Provider:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()

    @contextmanager
    def down(self) -> Iterator[None]:
        """Make the provider answer HTTP 503 inside the ``with`` block."""
        self.fail = True
        try:
            yield
        finally:
            self.fail = False
