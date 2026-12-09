"""File repository connector (read-only): a directory tree of documents.

Architecture, in two layers so a remote repository (object storage, a document share) can later be added without
touching the connector or the engine:

- :class:`FileStore` is the storage boundary: *list* the eligible files of a repository and *read* one file safely.
  :class:`LocalFileStore` implements it for a local directory and owns every filesystem rule (traversal, symlinks,
  hidden and temporary files, patterns, size, change-during-read).
- :class:`FilesystemConnector` is the ``SourceConnector``: it maps a store onto the existing contract
  (``discover`` / ``fetch`` / ``confirm_missing`` / health / diagnostics). The engine does everything else: leases,
  parsing (``ingestion/parsers.py``), versions, deletions, access metadata, tenants.

Identity: a file's URI is its path relative to the repository root, in POSIX form. A rename is therefore a deletion
at the old path and a new resource at the new one (the new path's access rules apply, and embeddings are reused from
the content-keyed cache, so nothing is re-embedded). Modification detection is ``mtime_ns:size``; the engine's
content hash decides whether a touched file really changed.

Safety: the repository root is a boundary. Nothing outside it is read, whatever a file name, a symlink, a junction or
a webhook URI says. Access is never derived from a file: only from the source's configured ``access``/``path_rules``
and the policy.
"""

from __future__ import annotations

import asyncio
import os
import re
import stat as stat_mod
import types
from collections import Counter
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Protocol
from urllib.parse import quote

from webmind.core.config import FilesystemSourceConfig, WebMindConfig
from webmind.core.errors import ConnectorError
from webmind.ingestion.connectors.base import (
    FetchResult,
    HealthCheck,
    PreviousState,
    ResourceRef,
    SourceConnector,
)
from webmind.ingestion.connectors.boundary import uri_problem
from webmind.ingestion.connectors.safe_open import (
    FileMissing,
    FileRejected,
    FileUnreadable,
    component_problem,
    open_regular,
    posix_supported,
    split_untrusted,
)
from webmind.ingestion.parsers import detect_kind, parser_available

MAX_FILES = 200_000  # listing bound: a source with more files is a configuration problem, not a sync
MASS_DELETION_FLOOR = 10  # smaller indexes may lose any share of their files without the guard

_CONTENT_TYPES = {
    ".html": "text/html",
    ".htm": "text/html",
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".txt": "text/plain",
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}


def content_type_for(name: str) -> str | None:
    """The media type of a file by its extension (fixed for the formats WebMind parses, so it does not depend on the
    operating system's registry)."""
    suffix = PurePosixPath(name).suffix.lower()
    if suffix in _CONTENT_TYPES:
        return _CONTENT_TYPES[suffix]
    import mimetypes

    return mimetypes.guess_type(name)[0]


# ------------------------------------------------------------------------------------------- store contract


@dataclass(frozen=True)
class FileEntry:
    path: str  # POSIX path relative to the repository root; also the resource URI
    size: int
    mtime_ns: int

    @property
    def hint(self) -> str:
        return f"{self.mtime_ns}:{self.size}"


@dataclass
class Listing:
    entries: list[FileEntry] = field(default_factory=list)
    complete: bool = True  # False: part of the tree could not be read, so absence proves nothing
    skipped: Counter[str] = field(default_factory=Counter)  # why files/dirs were left out, by reason
    unsupported: Counter[str] = field(default_factory=Counter)  # extensions WebMind cannot parse, by extension
    formats: Counter[str] = field(default_factory=Counter)  # listed files by kind


@dataclass(frozen=True)
class FileRead:
    hint: str
    content: bytes | None  # None: unchanged since ``skip_if_hint`` (not read)
    size: int


class FileExcluded(FileRejected):
    """Inside the repository, but a file the rules do not index (hidden, excluded): treated as not there."""


class FileTooLarge(Exception):
    def __init__(self, size: int | None, limit: int) -> None:
        super().__init__(f"file is {_mb(size)} but the limit is {_mb(limit)} (ingestion.max_document_bytes)")


