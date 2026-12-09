"""First-run experience: ``webmind init`` (guided setup) and the readiness hints ``webmind doctor`` prints.

This module only *decides and writes configuration*. Everything it relies on already exists: the configuration
loader and its validation, the file connector's own listing and parser detection, and the ``doctor`` / ``index`` /
``ask`` commands (``init`` runs those same commands, it does not reimplement them).

Rules it keeps:

- Nothing is written until every question is answered, so Ctrl-C or a closed terminal leaves nothing half-done.
- Secrets go to ``.env`` (git-ignored, mode 0600 where the OS supports it), never to ``webmind.yaml``, and are never echoed.
- A local folder is indexed as **restricted** (signed-in members) unless the person says it is public.
"""

from __future__ import annotations

import getpass
import importlib.util
import json
import os
import secrets
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------------------------------- catalogs


@dataclass(frozen=True)
class Provider:
    label: str
    model: str | None = None
    key_env: str | None = None  # environment variable that holds the API key (None: no key)
    key_required: bool = False
    extra: str | None = None  # pip extra that installs the client library
    module: str | None = None  # importable module that proves the extra is installed
    base_url: str | None = None
    base_url_env: str | None = None
    help: str = ""


LLM_PROVIDERS: dict[str, Provider] = {
    "none": Provider("none (no language model: answers are quoted passages with citations)", help="no setup needed"),
    "ollama": Provider(
        "Ollama (a model running on your own machine)",
        model="llama3.1",
        base_url="http://localhost:11434",
        base_url_env="OLLAMA_URL",
        help="install Ollama, then `ollama pull llama3.1`",
    ),
    "openai": Provider(
        "OpenAI or any OpenAI-compatible endpoint",
        model="gpt-4o-mini",
        key_env="WEBMIND_LLM_API_KEY",
        base_url="https://api.openai.com/v1",
        base_url_env="WEBMIND_LLM_BASE_URL",
        help="an API key (a local compatible server may not need one)",
    ),
    "anthropic": Provider(
        "Anthropic Claude",
        model="claude-opus-5-5",
        key_env="ANTHROPIC_API_KEY",
        key_required=True,
        extra="anthropic",
        module="anthropic",
        help="an Anthropic API key",
    ),
}

EMBEDDING_PROVIDERS: dict[str, Provider] = {
    "hashing": Provider("hashing (built in, nothing to install; matches words, not meaning)"),
    "ollama": Provider(
        "Ollama embeddings (semantic search, local)",
        model="nomic-embed-text",
        base_url="http://localhost:11434",
        base_url_env="OLLAMA_URL",
        help="`ollama pull nomic-embed-text`",
    ),
    "openai": Provider(
        "OpenAI-compatible embeddings (semantic search)",
        model="text-embedding-3-small",
        key_env="WEBMIND_EMBEDDINGS_API_KEY",
        base_url="https://api.openai.com/v1",
        base_url_env="WEBMIND_EMBEDDINGS_BASE_URL",
    ),
    "sentence_transformers": Provider(
        "sentence-transformers (semantic search, local, downloads a model)",
        model="sentence-transformers/all-MiniLM-L6-v2",
        extra="local-embeddings",
        module="sentence_transformers",
    ),
}

# Parsers a file kind needs: kind -> (pip extra, importable module)
PARSER_EXTRAS = {"pdf": ("pdf", "pypdf"), "docx": ("docx", "docx"), "xlsx": ("xlsx", "openpyxl")}
FILE_GLOBS = {
    "html": "**/*.html",
    "markdown": "**/*.md",
    "text": "**/*.txt",
    "pdf": "**/*.pdf",
    "docx": "**/*.docx",
    "xlsx": "**/*.xlsx",
    "pptx": "**/*.pptx",
}
DEFAULT_GLOBS = ["**/*.html", "**/*.md", "**/*.txt", "**/*.pdf"]  # what `init` has always written


def q(value: str) -> str:
    """A YAML scalar for user-typed text. JSON strings are valid YAML, so ``#``, ``:`` and quotes cannot truncate the
    value or add keys; ``${VAR}`` references inside are still substituted by the configuration loader."""
    return json.dumps(value, ensure_ascii=False)


