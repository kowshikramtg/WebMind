"""``webmind connector ...``: developer tooling for connector authors (as opposed to ``webmind connectors``, which
operates configured sources).

    new NAME            generate a runnable connector project
    check TARGET        validate metadata, compatibility and configuration model (a project dir, `module:callable`,
                        or an installed type name)
    test TARGET --source FILE   run the contract tests against a live/test provider described by a source file
    package DIR         validate and build a wheel
    info                SDK API version, platform version and every installed connector with its compatibility
"""

from __future__ import annotations

import argparse
import importlib
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from webmind.core import connector_compat, connector_registry
from webmind.core.connector_registry import ConnectorType, metadata_problems
from webmind.version import __version__


def _entry_points_of(project: Path) -> dict[str, str]:
    text = (project / "pyproject.toml").read_text(encoding="utf-8")
    try:
        import tomllib

        data = tomllib.loads(text)
        return dict(data.get("project", {}).get("entry-points", {}).get(connector_registry.ENTRY_POINT_GROUP, {}))
    except ModuleNotFoundError:  # Python 3.10: no tomllib; the generated layout is simple enough to read directly
        section = re.search(r'\[project\.entry-points\."webmind\.connectors"\]\s*\n((?:[^\[\n].*\n?)*)', text)
        pairs = re.findall(r'^\s*([\w.-]+)\s*=\s*"([^"]+)"', section.group(1), re.M) if section else []
        return dict(pairs)


def _load_specs(target: str) -> list[ConnectorType]:
    path = Path(target)
    if path.is_dir():
        if not (path / "pyproject.toml").exists():
            raise SystemExit(f"{path} has no pyproject.toml")
        entries = _entry_points_of(path)
        if not entries:
            raise SystemExit(f'{path}/pyproject.toml has no [project.entry-points."webmind.connectors"] entry')
        for extra in (path / "src", path):
            if extra.is_dir() and str(extra.resolve()) not in sys.path:
                sys.path.insert(0, str(extra.resolve()))
        return [s for ref in entries.values() for s in _call_entry(ref)]
    if ":" in target:
        return _call_entry(target)
    spec = connector_registry.get(target)
    if spec is None:
        failed = connector_registry.plugin_errors()
        hint = f" (plugins that failed to load: {', '.join(failed)})" if failed else ""
        raise SystemExit(f"no connector type '{target}' is installed{hint}")
    return [spec]


def _call_entry(ref: str) -> list[ConnectorType]:
    module, _, attr = ref.partition(":")
    obj: Any = importlib.import_module(module)
    for part in attr.split(".") if attr else []:
        obj = getattr(obj, part)
    specs = obj() if callable(obj) and not isinstance(obj, ConnectorType) else obj
    out = list(specs) if isinstance(specs, (list, tuple)) else [specs]
    if not out or not all(isinstance(s, ConnectorType) for s in out):
        raise SystemExit(f"{ref} must return ConnectorType objects (use webmind.connector_sdk.connector_type)")
    return out


def info() -> dict[str, Any]:
    types = []
    for t in connector_registry.all_types():
        types.append(
            {
                "type": t.type,
                "version": t.version or None,
                "origin": t.origin,
                "builtin": t.builtin,
                "sdk_api": t.sdk_api,
                "min_platform": t.min_platform,
                "compat": "built-in" if t.builtin else t.compat,
            }
        )
    return {
        "webmind": __version__,
        "sdk_api": connector_compat.SDK_API_VERSION,
        "supported_sdk_majors": sorted(connector_compat.SUPPORTED_MAJORS),
        "plugin_policy": connector_registry.os.environ.get(connector_registry.PLUGINS_ENV) or "all installed",
        "types": types,
        "plugin_errors": connector_registry.plugin_errors(),
        "plugins_not_loaded_by_policy": connector_registry.plugin_skipped(),
    }


def _print_info(data: dict[str, Any]) -> None:
    print(
        f"WebMind {data['webmind']}; connector SDK API {data['sdk_api']} "
        f"(supports majors {', '.join(map(str, data['supported_sdk_majors']))}); plugins: {data['plugin_policy']}"
    )
    for t in data["types"]:
        print(
            f"  {t['type']:16} {t['version'] or '-':8} sdk_api={t['sdk_api'] or '-':5} {t['compat']:11} {t['origin']}"
        )
    for name, err in data["plugin_errors"].items():
        print(f"  NOT LOADED  {name}: {err}")
    for name in data["plugins_not_loaded_by_policy"]:
        print(f"  skipped     {name} (not allowed by {connector_registry.PLUGINS_ENV})")


