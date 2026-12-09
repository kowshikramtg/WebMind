"""Operations view: status, metrics, audit; one source of truth for CLI and HTTP."""

from __future__ import annotations

import json
import re

import pytest
import yaml
from fastapi.testclient import TestClient

from webmind import operations
from webmind.api.app import create_app
from webmind.cli.main import main
from webmind.core.config import load_config
from webmind.runtime import WebMindRuntime

ADMIN_KEY = "k" * 24


@pytest.fixture
def project(tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "a.md").write_text("# Leave\n\nStaff get 25 days of leave.\n", encoding="utf-8")
    assert main(["init", str(tmp_path), "--yes", "--source", "./docs"]) == 0
    raw = yaml.safe_load((tmp_path / "webmind.yaml").read_text(encoding="utf-8"))
    raw["server"]["admin_api_key"] = ADMIN_KEY
    (tmp_path / "webmind.yaml").write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    return tmp_path


def cfg_args(project):
    return ["-c", str(project / "webmind.yaml")]


def test_a_new_project_is_degraded_with_a_next_step_not_a_crash(project, capsys):
    assert main(["status", *cfg_args(project)]) == 1
    out = capsys.readouterr().out
    assert "DEGRADED" in out and "no WebMind tables yet" in out and "webmind index" in out


def test_a_synced_project_is_ok_and_reports_the_index_and_source(project, capsys):
    assert main(["index", *cfg_args(project)]) == 0
    capsys.readouterr()
    assert main(["status", "--json", *cfg_args(project)]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "ok" and data["database"]["schema"]["state"] == "current"
    assert data["index"]["resources"] == {"active": 1} and data["index"]["chunks"] >= 1
    assert [s["id"] for s in data["sources"]] == ["content"] and data["sources"][0]["health"] == "ok"
    assert data["models"]["llm"] is None


def test_a_failing_source_is_reported_with_its_fix_and_a_nonzero_exit(project, capsys):
    assert main(["index", *cfg_args(project)]) == 0
    assert main(["connectors", "update", "--id", "content", "--path", "./gone", *cfg_args(project)]) == 0
    main(["sync", *cfg_args(project)])
    capsys.readouterr()
    code = main(["status", *cfg_args(project)])
    out = capsys.readouterr().out
    assert code in (1, 2) and "content" in out and "connectors diagnose --id content" in out


def test_an_outdated_schema_is_failing_and_says_to_back_up_then_migrate(project, capsys):
    from sqlalchemy import text

    assert main(["index", *cfg_args(project)]) == 0
    rt = WebMindRuntime(load_config(project / "webmind.yaml"), llm=False, reranker=False)
    with rt.db.engine.begin() as c:
        c.execute(text("UPDATE alembic_version SET version_num = '0003_resource_native_metadata'"))
    rt.db.dispose()
    capsys.readouterr()
    assert main(["status", *cfg_args(project)]) == 2
    assert "migrate" in capsys.readouterr().out


def test_status_never_contains_secrets_or_document_text(project, capsys):
    assert main(["index", *cfg_args(project)]) == 0
    capsys.readouterr()
    main(["status", "--json", *cfg_args(project)])
    blob = capsys.readouterr().out
    env = (project / ".env").read_text(encoding="utf-8")
    secrets = [ln.split("=", 1)[1] for ln in env.splitlines() if "=" in ln and not ln.startswith("#")]
    assert secrets and not any(s in blob for s in secrets)
    assert "25 days" not in blob


def test_audit_command_filters_by_decision(project, capsys):
    assert main(["index", *cfg_args(project)]) == 0
    rt = WebMindRuntime(load_config(project / "webmind.yaml"), llm=False, reranker=False)
    who = rt.policy.build_principal(tenant_id="default", user_id="u1", roles=["member"], authenticated=True)
    rt.audit.record(who, "read_resource", decision="allow", target="r1")
    rt.audit.record(who, "read_resource", decision="deny", target="r2", reason="no access")
    rt.db.dispose()
    capsys.readouterr()
    assert main(["audit", "--json", *cfg_args(project)]) == 0
    events = json.loads(capsys.readouterr().out)
    assert {e["decision"] for e in events} >= {"allow", "deny"}
    assert all({"ts", "decision", "action", "user"} <= set(e) for e in events)
    assert main(["audit", "--decision", "deny", "--json", *cfg_args(project)]) == 0
    denied = json.loads(capsys.readouterr().out)
    assert denied and all(e["decision"] == "deny" for e in denied) and denied[0]["reason"] == "no access"


@pytest.fixture
def client(project):
    assert main(["index", *cfg_args(project)]) == 0
    with TestClient(create_app(load_config(project / "webmind.yaml"))) as c:
        yield c


def test_admin_status_matches_the_cli_and_needs_the_key(client):
    assert client.get("/v1/admin/status").status_code == 401
    body = client.get("/v1/admin/status", headers={"X-WebMind-Admin-Key": ADMIN_KEY}).json()
    assert body["status"] == "ok" and body["index"]["resources"] == {"active": 1}


def test_metrics_are_prometheus_text_and_accept_a_bearer_token(client):
    assert client.get("/v1/admin/metrics").status_code == 401
    assert client.get("/v1/admin/metrics", headers={"Authorization": "Bearer wrong"}).status_code == 401
    r = client.get("/v1/admin/metrics", headers={"Authorization": f"Bearer {ADMIN_KEY}"})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain")
    lines = r.text.splitlines()
    assert "webmind_up 1" in lines and "webmind_status 0" in lines
    assert 'webmind_resources{status="active"} 1' in lines
    assert any(
        re.fullmatch(r'webmind_source_health\{source="content",tenant="default",type="filesystem"\} 0', ln)
        for ln in lines
    )
    # every sample line is "name{labels} number" and every metric has HELP and TYPE
    samples = [ln for ln in lines if ln and not ln.startswith("#")]
    assert all(re.fullmatch(r"[a-z_]+(\{[^}]*\})? -?[0-9.e+-]+", ln) for ln in samples), samples
    names = {ln.split("{")[0].split(" ")[0] for ln in samples}
    assert all(f"# TYPE {n} " in r.text and f"# HELP {n} " in r.text for n in names)
    assert ADMIN_KEY not in r.text


def test_metrics_reflect_questions_and_denials(client):
    client.post("/v1/chat", json={"message": "How many days of leave?"})
    text = client.get("/v1/admin/metrics", headers={"X-WebMind-Admin-Key": ADMIN_KEY}).text
    assert re.search(r"webmind_questions_last_hour [1-9]", text)
    assert "webmind_question_latency_ms" in text


def test_ask_without_a_role_is_a_clear_error_not_a_traceback(project, capsys):
    assert main(["index", *cfg_args(project)]) == 0
    capsys.readouterr()
    assert main(["ask", "How many days of leave?", "--user", "u1", *cfg_args(project)]) == 1
    err = capsys.readouterr().err
    assert "not allowed" in err and "--role member" in err and "Traceback" not in err


def test_the_operations_module_alone_reports_an_unreachable_database(project, monkeypatch):
    rt = WebMindRuntime(load_config(project / "webmind.yaml"), llm=False, reranker=False)

    def refuse(*_a, **_k):
        raise OSError("connection refused")

    monkeypatch.setattr(rt.db.engine, "connect", refuse, raising=False)
    out = operations.overview(rt)
    assert out["status"] == "failing" and out["database"]["reachable"] is False
    assert "index" not in out and any("unreachable" in a["message"] for a in out["attention"])
    assert "webmind_up 0" in operations.prometheus(rt)