def has_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def install_hint(extra: str) -> str:
    return f"pip install 'webmind[{extra}]'"


# ------------------------------------------------------------------------------------------------------ prompts


class Aborted(Exception):
    """The person cancelled (Ctrl-C) or the terminal closed before the questions were answered."""


class InitError(Exception):
    """A choice that cannot work; the message says what to do instead."""


class Prompter:
    def __init__(self, interactive: bool, *, read: Callable[[str], str] | None = None) -> None:
        self.interactive = interactive
        self._read = read or input

    def _line(self, text: str) -> str:
        try:
            return self._read(text).strip()
        except (EOFError, KeyboardInterrupt):
            raise Aborted from None

    def ask(self, prompt: str, default: str, *, check: Callable[[str], str | None] | None = None) -> str:
        """The answer, or ``default`` without asking when not interactive. ``check`` returns a problem or None; an
        interactive person is asked again, a script is told about it later by the caller."""
        if not self.interactive:
            return default
        for _ in range(5):
            value = self._line(f"{prompt} [{default}]: ") or default
            problem = check(value) if check else None
            if problem is None:
                return value
            print(f"  {problem}")
        raise InitError(f"{prompt}: no usable answer")

    def choice(self, prompt: str, options: dict[str, str], default: str) -> str:
        if not self.interactive:
            return default
        print(prompt)
        for key, label in options.items():
            print(f"  {key:<22} {label}")
        for _ in range(5):
            value = (self._line(f"Choose [{default}]: ") or default).lower()
            if value in options:
                return value
            print(f"  '{value}' is not one of: {', '.join(options)}")
        raise InitError(f"{prompt.strip()}: no valid choice")

    def secret(self, prompt: str) -> str:
        """A secret typed without echo (Enter skips). Never shown, never stored in webmind.yaml."""
        try:
            return getpass.getpass(prompt).strip()
        except (EOFError, KeyboardInterrupt):
            raise Aborted from None


# ------------------------------------------------------------------------------------------------- the plan


@dataclass
class SourceInfo:
    kind: str  # "website" | "filesystem"
    value: str  # URL or path as typed
    problems: list[str] = field(default_factory=list)  # why it cannot work yet
    notes: list[str] = field(default_factory=list)
    files: int | None = None
    globs: list[str] = field(default_factory=lambda: list(DEFAULT_GLOBS))
    extras: list[str] = field(default_factory=list)  # pip extras the folder's files need


def inspect_source(value: str, base_dir: Path) -> SourceInfo:
    """What WebMind can say about a source before anything is indexed. Uses the file connector's own listing, so the
    count and the formats are exactly what ``webmind index`` will see."""
    if value.startswith(("http://", "https://")):
        return SourceInfo("website", value, notes=["the website is checked when you run `webmind doctor`"])
    info = SourceInfo("filesystem", value)
    path = Path(value)
    path = path if path.is_absolute() else base_dir / path
    if not path.exists():
        info.problems.append(f"folder {path} does not exist yet (create it or fix the path in webmind.yaml)")
        return info
    if not path.is_dir():
        info.problems.append(f"{path} is a file, not a folder")
        return info
    from webmind.ingestion.connectors.filesystem import LocalFileStore
    from webmind.ingestion.parsers import parser_available

    try:
        listing = LocalFileStore(path, list(FILE_GLOBS.values()), []).list()
    except Exception as exc:  # unreadable folder, too many files: say so, do not crash the setup
        info.problems.append(f"{path} cannot be listed: {exc}")
        return info
    info.files = len(listing.entries)
    kinds = sorted(listing.formats)
    info.globs = sorted({*DEFAULT_GLOBS, *(FILE_GLOBS[k] for k in kinds if k in FILE_GLOBS)})
    for kind in kinds:
        if not parser_available(kind) and kind in PARSER_EXTRAS:
            info.extras.append(PARSER_EXTRAS[kind][0])
    if info.files == 0:
        info.problems.append(f"{path} has no html, md, txt, pdf, docx, xlsx or pptx files to index")
    return info


