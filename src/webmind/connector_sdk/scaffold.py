"""``webmind connector new``: generate a complete, runnable connector project.

The generated connector talks to a small JSON-over-HTTP API (list with a cursor, get one item, bearer token) through
the SDK's :class:`JsonApi`, ships with a stdlib test provider and a contract test, and is installed through the
``webmind.connectors`` entry point. It is meant to be *edited* into your connector: the provider specifics are
isolated in ``connector.py``. The files are templates under ``templates/``.
"""

from __future__ import annotations

import re
from pathlib import Path

from webmind.core.connector_compat import SDK_API_VERSION
from webmind.core.connector_registry import TYPE_NAME

TEMPLATES = Path(__file__).parent / "templates"
LAYOUT = {
    "pyproject.toml.tmpl": "pyproject.toml",
    "README.md.tmpl": "README.md",
    "package_init.py.tmpl": "src/__PKG__/__init__.py",
    "connector.py.tmpl": "src/__PKG__/connector.py",
    "provider.py.tmpl": "tests/provider.py",
    "test_contract.py.tmpl": "tests/test_contract.py",
    "gitignore.tmpl": ".gitignore",
}


def python_package(name: str) -> str:
    return "webmind_" + name.replace("-", "_")


def render(name: str, description: str) -> dict[str, str]:
    """The project's files (relative path -> text) for connector ``name``."""
    if not TYPE_NAME.match(name):
        raise ValueError(f"connector name {name!r} must match {TYPE_NAME.pattern} (lowercase letters, digits, - and _)")
    replacements = {
        "__DIST__": f"webmind-connector-{name.replace('_', '-')}",
        "__PKG__": python_package(name),
        "__NAME__": name,
        "__CLASS__": "".join(part.capitalize() for part in re.split(r"[-_]", name)),
        "__DESCRIPTION__": description.replace('"', "'"),
        "__SDK__": SDK_API_VERSION,
        "__ENV__": re.sub(r"[^A-Z0-9]", "_", name.upper()),
    }
    out: dict[str, str] = {}
    for template, dest in LAYOUT.items():
        text = (TEMPLATES / template).read_text(encoding="utf-8")
        for key, value in replacements.items():
            dest, text = dest.replace(key, value), text.replace(key, value)
        out[dest] = text
    return out


def scaffold(name: str, directory: Path, *, description: str | None = None) -> list[Path]:
    """Write the project into ``directory`` (which must not exist or be empty). Returns the files written."""
    files = render(name, description or f"WebMind connector for {name} sources")
    directory = Path(directory)
    if directory.exists() and any(directory.iterdir()):
        raise FileExistsError(f"{directory} is not empty; refusing to overwrite")
    written = []
    for rel, text in files.items():
        path = directory / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
        written.append(path)
    return written
