"""Connection Hub: add -> check -> sync -> diagnose -> update -> remove, through the CLI and the admin API."""

from __future__ import annotations

import json

import pytest
import yaml
from fastapi.testclient import TestClient

from webmind.api.app import create_app
from webmind.cli.connections import apply_update, hint_for, summarize
from webmind.cli.main import main
from webmind.core.config import load_config

ADMIN = {"X-WebMind-Admin-Key": "k" * 24}


@pytest.fixture
def project(tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "leave.md").write_text("# Leave\n\nStaff get 25 days of leave.\n", encoding="utf-8")
    assert main(["init", str(tmp_path), "--yes", "--source", "./docs"]) == 0
    return tmp_path


def cfg_args(project):
    return ["-c", str(project / "webmind.yaml")]


# -- hints ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("detail", "expect"),
    [
        ("/x is not a directory", "--path"),
        ("[Errno 13] Permission denied: '/x'", "read access"),
        ("HTTPStatusError: Client error '401 Unauthorized'", "credentials"),
        ("ConnectError: [Errno -2] Name or service not known", "did not resolve"),
        ("ConnectError: All connection attempts failed", "could not be reached"),
        ("robots.txt disallows the start URL", "robots.txt"),
        ("no parser for pdf files; pip install 'webmind[pdf]'", "install the parser"),
        ("CERTIFICATE_VERIFY_FAILED", "TLS"),
    ],
)
def test_hints_are_specific_and_name_the_source(detail, expect):
    assert expect in (hint_for(detail, "docs") or "")


def test_unknown_failures_get_no_invented_hint():
    assert hint_for("something odd happened", "docs") is None


def test_summary_flags_unsynced_and_failed_sources():
    ok = [{"name": "directory", "ok": True, "detail": "1 file"}]
    never = summarize("docs", ok, {"health": "never_synced", "last_job": None, "resources": {}})
    assert any("connectors sync --id docs" in f for f in never["fixes"])
    bad = summarize(
        "docs",
        [{"name": "directory", "ok": False, "detail": "/x is not a directory"}],
        {"health": "failing", "last_job": {"status": "failed", "error": "Permission denied"}, "resources": {}},
    )
    assert not bad["healthy"] and len(bad["fixes"]) == 2


# -- update transform ----------------------------------------------------------------------------------


def test_update_refuses_settings_the_type_does_not_have():
    entry = {"id": "w", "type": "website", "url": "https://e.org"}
    with pytest.raises(ValueError, match="does not apply"):
        apply_update(entry, url=None, path="./x", patterns=None, visibility=None, roles=None, interval_minutes=None)
    assert entry == {"id": "w", "type": "website", "url": "https://e.org"}


def test_roles_need_a_restricted_source():
    entry = {"id": "f", "type": "filesystem", "path": ".", "access": {"visibility": "public"}}
    with pytest.raises(ValueError, match="restricted"):
        apply_update(entry, url=None, path=None, patterns=None, visibility=None, roles=["a"], interval_minutes=None)


# -- CLI lifecycle -------------------------------------------------------------------------------------


def test_add_check_and_sync_in_one_command(project, capsys):
    other = project / "wiki"
    other.mkdir()
    (other / "it.md").write_text("# IT\n\nReset your password at the portal.\n", encoding="utf-8")
    rc = main(
        [
            "connectors",
            "add",
            "--id",
            "wiki",
            "--type",
            "filesystem",
            "--path",
            "./wiki",
            "--visibility",
            "restricted",
            "--roles",
            "member",
            "--sync",
            *cfg_args(project),
        ]
    )
    out = capsys.readouterr().out
    assert rc == 0 and "[wiki] succeeded" in out and "new=1" in out
    src = load_config(project / "webmind.yaml").source("wiki")
    assert src.access.visibility == "restricted" and src.access.roles == ["member"]


def test_add_with_check_stops_before_syncing_when_the_source_is_broken(project, capsys):
    rc = main(
        [
            "connectors",
            "add",
            "--id",
            "gone",
            "--type",
            "filesystem",
            "--path",
            "./missing",
            "--sync",
            *cfg_args(project),
        ]
    )
    captured = capsys.readouterr()
    assert rc == 1 and "FAIL" in captured.out and "--path" in captured.out and "succeeded" not in captured.out


def test_diagnose_reports_fix_for_a_missing_folder_and_exits_nonzero(project, capsys):
    assert main(["connectors", "update", "--id", "content", "--path", "./nowhere", *cfg_args(project)]) == 0
    capsys.readouterr()
    assert main(["connectors", "diagnose", "--id", "content", *cfg_args(project)]) == 1
    out = capsys.readouterr().out
    assert "NEEDS ATTENTION" in out and "-> fix the location" in out


