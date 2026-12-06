"""A small read-only REST API to try the WebMind REST connector without any external service (standard library only).

    python examples/rest-api/mock_api.py            # serves http://127.0.0.1:8099

Behaves like a typical SaaS knowledge-base API:
  - Authorization: Bearer <MOCK_API_TOKEN> (default: demo-token-change-me)
  - GET /v1/articles?limit=&cursor=&updated_since=   -> {"data": [...], "next_cursor": "..." | null}
  - GET /v1/articles/{id}                            -> one article (404 if unknown)
  - --rate-limit N: every Nth request answers 429 with Retry-After: 1 (to watch the connector back off)
Articles are generated in memory; edit ARTICLES (or POST nothing: the API is read-only) to change them.
"""

from __future__ import annotations

import argparse
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

TOKEN = os.environ.get("MOCK_API_TOKEN", "demo-token-change-me")
TOPICS = [
    (
        "Refund policy",
        "support",
        "Refunds are processed within 14 days of the request.\n\nContact support to start one.",
    ),
    ("Password reset", "support", "Use the reset link on the sign-in page. Links expire after 30 minutes."),
    ("Salary bands", "hr", "Engineering salary bands for 2027 are confidential to the HR team."),
    ("Onboarding checklist", "hr", "Laptop, accounts and security training are completed in the first week."),
    ("Release process", "engineering", "Releases ship on Tuesdays after the staging soak completes."),
]
ARTICLES = [
    {
        "id": 100 + i,
        "title": f"{TOPICS[i % len(TOPICS)][0]} ({i // len(TOPICS) + 1})",
        "body": TOPICS[i % len(TOPICS)][2],
        "team": TOPICS[i % len(TOPICS)][1],
        "visibility": "internal" if TOPICS[i % len(TOPICS)][1] == "hr" else "public",
        "readers": ["alice"] if i % 7 == 0 else [],
        "updated_at": f"2026-11-{1 + i % 28:02d}T09:00:00Z",
    }
    for i in range(23)
]


def make_handler(rate_limit: int) -> type[BaseHTTPRequestHandler]:
    counter = {"n": 0}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: object) -> None:
            print("mock-api:", fmt % args)

        def _send(self, status: int, body: object, headers: dict[str, str] | None = None) -> None:
            raw = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            counter["n"] += 1
            if self.headers.get("Authorization") != f"Bearer {TOKEN}":
                return self._send(401, {"error": "invalid token"})
            if rate_limit and counter["n"] % rate_limit == 0:
                return self._send(429, {"error": "slow down"}, {"Retry-After": "1"})
            url = urlsplit(self.path)
            query = parse_qs(url.query)
            if url.path == "/v1/articles":
                limit = min(int(query.get("limit", ["10"])[0]), 50)
                start = int(query.get("cursor", ["0"])[0] or 0)
                since = query.get("updated_since", [""])[0]
                items = [a for a in ARTICLES if not since or a["updated_at"] >= since]
                page = items[start : start + limit]
                more = start + limit < len(items)
                return self._send(200, {"data": page, "next_cursor": str(start + limit) if more else None})
            if url.path.startswith("/v1/articles/"):
                for article in ARTICLES:
                    if str(article["id"]) == url.path.rsplit("/", 1)[1]:
                        return self._send(200, article)
            self._send(404, {"error": "not found"})

    return Handler


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", type=int, default=8099)
    parser.add_argument("--rate-limit", type=int, default=0, help="every Nth request answers 429")
    args = parser.parse_args()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(args.rate_limit))
    print(f"mock API on http://127.0.0.1:{args.port} (token from MOCK_API_TOKEN)")
    server.serve_forever()
