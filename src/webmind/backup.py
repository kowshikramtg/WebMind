"""Backup, verify and restore of a WebMind instance's own state.

What is saved: the metadata database (sources, index, conversations, audit, schema version) and the object store
(stored document content). Configuration and secrets (``webmind.yaml``, ``.env``) are deliberately NOT included: keep
them in your configuration/secret management, and treat a backup as sensitive because it contains indexed content
and conversation history.

SQLite is copied with SQLite's online backup API, which is consistent while WebMind is serving. PostgreSQL is
dumped with ``pg_dump`` (custom format) when it is on PATH; restoring it is left to ``pg_restore`` (the command is
printed), because replacing a production database should be an explicit operator action. The object store is
content-addressed (immutable files), so copying it while running is safe; every file is checksummed in the manifest.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess  # noqa: S404
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy.engine import make_url

from webmind.core.errors import ConfigurationError
from webmind.version import __version__

if TYPE_CHECKING:
    from webmind.core.config import WebMindConfig

MANIFEST = "manifest.json"
FORMAT = 1


class BackupError(ConfigurationError):
    """A backup could not be made, verified or restored (the message says what to do)."""


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _object_root(cfg: WebMindConfig) -> Path:
    return cfg.resolve_path(cfg.object_store.path)


def _schema_revision(db_path: Path) -> str | None:
    try:
        con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        try:
            row = con.execute("SELECT version_num FROM alembic_version").fetchone()
        finally:
            con.close()
        return row[0] if row else None
    except sqlite3.Error:
        return None


def create(cfg: WebMindConfig, dest: str | Path) -> dict[str, Any]:
    """Write a backup into the new directory ``dest`` and return its manifest."""
    from webmind.storage.database import Database

    dest = Path(dest).resolve()
    if dest.exists() and any(dest.iterdir()):
        raise BackupError(f"{dest} already exists and is not empty; choose a new directory")
    dest.mkdir(parents=True, exist_ok=True)
    db = Database(cfg.database.url, base_dir=cfg.base_dir, echo=False)
    files: dict[str, str] = {}
    try:
        if db.dialect == "sqlite":
            if db.sqlite_path is None or not db.sqlite_path.exists():
                raise BackupError("the SQLite database does not exist yet, so there is nothing to back up")
            target = dest / "database.sqlite"
            src = sqlite3.connect(f"file:{db.sqlite_path.as_posix()}?mode=ro", uri=True, timeout=30)
            out = sqlite3.connect(target)
            try:
                src.backup(out)
            finally:
                out.close()
                src.close()
            db_info = {"dialect": "sqlite", "file": "database.sqlite", "schema": _schema_revision(target)}
        else:
            pg_dump = shutil.which("pg_dump")
            if not pg_dump:
                raise BackupError(
                    "pg_dump was not found on PATH. Install the PostgreSQL client tools (the same major version as the"
                    " server). `webmind backup` cannot back up a PostgreSQL database without it."
                )
            url = make_url(cfg.database.url)
            env = {**os.environ, **({"PGPASSWORD": url.password} if url.password else {})}
            cmd = [pg_dump, "-Fc", "-h", url.host or "localhost", "-p", str(url.port or 5432), "-d", url.database or ""]
            if url.username:
                cmd += ["-U", url.username]
            cmd += ["-f", str(dest / "database.dump")]
            done = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)  # noqa: S603
            if done.returncode != 0:
                raise BackupError(f"pg_dump failed: {done.stderr.strip()[:300]}")
            db_info = {"dialect": "postgresql", "file": "database.dump", "schema": None}
    finally:
        db.dispose()
    files[db_info["file"]] = _sha256(dest / db_info["file"])

    root = _object_root(cfg)
    count = 0
    if root.is_dir():
        for p in sorted(root.rglob("*")):
            if p.is_file() and not p.name.startswith(".tmp-"):
                rel = p.relative_to(root).as_posix()
                target = dest / "objects" / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(p, target)
                files[f"objects/{rel}"] = _sha256(target)
                count += 1
    manifest = {
        "format": FORMAT,
        "webmind_version": __version__,
        "created": datetime.now(timezone.utc).isoformat(),
        "database": db_info,
        "objects": count,
        "files": files,
    }
    (dest / MANIFEST).write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


def verify(src: str | Path) -> dict[str, Any]:
    """Check every file against the manifest. Raises ``BackupError`` listing what is missing or corrupt."""
    src = Path(src).resolve()
    mf = src / MANIFEST
    if not mf.is_file():
        raise BackupError(f"{src} is not a WebMind backup (no {MANIFEST})")
    manifest = json.loads(mf.read_text(encoding="utf-8"))
    if manifest.get("format") != FORMAT:
        raise BackupError(f"unsupported backup format {manifest.get('format')!r}")
    bad = []
    for rel, digest in manifest["files"].items():
        p = src / rel
        if not p.is_file():
            bad.append(f"missing: {rel}")
        elif _sha256(p) != digest:
            bad.append(f"corrupt: {rel}")
    if bad:
        raise BackupError("backup verification failed:\n  " + "\n  ".join(bad[:20]))
    return manifest


def restore(cfg: WebMindConfig, src: str | Path, *, force: bool = False) -> dict[str, Any]:
    """Restore a verified backup into this configuration's (SQLite) database and object store.

    Refuses to overwrite an existing database or non-empty object store unless ``force``; with ``force`` the existing
    database file is first moved aside to ``<name>.before-restore``. Stop WebMind before restoring.
    """
    from webmind.storage.database import Database

    src = Path(src).resolve()
    manifest = verify(src)
    info = manifest["database"]
    if info["dialect"] == "postgresql":
        raise BackupError(
            "this is a PostgreSQL backup. Restore it with, e.g.: pg_restore --clean --if-exists -d <postgresql:// connection string>"
            f" {src / info['file']}   (then copy {src / 'objects'} into the configured object_store.path)"
        )
    db = Database(cfg.database.url, base_dir=cfg.base_dir, echo=False)
    try:
        if db.dialect != "sqlite" or db.sqlite_path is None:
            raise BackupError("this backup is a SQLite database but the configuration points at PostgreSQL")
        target = db.sqlite_path
    finally:
        db.dispose()
    root = _object_root(cfg)
    if not force and (target.exists() or (root.is_dir() and any(root.iterdir()))):
        raise BackupError(
            f"{target} or {root} already has data. Stop WebMind and re-run with --force to replace it"
            " (the current database is kept as a .before-restore file)."
        )
    if target.exists():
        aside = target.with_name(target.name + ".before-restore")
        os.replace(target, aside)
    for suffix in ("-wal", "-shm"):
        stale = target.with_name(target.name + suffix)
        if stale.exists():
            stale.unlink()
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src / info["file"], target)
    root.mkdir(parents=True, exist_ok=True)
    for rel in manifest["files"]:
        if rel.startswith("objects/"):
            out = root / rel[len("objects/") :]
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src / rel, out)
    return manifest
