"""Open a file *inside* a repository root without a time-of-check / time-of-use gap.

Resolving a path, checking the result and opening it by name later is racy: any component may be swapped for a
symlink or junction in between. Two techniques avoid that, one per platform family:

- **POSIX** (:func:`open_regular_posix`): walk the path component by component with directory file descriptors. Every
  step is relative to a directory we already hold open and uses ``O_NOFOLLOW``, so a component swapped for a link
  after we looked is refused by the kernel instead of followed. Symbolic links are resolved *here* (spliced into the
  remaining path), never by the kernel, and ``..`` is applied to our own stack, so no link and no ``..`` can leave the
  root. The decision logic is :func:`walk_open`, written against a small :class:`Ops` interface.
- **Windows** (:func:`open_regular_windows`): there is no ``openat``, so the file is opened first and the *opened
  handle* is then validated (``GetFinalPathNameByHandle``, ``GetFileType``). What is checked is what is read:
  junctions, symlinks, 8.3 aliases and device names all show up in the final path of the handle.

Both return an open file descriptor of a regular file plus the real path (as components) it was reached through, so
the caller can apply its hidden/excluded rules to where the file *really* is.
"""

from __future__ import annotations

import errno
import os
import re
import stat as stat_mod
import sys
from collections import deque
from pathlib import Path
from typing import Protocol

MAX_LINKS = 40  # symbolic links followed in one path (the kernel's own limit is similar)
MAX_COMPONENTS = 256


class FileMissing(Exception):
    """The file is definitively not there."""


class FileRejected(Exception):
    """The path is outside the repository or not a regular file: never read."""


class FileUnreadable(Exception):
    """Exists (or may exist) but cannot be examined now: permissions, I/O, an unavailable repository root."""


# --------------------------------------------------------------------------------------------- name rules

_WINDOWS_RESERVED = re.compile(r"^(con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³])$", re.IGNORECASE)
_WINDOWS_BAD_CHARS = re.compile(r'[<>:"|?*\x00-\x1f]')


def component_problem(name: str, *, windows: bool | None = None) -> str | None:
    """Why ``name`` cannot be one component of a repository path, or None. Applied to listed names and to every
    untrusted URI. On Windows this refuses what Win32 would reinterpret: alternate data streams (``a.md:stream``),
    device names (``NUL``, ``COM1.txt``), trailing dots and spaces (silently stripped), reserved characters."""
    if "\x00" in name:
        return "contains a null byte"
    if windows is None:
        windows = sys.platform == "win32"
    if not windows:
        return None
    if _WINDOWS_BAD_CHARS.search(name):
        return "contains a character Windows reserves (':' would select an alternate data stream)"
    if name != name.rstrip(" .") and name not in (".", ".."):
        return "ends with a dot or a space, which Windows silently strips"
    if _WINDOWS_RESERVED.match(name.split(".", 1)[0].rstrip(" ")):
        return "is a reserved Windows device name"
    return None


def split_untrusted(path: object, *, windows: bool | None = None) -> list[str]:
    """The components of an untrusted repository-relative POSIX path, or FileRejected. Purely lexical: it touches
    no filesystem, so it can run before anything is opened."""
    if windows is None:
        windows = sys.platform == "win32"
    if not isinstance(path, str) or not path or "\x00" in path:
        raise FileRejected("path is empty or contains a null byte")
    if path.startswith("/") or re.match(r"^[A-Za-z]:", path) or (windows and ("\\" in path or path.startswith("//"))):
        raise FileRejected("path escapes source root")
    raw = path.split("/")
    if len(raw) > MAX_COMPONENTS:
        raise FileRejected("path is too deep")
    parts: list[str] = []
    for part in raw:
        if part == "..":
            raise FileRejected("path escapes source root")
        if part in ("", "."):
            continue  # `./a`, `a//b` and a trailing `/` mean what they always meant
        if (why := component_problem(part, windows=windows)) is not None:
            raise FileRejected(f"path component {why}")
        parts.append(part)
    if not parts:
        raise FileRejected("path does not name a file")
    return parts


# ------------------------------------------------------------------------------------------------- POSIX


class Ops(Protocol):
    """The few directory-relative operations the walk needs (the real ones are in :class:`PosixOps`)."""

    def open_root(self) -> int: ...
    def lstat_mode(self, dir_fd: int, name: str) -> int: ...
    def readlink(self, dir_fd: int, name: str) -> str: ...
    def open_dir(self, dir_fd: int, name: str) -> int: ...
    def open_file(self, dir_fd: int, name: str) -> int: ...
    def file_mode(self, fd: int) -> int: ...
    def close(self, fd: int) -> None: ...


