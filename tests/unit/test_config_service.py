"""C1: ConfigService is the single configuration authority (load, validate, check, plan, apply)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from webmind.cli.main import main as cli
from webmind.core import config_service as cs
from webmind.core.config import WebMindConfig, config_from_dict, load_config
from webmind.core.config_service import ENV_OVERRIDES, ConfigService
from webmind.core.errors import ConfigurationError

ROOT = Path(__file__).resolve().parents[2]
SHIPPED = [
    ROOT / "examples" / "basic-website" / "webmind.yaml",
    ROOT / "examples" / "basic-website" / "webmind-ollama.yaml",
    ROOT / "examples" / "local-llm" / "webmind.yaml",
    ROOT / "deployments" / "docker" / "webmind.yaml",
]
BASE = """\
app:
  name: Test
database:
  url: sqlite:///./data/webmind.db
llm:
  provider: none
security:
  roles:
    public: {capabilities: [chat, search, navigate, "documents:read"]}
    staff: {inherits: [public], capabilities: ["records:read"]}
sources:
  - id: docs
    type: filesystem
    path: ./site
    access: {visibility: public}
"""


@pytest.fixture
def project(tmp_path, monkeypatch):
    for name in list(os.environ):
        if name.startswith("WEBMIND__"):
            monkeypatch.delenv(name)
    (tmp_path / "site").mkdir()
    (tmp_path / "webmind.yaml").write_text(BASE, encoding="utf-8")
    return tmp_path


def frag(project: Path, name: str, text: str) -> Path:
    d = project / "webmind.d"
    d.mkdir(exist_ok=True)
    p = d / name
    p.write_text(text, encoding="utf-8")
    return p


# ----------------------------------------------------------------------------------------- one authority


def test_every_loading_path_goes_through_configservice_build(project, monkeypatch):
    calls: list[str] = []
    real = ConfigService.build

    def spy(*args, **kwargs):
        calls.append("build")
        return real(*args, **kwargs)

    monkeypatch.setattr(ConfigService, "build", staticmethod(spy))
    from webmind import WebMind
    from webmind.cli.main import _load, build_parser

    load_config(project / "webmind.yaml")
    config_from_dict(yaml.safe_load(BASE), base_dir=project)
    _load(build_parser().parse_args(["doctor", "-c", str(project / "webmind.yaml")]))
    WebMind(project / "webmind.yaml")
    ConfigService(project / "webmind.yaml").load()
    assert calls == ["build"] * 5


@pytest.mark.parametrize("path", SHIPPED, ids=lambda p: str(p.relative_to(ROOT)))
def test_shipped_configs_load_exactly_as_before(path, monkeypatch):
    """Without fragments or overrides, loading a file equals the 0.1 path (YAML → config_from_dict)."""
    monkeypatch.setenv("WEBMIND_JWT_SECRET", "x" * 48)
    monkeypatch.setenv("WEBMIND_DATABASE_URL", "postgresql+psycopg://u:p@db:5432/webmind")
    loaded = ConfigService(path).load()
    legacy = config_from_dict(yaml.safe_load(path.read_text(encoding="utf-8")), base_dir=path.parent)
    assert loaded.config.model_dump() == legacy.model_dump() == load_config(path).model_dump()
    assert loaded.files == [path] and loaded.findings == []


def test_direct_construction_and_sdk_are_unchanged(project):
    from webmind import WebMind

    plain = {k: v for k, v in WebMindConfig().model_dump().items()}
    assert plain == config_from_dict({}).model_dump()  # base_dir is excluded from dumps
    cfg = config_from_dict(yaml.safe_load(BASE), base_dir=project)
    assert WebMind(cfg).config is cfg  # an object passes through untouched
    assert WebMind(project / "webmind.yaml").config.model_dump() == cfg.model_dump()


# ----------------------------------------------------------------------------------------- precedence and env


def test_env_substitution_dotenv_and_webmind_config_precedence(project, monkeypatch):
    (project / "webmind.yaml").write_text(BASE.replace("name: Test", "name: ${APP_NAME:-fallback}"), encoding="utf-8")
    monkeypatch.delenv("APP_NAME", raising=False)
    assert ConfigService(project / "webmind.yaml").load().config.app.name == "fallback"
    (project / ".env").write_text("APP_NAME=from-dotenv\n", encoding="utf-8")
    monkeypatch.delenv("APP_NAME", raising=False)
    assert ConfigService(project / "webmind.yaml").load().config.app.name == "from-dotenv"
    monkeypatch.setenv("APP_NAME", "from-environment")  # existing variables win over .env
    assert ConfigService(project / "webmind.yaml").load().config.app.name == "from-environment"
    monkeypatch.setenv("WEBMIND_CONFIG", str(project / "webmind.yaml"))
    assert ConfigService().load().main_file == project / "webmind.yaml"
    monkeypatch.delenv("NEEDED_SECRET", raising=False)
    required = {"security": {"authentication": {"mode": "host_application", "jwt": {"secret": "${NEEDED_SECRET}"}}}}
    with pytest.raises(ConfigurationError, match="unset environment variables: NEEDED_SECRET"):
        config_from_dict(required)  # unchanged 0.1 behaviour: the hint appears when validation then fails


def test_webmind_overrides_are_allow_listed_and_win_over_files(project, monkeypatch):
    monkeypatch.setenv("WEBMIND__SERVER__PORT", "9091")
    monkeypatch.setenv("WEBMIND__LLM__MODEL", "llama3.2")
    loaded = ConfigService(project / "webmind.yaml").load()
    assert loaded.config.server.port == 9091 and loaded.config.llm.model == "llama3.2"
    assert loaded.origins["server.port"] == "env:WEBMIND__SERVER__PORT"
    assert config_from_dict(yaml.safe_load(BASE)).server.port == 8080  # mapping/programmatic path: no overrides
    monkeypatch.setenv("WEBMIND__SECURITY__ROLES", "x")
    with pytest.raises(ConfigurationError, match="unknown configuration override WEBMIND__SECURITY__ROLES"):
        ConfigService(project / "webmind.yaml").load()
    monkeypatch.delenv("WEBMIND__SECURITY__ROLES")
    monkeypatch.setenv("WEBMIND__SERVER__PORT", "not-a-port")
    with pytest.raises(ConfigurationError, match="server.port"):
        ConfigService(project / "webmind.yaml").load()


def test_every_override_names_a_real_scalar_setting():
    fields = WebMindConfig.model_fields
    for path in ENV_OVERRIDES:
        section, leaf = path.split(".")
        assert leaf in fields[section].annotation.model_fields, path


def test_contract_keys_keep_c0_behaviour_through_the_service(project):
    frag(project, "10-contract.yaml", "version: 2\n")
    with pytest.raises(ConfigurationError, match="`version: 2` is not supported"):
        ConfigService(project / "webmind.yaml").load()
    frag(project, "10-contract.yaml", 'policy_model: ""\n')
    with pytest.raises(ConfigurationError, match="`policy_model` is empty"):
        ConfigService(project / "webmind.yaml").load()


# ----------------------------------------------------------------------------------------- fragments and includes


def test_fragments_merge_in_lexical_order_with_origins(project):
    frag(project, "20-server.yaml", "server:\n  port: 9000\n")
    frag(project, "10-datasets.yaml", "retrieval:\n  top_k: 9\n")
    (project / "webmind.d" / "notes.txt").write_text("ignored", encoding="utf-8")
    loaded = ConfigService(project / "webmind.yaml").load()
    assert [p.name for p in loaded.files] == ["webmind.yaml", "10-datasets.yaml", "20-server.yaml"]
    assert loaded.config.server.port == 9000 and loaded.config.retrieval.top_k == 9
    assert loaded.origins["server.port"] == "webmind.d/20-server.yaml"
    assert loaded.origins["app.name"] == "webmind.yaml"


def test_a_key_defined_in_two_files_is_an_error_naming_both(project):
    frag(project, "10-a.yaml", "server:\n  port: 9000\n")
    frag(project, "20-b.yaml", "server:\n  port: 9001\n")
    with pytest.raises(
        ConfigurationError, match=r"`server.port` is defined in both webmind.d/10-a.yaml and webmind.d/20-b.yaml"
    ):
        ConfigService(project / "webmind.yaml").load()
    frag(project, "20-b.yaml", "sources: []\n")
    with pytest.raises(ConfigurationError, match="`sources` is defined in both webmind.yaml and webmind.d/20-b.yaml"):
        ConfigService(project / "webmind.yaml").load()


def test_include_files_globs_and_safety(project):
    (project / "datasets").mkdir()
    (project / "datasets" / "a.yaml").write_text(
        "- {id: a, connection: 'sqlite:///a.db', table: t, columns: [{name: x}]}\n"
    )
    (project / "datasets" / "b.yaml").write_text(
        "- {id: b, connection: 'sqlite:///b.db', table: t, columns: [{name: x}]}\n"
    )
    (project / "retrieval.yaml").write_text("top_k: 4\n")
    frag(project, "10-inc.yaml", "datasets: !include ../datasets/*.yaml\nretrieval: !include ../retrieval.yaml\n")
    cfg = ConfigService(project / "webmind.yaml").load().config
    assert [d.id for d in cfg.datasets] == ["a", "b"] and cfg.retrieval.top_k == 4
    outside = project.parent / f"outside-{project.name}.yaml"
    outside.write_text("top_k: 5\n")
    for bad, match in (
        (f"retrieval: !include ../../{outside.name}\n", "leaves the configuration directory"),
        (f"retrieval: !include {outside.as_posix()}\n", "relative path"),
        ("retrieval: !include ../missing.yaml\n", "matched no file"),
        ("retrieval: !include ../site\n", "matched no file|only reads"),
    ):
        frag(project, "10-inc.yaml", bad)
        with pytest.raises(ConfigurationError, match=match):
            ConfigService(project / "webmind.yaml").load()
    (project / "loop.yaml").write_text("x: !include loop.yaml\n")
    frag(project, "10-inc.yaml", "retrieval: !include ../loop.yaml\n")
    with pytest.raises(ConfigurationError, match="cycle"):
        ConfigService(project / "webmind.yaml").load()


# ----------------------------------------------------------------------------------------- semantic checks


def test_semantic_checks_flag_unknown_roles():
    data = yaml.safe_load(BASE)
    data["datasets"] = [
        {
            "id": "d",
            "connection": "sqlite:///d.db",
            "table": "t",
            "columns": [{"name": "dept"}, {"name": "pay", "access": {"visibility": "restricted", "roles": ["hr"]}}],
            "row_filters": [{"column": "dept", "equals_attribute": "department", "unless_roles": ["mngr"]}],
        }
    ]
    data["sources"][0]["path_rules"] = [{"pattern": "^x/", "access": {"visibility": "restricted", "roles": ["stafff"]}}]
    found = {(f.path, f.message) for f in ConfigService.check(config_from_dict(data))}
    assert any(p == "datasets[d].columns[pay].access.roles" and "'hr'" in m for p, m in found)
    assert any(p == "datasets[d].row_filters[0].unless_roles" and "'mngr'" in m for p, m in found)
    assert ConfigService.check(config_from_dict(yaml.safe_load(BASE))) == []  # a clean config has no findings
    assert any(p == "sources[docs].path_rules[0].access.roles" and "stafff" in m for p, m in found)
    assert all(f.severity == "warning" for f in ConfigService.check(config_from_dict(data)))


# ----------------------------------------------------------------------------------------- plan and apply


CANDIDATE = (
    BASE.replace("url: sqlite:///./data/webmind.db", "url: postgresql+psycopg://wm:hunter2@db/w").replace(
        "  provider: none\n", "  provider: ollama\n  model: llama3.2\n  api_key: sk-secret\n"
    )
    + """\
  - id: web
    type: website
    url: https://e.org
    headers: {X-Api-Key: k123}