class FileChanged(Exception):
    """The file kept changing while it was read: no consistent snapshot."""


def _mb(n: int | None) -> str:
    return "larger than the limit" if n is None else f"{n / (1024 * 1024):.1f} MB"


class FileStore(Protocol):
    """A repository of files. The connector depends on this and nothing else about where the files live."""

    def problem(self) -> str | None:
        """Why the repository cannot be used right now (missing, not a directory, not allowed), or None."""

    def list(self) -> Listing:
        """Every eligible file. Raises ``ConnectorError`` for a listing beyond the supported size."""

    def eligible(self, path: str) -> bool:
        """Would ``path`` be listed by the rules (pattern, hidden, excluded, supported format)?"""

    def read(self, path: str, max_bytes: int, skip_if_hint: str | None = None) -> FileRead:
        """A consistent snapshot of one file, or one of the ``File*`` exceptions."""

    def validate(self, path: str) -> None:
        """Raises FileRejected when ``path`` (untrusted) could lead outside the repository."""

    def exists(self, path: str) -> bool | None:
        """True / False when known, None when it cannot be determined (permissions)."""


# ------------------------------------------------------------------------------------------- local directory


def _glob_regex(pattern: str) -> re.Pattern[str]:
    """A glob as ``pathlib`` reads it (``**/`` = any directories, including none) over POSIX relative paths."""
    p = pattern.replace("\\", "/").removeprefix("./")
    out: list[str] = []
    i = 0
    while i < len(p):
        c = p[i]
        if p.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif p.startswith("**", i):
            out.append(".*")
            i += 2
        elif c == "*":
            out.append("[^/]*")
            i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        elif c == "[" and (j := p.find("]", i + 2)) != -1:
            body = p[i + 1 : j]
            body = "^" + body[1:] if body.startswith("!") else body
            out.append("[" + body.replace("\\", "\\\\") + "]")
            i = j + 1
        else:
            out.append(re.escape(c))
            i += 1
    return re.compile("".join(out) + r"\Z", re.IGNORECASE)


def _glob_exclude(pattern: str) -> re.Pattern[str]:
    """``exclude`` patterns are shell patterns (``*`` also crosses ``/``), as they always were."""
    import fnmatch

    return re.compile(fnmatch.translate(pattern.replace("\\", "/")), re.IGNORECASE)


