"""Every configuration file shipped in the repository must validate."""

from pathlib import Path

import pytest

from webmind.core.config import load_config

ROOT = Path(__file__).resolve().parents[2]
CONFIGS = [
    ROOT / "examples" / "basic-website" / "webmind.yaml",
    ROOT / "examples" / "local-llm" / "webmind.yaml",
    ROOT / "deployments" / "docker" / "webmind.yaml",
]


@pytest.mark.parametrize("path", CONFIGS, ids=lambda p: str(p.relative_to(ROOT)))
def test_shipped_config_is_valid(path, monkeypatch):
    monkeypatch.setenv("WEBMIND_JWT_SECRET", "x" * 48)
    monkeypatch.setenv("WEBMIND_DATABASE_URL", "postgresql+psycopg://u:p@db:5432/webmind")
    cfg = load_config(path)
    assert cfg.security.read_only_default is True


def test_cli_init_creates_valid_config(tmp_path, monkeypatch):
    from webmind.cli.main import main

    assert main(["init", str(tmp_path), "--yes", "--source", "./site", "--auth", "host_application"]) == 0
    env = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "WEBMIND_JWT_SECRET=" in env and ".env" in (tmp_path / ".gitignore").read_text(encoding="utf-8")
    monkeypatch.delenv("WEBMIND_JWT_SECRET", raising=False)
    cfg = load_config(tmp_path / "webmind.yaml")  # picks secrets up from the generated .env
    assert cfg.security.authentication.mode == "host_application"
    assert main(["init", str(tmp_path), "--yes"]) == 1  # refuses to overwrite


def test_cli_index_and_ask(tmp_path, capsys):
    from webmind.cli.main import main

    site = tmp_path / "site"
    site.mkdir()
    (site / "faq.md").write_text("# FAQ\n## Opening hours\nWe are open from 9 to 5 on weekdays.\n", encoding="utf-8")
    assert main(["init", str(tmp_path), "--yes", "--source", "./site"]) == 0
    cfg = str(tmp_path / "webmind.yaml")
    assert main(["index", "--config", cfg]) == 0
    assert "new=1" in capsys.readouterr().out
    assert main(["ask", "When are you open?", "--user", "alice", "--role", "member", "--config", cfg]) == 0
    assert "9 to 5" in capsys.readouterr().out
    assert main(["connectors", "list", "--config", cfg]) == 0


def test_shipped_governance_v2_fragment_applies_to_the_demo(tmp_path, monkeypatch):
    """examples/basic-website/governance-v2.yaml merges into the demo as a webmind.d fragment and validates."""
    import shutil

    from webmind.core.config_service import ConfigService

    monkeypatch.setenv("WEBMIND_JWT_SECRET", "x" * 48)
    shutil.copy(ROOT / "examples" / "basic-website" / "webmind.yaml", tmp_path / "webmind.yaml")
    (tmp_path / "webmind.d").mkdir()
    shutil.copy(
        ROOT / "examples" / "basic-website" / "governance-v2.yaml", tmp_path / "webmind.d" / "30-governance.yaml"
    )
    loaded = ConfigService(tmp_path / "webmind.yaml").load()
    assert loaded.config.policy_model == 2
    assert [st.id for st in loaded.config.security.policies] == [
        "students-never-read-internal",
        "reviewers-see-finished-work-only",
        "revenue-for-finance-staff",
    ]
    assert loaded.origins["policy_model"] == "webmind.d/30-governance.yaml"
    assert [f for f in loaded.findings if f.severity == "error"] == []


def test_shipped_tenant_governance_fragment_applies_to_the_demo(tmp_path, monkeypatch):
    """examples/basic-website/governance-tenants.yaml (G3) merges into the demo and validates."""
    import shutil

    from webmind.core.config_service import ConfigService

    monkeypatch.setenv("WEBMIND_JWT_SECRET", "x" * 48)
    shutil.copy(ROOT / "examples" / "basic-website" / "webmind.yaml", tmp_path / "webmind.yaml")
    (tmp_path / "webmind.d").mkdir()
    shutil.copy(
        ROOT / "examples" / "basic-website" / "governance-tenants.yaml", tmp_path / "webmind.d" / "30-governance.yaml"
    )
    cfg = ConfigService(tmp_path / "webmind.yaml").load()
    assert cfg.config.policy_model == 2 and cfg.config.tenant_mode
    assert [st.id for st in cfg.config.security.policies] == ["suspended-accounts-read-nothing"]
    assert [st.id for st in cfg.config.security.tenants["default"].policies] == [
        "students-never-read-internal",
        "reviewers-see-finished-work-only",
        "revenue-for-finance-staff",
    ]
    assert [f for f in cfg.findings if f.severity == "error"] == []


def test_shipped_identity_providers_fragment_applies_with_tenant_governance(tmp_path, monkeypatch):
    """examples/basic-website/identity-providers.yaml (G1) merges with governance-tenants.yaml and validates."""
    import shutil

    from webmind.core.config_service import ConfigService

    monkeypatch.setenv("WEBMIND_JWT_SECRET", "x" * 48)
    demo = ROOT / "examples" / "basic-website"
    shutil.copy(demo / "webmind.yaml", tmp_path / "webmind.yaml")
    (tmp_path / "webmind.d").mkdir()
    shutil.copy(demo / "governance-tenants.yaml", tmp_path / "webmind.d" / "30-governance.yaml")
    shutil.copy(demo / "identity-providers.yaml", tmp_path / "webmind.d" / "40-identity.yaml")
    loaded = ConfigService(tmp_path / "webmind.yaml").load()
    cfg = loaded.config
    assert [(t, p.id, p.issuer.split("/")[2]) for t, p in cfg.identity_providers()] == [
        ("default", "lumen-entra", "login.microsoftonline.com"),
        ("partner", "partner-keycloak", "sso.partner.example"),
    ]
    assert cfg.security.roles_for("partner")["editor"].inherits == ["employee"]
    assert [f for f in loaded.findings if f.severity == "error"] == []
