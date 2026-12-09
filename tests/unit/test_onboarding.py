"""First-run experience: guided init, secure defaults, and actionable doctor output."""

from __future__ import annotations

import builtins

import pytest

from webmind.cli import onboarding as ob
from webmind.cli.main import main
from webmind.core.config import load_config


def _docs(tmp_path):
    d = tmp_path / "docs"
    d.mkdir()
    (d / "a.md").write_text("# Leave\nStaff get 25 days of leave.\n", encoding="utf-8")
    return d


def test_folder_defaults_to_restricted_members_with_signed_tokens(tmp_path):
    _docs(tmp_path)
    assert main(["init", str(tmp_path), "--yes", "--source", "./docs"]) == 0
    cfg = load_config(tmp_path / "webmind.yaml")
    src = cfg.sources[0]
    assert src.access.visibility == "restricted" and src.access.roles == ["member", "admin"]
    assert cfg.security.authentication.mode == "host_application"


def test_the_generated_admin_role_reads_what_members_read_and_a_stranger_does_not(tmp_path, capsys):
    # roles in source rules match literally (inheritance widens capabilities, not document access), so the
    # generated rule names the generated admin role explicitly
    _docs(tmp_path)
    assert main(["init", str(tmp_path), "--yes", "--source", "./docs"]) == 0
    cfg = ["-c", str(tmp_path / "webmind.yaml")]
    assert main(["index", *cfg]) == 0
    for role, expect in (("admin", True), ("member", True), ("public", False)):
        capsys.readouterr()
        main(["ask", "How many days of leave?", "--user", "u", "--role", role, *cfg])
        assert ("25 days" in capsys.readouterr().out) is expect, role


def test_website_and_explicit_public_stay_public(tmp_path):
    assert main(["init", str(tmp_path), "--yes", "--source", "https://example.org"]) == 0
    assert load_config(tmp_path / "webmind.yaml").sources[0].access.visibility == "public"
    other = tmp_path / "b"
    assert main(["init", str(other), "--yes", "--source", "./docs", "--access", "public"]) == 0
    assert load_config(other / "webmind.yaml").sources[0].access.visibility == "public"


def test_closed_input_aborts_cleanly_and_writes_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(ob, "isatty", lambda: True)

    def eof(_prompt=""):
        raise EOFError

    monkeypatch.setattr(builtins, "input", eof)
    assert main(["init", str(tmp_path)]) == 130
    assert "nothing was written" in capsys.readouterr().err
    assert not (tmp_path / "webmind.yaml").exists() and not (tmp_path / ".env").exists()


def test_interactive_answers_drive_the_config(tmp_path, monkeypatch):
    _docs(tmp_path)
    monkeypatch.setattr(ob, "isatty", lambda: True)
    answers = iter(["myapp", "./docs", "public", "none", "hashing", ""])  # name, source, access, llm, emb, database
    monkeypatch.setattr(builtins, "input", lambda _p="": next(answers))
    assert main(["init", str(tmp_path)]) == 0
    cfg = load_config(tmp_path / "webmind.yaml")
    assert cfg.app.name == "myapp" and cfg.sources[0].access.visibility == "public"


def test_interactive_bad_folder_is_reasked(tmp_path, monkeypatch):
    _docs(tmp_path)
    monkeypatch.setattr(ob, "isatty", lambda: True)
    answers = iter(["app", "./nope", "./docs", "", "", "", ""])
    monkeypatch.setattr(builtins, "input", lambda _p="": next(answers))
    assert main(["init", str(tmp_path)]) == 0
    assert load_config(tmp_path / "webmind.yaml").sources[0].path == "./docs"


def test_postgres_url_goes_to_env_not_yaml(tmp_path):
    url = "postgresql+psycopg://u:s3cretpw@db:5432/w"
    assert main(["init", str(tmp_path), "--yes", "--source", "./x", "--database", url]) == 0
    assert "s3cretpw" not in (tmp_path / "webmind.yaml").read_text(encoding="utf-8")
    assert f"WEBMIND_DATABASE_URL={url}" in (tmp_path / ".env").read_text(encoding="utf-8")


def test_bad_database_value_is_rejected_before_writing(tmp_path, capsys):
    assert main(["init", str(tmp_path), "--yes", "--database", "mysql://x"]) == 2
    assert not (tmp_path / "webmind.yaml").exists()


