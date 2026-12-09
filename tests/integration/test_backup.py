"""Backup, verify and restore."""

from __future__ import annotations

import json
import shutil
import sqlite3
import threading

import pytest

from webmind import backup
from webmind.cli.main import main
from webmind.core.config import load_config


@pytest.fixture
def project(tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "a.md").write_text("# Leave\n\nStaff get 25 days of leave.\n", encoding="utf-8")
    assert main(["init", str(tmp_path), "--yes", "--source", "./docs"]) == 0
    assert main(["index", "-c", str(tmp_path / "webmind.yaml")]) == 0
    return tmp_path


def args(project):
    return ["-c", str(project / "webmind.yaml")]


def count_chunks(project) -> int:
    con = sqlite3.connect(project / "data" / "webmind.db")
    try:
        return con.execute("SELECT count(*) FROM chunks").fetchone()[0]
    finally:
        con.close()


def test_round_trip_restores_the_index_into_an_empty_instance(project, tmp_path_factory, capsys):
    dest = tmp_path_factory.mktemp("bk") / "b1"
    assert main(["backup", str(dest), *args(project)]) == 0
    manifest = json.loads((dest / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["database"]["schema"] and manifest["files"]["database.sqlite"]
    before = count_chunks(project)
    assert before > 0
    # lose everything, then restore
    shutil.rmtree(project / "data")
    assert main(["restore", str(dest), *args(project)]) == 0
    assert count_chunks(project) == before
    capsys.readouterr()
    assert main(["ask", "How many days of leave?", "--user", "u", "--role", "member", *args(project)]) == 0
    assert "25 days" in capsys.readouterr().out
    assert main(["status", *args(project)]) == 0


def test_restore_refuses_to_overwrite_without_force_and_keeps_the_old_database(project, tmp_path_factory, capsys):
    dest = tmp_path_factory.mktemp("bk") / "b2"
    assert main(["backup", str(dest), *args(project)]) == 0
    capsys.readouterr()
    assert main(["restore", str(dest), *args(project)]) == 2
    assert "--force" in capsys.readouterr().err
    assert main(["restore", str(dest), "--force", *args(project)]) == 0
    assert (project / "data" / "webmind.db.before-restore").exists()


def test_a_corrupted_or_missing_file_fails_verification_and_restore_changes_nothing(project, tmp_path_factory, capsys):
    dest = tmp_path_factory.mktemp("bk") / "b3"
    assert main(["backup", str(dest), *args(project)]) == 0
    (dest / "database.sqlite").write_bytes(b"tampered")
    capsys.readouterr()
    assert main(["restore", str(dest), "--verify-only"]) == 2
    assert "corrupt: database.sqlite" in capsys.readouterr().err
    before = count_chunks(project)
    assert main(["restore", str(dest), "--force", *args(project)]) == 2
    assert count_chunks(project) == before and not (project / "data" / "webmind.db.before-restore").exists()


def test_verify_only_accepts_an_intact_backup_without_a_config(project, tmp_path_factory, capsys):
    dest = tmp_path_factory.mktemp("bk") / "b4"
    assert main(["backup", str(dest), *args(project)]) == 0
    capsys.readouterr()
    assert main(["restore", str(dest), "--verify-only"]) == 0
    assert "backup OK" in capsys.readouterr().out


def test_the_backup_never_contains_configuration_or_secrets(project, tmp_path_factory):
    dest = tmp_path_factory.mktemp("bk") / "b5"
    assert main(["backup", str(dest), *args(project)]) == 0
    names = {p.name for p in dest.rglob("*") if p.is_file()}
    assert not names & {"webmind.yaml", ".env"}
    secrets = [ln.split("=", 1)[1] for ln in (project / ".env").read_text(encoding="utf-8").splitlines() if "=" in ln]
    blob = b"".join(p.read_bytes() for p in dest.rglob("*") if p.is_file())
    assert secrets and not any(s.encode() in blob for s in secrets)


def test_backup_refuses_a_non_empty_destination(project, tmp_path_factory, capsys):
    dest = tmp_path_factory.mktemp("bk") / "b6"
    dest.mkdir()
    (dest / "keep.txt").write_text("x", encoding="utf-8")
    assert main(["backup", str(dest), *args(project)]) == 2
    assert "not empty" in capsys.readouterr().err and (dest / "keep.txt").exists()


def test_a_backup_taken_while_writes_continue_is_consistent(project, tmp_path_factory):
    db_path = project / "data" / "webmind.db"
    stop = threading.Event()

    def writer():
        con = sqlite3.connect(db_path, timeout=30)
        i = 0
        while not stop.is_set():
            con.execute(
                "INSERT INTO audit_events (id, ts, tenant_id, user_key, action, decision, details) VALUES (?, datetime('now'), 't', 'u', 'x', 'allow', '{}')",
                (f"w{i}",),
            )
            con.commit()
            i += 1
        con.close()

    t = threading.Thread(target=writer)
    t.start()
    try:
        dest = tmp_path_factory.mktemp("bk") / "b7"
        backup.create(load_config(project / "webmind.yaml"), dest)
    finally:
        stop.set()
        t.join()
    con = sqlite3.connect(dest / "database.sqlite")
    try:
        assert con.execute("SELECT count(*) FROM audit_events WHERE id LIKE 'w%'").fetchone()[0] > 0, (
            "writer never wrote"
        )
        assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        con.close()
    backup.verify(dest)


def test_a_postgres_backup_is_not_restored_into_sqlite(project, tmp_path_factory):
    dest = tmp_path_factory.mktemp("bk") / "b8"
    assert main(["backup", str(dest), *args(project)]) == 0
    mf = json.loads((dest / "manifest.json").read_text(encoding="utf-8"))
    mf["database"]["dialect"] = "postgresql"
    (dest / "manifest.json").write_text(json.dumps(mf), encoding="utf-8")
    with pytest.raises(backup.BackupError, match="pg_restore"):
        backup.restore(load_config(project / "webmind.yaml"), dest)