@dataclass
class InitPlan:
    name: str
    source: SourceInfo
    source_id: str
    access: str  # "public" | "restricted"
    auth: str  # "public" | "host_application"
    llm: str
    llm_model: str | None
    embeddings: str
    embeddings_model: str | None
    secrets: dict[str, str] = field(default_factory=dict)  # name -> value, written to .env
    warnings: list[str] = field(default_factory=list)
    base_dir: Path = Path(".")


def _block(provider: str, catalog: dict[str, Provider], model: str | None, *, section: str) -> str:
    spec = catalog[provider]
    if provider in ("none", "hashing"):
        return ""
    lines = [f"  model: {q(model or spec.model or '')}"]
    if spec.base_url_env:
        lines.append(f"  base_url: ${{{spec.base_url_env}:-{spec.base_url}}}")
    if spec.key_env:
        lines.append(f"  api_key: ${{{spec.key_env}}}")
    return "\n".join(lines) + "\n"


def render_sources(plan: InitPlan) -> str:
    src = plan.source
    access = (
        "{ visibility: public }" if plan.access == "public" else "{ visibility: restricted, roles: [member, admin] }"
    )
    if src.kind == "website":
        return f"  - id: {plan.source_id}\n    type: website\n    url: {q(src.value)}\n    access: {access}\n"
    globs = ", ".join(f'"{g}"' for g in src.globs)
    return (
        f"  - id: {plan.source_id}\n    type: filesystem\n    path: {q(src.value)}\n"
        f"    patterns: [{globs}]\n    access: {access}\n"
    )


def merge_env(path: Path, updates: dict[str, str], *, replace: frozenset[str] = frozenset()) -> list[str]:
    """Write KEY=VALUE lines to ``path``. Existing keys are kept (a re-run never rotates a generated secret) unless
    named in ``replace`` (a value the person just typed). Returns the keys added or replaced."""
    for key, value in updates.items():
        if any(ch in value for ch in "\r\n\0"):
            raise InitError(f"{key}: the value must be a single line")
    existing = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    name = lambda ln: ln.split("=", 1)[0].strip().removeprefix("export ").strip()  # noqa: E731
    have = {name(ln) for ln in existing if "=" in ln and not ln.lstrip().startswith("#")}
    changed = [k for k in updates if k not in have or k in replace]
    kept = [ln for ln in existing if not ("=" in ln and not ln.lstrip().startswith("#") and name(ln) in changed)]
    if not kept:
        kept = ["# Local secrets for WebMind - never commit this file."]
    kept += [f"{k}={updates[k]}" for k in changed]
    path.write_text("\n".join(kept) + "\n", encoding="utf-8")
    try:
        os.chmod(path, 0o600)  # owner only where the OS has file modes (not on Windows: protect the folder instead)
    except OSError:
        pass
    return changed


def generated_secrets(plan: InitPlan) -> dict[str, str]:
    out = {
        "WEBMIND_ADMIN_API_KEY": secrets.token_urlsafe(32),
        "WEBMIND_JWT_SECRET": secrets.token_urlsafe(48),
    }
    out.update(plan.secrets)
    return out


# ----------------------------------------------------------------------------------------------- collecting answers