class PosixOps:
    def __init__(self, root: str) -> None:
        self.root = root

    def open_root(self) -> int:
        return os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)

    def lstat_mode(self, dir_fd: int, name: str) -> int:
        return os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode

    def readlink(self, dir_fd: int, name: str) -> str:
        return os.readlink(name, dir_fd=dir_fd)

    def open_dir(self, dir_fd: int, name: str) -> int:
        return os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)

    def open_file(self, dir_fd: int, name: str) -> int:
        # O_NONBLOCK: opening a FIFO must not wait for a writer; the type is checked on the descriptor afterwards.
        return os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)

    def file_mode(self, fd: int) -> int:
        return os.fstat(fd).st_mode

    def close(self, fd: int) -> None:
        os.close(fd)


def _probe_posix() -> bool:
    """Can this platform walk directories through descriptors with ``O_NOFOLLOW``?

    Decided by function *name* from the platform's static capability sets, never by testing the live ``os.open`` /
    ``os.scandir`` attributes: those are routinely wrapped (test spies, profilers, instrumentation, ``sys.audit``
    shims), and a wrapper is not a member of ``os.supports_dir_fd``. A check on the live attributes would flip to
    "unsupported" while something wraps them, silently downgrading the listing to the path-based walk and making every
    read fail."""

    def names(group: set) -> set[str]:
        return {getattr(f, "__name__", "") for f in group}

    return (
        os.name == "posix"
        and {"open", "stat", "readlink"} <= names(os.supports_dir_fd)
        and "scandir" in names(os.supports_fd)
        and hasattr(os, "O_DIRECTORY")
        and hasattr(os, "O_NOFOLLOW")
    )


POSIX_SAFE_OPEN: bool = _probe_posix()  # fixed at import: the platform's capability does not change at run time


def posix_supported() -> bool:
    return POSIX_SAFE_OPEN


def walk_open(ops: Ops, rel: str, root: str, *, follow_symlinks: bool) -> tuple[int, list[str]]:
    """Open ``rel`` (already lexically validated) under the root, returning ``(fd, real components)``.

    Raises FileMissing (definitely not there), FileRejected (a link or special file that must not be read) or
    FileUnreadable (cannot tell). Every directory is entered through a descriptor, so nothing here is a path that
    could be swapped between a check and its use."""
    queue: deque[str] = deque(rel.split("/"))
    fds: list[int] = []
    trail: list[str] = []
    links = 0
    root_prefix = root.rstrip("/")
    try:
        try:
            fds.append(ops.open_root())
        except OSError:  # an unmounted or unreadable repository is not evidence that a file is gone
            raise FileUnreadable("the repository root is not available") from None
        while queue:
            name = queue.popleft()
            if name in ("", "."):
                continue
            if name == "..":
                if not trail:
                    raise FileRejected("path escapes source root")
                ops.close(fds.pop())
                trail.pop()
                continue
            last = all(q in ("", ".") for q in queue)
            mode = ops.lstat_mode(fds[-1], name)
            if stat_mod.S_ISLNK(mode):
                if not follow_symlinks:
                    raise FileRejected("path goes through a symbolic link")
                links += 1
                if links > MAX_LINKS:
                    raise FileRejected("too many symbolic links")
                target = ops.readlink(fds[-1], name)
                if target.startswith("/"):
                    if target != root_prefix and not target.startswith(root_prefix + "/"):
                        raise FileRejected("symbolic link leaves the repository")
                    while len(fds) > 1:  # an absolute link into the repository: continue from the root
                        ops.close(fds.pop())
                    trail.clear()
                    target = target[len(root_prefix) :]
                if len(queue) + target.count("/") > MAX_COMPONENTS:
                    raise FileRejected("path is too deep")
                queue.extendleft(reversed(target.split("/")))
                continue
            if stat_mod.S_ISDIR(mode):
                if last:
                    raise FileRejected("not a regular file")
                fds.append(ops.open_dir(fds[-1], name))
                trail.append(name)
                continue
            if not last:
                raise FileMissing(name)  # a file where a directory is needed
            if not stat_mod.S_ISREG(mode):
                raise FileRejected("not a regular file")  # a pipe, socket or device is never opened at all
            fd = ops.open_file(fds[-1], name)
            try:
                if not stat_mod.S_ISREG(ops.file_mode(fd)):
                    raise FileRejected("not a regular file")
            except BaseException:
                ops.close(fd)
                raise
            trail.append(name)
            return fd, trail
        raise FileRejected("path does not name a file")
    except OSError as exc:
        raise _classify(exc) from None
    finally:
        for fd in fds:
            ops.close(fd)


