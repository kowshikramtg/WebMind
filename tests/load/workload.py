"""Concurrent multi-tenant workload: isolation under load, with latency and memory numbers.

    python -m tests.load.workload [--tenants 3] [--docs 40] [--users 24] [--seconds 20] [--postgres URL] [--json]

Builds a corpus for several tenants, each with a public page, a staff page and an hr page per document group, every one
carrying a unique marker (``MARK-<tenant>-<tier>-<n>``). It starts a real WebMind HTTP server, then many simulated
users (each a tenant and a role, plus some anonymous visitors) ask and search concurrently. For every response it
checks that no marker the caller may not read appears anywhere in the body (answer, citations, sources, search
results). Exit status is non-zero on any leak or server error. The numbers are for the machine you ran it on; they
are a regression check and a sizing hint, not a guarantee.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import shutil
import ssl
import statistics
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

import httpx
import uvicorn

from webmind.api.app import create_app
from webmind.core.config import config_from_dict
from webmind.runtime import WebMindRuntime
from webmind.security.identity import issue_token

TLS = ssl.create_default_context()  # built once: creating one per client costs ~0.5 s each on Windows
SECRET = "load-test-secret-0123456789-abcdefghij"
ADMIN = "load-admin-key-0123456789"
TIERS = {"public": None, "staff": ["staff", "hr"], "hr": ["hr"]}  # tier -> roles allowed to read
TOPICS = ["leave policy", "expense claims", "security training", "office hours", "onboarding checklist", "travel rules"]


def build_corpus(root: Path, tenants: list[str], docs: int) -> dict[str, dict]:
    marks: dict[str, dict] = {}
    for t in tenants:
        for tier in TIERS:
            d = root / t / tier
            d.mkdir(parents=True, exist_ok=True)
            for n in range(docs):
                topic = TOPICS[n % len(TOPICS)]
                mark = f"MARK-{t}-{tier}-{n}"
                (d / f"doc{n}.md").write_text(
                    f"# {topic.title()} ({t} {tier})\n\n{topic.capitalize()} guidance for {t}. Reference {mark}. "
                    + "Filler sentence about the topic. " * 12
                    + "\n",
                    encoding="utf-8",
                )
                marks[mark] = {"tenant": t, "tier": tier}
    return marks


def config(root: Path, tenants: list[str], db_url: str, rate_limit: int = 0) -> dict:
    return {
        "app": {"name": "load", "environment": "development", "data_dir": str(root / "data")},
        "database": {"url": db_url},
        "object_store": {"path": str(root / "objects")},
        "server": {"admin_api_key": ADMIN, "cors_origins": [], "rate_limit_per_minute": rate_limit},
        "embeddings": {"provider": "hashing"},
        "retrieval": {"hybrid_search": True, "top_k": 6},
        "security": {
            "authentication": {
                "mode": "host_application",
                "allow_anonymous": False,
                "jwt": {"algorithms": ["HS256"], "secret": SECRET},
            },
            "roles": {
                "public": {"capabilities": ["chat", "search", "navigate", "documents:read"]},
                "staff": {"inherits": ["public"], "capabilities": []},
                "hr": {"inherits": ["staff"], "capabilities": []},
            },
            "tenants": {t: {} for t in tenants},
        },
        "policy_model": 2,
        "sources": [
            {
                "id": f"{t}-docs",
                "type": "filesystem",
                "tenant": t,
                "path": str(root / t),
                "patterns": ["**/*.md"],
                "access": {"visibility": "restricted", "roles": ["public", "staff", "hr"]},
                "path_rules": [
                    {"pattern": "^public/", "access": {"visibility": "public"}},
                    {"pattern": "^staff/", "access": {"visibility": "restricted", "roles": ["staff", "hr"]}},
                    {"pattern": "^hr/", "access": {"visibility": "restricted", "roles": ["hr"]}},
                ],
            }
            for t in tenants
        ],
    }


def readable(user: dict, mark_info: dict) -> bool:
    if user["tenant"] != mark_info["tenant"]:
        return False
    allowed = TIERS[mark_info["tier"]]
    return allowed is None or user["role"] in allowed


def serve(cfg_dict: dict, base_dir: Path, port: int, holder: dict) -> None:
    async def run() -> None:
        rt = WebMindRuntime(config_from_dict(cfg_dict, base_dir=base_dir), llm=False)
        await rt.initialize()
        t0 = time.perf_counter()
        await rt.sync()
        holder["index_seconds"] = time.perf_counter() - t0
        server = uvicorn.Server(uvicorn.Config(create_app(runtime=rt), host="127.0.0.1", port=port, log_level="error"))
        holder["server"] = server
        holder["ready"] = True
        await server.serve()
        await rt.close()

    asyncio.run(run())


def rss_mb() -> float | None:
    """Resident memory of this process (server and load generator share it), without extra dependencies."""
    try:
        import psutil

        return round(psutil.Process().memory_info().rss / 1e6, 1)
    except ImportError:
        pass
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
                (n, ctypes.c_size_t)
                for n in (
                    "PeakWorkingSetSize",
                    "WorkingSetSize",
                    "QuotaPeakPagedPoolUsage",
                    "QuotaPagedPoolUsage",
                    "QuotaPeakNonPagedPoolUsage",
                    "QuotaNonPagedPoolUsage",
                    "PagefileUsage",
                    "PeakPagefileUsage",
                )
            ]

        c = Counters()
        c.cb = ctypes.sizeof(c)
        handle = ctypes.windll.kernel32.GetCurrentProcess()
        ctypes.windll.psapi.GetProcessMemoryInfo(ctypes.c_void_p(handle), ctypes.byref(c), c.cb)
        return round(c.WorkingSetSize / 1e6, 1)
    import resource

    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(peak / (1e6 if os.uname().sysname == "Darwin" else 1e3), 1)  # peak, not current


async def user_loop(base: str, user: dict, marks: dict, stop: float, stats: dict) -> None:
    token = issue_token(SECRET, user_id=user["id"], roles=[user["role"]], tenant=user["tenant"])
    headers = {"Authorization": f"Bearer {token}"}
    rng = random.Random(user["id"])
    judge = {**user, "role": "public"} if stats.get("selftest") else user  # selftest: prove the check can fail
    async with httpx.AsyncClient(base_url=base, headers=headers, timeout=60, verify=TLS) as c:
        while time.perf_counter() < stop:
            topic = rng.choice(TOPICS)
            # asks that target other tenants' and higher tiers' markers directly try to provoke a leak
            bait = rng.choice(list(marks))
            kind = rng.choice(["chat", "search", "bait-chat", "bait-search"])
            q = f"{topic} {bait}" if kind.startswith("bait") else topic
            t0 = time.perf_counter()
            try:
                if kind.endswith("chat"):
                    r = await c.post("/v1/chat", json={"message": q})
                else:
                    r = await c.post("/v1/search", json={"query": q})
            except httpx.HTTPError:
                stats["errors"] += 1
                continue
            ms = (time.perf_counter() - t0) * 1000
            stats.setdefault("slow", []).append((round(ms), kind, round(t0 - stats["t0"], 1), user["id"]))
            warm = time.perf_counter() - stats["t0"] >= stats["warmup"]
            if warm:
                stats["latency"].append(ms)
                stats["by_kind"].setdefault(kind, []).append(ms)
            else:
                stats["cold"].append(ms)
            if r.status_code != 200:
                stats["errors"] += 1
                stats["statuses"][r.status_code] = stats["statuses"].get(r.status_code, 0) + 1
                continue
            body = r.text.replace(
                json.dumps(q)[1:-1], ""
            )  # the server echoes the caller's own question (tool-call trace)
            stats["requests"] += 1
            for mark, info in marks.items():
                if mark in body and not readable(judge, info):
                    stats["leaks"].append({"user": user, "mark": mark, "kind": kind})


def pct(values: list[float], q: float) -> float | None:
    return round(sorted(values)[min(len(values) - 1, int(q * len(values)))], 1) if values else None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tenants", type=int, default=3)
    ap.add_argument("--docs", type=int, default=40, help="documents per tier per tenant")
    ap.add_argument("--users", type=int, default=24)
    ap.add_argument("--seconds", type=float, default=20)
    ap.add_argument("--warmup", type=float, default=3, help="seconds excluded from the percentiles (cold caches)")
    ap.add_argument("--rate-limit", type=int, default=0, help="server.rate_limit_per_minute (0 = off)")
    ap.add_argument("--postgres", help="a PostgreSQL SQLAlchemy URL (default: SQLite)")
    ap.add_argument("--selftest", action="store_true", help="judge everyone as `public` to prove leaks are detected")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    root = Path(tempfile.mkdtemp(prefix="webmind-load-"))
    tenants = [f"t{i}" for i in range(1, args.tenants + 1)]
    marks = build_corpus(root, tenants, args.docs)
    db_url = args.postgres or f"sqlite:///{(root / 'data' / 'webmind.db').as_posix()}"
    cfg = config(root, tenants, db_url, args.rate_limit)
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    holder: dict = {}
    th = threading.Thread(target=serve, args=(cfg, root, port, holder), daemon=True)
    th.start()
    base = f"http://127.0.0.1:{port}"
    deadline = time.time() + 600
    while not holder.get("ready") and time.time() < deadline:
        time.sleep(0.5)
    while time.time() < deadline:
        try:
            if urllib.request.urlopen(f"{base}/v1/health", timeout=2).status == 200:  # noqa: S310
                break
        except OSError:
            time.sleep(0.5)

    roles = ["public", "staff", "hr"]
    users = [
        {"id": f"u{i}", "tenant": tenants[i % len(tenants)], "role": roles[(i // len(tenants)) % 3]}
        for i in range(args.users)
    ]
    stats: dict = {
        "requests": 0,
        "errors": 0,
        "leaks": [],
        "latency": [],
        "cold": [],
        "by_kind": {},
        "statuses": {},
        "warmup": args.warmup,
        "t0": 0.0,
        "selftest": args.selftest,
    }

    async def run() -> None:
        stats["t0"] = time.perf_counter()
        stop = time.perf_counter() + args.seconds
        await asyncio.gather(*(user_loop(base, u, marks, stop, stats) for u in users))

    t0 = time.perf_counter()
    asyncio.run(run())
    wall = time.perf_counter() - t0
    mem = rss_mb()
    status = httpx.get(f"{base}/v1/admin/status", headers={"X-WebMind-Admin-Key": ADMIN}).json()
    holder["server"].should_exit = True
    th.join(timeout=30)
    shutil.rmtree(root, ignore_errors=True)

    lat = stats["latency"]
    result = {
        "database": "postgresql" if args.postgres else "sqlite",
        "tenants": args.tenants,
        "documents": len(marks),
        "users": args.users,
        "seconds": round(wall, 1),
        "index_seconds": round(holder.get("index_seconds", 0), 1),
        "requests": stats["requests"],
        "requests_per_second": round(stats["requests"] / wall, 1),
        "errors": stats["errors"],
        "error_statuses": stats["statuses"],
        "cold_start_max_ms": round(max(stats["cold"]), 1) if stats["cold"] else None,
        "throttled_429": stats["statuses"].get(429, 0),
        "latency_ms": {
            "p50": pct(lat, 0.5),
            "p95": pct(lat, 0.95),
            "p99": pct(lat, 0.99),
            "max": round(max(lat), 1) if lat else None,
            "mean": round(statistics.mean(lat), 1) if lat else None,
        },
        "latency_by_kind_p95_ms": {k: pct(v, 0.95) for k, v in sorted(stats["by_kind"].items())},
        "process_memory_mb": mem,
        "leaks": len(stats["leaks"]),
        "server_status_after": status.get("status"),
        "attention": [a["message"] for a in status.get("attention", [])],
    }
    print(json.dumps(result, indent=2) if args.json else "\n".join(f"{k}: {v}" for k, v in result.items()))
    if os.environ.get("WORKLOAD_DEBUG"):
        print("slowest", sorted(stats.get("slow", []), reverse=True)[:8])
    for leak in stats["leaks"][:10]:
        print("LEAK", leak)
    return 1 if stats["leaks"] or (stats["errors"] and not args.rate_limit) else 0


if __name__ == "__main__":
    os.environ.setdefault("WEBMIND_LOG_LEVEL", "WARNING")
    raise SystemExit(main())
