"""Connector SDK versioning and compatibility rules (no dependencies, importable by the registry and the SDK).

The **SDK API version** (``MAJOR.MINOR``) is the version of the public contract in :mod:`webmind.connector_sdk`. It is
independent of the WebMind release number:

- A **minor** bump only adds optional things (a new optional method with a safe default, a new helper, a new optional
  capability). A connector built against ``1.0`` keeps working on a platform that provides ``1.3``.
- A **major** bump may remove or change behaviour. The platform lists the majors it still supports in
  :data:`SUPPORTED_MAJORS`; a connector built for any other major is refused at load, never loaded silently.
- A connector declares the *minimum* SDK API it was built against (``ConnectorType.sdk_api``) and optionally the
  minimum WebMind release it needs (``min_platform``). A connector that needs a newer SDK minor than the platform
  provides is refused with a message that names both versions.
"""

from __future__ import annotations

from dataclasses import dataclass

SDK_API_VERSION = "1.0"
SUPPORTED_MAJORS = frozenset({1})


def parse_version(text: str) -> tuple[int, ...]:
    """``"1.2"`` or ``"0.10.3"`` as a tuple of integers (pre-release suffixes after ``-``/``+`` are ignored)."""
    core = str(text).strip().split("+", 1)[0].split("-", 1)[0]
    parts = core.split(".")
    if not core or not all(p.isdigit() for p in parts) or len(parts) > 4:
        raise ValueError(f"not a version number: {text!r}")
    return tuple(int(p) for p in parts)


@dataclass(frozen=True)
class Compat:
    status: str  # ok | unversioned | incompatible
    detail: str = ""

    @property
    def loadable(self) -> bool:
        return self.status != "incompatible"


def check_sdk_api(declared: str | None) -> Compat:
    """Is a connector built for SDK API ``declared`` loadable on this platform?"""
    if declared is None:
        return Compat(
            "unversioned",
            "declares no sdk_api (written before the SDK existed); loaded on trust. "
            f"Set sdk_api={SDK_API_VERSION!r} after checking it with `webmind connector check`",
        )
    try:
        want = parse_version(declared)
        have = parse_version(SDK_API_VERSION)
    except ValueError as exc:
        return Compat("incompatible", f"invalid sdk_api: {exc}")
    if len(want) < 2:
        return Compat("incompatible", f"sdk_api {declared!r} must be MAJOR.MINOR")
    if want[0] not in SUPPORTED_MAJORS:
        supported = ", ".join(str(m) for m in sorted(SUPPORTED_MAJORS))
        return Compat(
            "incompatible",
            f"built for SDK API {declared}, this WebMind provides SDK API {SDK_API_VERSION} "
            f"(supported majors: {supported}); upgrade the connector or WebMind",
        )
    if want[0] == have[0] and want[1:2] > have[1:2]:
        return Compat(
            "incompatible",
            f"needs SDK API {declared} but this WebMind provides {SDK_API_VERSION}; upgrade WebMind",
        )
    return Compat("ok")


def check_platform(min_platform: str | None, current: str | None = None) -> Compat:
    """Does this WebMind release satisfy the connector's ``min_platform``?"""
    if not min_platform:
        return Compat("ok")
    if current is None:
        from webmind.version import __version__ as current
    try:
        need, have = parse_version(min_platform), parse_version(current)
    except ValueError as exc:
        return Compat("incompatible", f"invalid min_platform: {exc}")
    if have < need:
        return Compat("incompatible", f"needs WebMind >= {min_platform}, this is {current}; upgrade WebMind")
    return Compat("ok")