def collect(args: Any, target: Path, prompt: Prompter, environ: dict[str, str] | None = None) -> InitPlan:
    env = os.environ if environ is None else environ
    warnings: list[str] = []
    name = prompt.ask("Application name", target.name or "webmind")

    def source_problem(value: str) -> str | None:
        found = inspect_source(value, target)
        return found.problems[0] if found.problems else None

    value = prompt.ask("Your content: a folder path or a website URL", args.source or "./site", check=source_problem)
    source = inspect_source(value, target)
    warnings += source.problems  # a script gets the same finding as a warning; setup still completes

    default_access = "public" if source.kind == "website" else "restricted"
    access = args.access or prompt.choice(
        "\nWho may read this content?",
        {
            "restricted": "signed-in members only (recommended; your application vouches for them with a token)",
            "public": "everyone, including anonymous visitors (a public website or documentation)",
        },
        default_access,
    )
    auth = args.auth or ("public" if access == "public" else "host_application")
    if access == "restricted" and auth == "public":
        warnings.append(
            "restricted content with authentication.mode=public: only the command line (an operator) can read it; "
            "the HTTP API cannot identify members"
        )

    llm = args.llm or prompt.choice(
        "\nLanguage model for answers:", {k: v.label for k, v in LLM_PROVIDERS.items()}, "none"
    )
    if llm not in LLM_PROVIDERS:
        raise InitError(f"unknown llm provider {llm!r}; choose one of: {', '.join(LLM_PROVIDERS)}")
    llm_model = LLM_PROVIDERS[llm].model
    if llm != "none":
        llm_model = prompt.ask("Model", llm_model or "")
    emb = args.embeddings or prompt.choice(
        "\nSearch quality (embeddings):", {k: v.label for k, v in EMBEDDING_PROVIDERS.items()}, "hashing"
    )
    if emb not in EMBEDDING_PROVIDERS:
        raise InitError(f"unknown embeddings provider {emb!r}; choose one of: {', '.join(EMBEDDING_PROVIDERS)}")
    emb_model = EMBEDDING_PROVIDERS[emb].model

    plan = InitPlan(
        name=name,
        source=source,
        source_id="website" if source.kind == "website" else "content",
        access=access,
        auth=auth,
        llm=llm,
        llm_model=llm_model,
        embeddings=emb,
        embeddings_model=emb_model,
        warnings=warnings,
        base_dir=target,
    )
    for label, chosen, catalog in (("language model", llm, LLM_PROVIDERS), ("embeddings", emb, EMBEDDING_PROVIDERS)):
        spec = catalog[chosen]
        if spec.key_env:
            _collect_key(plan, spec, label, prompt, env)
        if spec.module and not has_module(spec.module) and spec.extra:
            plan.warnings.append(f"the {label} provider '{chosen}' needs a library: {install_hint(spec.extra)}")
    if source.extras:
        plan.warnings.append(
            "your folder has files that need a parser: " + " ".join(install_hint(e) for e in sorted(set(source.extras)))
        )
    database = args.database or prompt.ask("Database (Enter for a local SQLite file, or a PostgreSQL URL)", "sqlite")
    if any(ch in database for ch in "\r\n\0"):
        raise InitError("the database value must be a single line")
    if database != "sqlite":
        if not database.startswith(("postgresql", "postgres")):
            raise InitError(
                "the database must be 'sqlite' or a PostgreSQL URL such as postgresql+psycopg://user:pw@host/db"
            )
        plan.secrets["WEBMIND_DATABASE_URL"] = database  # may contain a password: .env, not webmind.yaml
        if not has_module("psycopg"):
            plan.warnings.append(f"PostgreSQL needs its driver: {install_hint('postgres')}")
    return plan


def _collect_key(plan: InitPlan, spec: Provider, label: str, prompt: Prompter, env: dict[str, str]) -> None:
    var = spec.key_env or ""
    if env.get(var):
        print(f"Using {var} from your environment for the {label} (it is not copied anywhere).")
        return
    if prompt.interactive:
        key = prompt.secret(f"{var} for the {label} (input hidden, stored in .env; Enter to set it later): ")
        if key:
            plan.secrets[var] = key
            return
    if spec.key_required:
        plan.warnings.append(f"set {var} (in .env or your environment) before using the {label}")


# ----------------------------------------------------------------------------------------------------- writing


def render(plan: InitPlan, template: str) -> str:
    return template.format(
        name=q(plan.name),
        llm_provider=plan.llm,
        llm_block=_block(plan.llm, LLM_PROVIDERS, plan.llm_model, section="llm"),
        embeddings_provider=plan.embeddings,
        embeddings_block=_block(plan.embeddings, EMBEDDING_PROVIDERS, plan.embeddings_model, section="embeddings"),
        auth_mode=plan.auth,
        jwt_block=(
            "    jwt:\n      algorithms: [HS256]\n      secret: ${WEBMIND_JWT_SECRET}\n"
            if plan.auth == "host_application"
            else ""
        ),
        source_block=render_sources(plan),
    )