def _classify(exc: OSError) -> Exception:
    if isinstance(exc, (FileNotFoundError, NotADirectoryError)):
        return FileMissing(type(exc).__name__)
    if exc.errno in (errno.ELOOP, getattr(errno, "EMLINK", -1)):
        # `O_NOFOLLOW` refused a component that became a symbolic link between looking at it and opening it.
        return FileRejected("a path component changed into a symbolic link while it was opened")
    return FileUnreadable(f"cannot be opened ({type(exc).__name__})")


def open_regular_posix(root: str, rel: str, *, follow_symlinks: bool) -> tuple[int, list[str]]:
    return walk_open(PosixOps(root), rel, root, follow_symlinks=follow_symlinks)


# ----------------------------------------------------------------------------------------------- Windows

_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_OFFLINE_ATTRIBUTES = 0x1000 | 0x40000 | 0x400000  # OFFLINE, RECALL_ON_OPEN, RECALL_ON_DATA_ACCESS (cloud files)
_FILE_TYPE_DISK = 1


def offline_problem(st: os.stat_result) -> str | None:
    """Windows: a cloud placeholder (OneDrive and similar) is not stored locally; opening it would download it. Not
    a reason to think the file is gone, only that it cannot be read now. None elsewhere."""
    if getattr(st, "st_file_attributes", 0) & _OFFLINE_ATTRIBUTES:
        return "is a cloud placeholder that is not stored locally (reading it would download it)"
    return None


def _final_path(handle: int) -> str:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    kernel32.GetFinalPathNameByHandleW.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    kernel32.GetFinalPathNameByHandleW.restype = wintypes.DWORD
    buf = ctypes.create_unicode_buffer(32768)
    n = kernel32.GetFinalPathNameByHandleW(handle, buf, len(buf), 0)
    if n == 0 or n >= len(buf):
        raise OSError("the final path of the handle is not available")
    path = buf.value
    if path.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path[8:]
    return path.removeprefix("\\\\?\\")


def _file_type(handle: int) -> int:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    kernel32.GetFileType.argtypes = [wintypes.HANDLE]
    kernel32.GetFileType.restype = wintypes.DWORD
    return int(kernel32.GetFileType(handle))


def _has_link_component(root: Path, parts: list[str]) -> bool:
    here = root
    for part in parts:
        here = here / part
        try:
            st = os.lstat(here)
        except OSError:
            return False
        if stat_mod.S_ISLNK(st.st_mode) or getattr(st, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT:
            return True
    return False


def open_regular_windows(root: Path, rel: str, *, follow_symlinks: bool) -> tuple[int, list[str]]:
    """Open first, validate the opened handle after: the file that is read is the file that was checked."""
    import msvcrt

    parts = rel.split("/")
    if not root.is_dir():
        raise FileUnreadable("the repository root is not available")
    full = os.path.join(str(root), *parts)
    try:
        st = os.lstat(full)  # does not recall cloud files
    except (FileNotFoundError, NotADirectoryError):
        raise FileMissing(rel) from None
    except OSError as exc:
        raise FileUnreadable(f"cannot be examined ({type(exc).__name__})") from None
    if (why := offline_problem(st)) is not None:
        raise FileUnreadable(why)
    try:
        fd = os.open(full, os.O_RDONLY | os.O_BINARY)  # type: ignore[attr-defined]
    except (FileNotFoundError, NotADirectoryError):
        raise FileMissing(rel) from None
    except OSError as exc:
        raise FileUnreadable(f"cannot be opened ({type(exc).__name__})") from None
    try:
        handle = msvcrt.get_osfhandle(fd)  # type: ignore[attr-defined]
        if _file_type(handle) != _FILE_TYPE_DISK:
            raise FileRejected("not a regular file")
        final = Path(_final_path(handle))
        if not (final == root or root in final.parents):
            raise FileRejected("path escapes source root")
        trail = list(final.relative_to(root).parts)
        if [p.casefold() for p in trail] != [p.casefold() for p in parts] and not (
            follow_symlinks and _has_link_component(root, parts)
        ):
            # The name reaches the file through something other than itself: a link (not allowed here), a junction
            # or an 8.3 short-name alias. Identity is the real path, so refuse the alias.
            raise FileRejected("path is not the real path of the file (alias, junction or link)")
        return fd, trail
    except BaseException:
        os.close(fd)
        raise


def open_regular(root: Path, rel: str, *, follow_symlinks: bool) -> tuple[int, list[str]]:
    """Platform dispatch; ``rel`` must come from :func:`split_untrusted` joined with ``/``."""
    if os.name == "nt":
        return open_regular_windows(root, rel, follow_symlinks=follow_symlinks)
    if posix_supported():
        return open_regular_posix(str(root), rel, follow_symlinks=follow_symlinks)
    raise FileUnreadable("this platform cannot open files race-free; the repository cannot be read")