def _within(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


class LocalFileStore:
    def __init__(
        self,
        root: Path,
        patterns: list[str],
        exclude: list[str],
        *,
        follow_symlinks: bool = True,
        allowed_roots: list[Path] | None = None,
    ) -> None:
        self.root = root.resolve()
        self._patterns = [_glob_regex(p) for p in patterns]
        self._exclude = [_glob_exclude(p) for p in exclude]
        self.follow_symlinks = follow_symlinks
        self._allowed = allowed_roots or []

    # ---- rules
    def describe(self) -> str:
        return str(self.root)

    def problem(self) -> str | None:
        if not self.root.is_dir():
            return f"{self.root} is not a directory"
        if self._allowed and not any(_within(self.root, a) for a in self._allowed):
            return f"{self.root} is outside the allowed repository roots (ingestion.file_roots)"
        try:
            with os.scandir(self.root):
                pass
        except OSError as exc:
            return f"{self.root} cannot be read ({type(exc).__name__})"
        return None

    def _excluded(self, rel: str) -> bool:
        return any(rx.match(rel) for rx in self._exclude)

    @staticmethod
    def _hidden(rel: str) -> bool:
        return any(part.startswith(".") or part.startswith("~$") for part in rel.split("/"))

    def _kind(self, rel: str) -> str | None:
        return detect_kind(content_type_for(rel), rel)

    def eligible(self, path: str) -> bool:
        return (
            not self._hidden(path)
            and not self._excluded(path)
            and any(rx.match(path) for rx in self._patterns)
            and self._kind(path) is not None
        )

    # ---- listing
    def list(self) -> Listing:
        out = Listing()
        files: dict[str, FileEntry] = {}
        links: list[tuple[str, Path]] = []
        root_fd: int | None = None
        if posix_supported():
            # Directories are entered through descriptors opened with O_NOFOLLOW (see `_descend`): a directory that is
            # swapped for a link while the tree is scanned is refused by the kernel, not followed out of the root.
            try:
                root_fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
            except OSError:
                out.skipped["unreadable_directories"] += 1
                out.complete = False
                return out
        try:
            self._walk(str(self.root), "", root_fd, out, files, links)
        finally:
            if root_fd is not None:
                os.close(root_fd)
        self._resolve_links(links, files, out)
        out.entries = sorted(files.values(), key=lambda f: f.path)
        for f in out.entries:
            out.formats[self._kind(f.path) or "text"] += 1
        return out

    def _walk(
        self,
        directory: str,
        prefix: str,
        dfd: int | None,
        out: Listing,
        files: dict[str, FileEntry],
        links: list[tuple[str, Path]],
    ) -> None:
        try:
            with os.scandir(directory if dfd is None else dfd) as it:
                children = sorted(it, key=lambda e: e.name)
        except OSError:
            out.skipped["unreadable_directories"] += 1
            out.complete = False
            return
        for e in children:
            rel = prefix + e.name
            if self._hidden(e.name):
                out.skipped["hidden_or_temporary"] += 1
                continue
            full = os.path.join(directory, e.name)
            try:
                is_link = e.is_symlink()
                is_dir = e.is_dir(follow_symlinks=False)
                is_file = e.is_file(follow_symlinks=False)
            except OSError:
                out.skipped["unreadable_entries"] += 1
                out.complete = False
                continue
            if is_dir:
                # A directory is walked only when it really is where its name says. A symlink, a Windows junction
                # or a mount point leads elsewhere: outside the repository (escape), into a hidden or excluded
                # folder, or back up the tree (a loop). None of those are followed.
                try:
                    resolved = Path(full).resolve()
                except OSError:
                    resolved = None
                if resolved is None or not _within(resolved, self.root):
                    out.skipped["escaping_links"] += 1
                elif os.path.normcase(str(resolved)) != os.path.normcase(os.path.abspath(full)):
                    out.skipped["symlinked_directories"] += 1
                elif not self._excluded(rel):
                    self._descend(e.name, full, rel + "/", dfd, out, files, links)
            elif is_link:
                self._note_link(types.SimpleNamespace(path=full), rel, out, links)
            elif is_file:
                self._note_file(rel, e, out, files)
            else:
                out.skipped["special_files"] += 1
        if len(files) + len(links) > MAX_FILES:
            raise ConnectorError(
                f"the repository has more than {MAX_FILES} eligible files; narrow `patterns`/`exclude` "
                "or split it into several sources"
            )

    def _descend(
        self,
        name: str,
        full: str,
        prefix: str,
        dfd: int | None,
        out: Listing,
        files: dict[str, FileEntry],
        links: list[tuple[str, Path]],
    ) -> None:
        if dfd is None:  # Windows: the entry was verified by its resolved path above
            self._walk(full, prefix, None, out, files, links)
            return
        try:
            child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dfd)
        except PermissionError:
            out.skipped["unreadable_directories"] += 1
            out.complete = False
            return
        except OSError:
            # Renamed, deleted or replaced by a link between listing its parent and entering it. What lies below it
            # was not seen, so the listing proves nothing about those files.
            out.skipped["changed_during_scan"] += 1
            out.complete = False
            return
        try:
            self._walk(full, prefix, child, out, files, links)
        finally:
            os.close(child)

    def _supported(self, rel: str, out: Listing) -> bool:
        """The rules for a *file*: pattern, excluded, name, supported format (counted when not supported)."""
        if self._excluded(rel) or not any(rx.match(rel) for rx in self._patterns):
            return False
        if uri_problem(rel) is not None or _surrogates(rel) or any(component_problem(p) for p in rel.split("/")):
            out.skipped["unusable_names"] += 1
            return False
        if self._kind(rel) is None:
            out.unsupported[PurePosixPath(rel).suffix.lower() or "(no extension)"] += 1
            return False
        return True

    def _note_file(self, rel: str, e: os.DirEntry[str], out: Listing, files: dict[str, FileEntry]) -> None:
        if not self._supported(rel, out):
            return
        try:
            st = e.stat(follow_symlinks=False)
        except OSError:
            out.skipped["unreadable_entries"] += 1
            out.complete = False
            return
        files[rel] = FileEntry(rel, st.st_size, st.st_mtime_ns)

    def _note_link(self, e: os.DirEntry[str], rel: str, out: Listing, links: list[tuple[str, Path]]) -> None:
        if not self.follow_symlinks:
            out.skipped["symlinks"] += 1
            return
        try:
            target = Path(e.path).resolve(strict=True)
        except (OSError, RuntimeError):
            out.skipped["broken_links"] += 1
            return
        if not _within(target, self.root):
            out.skipped["escaping_links"] += 1
            return
        if not target.is_file():  # a link to a directory is never traversed
            out.skipped["symlinked_directories"] += 1
            return
        links.append((rel, target))

    def _resolve_links(self, links: list[tuple[str, Path]], files: dict[str, FileEntry], out: Listing) -> None:
        """Index a symlinked file once: under its real path when that is listed, else under the first link."""
        claimed: set[Path] = {(self.root / p).resolve() for p in files}
        for rel, target in sorted(links):
            target_rel = target.relative_to(self.root).as_posix()
            # a link must not expose a file the rules hide (a link into `.git/` or an excluded folder)
            if self._hidden(target_rel) or self._excluded(target_rel):
                out.skipped["links_to_hidden_files"] += 1
                continue
            if target in claimed:
                out.skipped["duplicate_links"] += 1
                continue
            if not self._supported(rel, out):
                continue
            try:
                st = target.stat()
            except OSError:
                out.skipped["broken_links"] += 1
                continue
            claimed.add(target)
            files[rel] = FileEntry(rel, st.st_size, st.st_mtime_ns)

    # ---- reading
    def _open(self, path: object) -> int:
        """An open descriptor of the regular file ``path`` (untrusted) names inside the repository, or a File*
        exception. Nothing is checked by name and opened later: every directory is entered through a descriptor
        and the file is validated as the object that was opened (see ``safe_open``)."""
        norm = path.replace("\\", "/") if isinstance(path, str) else path
        rel = "/".join(split_untrusted(norm))
        if self._hidden(rel) or self._excluded(rel):
            raise FileExcluded("path leads to a hidden or excluded file")
        fd, trail = open_regular(self.root, rel, follow_symlinks=self.follow_symlinks)
        real = "/".join(trail)
        if self._hidden(real) or self._excluded(real):  # a link must not reach what the rules hide
            os.close(fd)
            raise FileExcluded("path leads to a hidden or excluded file")
        return fd

    def validate(self, path: str) -> None:
        split_untrusted(path.replace("\\", "/") if isinstance(path, str) else path)

    def exists(self, path: str) -> bool | None:
        try:
            fd = self._open(path)
        except (FileMissing, FileRejected):
            return False
        except FileUnreadable:
            return None
        os.close(fd)
        return True

    def read(self, path: str, max_bytes: int, skip_if_hint: str | None = None) -> FileRead:
        for _attempt in (1, 2):
            with os.fdopen(self._open(path), "rb") as fh:
                before = os.fstat(fh.fileno())
                if not stat_mod.S_ISREG(before.st_mode):
                    raise FileRejected("not a regular file")
                if before.st_size > max_bytes:
                    raise FileTooLarge(before.st_size, max_bytes)
                hint = f"{before.st_mtime_ns}:{before.st_size}"
                if skip_if_hint and skip_if_hint == hint:
                    return FileRead(hint, None, before.st_size)
                try:
                    data = fh.read(max_bytes + 1)
                except OSError as exc:
                    raise FileUnreadable(f"cannot be read ({type(exc).__name__})") from None
                after = os.fstat(fh.fileno())
            if len(data) > max_bytes:
                raise FileTooLarge(None, max_bytes)
            if (after.st_mtime_ns, after.st_size) == (before.st_mtime_ns, before.st_size) and len(
                data
            ) == after.st_size:
                return FileRead(hint, data, len(data))
            # The file changed while it was read: try once more, then give up and keep what is indexed.
        raise FileChanged(path)