def test_provider_config_references_env_and_never_embeds_keys(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-secret-value")
    assert main(["init", str(tmp_path), "--yes", "--source", "./x", "--llm", "anthropic"]) == 0
    text = (tmp_path / "webmind.yaml").read_text(encoding="utf-8")
    assert "${ANTHROPIC_API_KEY}" in text and "sk-ant-secret-value" not in text
    assert "sk-ant-secret-value" not in (tmp_path / ".env").read_text(encoding="utf-8")


def test_rerun_with_force_keeps_existing_secrets(tmp_path):
    assert main(["init", str(tmp_path), "--yes"]) == 0
    before = (tmp_path / ".env").read_text(encoding="utf-8")
    assert main(["init", str(tmp_path), "--yes", "--force"]) == 0
    assert (tmp_path / ".env").read_text(encoding="utf-8") == before


def test_inspect_source_reports_missing_empty_and_counts(tmp_path):
    assert "does not exist" in ob.inspect_source("./nope", tmp_path).problems[0]
    (tmp_path / "empty").mkdir()
    assert "no html" in ob.inspect_source("empty", tmp_path).problems[0]
    _docs(tmp_path)
    found = ob.inspect_source("docs", tmp_path)
    assert found.files == 1 and not found.problems


def test_doctor_names_the_missing_library_and_how_to_install_it(tmp_path, monkeypatch, capsys):
    assert main(["init", str(tmp_path), "--yes", "--source", "./x", "--llm", "anthropic"]) == 0
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    monkeypatch.setattr(ob, "has_module", lambda name: name != "anthropic")
    assert main(["doctor", "-c", str(tmp_path / "webmind.yaml")]) == 1
    assert "pip install 'webmind[anthropic]'" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("provider", "error", "expect"),
    [
        ("ollama", "Client error '404 Not Found'", "ollama pull"),
        ("ollama", "All connection attempts failed", "ollama serve"),
        ("openai", "401 Unauthorized", "WEBMIND_LLM_API_KEY"),
    ],
)
def test_llm_fix_is_specific(provider, error, expect):
    class Cfg:
        class llm:  # noqa: N801
            model = "m"

    Cfg.llm.provider = provider
    assert expect in ob.llm_fix(Cfg, error)


@pytest.mark.parametrize("value", ["./my docs # private", "./a: b", 'dir "quoted"', "./x\\y", "- item"])
def test_special_characters_in_the_source_path_survive_round_trip(tmp_path, value):
    assert main(["init", str(tmp_path), "--yes", "--source", value]) == 0
    cfg = load_config(tmp_path / "webmind.yaml")
    assert cfg.sources[0].path == value and len(cfg.sources) == 1


def test_application_name_cannot_inject_configuration(tmp_path, monkeypatch):
    _docs(tmp_path)
    monkeypatch.setattr(ob, "isatty", lambda: True)
    answers = iter(["x\nsecurity: {}", "./docs", "", "", "", ""])
    # a newline cannot arrive from input(); a colon and hash can
    answers = iter(["my: app # x", "./docs", "", "", "", ""])
    monkeypatch.setattr(builtins, "input", lambda _p="": next(answers))
    assert main(["init", str(tmp_path)]) == 0
    assert load_config(tmp_path / "webmind.yaml").app.name == "my: app # x"


def test_a_newly_given_database_replaces_the_old_one_but_secrets_stay(tmp_path):
    assert main(["init", str(tmp_path), "--yes"]) == 0
    first = dict(ln.split("=", 1) for ln in (tmp_path / ".env").read_text(encoding="utf-8").splitlines() if "=" in ln)
    url = "postgresql+psycopg://u:p@h/db"
    assert main(["init", str(tmp_path), "--yes", "--force", "--database", url]) == 0
    now = dict(ln.split("=", 1) for ln in (tmp_path / ".env").read_text(encoding="utf-8").splitlines() if "=" in ln)
    assert now["WEBMIND_DATABASE_URL"] == url
    assert now["WEBMIND_JWT_SECRET"] == first["WEBMIND_JWT_SECRET"]


def test_multiline_database_value_is_refused_before_anything_is_written(tmp_path):
    assert main(["init", str(tmp_path), "--yes", "--database", "postgresql://x\nEVIL=1"]) == 2
    assert not (tmp_path / "webmind.yaml").exists() and not (tmp_path / ".env").exists()