def _run_check(specs: list[ConnectorType], source: dict[str, Any] | None, as_json: bool) -> int:
    from webmind.connector_sdk.testing import check_connector

    status = 0
    out = []
    for spec in specs:
        report = check_connector(spec, source)
        out.append(report)
        if not report.ok:
            status = 1
    if as_json:
        print(json.dumps([r.as_dict() for r in out], indent=2))
    else:
        for report in out:
            print(report.format())
    return status


def cmd_connector(args: argparse.Namespace) -> int:
    action = args.action
    if action == "info":
        data = info()
        if args.json:
            print(json.dumps(data, indent=2))
        else:
            _print_info(data)
        return 1 if data["plugin_errors"] else 0

    if action == "new":
        from webmind.connector_sdk.scaffold import python_package, scaffold

        if not args.target:
            raise SystemExit("usage: webmind connector new NAME [--dir DIR]")
        directory = Path(args.dir) if args.dir else Path(f"webmind-connector-{args.target}")
        try:
            files = scaffold(args.target, directory, description=args.description)
        except (ValueError, FileExistsError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        print(f"created {directory} ({len(files)} files; package {python_package(args.target)})")
        print(f'next:  cd {directory} && pip install -e ".[test]" && pytest')
        return 0

    if not args.target:
        raise SystemExit(f"usage: webmind connector {action} TARGET")

    if action == "check":
        specs = _load_specs(args.target)
        status = 0
        for spec in specs:
            problems = metadata_problems(spec)
            if problems:
                status = 1
                print(f"{spec.type}: " + "; ".join(problems), file=sys.stderr)
        return _run_check(specs, None, args.json) or status

    if action == "test":
        if not args.source:
            raise SystemExit("usage: webmind connector test TARGET --source FILE  (a YAML file with one source)")
        import yaml

        from webmind.core.config import _substitute_env

        raw = yaml.safe_load(Path(args.source).read_text(encoding="utf-8"))
        missing: list[str] = []
        raw = _substitute_env(raw, missing)
        if missing:
            print(f"error: environment variable(s) not set: {', '.join(sorted(set(missing)))}", file=sys.stderr)
            return 2
        return _run_check(_load_specs(args.target), raw, args.json)

    if action == "package":
        project = Path(args.target)
        specs = _load_specs(args.target)
        status = 0
        for spec in specs:
            problems = metadata_problems(spec)
            if spec.sdk_api is None:
                problems.append("sdk_api is required to package (declare the SDK API version you built against)")
            if not spec.version:
                problems.append("version is required to package")
            if problems:
                status = 1
                print(f"{spec.type}: " + "; ".join(problems), file=sys.stderr)
        if status:
            print("not packaging: fix the problems above (see `webmind connector check`)", file=sys.stderr)
            return status
        out = Path(args.out) if args.out else project / "dist"
        cmd = [sys.executable, "-m", "pip", "wheel", "--no-deps", "-w", str(out), str(project)]
        if args.no_isolation:
            cmd.insert(-1, "--no-build-isolation")
        print("running:", " ".join(cmd))
        code = subprocess.run(cmd, check=False).returncode  # noqa: S603 - fixed argv, no shell
        if code == 0:
            for wheel in sorted(out.glob("*.whl")):
                print(f"built {wheel}")
            print("install with:  pip install <wheel>   (WebMind finds it through the webmind.connectors entry point)")
        return code

    raise SystemExit(f"unknown action {action}")  # pragma: no cover


def add_parser(sub: Any) -> None:
    sp = sub.add_parser("connector", help="connector SDK: scaffold, check, test and package a connector")
    sp.add_argument("action", choices=["new", "check", "test", "package", "info"])
    sp.add_argument(
        "target", nargs="?", help="new: connector name; check/test/package: project dir, module:callable or type"
    )
    sp.add_argument("--dir", help="`new`: output directory (default: webmind-connector-NAME)")
    sp.add_argument("--description", help="`new`: one-line description")
    sp.add_argument("--source", help="`test`: YAML file with one source definition for the test provider")
    sp.add_argument("--out", help="`package`: output directory (default: DIR/dist)")
    sp.add_argument("--no-isolation", action="store_true", help="`package`: use the build backend already installed")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_connector)