def next_steps(plan: InitPlan, config_arg: str) -> list[str]:
    cfg = f" --config {config_arg}" if config_arg else ""
    steps = [f"webmind doctor{cfg}                 # checks everything and tells you how to fix what is missing"]
    steps.append(f"webmind index{cfg}                  # reads your content")
    ask_role = " --user alice --role member" if plan.access == "restricted" else ""
    steps.append(f'webmind ask "your question"{ask_role}{cfg}')
    if plan.auth == "host_application":
        steps.append(f"webmind token --user alice --role member{cfg}   # a test token for the HTTP API")
    steps.append(f"webmind serve{cfg}                  # the HTTP API (docs at http://127.0.0.1:8080/docs)")
    return steps


# --------------------------------------------------------------------------------------------- doctor helpers


def dependency_findings(cfg: Any) -> list[tuple[str, str, str]]:
    """(severity, message, fix) for optional libraries the configuration needs and this environment lacks."""
    out: list[tuple[str, str, str]] = []
    llm = cfg.llm.provider
    spec = LLM_PROVIDERS.get(llm)
    if spec and spec.module and not has_module(spec.module):
        out.append(("error", f"llm.provider={llm} needs the '{spec.module}' library", install_hint(spec.extra or llm)))
    emb = EMBEDDING_PROVIDERS.get(cfg.embeddings.provider)
    if emb and emb.module and not has_module(emb.module):
        out.append(
            (
                "error",
                f"embeddings.provider={cfg.embeddings.provider} needs the '{emb.module}' library",
                install_hint(emb.extra or "local-embeddings"),
            )
        )
    url = str(cfg.database.url or "")
    if url.startswith(("postgresql", "postgres")) and not has_module("psycopg"):
        out.append(("error", "the PostgreSQL driver is not installed", install_hint("postgres")))
    if url.startswith("mysql") and not has_module("pymysql"):
        out.append(("error", "the MySQL driver is not installed", install_hint("mysql")))
    return out


def llm_fix(cfg: Any, error: str) -> str:
    """One concrete next step for an unreachable language model, from the provider and the error text."""
    provider = cfg.llm.provider
    text = error.lower()
    model = cfg.llm.model or ""
    if provider == "ollama":
        if "connect" in text or "refused" in text or "timed out" in text:
            return "start Ollama (`ollama serve`) and check llm.base_url / OLLAMA_URL"
        return f"pull the model first: `ollama pull {model}` (a 404 from Ollama usually means the model is missing)"
    spec = LLM_PROVIDERS.get(provider)
    if "401" in text or "403" in text or "auth" in text or "api key" in text or "api_key" in text:
        return (
            f"check the API key: {spec.key_env if spec and spec.key_env else 'llm.api_key'} in .env or your environment"
        )
    if "404" in text:
        return f"check llm.model ({model!r}) and llm.base_url for provider '{provider}'"
    if "connect" in text or "timed out" in text or "resolve" in text:
        return "check your network connection and llm.base_url"
    return (
        "check llm.provider, llm.model, llm.base_url and the API key; `webmind config show` prints the effective values"
    )


def indexed_count(rt: Any) -> int:
    from sqlalchemy import func, select

    from webmind.storage.models import Resource

    with rt.db.session() as s:
        return int(
            s.execute(select(func.count()).select_from(Resource).where(Resource.status == "active")).scalar() or 0
        )


def public_source_warnings(cfg: Any) -> list[str]:
    """A local folder or database source that anyone, including anonymous visitors, can read is usually a mistake."""
    out = []
    for src in cfg.sources:
        access = getattr(src, "access", None)
        if src.type != "website" and access is not None and access.visibility == "public":
            out.append(
                f"source '{src.id}' ({src.type}) is public: anonymous visitors can read everything it indexes; "
                "use `visibility: restricted` with roles unless that is intended"
            )
    return out


def isatty() -> bool:
    try:
        return sys.stdin.isatty()
    except (AttributeError, ValueError):
        return False
