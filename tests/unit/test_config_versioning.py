"""C0: explicit configuration versioning (``version``, ``policy_model``) without behaviour changes."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from webmind.cli.main import main as cli
from webmind.core.config import (
    SUPPORTED_CONFIG_VERSIONS,
    SUPPORTED_POLICY_MODELS,
    WebMindConfig,
    config_from_dict,
    load_config,
)
from webmind.core.errors import ConfigurationError

ROOT = Path(__file__).resolve().parents[2]
SHIPPED = [
    ROOT / "examples" / "basic-website" / "webmind.yaml",
    ROOT / "examples" / "basic-website" / "webmind-ollama.yaml",
    ROOT / "examples" / "local-llm" / "webmind.yaml",
    ROOT / "deployments" / "docker" / "webmind.yaml",
]
# A representative 0.1 configuration (no version keys), exercising most sections.
LEGACY = {
    "app": {"name": "Legacy", "default_tenant": "default"},
    "database": {"url": "sqlite:///./data/webmind.db"},
    "llm": {"provider": "none"},
    "security": {
        "authentication": {
            "mode": "host_application",
            "jwt": {"algorithms": ["HS256"], "secret": "s" * 40},
        },
        "roles": {"public": {"capabilities": ["chat", "documents:read"]}, "staff": {"inherits": ["public"]}},
    },
    "sources": [
        {
            "id": "docs",
            "type": "filesystem",
            "path": "./site",
            "access": {"visibility": "public"},
            "path_rules": [{"pattern": "^internal/", "access": {"visibility": "restricted", "roles": ["staff"]}}],
        }
    ],
}


def cfg(**keys):
    return config_from_dict({**LEGACY, **keys}, base_dir=".")


def _err(**keys) -> str:
    with pytest.raises(ConfigurationError) as info:
        cfg(**keys)
    return str(info.value)


# ----------------------------------------------------------------------------------------- the contract


def test_supported_values_are_exactly_one():
    assert SUPPORTED_CONFIG_VERSIONS == (1,) and SUPPORTED_POLICY_MODELS == (1, 2)


def test_neither_key_defaults_to_one_and_is_not_marked_explicit():
    c = cfg()
    assert (c.version, c.policy_model) == (1, 1)
    assert not {"version", "policy_model"} & c.model_fields_set


def test_only_version():
    c = cfg(version=1)
    assert (c.version, c.policy_model) == (1, 1) and "version" in c.model_fields_set
    assert "policy_model" not in c.model_fields_set


def test_only_policy_model():
    c = cfg(policy_model=1)
    assert (c.version, c.policy_model) == (1, 1) and "policy_model" in c.model_fields_set
    assert "version" not in c.model_fields_set


def test_both_explicit():
    c = cfg(version=1, policy_model=1)
    assert (c.version, c.policy_model) == (1, 1) and {"version", "policy_model"} <= c.model_fields_set


@pytest.mark.parametrize("value", [2, 3, 99, 10**12, "2"])
def test_future_config_version_is_rejected_with_guidance(value):
    msg = _err(version=value)
    assert "`version:" in msg and "is not supported (supported: 1)" in msg and "upgrade WebMind" in msg


@pytest.mark.parametrize("value", [0, -1, "0"])
def test_config_version_below_one_is_rejected(value):
    assert "configuration versions start at 1" in _err(version=value)


@pytest.mark.parametrize("value", [2, "2"])
def test_policy_model_two_is_supported_explicitly(value):
    c = cfg(policy_model=value)
    assert c.policy_model == 2 and "policy_model" in c.model_fields_set  # opt-in, never a default


@pytest.mark.parametrize("value", [3, 99, "3"])
def test_policy_models_beyond_two_are_rejected(value):
    msg = _err(policy_model=value)
    assert "`policy_model:" in msg and "(supported: 1, 2)" in msg
    assert "implements policy models 1 and 2" in msg


@pytest.mark.parametrize("value", [0, -3])
def test_policy_model_below_one_is_rejected(value):
    assert "policy models start at 1" in _err(policy_model=value)


@pytest.mark.parametrize("key", ["version", "policy_model"])
@pytest.mark.parametrize(
    "value", [True, False, None, 1.0, 1.5, "1.0", "v1", "one", "1 2", "-1", "+1", "0x1", [1], {"v": 1}]
)
def test_invalid_types_and_malformed_values_are_rejected_not_coerced(key, value):
    msg = _err(**{key: value})
    assert f"`{key}`" in msg and ("whole number" in msg or "not supported" in msg)


@pytest.mark.parametrize("key", ["version", "policy_model"])
def test_explicit_empty_string_is_rejected_not_silently_defaulted(key):
    assert f"`{key}` is empty" in _err(**{key: ""})


@pytest.mark.parametrize("key", ["version", "policy_model"])
@pytest.mark.parametrize("value", ["1", " 1 ", "01"])
def test_whole_number_strings_are_accepted(key, value):
    assert getattr(cfg(**{key: value}), key) == 1


# ----------------------------------------------------------------------------------------- every loading path


def _write(tmp_path: Path, extra: str) -> Path:
    p = tmp_path / "webmind.yaml"
    p.write_text(extra + yaml.safe_dump(LEGACY, sort_keys=False), encoding="utf-8")
    return p


def test_yaml_file_path(tmp_path):
    assert load_config(_write(tmp_path, "")).version == 1
    c = load_config(_write(tmp_path, "version: 1\npolicy_model: 1\n"))
    assert {"version", "policy_model"} <= c.model_fields_set
    with pytest.raises(ConfigurationError, match="not supported"):
        load_config(_write(tmp_path, "version: 2\n"))
    with pytest.raises(ConfigurationError, match="whole number"):
        load_config(_write(tmp_path, "policy_model: yes\n"))  # YAML boolean
    with pytest.raises(ConfigurationError, match="whole number"):
        load_config(_write(tmp_path, "version:\n"))  # explicit null
    with pytest.raises(ConfigurationError, match="is empty"):
        load_config(_write(tmp_path, 'version: ""\n'))


def test_environment_variable_substitution_path(tmp_path, monkeypatch):
    path = _write(tmp_path, "version: ${WM_CFG_VERSION:-1}\npolicy_model: ${WM_POLICY_MODEL:-1}\n")
    monkeypatch.delenv("WM_CFG_VERSION", raising=False)
    monkeypatch.delenv("WM_POLICY_MODEL", raising=False)
    c = load_config(path)
    assert (c.version, c.policy_model) == (1, 1)
    monkeypatch.setenv("WM_CFG_VERSION", "1")
    assert load_config(path).version == 1
    monkeypatch.setenv("WM_CFG_VERSION", "2")
    with pytest.raises(ConfigurationError, match="not supported"):
        load_config(path)
    monkeypatch.setenv("WM_CFG_VERSION", "1")
    monkeypatch.setenv("WM_POLICY_MODEL", "3")
    with pytest.raises(ConfigurationError, match="not supported"):
        load_config(path)
    monkeypatch.setenv("WM_POLICY_MODEL", "true")
    with pytest.raises(ConfigurationError, match="whole number"):
        load_config(path)
    # An unset variable without a default means "not configured", like every other key: the default applies.
    unset = _write(tmp_path, "version: ${WM_NOT_SET_ANYWHERE:-}\n")
    assert load_config(unset).version == 1


def test_webmind_config_environment_selects_the_file(tmp_path, monkeypatch):
    monkeypatch.setenv("WEBMIND_CONFIG", str(_write(tmp_path, "version: 2\n")))
    with pytest.raises(ConfigurationError, match="not supported"):
        load_config()


def test_direct_model_construction_follows_the_same_rules():
    assert WebMindConfig().version == 1
    assert WebMindConfig(version="1", policy_model=1).policy_model == 1
    for bad in ({"version": 2}, {"policy_model": 3}, {"version": True}, {"policy_model": 1.0}, {"version": ""}):
        with pytest.raises(ValidationError):
            WebMindConfig.model_validate(bad)


def test_sdk_path(tmp_path):
    from webmind import WebMind

    assert WebMind(_write(tmp_path, "policy_model: 1\n")).config.policy_model == 1
    with pytest.raises(ConfigurationError, match="not supported"):
        WebMind(_write(tmp_path, "policy_model: 3\n"))


def test_cli_init_writes_explicit_keys_that_load(tmp_path):
    assert cli(["init", str(tmp_path), "--yes", "--source", "./site"]) == 0
    text = (tmp_path / "webmind.yaml").read_text(encoding="utf-8")
    assert "\nversion: 1 " in text and "\npolicy_model: 1 " in text
    c = load_config(tmp_path / "webmind.yaml")
    assert (c.version, c.policy_model) == (1, 1) and {"version", "policy_model"} <= c.model_fields_set


def test_cli_connectors_add_preserves_the_keys(tmp_path):
    path = _write(tmp_path, "version: 1\npolicy_model: 1\n")
    assert (
        cli(["connectors", "add", "-c", str(path), "--id", "web", "--type", "website", "--url", "https://e.org"]) == 0
    )
    rewritten = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert rewritten["version"] == 1 and rewritten["policy_model"] == 1
    assert {s.id for s in load_config(path).sources} == {"docs", "web"}


def test_cli_rejects_unsupported_versions_early_with_the_message(tmp_path, capsys):
    path = _write(tmp_path, "version: 7\n")
    assert cli(["migrate", "--status", "-c", str(path)]) == 2
    err = capsys.readouterr().err
    assert "configuration error" in err and "`version: 7` is not supported" in err
    assert not (tmp_path / "data").exists()  # failed before touching any database


def test_doctor_reports_the_contract(tmp_path, capsys):
    (tmp_path / "site").mkdir()
    cli(["doctor", "-c", str(_write(tmp_path, "version: 1\n"))])
    out = capsys.readouterr().out
    assert "configuration contract: version 1 (explicit), policy model 1 (default)" in out


# ----------------------------------------------------------------------------------------- compatibility


@pytest.mark.parametrize("path", SHIPPED, ids=lambda p: str(p.relative_to(ROOT)))
def test_shipped_0_1_configs_load_unchanged(path, monkeypatch):
    monkeypatch.setenv("WEBMIND_JWT_SECRET", "x" * 48)
    monkeypatch.setenv("WEBMIND_DATABASE_URL", "postgresql+psycopg://u:p@db:5432/webmind")
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert "version" not in raw and "policy_model" not in raw  # genuine 0.1-style files
    c = load_config(path)
    assert (c.version, c.policy_model) == (1, 1)
    # Adding the explicit keys changes nothing else in the effective configuration.
    explicit = config_from_dict({"version": 1, "policy_model": 1, **raw}, base_dir=path.parent)
    assert explicit.model_dump(exclude={"version", "policy_model"}) == c.model_dump(exclude={"version", "policy_model"})


def test_the_0_1_fixture_generator_config_still_loads():
    """The configuration the committed 0.1 code used to build tests/fixtures/webmind_0_1.sql."""
    data = yaml.safe_load((ROOT / "examples" / "basic-website" / "webmind.yaml").read_text(encoding="utf-8"))
    data["security"]["authentication"]["jwt"]["secret"] = "fixture-secret-" + "f" * 40
    data["llm"] = {"provider": "none"}
    assert config_from_dict(data, base_dir=ROOT / "examples" / "basic-website").version == 1


async def test_versioned_and_unversioned_configs_authorize_identically(demo_dir):
    from tests.conftest import demo_config_dict

    from webmind.runtime import WebMindRuntime
    from webmind.security.explain import explain_dataset, explain_resource, principal_from_args

    results = []
    for extra in ({}, {"version": 1, "policy_model": 1}):
        rt = WebMindRuntime(config_from_dict({**demo_config_dict(demo_dir), **extra}, base_dir=demo_dir))
        await rt.initialize()
        await rt.sync()
        out = []
        for roles, attrs in (([], {}), (["employee"], {"department": "research"}), (["admin"], {})):
            p = (
                principal_from_args(rt, anonymous=True)
                if not roles
                else principal_from_args(rt, user="u", roles=roles, attributes=attrs)
            )
            out.append(sorted(p.capabilities))
            out.append(sorted(r["url"] for r in rt.list_resources(p)))
            for uri in ("internal/staff-handbook.html", "research-report-q1-2026.pdf", "about.html"):
                out.append(explain_resource(rt, p, uri).decision)
            for ds, col in (("projects", None), ("projects", "budget")):
                e = explain_dataset(rt, p, ds, column=col, action="analytics")
                out.append((e.decision, e.row_scope))
        results.append(out)
        await rt.close()
    assert results[0] == results[1]