def _surrogates(text: str) -> bool:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return True
    return False


# --------------------------------------------------------------------------------------------- connector


def check_config(cfg: WebMindConfig, source: FilesystemSourceConfig) -> None:
    """Whole-configuration check: with ``ingestion.file_roots`` set, a source may only read inside those roots."""
    roots = [cfg.resolve_path(r).resolve() for r in cfg.ingestion.file_roots]
    if roots and not any(_within(cfg.resolve_path(source.path).resolve(), r) for r in roots):
        raise ValueError(
            f"source '{source.id}': path {source.path!r} is outside the allowed repository roots "
            f"(ingestion.file_roots: {', '.join(cfg.ingestion.file_roots)})"
        )


class FilesystemConnector(SourceConnector):
    type = "filesystem"

    def __init__(
        self, cfg: FilesystemSourceConfig, root: Path, max_bytes: int, *, allowed_roots: list[Path] | None = None
    ) -> None:
        super().__init__(cfg.id)
        self.cfg = cfg
        self.store: FileStore = LocalFileStore(
            root, cfg.patterns, cfg.exclude, follow_symlinks=cfg.follow_symlinks, allowed_roots=allowed_roots
        )
        self.root = getattr(self.store, "root", root.resolve())
        self.max_bytes = max_bytes
        self._listing: Listing | None = None
        self._renamed = 0

    @classmethod
    def from_config(cls, cfg: WebMindConfig, source: FilesystemSourceConfig) -> FilesystemConnector:
        roots = [cfg.resolve_path(r).resolve() for r in cfg.ingestion.file_roots]
        return cls(source, cfg.resolve_path(source.path), cfg.ingestion.max_document_bytes, allowed_roots=roots)

    def public_url(self, uri: str) -> str | None:
        if not self.cfg.base_url:
            return None
        return self.cfg.base_url.rstrip("/") + "/" + quote(uri)

    # ---- health
    async def check(self) -> list[HealthCheck]:
        problem = self.store.problem()
        if problem:
            return [HealthCheck("directory", False, problem)]
        try:
            listing = await asyncio.to_thread(self.store.list)
        except ConnectorError as exc:
            return [HealthCheck("directory", False, str(exc))]
        checks = [HealthCheck("directory", True, f"{len(listing.entries)} matching file(s) under {self.root}")]
        if listing.formats:
            kinds = ", ".join(f"{n} {k}" for k, n in sorted(listing.formats.items()))
            checks.append(HealthCheck("formats", True, kinds))
        missing = [k for k in sorted(listing.formats) if not parser_available(k)]
        if missing:
            extras = {"pdf": "pdf", "docx": "docx", "xlsx": "xlsx"}
            hint = " ".join(f"webmind[{extras[k]}]" for k in missing if k in extras)
            checks.append(
                HealthCheck("parsers", False, f"no parser for {', '.join(missing)} files; pip install {hint}")
            )
        too_big = [f for f in listing.entries if f.size > self.max_bytes]
        if too_big:
            checks.append(
                HealthCheck(
                    "size", False, f"{len(too_big)} file(s) exceed {_mb(self.max_bytes)} and will be reported as errors"
                )
            )
        if listing.unsupported:
            top = ", ".join(f"{n} {ext}" for ext, n in listing.unsupported.most_common(5))
            checks.append(HealthCheck("unsupported", True, f"not indexed (format not supported): {top}"))
        notable = {k: n for k, n in listing.skipped.items() if n}
        if notable:
            ok = not (
                listing.skipped["unreadable_directories"]
                or listing.skipped["unreadable_entries"]
                or listing.skipped["changed_during_scan"]
            )
            detail = ", ".join(f"{n} {k.replace('_', ' ')}" for k, n in sorted(notable.items()))
            checks.append(HealthCheck("skipped", ok, detail))
        loose = [r.pattern for r in self.cfg.path_rules if not r.pattern.startswith("^")]
        if loose:
            checks.append(
                HealthCheck(
                    "access rules",
                    True,
                    "warning: path rule pattern(s) not anchored with '^' also match a folder or file named the same "
                    f"anywhere in the tree: {', '.join(loose)}",
                )
            )
        return checks

    # ---- discovery
    async def discover(self) -> AsyncIterator[ResourceRef]:
        self.discovery_complete = False
        problem = self.store.problem()
        if problem:
            raise ConnectorError(f"filesystem source '{self.source_id}': {problem}")
        listing = await asyncio.to_thread(self.store.list)
        self._listing = listing
        found = len(listing.entries)
        known = len(self.previous)
        if (
            listing.complete
            and not self.cfg.allow_mass_deletion
            and known
            and (found == 0 or (known >= MASS_DELETION_FLOOR and found < known / 2))
        ):
            # An unmounted share, a wrong path or a failed copy looks like an empty folder. Deleting everything on
            # that evidence is not recoverable without a re-sync, so a person has to confirm it.
            raise ConnectorError(
                f"filesystem source '{self.source_id}': the repository lists {found} file(s) but {known} are indexed; "
                "refusing to delete them. Check that the directory is mounted and correct, or set "
                "`allow_mass_deletion: true` to accept the deletion"
            )
        listed = {f.path for f in listing.entries}
        gone_hints = {p.change_hint for uri, p in self.previous.items() if uri not in listed and p.change_hint}
        self._renamed = sum(1 for f in listing.entries if f.path not in self.previous and f.hint in gone_hints)
        for f in listing.entries:
            yield ResourceRef(uri=f.path, change_hint=f.hint)
        self.discovery_complete = listing.complete

    async def confirm_missing(self, uri: str) -> bool:
        """Used when the listing was incomplete (an unreadable folder): delete only what is provably gone or no
        longer eligible, never what might merely be unreadable."""
        exists = await asyncio.to_thread(self.store.exists, uri)
        if exists is None:
            return False
        if not exists:
            return True
        return not self.store.eligible(uri)

    # ---- content
    async def fetch(self, ref: ResourceRef, previous: PreviousState | None = None) -> FetchResult:
        uri = ref.uri
        now = datetime.now(timezone.utc)

        def error(why: str) -> FetchResult:
            return FetchResult(status="error", uri=uri, error=why, fetched_at=now)

        try:
            if not self.store.eligible(uri):
                # No longer a file this source indexes (deleted, excluded, hidden, a format it does not read).
                await asyncio.to_thread(self.store.validate, uri)
                return FetchResult(status="gone", uri=uri, fetched_at=now)
            read = await asyncio.to_thread(
                self.store.read, uri, self.max_bytes, previous.change_hint if previous else None
            )
        except (FileMissing, FileExcluded):
            return FetchResult(status="gone", uri=uri, fetched_at=now)
        except FileRejected as exc:
            return error(str(exc))
        except FileTooLarge as exc:
            return error(str(exc))
        except FileChanged:
            return error("the file changed while it was being read; it will be read again on the next sync")
        except FileUnreadable as exc:
            return error(f"the file {exc}")
        if read.content is None:
            return FetchResult(status="not_modified", uri=uri, change_hint=read.hint, fetched_at=now)
        return FetchResult(
            status="ok",
            uri=uri,
            content=read.content,
            content_type=content_type_for(uri),
            change_hint=read.hint,
            public_url=self.public_url(uri),
            fetched_at=now,
        )

    def diagnostics(self) -> dict[str, object] | None:
        listing = self._listing
        if listing is None:
            return None
        out: dict[str, object] = {
            "files": len(listing.entries),
            "formats": dict(listing.formats),
            "complete_listing": listing.complete,
        }
        skipped = {k: n for k, n in listing.skipped.items() if n}
        if skipped:
            out["skipped"] = skipped
        if listing.unsupported:
            out["unsupported"] = dict(listing.unsupported.most_common(10))
        if self._renamed:
            out["renamed_detected"] = self._renamed
        return out
