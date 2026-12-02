"""Regenerate ``tests/fixtures/webmind_0_1.sql``: a genuine WebMind 0.1 database (schema + data).

The database is produced by the *committed 0.1 code*, never by the working tree:

    git archive ec1e3f3 src/webmind examples/basic-website | tar -x -C /tmp/webmind-0.1
    python tests/fixtures/make_webmind_0_1_fixture.py /tmp/webmind-0.1 /tmp/webmind-0.1-work tests/fixtures/webmind_0_1.sql

It indexes the Lumen Valley demo, holds two conversations, an export, audit events and query metrics,
then dumps it faithfully:
- DDL verbatim from ``sqlite_master``.
- Rows via SQLite's own ``quote()``, so blobs and reals are exact.
- The FTS5 index refilled through its virtual table (``iterdump`` cannot restore FTS5).
- Triggers last.
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import shutil
import sqlite3
import sys
from pathlib import Path


def dump(db: Path, out: Path) -> None:
    con = sqlite3.connect(db)
    master = con.execute(
        "SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' ORDER BY rowid"
    ).fetchall()
    shadow = {n for t, n, _ in master if t == "table" and n.startswith("chunks_fts_")}
    plain = [n for t, n, _ in master if t == "table" and n != "chunks_fts" and n not in shadow]
    lines = [
        "-- A genuine WebMind 0.1 metadata database (schema + data), produced by the committed 0.1 code",
        "-- (git ec1e3f3) indexing examples/basic-website, with conversations, an export, audit events and",
        "-- query metrics. Schema DDL is verbatim from the 0.1 database's sqlite_master.",
        "BEGIN TRANSACTION;",
    ]
    lines += [sql.strip() + ";" for t, n, sql in master if t == "table" and n not in shadow]
    lines += [sql.strip() + ";" for t, _, sql in master if t == "index"]
    for table in plain:
        cols = [r[1] for r in con.execute(f'PRAGMA table_info("{table}")')]
        expr = " || ',' || ".join(f'quote("{c}")' for c in cols)
        query = f"SELECT 'INSERT INTO \"{table}\" VALUES(' || {expr} || ');' FROM \"{table}\" ORDER BY rowid"  # noqa: S608
        lines += [row for (row,) in con.execute(query)]
    lines += [
        row
        for (row,) in con.execute(
            "SELECT 'INSERT INTO chunks_fts(content, chunk_id) VALUES(' || quote(content) || ',' || "
            "quote(chunk_id) || ');' FROM chunks_fts ORDER BY rowid"
        )
    ]
    lines += [sql.strip() + ";" for t, _, sql in master if t == "trigger"]
    lines.append("COMMIT;")
    con.close()
    out.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


def build(legacy: Path, work: Path) -> Path:
    sys.path.insert(0, str(legacy / "src"))
    import webmind  # the 0.1 package from the archive

    assert Path(webmind.__file__).resolve().is_relative_to(legacy.resolve()), webmind.__file__
    import yaml

    from webmind.core.config import config_from_dict
    from webmind.intelligence.analytics import RecordQuery
    from webmind.runtime import WebMindRuntime

    demo = legacy / "examples" / "basic-website"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    shutil.copytree(demo / "site", work / "site")
    spec = importlib.util.spec_from_file_location("setup_demo", demo / "setup_demo.py")
    setup = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(setup)
    setup.build_database(work / "generated" / "records.db")
    setup.build_pdfs(work / "generated" / "docs")
    data = yaml.safe_load((demo / "webmind.yaml").read_text(encoding="utf-8"))
    data["security"]["authentication"]["jwt"]["secret"] = "fixture-secret-" + "f" * 40
    data["llm"] = {"provider": "none"}
    data["server"]["admin_api_key"] = None
    os.environ.pop("WEBMIND_JWT_SECRET", None)
    cfg = config_from_dict(data, base_dir=work)

    async def run() -> None:
        rt = WebMindRuntime(cfg)
        await rt.initialize()
        await rt.sync()
        anon = rt.identity.anonymous()
        reviewer = rt.policy.build_principal(
            tenant_id="default",
            user_id="rita",
            roles=["reviewer"],
            attributes={"department": "engineering", "access_from": "2026-01-01", "access_until": "2026-03-31"},
            authenticated=True,
        )
        first = await rt.orchestrator.chat(anon, "What are the admission requirements?")
        await rt.orchestrator.chat(anon, "And the deadlines?", first.conversation_id)
        await rt.orchestrator.chat(reviewer, "How many projects per department?")
        table = await rt.datasets.query_records(reviewer, RecordQuery(dataset="projects"), capability="export")
        rt.exports.create(reviewer, table, "csv", title="fixture export")
        rt.audit.record(anon, "fixture:deny", decision="deny", reason="fixture")
        await rt.close()

    asyncio.run(run())
    db = work / "data" / "webmind.db"
    con = sqlite3.connect(db)
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    con.close()
    return db


if __name__ == "__main__":
    legacy_dir, work_dir, out_file = (Path(a) for a in sys.argv[1:4])
    dump(build(legacy_dir, work_dir), out_file)
    print("wrote", out_file, out_file.stat().st_size, "bytes")