embeddings:
  provider: ollama
  model: nomic-embed-text
"""
)


def test_plan_classifies_changes_and_masks_sensitive_values(project):
    svc = ConfigService(project / "webmind.yaml")
    assert svc.plan(BASE).changes == []
    assert yaml.safe_load(CANDIDATE)["sources"][1]["id"] == "web"  # the candidate is well-formed
    plan = svc.plan(CANDIDATE)
    by = {c.path: c for c in plan.changes}
    assert by["database.url"].after == "postgresql+psycopg://wm:***@db/w" and "restart" in by["database.url"].requires
    assert by["llm.api_key"].after == "(secret)" and by["llm.api_key"].before is None
    assert "reindex" in by["embeddings.provider"].requires
    assert by["sources[web].headers.X-Api-Key"].after == "(secret)" and "sync" in by["sources[web].url"].requires
    assert by["sources[web].url"].before == "(absent)"
    text = json.dumps([c.__dict__ for c in plan.changes], default=str)
    assert "hunter2" not in text and "sk-secret" not in text and "k123" not in text
    assert set(plan.requires) == {"restart", "reindex", "sync"}
    assert (project / "webmind.yaml").read_text(encoding="utf-8") == BASE  # plan writes nothing


def test_apply_is_atomic_validated_and_keeps_history(project):
    svc = ConfigService(project / "webmind.yaml")
    new = BASE.replace("name: Test", "name: Renamed")
    result = svc.apply(new)
    assert (project / "webmind.yaml").read_text(encoding="utf-8") == new
    assert result.backup is not None and result.backup.read_text(encoding="utf-8") == BASE
    assert result.backup.parent == project / ".webmind" / "history"
    with pytest.raises(ConfigurationError):
        svc.apply(new.replace("provider: none", "provider: nonsense"))  # invalid: nothing written
    assert (project / "webmind.yaml").read_text(encoding="utf-8") == new
    created = svc.apply("server:\n  port: 9100\n", target="webmind.d/30-server.yaml")
    assert created.backup is None and svc.load().config.server.port == 9100
    with pytest.raises(ConfigurationError, match="defined in both"):
        svc.apply("app:\n  name: Clash\n", target="webmind.d/40-clash.yaml")  # conflict: nothing written
    assert not (project / "webmind.d" / "40-clash.yaml").exists()
    with pytest.raises(ConfigurationError, match="changed since it was read"):
        svc.apply(new.replace("Renamed", "Again"), expected_sha256="0" * 64)


@pytest.mark.parametrize("target", ["../elsewhere.yaml", "site/x.yaml", "webmind.d/a.txt", "webmind.d/sub/a.yaml"])
def test_apply_only_targets_the_main_file_or_a_fragment(project, target):
    with pytest.raises(ConfigurationError, match="may only target"):
        ConfigService(project / "webmind.yaml").plan(BASE, target=target)


def test_a_crash_during_apply_leaves_the_old_file_intact(project, monkeypatch):
    def crash(src, dst):
        raise OSError("simulated power loss before rename")

    monkeypatch.setattr(cs.os, "replace", crash)
    with pytest.raises(OSError, match="simulated"):
        ConfigService(project / "webmind.yaml").apply(BASE.replace("Test", "Lost"))
    assert (project / "webmind.yaml").read_text(encoding="utf-8") == BASE
    assert not [p for p in project.iterdir() if p.name.startswith(".webmind.yaml.tmp")]


# ----------------------------------------------------------------------------------------- CLI


def test_cli_config_show_validate_plan_apply(project, capsys):
    cfg = str(project / "webmind.yaml")
    (project / "webmind.yaml").write_text(BASE.replace("provider: none", "provider: none\n  api_key: sk-hidden"))
    assert cli(["config", "show", "-c", cfg, "--json", "--origins"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["contract"] == {"version": 1, "policy_model": 1} and out["files"] == ["webmind.yaml"]
    assert out["effective"]["llm"]["api_key"] == "(secret)" and "sk-hidden" not in json.dumps(out)
    assert out["origins"]["app.name"] == "webmind.yaml"
    assert cli(["config", "validate", "-c", cfg]) == 0 and "configuration valid" in capsys.readouterr().out

    cand = project / "candidate.yaml"
    cand.write_text(BASE.replace("name: Test", "name: Planned"), encoding="utf-8")
    assert cli(["config", "plan", "-c", cfg, "--with", str(cand)]) == 0
    assert "app.name: 'Test' -> 'Planned'" in capsys.readouterr().out
    assert cli(["config", "apply", "-c", cfg, "--with", str(cand)]) == 1  # no --yes: nothing written
    assert "re-run with --yes" in capsys.readouterr().err and "Planned" not in (project / "webmind.yaml").read_text()
    assert cli(["config", "apply", "-c", cfg, "--with", str(cand), "--yes"]) == 0
    assert "restart WebMind" in capsys.readouterr().out and "Planned" in (project / "webmind.yaml").read_text()
    cand.write_text("server: {port: nope}\n", encoding="utf-8")
    assert cli(["config", "plan", "-c", cfg, "--with", str(cand), "--target", "webmind.d/10-x.yaml"]) == 2
    assert "server.port" in capsys.readouterr().err


def test_cli_connectors_add_writes_through_the_service(project, capsys):
    cfg = str(project / "webmind.yaml")
    assert cli(["connectors", "add", "-c", cfg, "--id", "web", "--type", "website", "--url", "https://e.org"]) == 0
    assert {s.id for s in load_config(cfg).sources} == {"docs", "web"}
    assert (project / "webmind.yaml.bak").exists() and list((project / ".webmind" / "history").iterdir())
    capsys.readouterr()
    frag(project, "10-sources.yaml", "datasets: []\n")
    assert cli(["connectors", "add", "-c", cfg, "--id", "w2", "--type", "website", "--url", "https://f.org"]) == 0
    (project / "webmind.d" / "10-sources.yaml").write_text("sources: []\n", encoding="utf-8")
    before = (project / "webmind.yaml").read_text(encoding="utf-8")
    assert cli(["connectors", "add", "-c", cfg, "--id", "w3", "--type", "website", "--url", "https://g.org"]) == 2
    assert "defined in both" in capsys.readouterr().err
    assert (project / "webmind.yaml").read_text(encoding="utf-8") == before


def test_doctor_lists_fragments_and_semantic_warnings(project, capsys):
    frag(project, "10-roles.yaml", "server:\n  port: 9002\n")
    typo = BASE + "    path_rules:\n      - {pattern: '^x/', access: {visibility: restricted, roles: [stafff]}}\n"
    (project / "webmind.yaml").write_text(typo, encoding="utf-8")
    cli(["doctor", "-c", str(project / "webmind.yaml")])
    out = capsys.readouterr().out
    assert "configuration files: webmind.yaml, webmind.d/10-roles.yaml" in out
    assert "unknown role 'stafff'" in out


# ----------------------------------------------------------------------------------------- admin API


@pytest.fixture
def api(project, monkeypatch):
    from webmind.api.app import create_app

    (project / "webmind.yaml").write_text(
        BASE.replace("url: sqlite:///./data/webmind.db", "url: sqlite:///./data/webmind.db")
        + "server:\n  admin_api_key: admin-key-0123456789abcdef\n"
        + "  cors_origins: []\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("C1_SERVER_SECRET", "do-not-leak-0123456789")
    svc = ConfigService(project / "webmind.yaml")
    cfg = svc.load().config
    with TestClient(create_app(cfg, config_service=svc)) as client:
        yield client, project


ADMIN = {"X-WebMind-Admin-Key": "admin-key-0123456789abcdef"}


def test_admin_config_show_is_masked_and_reports_drift(api):
    client, project = api
    assert client.get("/v1/admin/config").status_code == 401
    body = client.get("/v1/admin/config", headers=ADMIN).json()
    assert body["contract"] == {"version": 1, "policy_model": 1} and body["files"] == ["webmind.yaml"]
    assert body["effective"]["server"]["admin_api_key"] == "(secret)" and body["on_disk_differs"] is False
    text = (project / "webmind.yaml").read_text(encoding="utf-8")
    (project / "webmind.yaml").write_text(text.replace("name: Test", "name: Edited"), encoding="utf-8")
    assert client.get("/v1/admin/config", headers=ADMIN).json()["on_disk_differs"] is True


def test_admin_validate_and_plan_never_return_values(api):
    client, project = api
    text = (project / "webmind.yaml").read_text(encoding="utf-8")
    leak = text.replace("name: Test", "name: ${C1_SERVER_SECRET}")
    r = client.post("/v1/admin/config/plan", json={"content": leak}, headers=ADMIN)
    assert r.status_code == 200 and r.json()["changes"] == [{"path": "app.name", "requires": ["restart"]}]
    assert "do-not-leak" not in r.text
    bad = text.replace("name: Test", "name: Test\n  environment: ${C1_SERVER_SECRET}")
    r = client.post("/v1/admin/config/validate", json={"content": bad}, headers=ADMIN)
    assert r.status_code == 422 and "do-not-leak" not in r.text
    assert r.json()["problems"][0]["path"] == "app.environment"
    (project / "other.yaml").write_text("top_k: 3\n", encoding="utf-8")
    r = client.post("/v1/admin/config/plan", json={"content": text + "retrieval: !include other.yaml\n"}, headers=ADMIN)
    assert r.status_code == 422  # remote candidates cannot read server files through !include
    r = client.post("/v1/admin/config/plan", json={"content": text, "target": "../x.yaml"}, headers=ADMIN)
    assert r.status_code == 422 and "may only target" in r.text


def test_admin_config_endpoints_without_files_and_audit(project, monkeypatch):
    from webmind.api.app import create_app

    cfg = config_from_dict(
        yaml.safe_load(BASE) | {"server": {"admin_api_key": "admin-key-0123456789abcdef"}}, base_dir=project
    )
    with TestClient(create_app(cfg)) as client:  # programmatic app: no file set
        assert client.get("/v1/admin/config", headers=ADMIN).json()["files"] is None
        assert client.post("/v1/admin/config/plan", json={"content": BASE}, headers=ADMIN).status_code == 409
        events = client.get("/v1/admin/audit", headers=ADMIN).json()["events"]
        assert any(e["action"] == "admin:config:show" for e in events)


def test_serve_hands_the_same_service_to_the_api(project, monkeypatch):
    import uvicorn

    captured = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: captured.setdefault("app", app))
    (project / "webmind.yaml").write_text(
        BASE + "server:\n  admin_api_key: admin-key-0123456789abcdef\n", encoding="utf-8"
    )
    frag(project, "10-x.yaml", "retrieval:\n  top_k: 7\n")
    assert cli(["serve", "-c", str(project / "webmind.yaml")]) == 0
    with TestClient(captured["app"]) as client:
        body = client.get("/v1/admin/config", headers=ADMIN).json()
    assert body["files"] == ["webmind.yaml", "webmind.d/10-x.yaml"] and body["effective"]["retrieval"]["top_k"] == 7
