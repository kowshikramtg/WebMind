"""Filesystem safety of the file repository connector (V2.5): no escape from the configured root, no hang on special
files, no unsafe ingestion or deletion when the tree changes during a scan or a read.

Four layers, so nothing important depends on one platform:

1. *Decision logic* of the race-free open (``safe_open.walk_open``) against an in-memory model filesystem whose
   entries can be swapped between any two system calls. It runs everywhere and pins the logic that the real kernel
   tests below exercise on Linux.
2. *Lexical rules* for names and paths (Windows device names, alternate data streams, traversal, Unicode).
3. *Real filesystem* tests, one set per platform: POSIX (symlinks, named pipes, sockets, permissions, a symlink-swap
   race) and Windows (junctions, device and stream names, 8.3 aliases, a junction-swap race). A test that needs a
   privilege the machine lacks skips locally; with ``WEBMIND_REQUIRE_PLATFORM_TESTS=1`` (set in CI) it fails instead,
   so coverage can never disappear silently.
4. *Engine* tests: concurrent changes and interrupted scans through the real sync engine.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import os
import shutil
import socket
import stat as stat_mod
import sys
import threading
import time
import unicodedata
from pathlib import Path

import pytest
from tests.integration.test_file_repository import F, one, src, store, uris
from tests.integration.test_integration_platform import active, cfg_dict, make
from tests.platform_support import junction, symlink, unavailable

from webmind.core.config import FilesystemSourceConfig
from webmind.ingestion.connectors import filesystem as fsmod
from webmind.ingestion.connectors.base import PreviousState
from webmind.ingestion.connectors.filesystem import FilesystemConnector
from webmind.ingestion.connectors.safe_open import (
    FileMissing,
    FileRejected,
    FileUnreadable,
    component_problem,
    posix_supported,
    split_untrusted,
    walk_open,
)

POSIX = posix_supported()
WINDOWS = sys.platform == "win32"
SECRET = b"TOP SECRET: outside the repository"


def disturb_after_root_scan(monkeypatch, disturb) -> dict:
    """Run ``disturb`` (a change to the tree) at the instant the repository root has been completely read and
    before anything below it is entered: the window in which a real tree changes under a running scan."""
    real = os.scandir
    state = {"n": 0, "fd_scans": 0}

    def scan(path="."):
        entries = list(real(path))  # a directory scan is lazy: read it all first
        state["n"] += 1
        state["fd_scans"] += isinstance(path, int)
        if state["n"] == 1:
            fsmod.os.scandir = real  # the disturbance itself must not be intercepted
            try:
                disturb()
            finally:
                fsmod.os.scandir = scan
        return contextlib.nullcontext(entries)

    monkeypatch.setattr(fsmod.os, "scandir", scan)
    return state


def assert_disturbed(state: dict) -> None:
    """The test really exercised the race it names: the tree was changed, and on POSIX the scan went through directory
    descriptors (a wrapped ``os`` function must not silently switch the listing to the path-based walk)."""
    assert state["n"] >= 1, "the scan never started"
    if POSIX:
        assert state["fd_scans"] >= 1, "the scan did not use directory descriptors"


def disturb_before_entering(monkeypatch, name: str, disturb) -> dict:
    """Run ``disturb`` after the scan decided that directory ``name`` is a real directory and immediately before it is
    opened: the check-to-use window of the POSIX descent."""
    real = os.open
    fired = {"done": False}

    def spy(path, *args, **kwargs):
        if not fired["done"] and path == name and kwargs.get("dir_fd") is not None:
            fired["done"] = True
            disturb()
        return real(path, *args, **kwargs)

    monkeypatch.setattr(fsmod.os, "open", spy)
    return fired


# ============================================================================== 1. the decision logic, modelled


class Link:
    def __init__(self, target: str) -> None:
        self.target = target


class Fifo:
    pass


def _mode(node: object) -> int:
    if isinstance(node, dict):
        return stat_mod.S_IFDIR | 0o755
    if isinstance(node, Link):
        return stat_mod.S_IFLNK | 0o777
    if isinstance(node, Fifo):
        return stat_mod.S_IFIFO | 0o644
    return stat_mod.S_IFREG | 0o644


class ModelOps:
    """An in-memory tree behind the same interface as the POSIX calls. ``when(op, name, fn)`` runs ``fn`` (a swap of
    some entry) exactly when the walk is about to perform ``op`` on ``name``: the instant between a check and a use."""

    def __init__(self, repo: dict) -> None:
        self.repo = repo
        self.open_fds: dict[int, object] = {}
        self._next = 3
        self._triggers: dict[tuple[str, str], object] = {}
        self.calls: list[tuple[str, str]] = []

    def when(self, op: str, name: str, fn) -> None:
        self._triggers[(op, name)] = fn

    def _new(self, node: object) -> int:
        fd, self._next = self._next, self._next + 1
        self.open_fds[fd] = node
        return fd

    def _enter(self, op: str, name: str) -> None:
        self.calls.append((op, name))
        if (fn := self._triggers.pop((op, name), None)) is not None:
            fn()

    def _child(self, dir_fd: int, name: str) -> object:
        directory = self.open_fds[dir_fd]
        if name not in directory:
            raise FileNotFoundError(name)
        return directory[name]

    def open_root(self) -> int:
        return self._new(self.repo)

    def lstat_mode(self, dir_fd: int, name: str) -> int:
        self._enter("lstat", name)
        return _mode(self._child(dir_fd, name))

    def readlink(self, dir_fd: int, name: str) -> str:
        return self._child(dir_fd, name).target

    def open_dir(self, dir_fd: int, name: str) -> int:
        self._enter("open_dir", name)
        node = self._child(dir_fd, name)
        if isinstance(node, Link):
            raise OSError(errno.ELOOP, "too many levels of symbolic links")
        if not isinstance(node, dict):
            raise NotADirectoryError(name)
        return self._new(node)

    def open_file(self, dir_fd: int, name: str) -> int:
        self._enter("open_file", name)
        node = self._child(dir_fd, name)
        if isinstance(node, Link):
            raise OSError(errno.ELOOP, "too many levels of symbolic links")
        return self._new(node)

    def file_mode(self, fd: int) -> int:
        return _mode(self.open_fds[fd])

    def close(self, fd: int) -> None:
        del self.open_fds[fd]  # a double close would raise: descriptors are closed exactly once


def tree() -> dict:
    return {
        "ok.md": b"inside",
        "docs": {"a.md": b"A", "deep": {"b.md": b"B"}},
        "alias.md": Link("docs/a.md"),
        "up.md": Link("docs/deep/../a.md"),
        "dirlink": Link("docs"),
        "chain1": Link("chain2"),
        "chain2": Link("docs/a.md"),
        "abs-in.md": Link("/repo/docs/a.md"),
        "abs-out.md": Link("/outside/secret.md"),
        "rel-out.md": Link("../outside/secret.md"),
        "back-in.md": Link("../repo/ok.md"),  # climbs out and walks back in: still an escape, not a shortcut
        "loop1": Link("loop2"),
        "loop2": Link("loop1"),
        "pipe.md": Fifo(),
    }


def walk(repo: dict, rel: str, *, follow: bool = True, ops: ModelOps | None = None):
    ops = ops or ModelOps(repo)
    try:
        fd, trail = walk_open(ops, rel, "/repo", follow_symlinks=follow)
    except Exception:
        assert ops.open_fds == {}, "a failed open leaked a descriptor"
        raise
    node = ops.open_fds[fd]
    assert len(ops.open_fds) == 1, "only the returned descriptor stays open"
    return node, trail


def test_walk_opens_plain_and_nested_files_and_follows_links_that_stay_inside():
    repo = tree()
    assert walk(repo, "ok.md") == (b"inside", ["ok.md"])
    assert walk(repo, "docs/deep/b.md") == (b"B", ["docs", "deep", "b.md"])
    for rel in ("alias.md", "up.md", "chain1", "abs-in.md", "dirlink/a.md"):
        assert walk(repo, rel) == (b"A", ["docs", "a.md"]), rel  # the real place, so hidden/excluded rules see it
    assert walk(repo, "dirlink/deep/b.md") == (b"B", ["docs", "deep", "b.md"])


@pytest.mark.parametrize("rel", ["abs-out.md", "rel-out.md", "back-in.md"])
def test_walk_refuses_links_that_leave_the_root_however_they_return(rel):
    with pytest.raises(FileRejected):
        walk(tree(), rel)


def test_walk_refuses_link_loops_and_links_when_not_following():
    with pytest.raises(FileRejected, match="too many"):
        walk(tree(), "loop1")
    for rel in ("alias.md", "dirlink/a.md", "chain1"):
        with pytest.raises(FileRejected, match="symbolic link"):
            walk(tree(), rel, follow=False)
    assert walk(tree(), "docs/a.md", follow=False)[0] == b"A"


def test_walk_distinguishes_missing_from_rejected_from_unreadable():
    with pytest.raises(FileMissing):
        walk(tree(), "nope.md")
    with pytest.raises(FileMissing):
        walk(tree(), "ok.md/under-a-file.md")  # a file where a directory is needed
    with pytest.raises(FileRejected, match="regular"):
        walk(tree(), "docs")  # a directory is not a file
    ops = ModelOps(tree())
    with pytest.raises(FileRejected, match="regular"):
        walk(tree(), "pipe.md", ops=ops)
    assert ("open_file", "pipe.md") not in ops.calls  # a pipe, socket or device is refused without being opened

    class NoRoot(ModelOps):
        def open_root(self):
            raise FileNotFoundError("unmounted")

    with pytest.raises(FileUnreadable):  # an unmounted repository is not evidence that a file is gone
        walk(tree(), "ok.md", ops=NoRoot(tree()))


def test_a_directory_swapped_for_a_link_between_check_and_open_is_refused_not_followed():
    repo = tree()
    repo["outside-copy"] = {}
    ops = ModelOps(repo)
    ops.when("open_dir", "docs", lambda: repo.__setitem__("docs", Link("/outside")))
    with pytest.raises(FileRejected, match="changed into a symbolic link"):
        walk(repo, "docs/a.md", ops=ops)


def test_a_file_swapped_for_a_pipe_or_removed_between_check_and_open_is_refused():
    repo = tree()
    ops = ModelOps(repo)
    ops.when("open_file", "ok.md", lambda: repo.__setitem__("ok.md", Fifo()))
    with pytest.raises(FileRejected, match="regular"):
        walk(repo, "ok.md", ops=ops)
    repo = tree()
    ops = ModelOps(repo)
    ops.when("open_file", "ok.md", lambda: repo.pop("ok.md"))
    with pytest.raises(FileMissing):
        walk(repo, "ok.md", ops=ops)
    repo = tree()
    ops = ModelOps(repo)
    ops.when("open_file", "ok.md", lambda: repo.__setitem__("ok.md", Link("/outside/secret.md")))
    with pytest.raises(FileRejected):
        walk(repo, "ok.md", ops=ops)


def test_a_swap_after_the_walk_chose_its_directory_cannot_redirect_it():
    """Entering a directory pins it: replacing ``docs`` afterwards changes nothing about what is read below it."""
    repo = tree()
    docs = repo["docs"]
    ops = ModelOps(repo)
    ops.when("lstat", "a.md", lambda: repo.__setitem__("docs", {"a.md": SECRET}))
    node, _ = walk(repo, "docs/a.md", ops=ops)
    assert node == b"A" and repo["docs"] is not docs  # the file of the directory that was entered


@pytest.mark.parametrize("wrapped", ["open", "stat", "readlink", "scandir", "close", "fstat"])
def test_the_choice_of_implementation_cannot_be_changed_by_wrapping_an_os_function(monkeypatch, tmp_path, wrapped):
    """Regression (CI run 48302745372): the capability check used to test the live ``os.open`` / ``os.scandir``
    objects against ``os.supports_*``; any wrapper (a test spy, a profiler) made it report "unsupported", which
    silently downgraded the listing to the path-based walk and made every read fail. Wrapping must change nothing."""
    from webmind.ingestion.connectors import safe_open

    (tmp_path / "a.md").write_text("x")
    before = safe_open.posix_supported()
    original = getattr(os, wrapped)
    monkeypatch.setattr(os, wrapped, lambda *a, **k: original(*a, **k))
    assert safe_open.posix_supported() == fsmod.posix_supported() == before == safe_open.POSIX_SAFE_OPEN == POSIX
    s = store(tmp_path)
    assert [e.path for e in s.list().entries] == ["a.md"]  # still lists and reads while the function is wrapped
    assert s.read("a.md", 100).content == b"x"


@pytest.mark.skipif(not POSIX, reason="needs the POSIX directory-descriptor API (Linux/macOS/BSD)")
def test_the_listing_uses_directory_descriptors_while_os_functions_are_wrapped(monkeypatch, tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs/a.md").write_text("x")
    seen = {"dir_fd_opens": 0, "fd_scans": 0}
    real_open, real_scandir = os.open, os.scandir

    def open_spy(path, *args, **kwargs):
        seen["dir_fd_opens"] += kwargs.get("dir_fd") is not None
        return real_open(path, *args, **kwargs)

    def scandir_spy(path="."):
        seen["fd_scans"] += isinstance(path, int)
        return real_scandir(path)

    monkeypatch.setattr(os, "open", open_spy)
    monkeypatch.setattr(os, "scandir", scandir_spy)
    assert [e.path for e in store(tmp_path).list().entries] == ["docs/a.md"]
    assert seen["dir_fd_opens"] >= 1 and seen["fd_scans"] >= 2  # entered `docs` by descriptor; scanned root and docs


# ================================================================================================= 2. lexical rules


@pytest.mark.parametrize(
    "bad",
    [
        "../x.md",
        "a/../../x.md",
        "/etc/passwd",
        "C:/x.md",
        "c:x.md",
        "a\x00.md",
        "",
        "..",
        "//server/share/x.md",
        "./",
        "/",
    ],
)
def test_untrusted_paths_that_could_leave_the_root_are_refused_before_anything_is_opened(bad):
    with pytest.raises(FileRejected):
        split_untrusted(bad, windows=False)
    with pytest.raises(FileRejected):
        split_untrusted(bad, windows=True)


def test_harmless_spellings_keep_their_meaning_and_unicode_is_untouched():
    assert split_untrusted("./a//b/c.md/", windows=False) == ["a", "b", "c.md"]
    for name in ["résumé.md", "日本語/文書.md", "emoji 🚀 notes.md", "ångström.txt", "e\u0301.md", "عربى.md"]:
        assert split_untrusted(name, windows=True) == name.split("/")  # no normalization: the name is the identity


@pytest.mark.parametrize(
    "name",
    ["NUL", "nul.md", "CON.txt", "aux", "COM1.txt", "lpt9.md", "com\u00b2.md", "a.md:stream", "a.md::$DATA", "a?.md",
     'a"b.md', "x|y.md", "trailing.", "trailing ", "tab\t.md"],
)  # fmt: skip
def test_windows_names_that_win32_would_reinterpret_are_refused(name):
    assert component_problem(name, windows=True) is not None
    with pytest.raises(FileRejected):
        split_untrusted(f"dir/{name}", windows=True)
    assert component_problem(name, windows=False) is None  # ordinary names elsewhere


def test_the_same_names_are_ordinary_on_posix_where_they_really_are_ordinary():
    for name in ["nul.md", "a.md:stream", "trailing.", "COM1.txt"]:
        assert component_problem(name, windows=False) is None


# =================================================================================== 3a. real filesystem: every OS


def test_unicode_file_and_folder_names_round_trip_through_listing_and_reading(tmp_path):
    names = ["résumé.md", "日本語/文書.md", "emoji 🚀 notes.md", "spaces in name/with  double.md", "ångström.txt"]
    nfd = "e\u0301cole.md"  # decomposed form: a different name from "école.md" on every filesystem that keeps names
    for rel in [*names, nfd]:
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"content of {rel}", encoding="utf-8")
    s = store(tmp_path)
    listed = {e.path for e in s.list().entries}
    assert set(names) <= listed
    for rel in names:
        assert s.read(rel, 1000).content == f"content of {rel}".encode()
    on_disk = {unicodedata.normalize("NFC", p.name) for p in tmp_path.iterdir()}
    assert "école.md" in on_disk  # present under one form or the other, never lost
    assert s.exists("does-not-exist-é.md") is False


def test_paths_with_dot_segments_and_doubled_separators_mean_what_they_always_meant(tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs/a.md").write_text("fine")
    (tmp_path.parent / "outside.md").write_text("TOP SECRET")
    s = store(tmp_path)
    for spelling in ["docs/a.md", "./docs/a.md", "docs//a.md", "docs/./a.md", r"docs\a.md"]:
        assert s.read(spelling, 100).content == b"fine"
    for attack in ["docs/../../outside.md", r"..\outside.md", "docs/..\\..\\outside.md"]:
        with pytest.raises(FileRejected):
            s.read(attack, 100)
        assert s.exists(attack) is False


def test_a_file_replaced_by_a_directory_or_removed_after_listing_is_not_read(tmp_path):
    (tmp_path / "a.md").write_text("x")
    (tmp_path / "b.md").write_text("x")
    s = store(tmp_path)
    assert {e.path for e in s.list().entries} == {"a.md", "b.md"}
    (tmp_path / "a.md").unlink()
    (tmp_path / "a.md").mkdir()  # same name, now a directory
    (tmp_path / "b.md").unlink()
    with pytest.raises((FileRejected, FileUnreadable)):
        s.read("a.md", 100)
    with pytest.raises(FileMissing):
        s.read("b.md", 100)
    assert s.exists("b.md") is False


async def test_the_connector_reports_changed_files_as_gone_or_error_never_as_content(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    for name in ("keep.md", "vanish.md", "becomes-dir.md", "renamed.md"):
        (root / name).write_text(f"# {name}\n\nbody")
    cfg = FilesystemSourceConfig(id="d", type="filesystem", path=str(root), patterns=["**/*.md"])
    conn = FilesystemConnector(cfg, root, 10_000)
    refs = [r async for r in conn.discover()]
    assert {r.uri for r in refs} == {"keep.md", "vanish.md", "becomes-dir.md", "renamed.md"} and conn.discovery_complete
    (root / "vanish.md").unlink()
    (root / "becomes-dir.md").unlink()
    (root / "becomes-dir.md").mkdir()
    (root / "renamed.md").rename(root / "renamed-new.md")
    out = {r.uri: await conn.fetch(r, PreviousState()) for r in refs}
    assert out["keep.md"].status == "ok"
    assert out["vanish.md"].status == "gone" and out["renamed.md"].status == "gone"
    assert out["becomes-dir.md"].status in ("error", "gone") and out["becomes-dir.md"].content is None


def test_a_listing_interrupted_by_a_vanishing_or_replaced_folder_is_never_authoritative(tmp_path, monkeypatch):
    for rel in ("keep/a.md", "gone/b.md", "other/c.md"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("x")
    state = disturb_after_root_scan(monkeypatch, lambda: shutil.rmtree(tmp_path / "gone"))  # the folder disappears
    listing = store(tmp_path).list()
    assert_disturbed(state)
    assert listing.complete is False  # absence proves nothing about a scan that was disturbed
    assert {e.path for e in listing.entries} == {"keep/a.md", "other/c.md"}


def test_an_unreadable_file_is_unreadable_not_missing(tmp_path):
    if WINDOWS or (hasattr(os, "geteuid") and os.geteuid() == 0):
        pytest.skip("needs POSIX permissions and a non-root user")
    (tmp_path / "locked.md").write_text("x")
    (tmp_path / "locked.md").chmod(0)
    try:
        assert store(tmp_path).exists("locked.md") is None  # cannot tell: the index must keep it
        with pytest.raises(FileUnreadable):
            store(tmp_path).read("locked.md", 100)
    finally:
        (tmp_path / "locked.md").chmod(0o644)


# ============================================================================================ 3b. real POSIX kernel

posix_only = pytest.mark.skipif(not POSIX, reason="needs the POSIX directory-descriptor API (Linux/macOS/BSD)")


def _within_time(fn, seconds: float = 15.0):
    """Run ``fn`` in a thread; a hang is a failure, not a stuck test run."""
    box: dict = {}

    def run() -> None:
        try:
            box["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 - reported to the test
            box["error"] = exc

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(seconds)
    assert not t.is_alive(), f"hung for more than {seconds}s"
    if "error" in box:
        raise box["error"]
    return box.get("value")


@pytest.mark.security
@posix_only
def test_posix_symlinks_never_lead_out_of_the_root_for_files_directories_or_chains(tmp_path):
    root = tmp_path / "repo"
    (root / "docs").mkdir(parents=True)
    (root / ".git").mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.md").write_bytes(SECRET)
    (root / "docs/real.md").write_text("real")
    (root / ".git/config.md").write_text("hidden")
    symlink(root / "leak.md", outside / "secret.md")
    symlink(root / "leakdir", outside)
    symlink(root / "twostep.md", root / "leak.md")  # a link to a link that escapes
    symlink(root / "dotdot.md", Path("docs/../../outside/secret.md"))  # relative: climbs out of the root
    symlink(root / "intohidden.md", root / ".git/config.md")
    symlink(root / "inside.md", root / "docs/real.md")
    s = store(root)
    for rel in ("leak.md", "leakdir/secret.md", "twostep.md", "dotdot.md"):
        with pytest.raises(FileRejected):
            s.read(rel, 1000)
        assert s.exists(rel) is False
    with pytest.raises(fsmod.FileExcluded):
        s.read("intohidden.md", 1000)
    assert s.read("inside.md", 1000).content == b"real"
    assert [e.path for e in s.list().entries] == ["docs/real.md"]
    assert all(SECRET not in (root / e.path).read_bytes() for e in s.list().entries)
    with pytest.raises(FileRejected, match="symbolic link"):
        store(root, follow_symlinks=False).read("inside.md", 1000)


@pytest.mark.security
@posix_only
def test_a_directory_swapped_for_a_symlink_during_the_scan_is_not_followed_and_marks_the_listing_incomplete(
    tmp_path, monkeypatch
):
    root = tmp_path / "repo"
    (root / "docs").mkdir(parents=True)
    (root / "docs/a.md").write_text("a")
    (root / "ok.md").write_text("ok")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.md").write_bytes(SECRET)

    def swap() -> None:  # `docs` becomes a link to the outside before it is entered
        shutil.rmtree(root / "docs")
        symlink(root / "docs", outside)

    fired = disturb_before_entering(monkeypatch, "docs", swap)
    listing = store(root).list()
    assert fired["done"], "the swap never happened: the scan did not enter `docs` through a descriptor"
    assert {e.path for e in listing.entries} == {"ok.md"}  # nothing from the outside
    assert listing.complete is False and listing.skipped["changed_during_scan"] == 1


@pytest.mark.security
@posix_only
def test_a_symlink_swap_race_never_returns_outside_content(tmp_path):
    """A writer flips a directory between the real one and a link to the outside as fast as it can while the reader
    reads through it. Every answer must be the inside file, a refusal, or "missing": never the secret."""
    root = tmp_path / "repo"
    (root / "d").mkdir(parents=True)
    (root / "d/f.md").write_bytes(b"INSIDE")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "f.md").write_bytes(SECRET)
    aside = tmp_path / "aside"
    stop = threading.Event()
    flips = {"n": 0}

    def flipper() -> None:
        while not stop.is_set():
            try:
                os.rename(root / "d", aside)
                os.symlink(outside, root / "d")
                flips["n"] += 1
                os.unlink(root / "d")
                os.rename(aside, root / "d")
            except OSError:
                pass

    s = store(root)
    results = {"inside": 0, "refused": 0, "missing": 0}
    t = threading.Thread(target=flipper, daemon=True)
    t.start()
    deadline = time.monotonic() + 3
    try:
        while time.monotonic() < deadline:
            try:
                data = s.read("d/f.md", 1000).content
            except FileRejected:
                results["refused"] += 1
            except (FileMissing, FileUnreadable):
                results["missing"] += 1
            else:
                assert data == b"INSIDE", "content from outside the root was returned"
                results["inside"] += 1
    finally:
        stop.set()
        t.join(10)
        if (root / "d").is_symlink():
            os.unlink(root / "d")
        if not (root / "d").exists() and aside.exists():
            os.rename(aside, root / "d")
    assert sum(results.values()) > 100 and flips["n"] > 0, (results, flips)


@posix_only
def test_named_pipes_sockets_and_devices_cannot_hang_or_be_read(tmp_path):
    os.mkfifo(tmp_path / "pipe.md")
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.bind(str(tmp_path / "sock.md"))
    except OSError:
        sock.close()
        unavailable("cannot bind a unix socket under this temporary path (path too long?)")
    (tmp_path / "ok.md").write_text("fine")
    s = store(tmp_path)
    try:
        listing = _within_time(s.list)
        assert [e.path for e in listing.entries] == ["ok.md"] and listing.skipped["special_files"] == 2
        for special in ("pipe.md", "sock.md"):
            with pytest.raises(FileRejected, match="regular"):
                _within_time(lambda special=special: s.read(special, 100))
            assert _within_time(lambda special=special: s.exists(special)) is False  # known not to be a file
        # swapped in after the listing: a regular file replaced by a pipe is refused without waiting for a writer
        (tmp_path / "ok.md").unlink()
        os.mkfifo(tmp_path / "ok.md")
        with pytest.raises(FileRejected):
            _within_time(lambda: s.read("ok.md", 100))
    finally:
        sock.close()


@posix_only
async def test_a_pipe_swapped_in_after_listing_is_reported_as_an_error_and_the_sync_goes_on(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "a.md").write_text("# a\n\nbody")
    (root / "b.md").write_text("# b\n\nbody")
    cfg = FilesystemSourceConfig(id="d", type="filesystem", path=str(root), patterns=["**/*.md"])
    conn = FilesystemConnector(cfg, root, 10_000)
    refs = [r async for r in conn.discover()]
    (root / "a.md").unlink()
    os.mkfifo(root / "a.md")
    results = await asyncio.wait_for(asyncio.gather(*(conn.fetch(r, PreviousState()) for r in refs)), 15)
    by = {r.uri: r for r in results}
    assert by["a.md"].status == "error" and by["a.md"].content is None and by["b.md"].status == "ok"


@posix_only
def test_an_unreadable_directory_makes_the_listing_incomplete_and_its_files_unconfirmable(tmp_path):
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root ignores directory permissions")
    (tmp_path / "open").mkdir()
    (tmp_path / "locked").mkdir()
    (tmp_path / "open/a.md").write_text("a")
    (tmp_path / "locked/b.md").write_text("b")
    (tmp_path / "locked").chmod(0)
    try:
        s = store(tmp_path)
        listing = s.list()
        assert [e.path for e in listing.entries] == ["open/a.md"] and listing.complete is False
        assert listing.skipped["unreadable_directories"] == 1
        assert s.exists("locked/b.md") is None  # cannot be confirmed gone, so it is never deleted
    finally:
        (tmp_path / "locked").chmod(0o755)


# ========================================================================================== 3c. real Windows kernel

windows_only = pytest.mark.skipif(not WINDOWS, reason="Windows-specific filesystem semantics")


@pytest.mark.security
@windows_only
def test_windows_junctions_and_links_never_lead_out_of_the_root_for_listing_or_reading(tmp_path):
    root = tmp_path / "repo"
    (root / "docs").mkdir(parents=True)
    (root / ".git").mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.md").write_bytes(SECRET)
    (root / "docs/real.md").write_text("real")
    (root / ".git/config.md").write_text("hidden")
    junction(root / "jn", outside)
    junction(root / "into-git", root / ".git")
    junction(root / "inner", root / "docs")  # a junction to a folder inside: not followed, the folder is listed itself
    s = store(root)
    assert [e.path for e in s.list().entries] == ["docs/real.md"]
    for rel in ("jn/secret.md", "into-git/config.md"):
        with pytest.raises(FileRejected):
            s.read(rel, 1000)
        assert s.exists(rel) is False
    with pytest.raises(FileRejected, match="alias|junction|link"):
        store(root, follow_symlinks=False).read("inner/real.md", 1000)  # the real path is docs/real.md
    assert s.read("docs/real.md", 1000).content == b"real"


@pytest.mark.security
@windows_only
def test_a_junction_swap_race_never_returns_outside_content(tmp_path):
    import _winapi

    root = tmp_path / "repo"
    (root / "d").mkdir(parents=True)
    (root / "d/f.md").write_bytes(b"INSIDE")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "f.md").write_bytes(SECRET)
    aside = tmp_path / "aside"
    stop = threading.Event()
    flips = {"n": 0}

    def flipper() -> None:
        while not stop.is_set():
            try:
                os.rename(root / "d", aside)
                try:
                    _winapi.CreateJunction(str(outside), str(root / "d"))
                except OSError:
                    os.rename(aside, root / "d")
                    continue
                flips["n"] += 1
                time.sleep(0.002)
                os.rmdir(root / "d")  # removes the junction only
                os.rename(aside, root / "d")
            except OSError:
                time.sleep(0.001)

    s = store(root)
    seen = {"inside": 0, "other": 0}
    t = threading.Thread(target=flipper, daemon=True)
    t.start()
    deadline = time.monotonic() + 4
    try:
        while time.monotonic() < deadline:
            try:
                data = s.read("d/f.md", 1000).content
            except (FileRejected, FileMissing, FileUnreadable):
                seen["other"] += 1
            else:
                assert data == b"INSIDE", "content from outside the root was returned"
                seen["inside"] += 1
    finally:
        stop.set()
        t.join(10)
        for _ in range(20):  # leave the tree as it was
            try:
                if (root / "d").exists() and not (root / "d/f.md").exists():
                    os.rmdir(root / "d")
                if aside.exists() and not (root / "d").exists():
                    os.rename(aside, root / "d")
                break
            except OSError:
                time.sleep(0.05)
    assert seen["inside"] + seen["other"] > 50, seen
    if flips["n"] == 0:
        unavailable("the junction could not be swapped on this volume")


@windows_only
@pytest.mark.parametrize("name", ["NUL.md", "CON", "COM1.txt", "aux.md", "LPT1.md"])
def test_windows_device_names_are_refused_without_being_opened(tmp_path, name):
    (tmp_path / "ok.md").write_text("fine")
    s = store(tmp_path)
    for rel in (name, f"sub/{name}"):
        with pytest.raises(FileRejected):
            _within_time(lambda rel=rel: s.read(rel, 100), 10)
        assert s.exists(rel) is False  # never "unknown": the name cannot be a repository file
    assert s.read("ok.md", 100).content == b"fine"


@windows_only
def test_windows_alternate_data_streams_are_not_files_of_the_repository(tmp_path):
    (tmp_path / "doc.md").write_text("visible")
    try:
        with open(str(tmp_path / "doc.md") + ":hidden", "w", encoding="utf-8") as stream:
            stream.write("SECRET STREAM")
    except OSError:
        pytest.skip("this volume has no alternate data streams (not NTFS)")
    s = store(tmp_path)
    assert [e.path for e in s.list().entries] == ["doc.md"]
    for rel in ("doc.md:hidden", "doc.md:hidden:$DATA", "doc.md::$DATA"):
        with pytest.raises(FileRejected):
            s.read(rel, 1000)
    assert s.read("doc.md", 1000).content == b"visible"


@windows_only
def test_windows_short_names_and_trailing_dots_cannot_alias_a_file(tmp_path):
    import ctypes

    long_dir = tmp_path / "a long directory name"
    long_dir.mkdir()
    (long_dir / "a long document name.md").write_text("real")
    buf = ctypes.create_unicode_buffer(1024)
    ctypes.windll.kernel32.GetShortPathNameW(str(long_dir / "a long document name.md"), buf, 1024)
    short = Path(buf.value)
    s = store(tmp_path)
    assert s.read("a long directory name/a long document name.md", 100).content == b"real"
    if short.name.lower() == "a long document name.md" or "~" not in str(short):
        pytest.skip("8.3 short names are disabled on this volume (a configuration, not a gap in the code)")
    rel = "/".join(short.parts[-2:])  # the two short components
    with pytest.raises(FileRejected):
        s.read(rel, 100)  # the same file under a second name: refused, identity is the real path
    with pytest.raises(FileRejected):
        s.read("a long directory name/a long document name.md.", 100)  # Win32 would silently strip the dot
    assert s.read("A Long Directory Name/A LONG document NAME.md", 100).content == b"real"  # case is not identity


@windows_only
def test_windows_cloud_placeholders_are_unreadable_not_deleted(tmp_path, monkeypatch):
    """A OneDrive-style placeholder would be downloaded by reading it. It is reported as unreadable (the index keeps
    what it has) and never opened."""
    from webmind.ingestion.connectors import safe_open

    (tmp_path / "cloud.md").write_text("x")
    real_lstat, real_open = os.lstat, os.open
    opened: list = []

    def fake_lstat(path, *a, **k):
        st = real_lstat(path, *a, **k)
        if str(path).endswith("cloud.md"):  # simulated: no cloud provider is installed to create a real placeholder
            attrs = getattr(st, "st_file_attributes", 0) | 0x400000  # RECALL_ON_DATA_ACCESS
            return type("St", (), {"st_mode": st.st_mode, "st_file_attributes": attrs, "st_size": st.st_size})()
        return st

    def watching_open(path, *a, **k):
        if str(path).endswith("cloud.md"):
            opened.append(path)
        return real_open(path, *a, **k)

    s = store(tmp_path)
    monkeypatch.setattr(safe_open.os, "lstat", fake_lstat)
    monkeypatch.setattr(safe_open.os, "open", watching_open)
    with pytest.raises(FileUnreadable, match="cloud placeholder"):
        s.read("cloud.md", 100)
    assert s.exists("cloud.md") is None and opened == []


# ================================================================================================ 4. engine level


async def test_unicode_names_synchronize_update_and_delete_through_the_real_engine(demo_dir):
    repo = demo_dir / "repo"
    F.build(repo)
    names = ["handbook/résumé guide.md", "日本語/文書.md", "emoji 🚀/notes.md"]
    for rel in names:
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(f"# {rel}\n\nunicode body for {rel}\n", encoding="utf-8")
    rt = await make(demo_dir, cfg_dict(demo_dir, src(repo)), sync=False)
    try:
        r = one(await rt.sync("docs"))
        assert r.status == "succeeded" and r.errors == 0
        assert set(names) <= uris(rt)
        again = one(await rt.sync("docs"))
        assert (again.new, again.changed, again.deleted, again.errors) == (0, 0, 0, 0)
        (repo / names[0]).write_text("# changed\n\nnew words: zebra\n", encoding="utf-8")
        (repo / names[1]).unlink()
        r = one(await rt.sync("docs"))
        assert r.changed == 1 and r.deleted == 1 and names[1] not in uris(rt) and names[0] in uris(rt)
    finally:
        await rt.close()


async def test_files_changing_during_a_sync_are_never_ingested_from_outside_and_never_deleted_unconfirmed(
    demo_dir, monkeypatch
):
    """The tree is disturbed while a sync runs: a folder is swapped for a link to the outside (a junction on Windows).
    Nothing from the outside is indexed; what moved outside the root is treated as gone; the rest is untouched."""
    repo = demo_dir / "repo"
    F.build(repo)
    outside = demo_dir / "outside"
    outside.mkdir()
    (outside / "secret.md").write_text("# Secret\n\nTOP SECRET outside the repository.\n")
    rt = await make(demo_dir, cfg_dict(demo_dir, src(repo)), sync=False)
    try:
        await rt.sync("docs")
        before = uris(rt)
        assert not any("secret" in u for u in before)

        def swap() -> None:  # `handbook` is replaced by a link to the outside folder
            shutil.rmtree(repo / "handbook")
            (junction if WINDOWS else symlink)(repo / "handbook", outside)

        state = disturb_after_root_scan(monkeypatch, swap)
        r = one(await rt.sync("docs"))
        assert_disturbed(state)
        monkeypatch.undo()
        assert not any("secret" in u for u in uris(rt))
        assert r.diagnostics["files"] == len({u for u in before if not u.startswith("handbook/")})
        handbook = {u for u in before if u.startswith("handbook/")}
        assert handbook and not (handbook & uris(rt))  # they now resolve outside the root: gone, not "unknown"
        assert r.deleted == len(handbook) and {u for u in before if not u.startswith("handbook/")} <= uris(rt)
    finally:
        await rt.close()


async def test_a_parser_that_crashes_in_any_way_cannot_stop_the_sync_or_damage_the_index(demo_dir, monkeypatch):
    repo = demo_dir / "repo"
    F.build(repo)
    rt = await make(demo_dir, cfg_dict(demo_dir, src(repo)), sync=False)
    try:
        await rt.sync("docs")
        indexed = {u: row.current_version for u, row in active(rt, "docs").items()}
        victims = {
            "handbook/onboarding.md": RecursionError("maximum recursion depth exceeded"),
            "handbook/remote-work.txt": MemoryError(),
            "finance/budget-2026.xlsx": UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
        }
        for rel in victims:  # a different content hash, so each file is parsed again
            (repo / rel).write_bytes((repo / rel).read_bytes() + b"\n")
        (repo / "handbook/fresh.md").write_text("# Fresh\n\nA healthy new file.\n")
        from webmind.ingestion import sync as sync_module

        real = sync_module.parse_document

        def crashing(content, *, content_type, uri, **kw):
            if uri in victims:
                raise victims[uri]
            return real(content, content_type=content_type, uri=uri, **kw)

        monkeypatch.setattr(sync_module, "parse_document", crashing)
        r = one(await rt.sync("docs"))
        assert r.status == "partial" and r.errors == len(victims) and r.new == 1
        now = active(rt, "docs")
        assert "handbook/fresh.md" in now  # the healthy file was indexed
        assert {u: now[u].current_version for u in victims} == {u: indexed[u] for u in victims}  # kept as they were
    finally:
        await rt.close()


def test_a_file_replaced_atomically_while_it_is_read_is_never_returned_torn(tmp_path):
    target = tmp_path / "doc.md"
    old, new = b"OLD" * 20_000, b"NEW" * 25_000
    target.write_bytes(old)
    s = store(tmp_path)
    stop = threading.Event()

    def writer() -> None:
        flip = False
        while not stop.is_set():
            tmp = tmp_path / "doc.md.tmp-write"
            tmp.write_bytes(new if flip else old)
            try:
                os.replace(tmp, target)
            except OSError:  # Windows: the destination is open for reading right now
                pass
            flip = not flip

    t = threading.Thread(target=writer, daemon=True)
    t.start()
    ok = 0
    try:
        end = time.monotonic() + 2
        while time.monotonic() < end:
            try:
                content = s.read("doc.md", 1_000_000).content
            except (fsmod.FileChanged, FileUnreadable, FileMissing):
                continue
            assert content in (old, new), "a torn or mixed read was returned"
            ok += 1
    finally:
        stop.set()
        t.join(10)
    assert ok > 0


@pytest.mark.skipif(POSIX, reason="real POSIX machines run the kernel tests above instead of this shim")
def test_the_descriptor_based_listing_branch_behaves_as_designed_under_a_path_backed_shim(tmp_path, monkeypatch):
    """The POSIX listing walks directories through descriptors. Where that API does not exist (Windows), this runs the
    same code against a shim that maps fake descriptors onto real directories, so its control flow (descent, descriptor
    release, refusal of a changed directory, unreadable directories) is exercised everywhere. It proves the logic, not
    the kernel: the kernel guarantees are tested on Linux."""
    import itertools

    for rel in ("a/one.md", "a/deeper/two.md", "b/three.md", "four.md"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("x")
    fds: dict[int, Path] = {}
    counter = itertools.count(1000)
    real_open, real_scandir, real_close = os.open, os.scandir, os.close
    refuse: dict[str, type[OSError]] = {}

    def fake_open(path, flags=0, mode=0o777, *, dir_fd=None):
        if dir_fd is None and not isinstance(path, (str, Path)):
            return real_open(path, flags, mode)
        base = fds[dir_fd] if dir_fd is not None else None
        target = (base / path) if base is not None else Path(path)
        name = str(path)
        if name in refuse:
            raise refuse[name](f"refused {name}")
        if not target.is_dir() or target.is_symlink():
            raise OSError(errno.ELOOP, "not a real directory")
        fd = next(counter)
        fds[fd] = target
        return fd

    def fake_scandir(arg="."):
        return real_scandir(fds[arg] if isinstance(arg, int) else arg)

    def fake_close(fd):
        if fd in fds:
            del fds[fd]
        else:
            real_close(fd)

    monkeypatch.setattr(fsmod, "posix_supported", lambda: True)
    for flag in ("O_DIRECTORY", "O_NOFOLLOW"):
        monkeypatch.setattr(os, flag, 0, raising=False)
    monkeypatch.setattr(fsmod.os, "open", fake_open)
    monkeypatch.setattr(fsmod.os, "scandir", fake_scandir)
    monkeypatch.setattr(fsmod.os, "close", fake_close)

    listing = store(tmp_path).list()
    assert [e.path for e in listing.entries] == ["a/deeper/two.md", "a/one.md", "b/three.md", "four.md"]
    assert listing.complete is True and fds == {}  # every descriptor released, success path

    refuse["a"] = FileNotFoundError  # `a` vanished or became a link between the scan of its parent and entering it
    listing = store(tmp_path).list()
    assert listing.complete is False and listing.skipped["changed_during_scan"] == 1
    assert [e.path for e in listing.entries] == ["b/three.md", "four.md"] and fds == {}

    refuse["a"] = PermissionError  # not allowed to enter: unreadable, also not authoritative
    listing = store(tmp_path).list()
    assert listing.complete is False and listing.skipped["unreadable_directories"] == 1 and fds == {}

    refuse.clear()
    refuse[str(tmp_path)] = PermissionError  # the repository root itself cannot be opened
    listing = store(tmp_path).list()
    assert listing.entries == [] and listing.complete is False and fds == {}