def test_diagnose_json_and_healthy_after_sync(project, capsys):
    assert main(["connectors", "sync", "--id", "content", *cfg_args(project)]) == 0
    capsys.readouterr()
    assert main(["connectors", "diagnose", "--json", *cfg_args(project)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report[0]["healthy"] is True and report[0]["last_job"]["status"] == "succeeded"


def test_sync_of_unknown_source_is_a_clear_error(project):
    with pytest.raises(SystemExit, match="unknown source"):
        main(["connectors", "sync", "--id", "nope", *cfg_args(project)])


def test_update_changes_only_what_was_asked_and_keeps_history(project):
    path = project / "webmind.yaml"
    before = load_config(path).source("content")
    assert main(["connectors", "update", "--id", "content", "--interval", "30", *cfg_args(project)]) == 0
    after = load_config(path).source("content")
    assert after.sync.interval_minutes == 30
    assert (after.path, after.access.visibility, after.access.roles) == (
        before.path,
        before.access.visibility,
        before.access.roles,
    )
    assert list((project / ".webmind" / "history").glob("*"))  # the previous version is kept


def test_making_a_source_public_needs_explicit_confirmation(project, capsys):
    rc = main(["connectors", "update", "--id", "content", "--visibility", "public", *cfg_args(project)])
    assert rc == 2 and "--confirm-public" in capsys.readouterr().err
    assert load_config(project / "webmind.yaml").source("content").access.visibility == "restricted"
    assert (
        main(
            [
                "connectors",
                "update",
                "--id",
                "content",
                "--visibility",
                "public",
                "--confirm-public",
                *cfg_args(project),
            ]
        )
        == 0
    )
    assert load_config(project / "webmind.yaml").source("content").access.visibility == "public"


def test_invalid_update_is_rejected_without_writing(project, capsys):
    before = (project / "webmind.yaml").read_text(encoding="utf-8")
    rc = main(["connectors", "update", "--id", "content", "--url", "https://e.org", *cfg_args(project)])
    assert rc == 2 and "does not apply" in capsys.readouterr().err
    assert (project / "webmind.yaml").read_text(encoding="utf-8") == before


def test_update_dry_run_writes_nothing(project):
    before = (project / "webmind.yaml").read_text(encoding="utf-8")
    assert main(["connectors", "update", "--id", "content", "--interval", "5", "--dry-run", *cfg_args(project)]) == 0
    assert (project / "webmind.yaml").read_text(encoding="utf-8") == before


def test_remove_purge_completes_the_lifecycle(project):
    assert main(["connectors", "sync", *cfg_args(project)]) == 0
    assert main(["connectors", "remove", "--id", "content", "--purge", *cfg_args(project)]) == 0
    assert load_config(project / "webmind.yaml").sources == []


# -- admin API -----------------------------------------------------------------------------------------


@pytest.fixture
def admin_client(project):
    raw = yaml.safe_load((project / "webmind.yaml").read_text(encoding="utf-8"))
    raw["server"]["admin_api_key"] = "k" * 24
    (project / "webmind.yaml").write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    cfg = load_config(project / "webmind.yaml")
    with TestClient(create_app(cfg)) as client:
        yield client


def test_admin_connectors_requires_the_admin_key(admin_client):
    assert admin_client.get("/v1/admin/connectors").status_code == 401
    assert admin_client.get("/v1/admin/connectors", headers={"X-WebMind-Admin-Key": "wrong" * 5}).status_code == 401
    assert admin_client.post("/v1/admin/connectors/content/diagnose").status_code == 401


def test_admin_connectors_lists_sources_with_health_and_no_secrets(admin_client):
    rows = admin_client.get("/v1/admin/connectors", headers=ADMIN).json()
    assert [r["id"] for r in rows] == ["content"]
    assert rows[0]["visibility"] == "restricted" and rows[0]["type"] == "filesystem"
    assert "k" * 24 not in json.dumps(rows)


def test_admin_diagnose_explains_and_unknown_source_is_404(admin_client):
    report = admin_client.post("/v1/admin/connectors/content/diagnose", headers=ADMIN).json()
    assert report["source"] == "content" and any(c["name"] == "directory" and c["ok"] for c in report["checks"])
    assert admin_client.post("/v1/admin/connectors/nope/diagnose", headers=ADMIN).status_code == 404
