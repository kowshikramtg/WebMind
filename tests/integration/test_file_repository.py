"""File repository connector (V2.3): a directory tree of PDF, DOCX, XLSX, PPTX, Markdown, TXT and HTML documents,
synchronized through the real engine into the governed index.

Covers formats and extraction (incl. corrupt, partial, hostile archives), identity / change / rename / deletion,
filesystem boundaries (traversal, symlinks, junctions, special files), large files, files that change mid-read,
interrupted runs, mass-deletion protection, tenant isolation, access metadata that content cannot widen, the CLI and
the example repository."""

from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import os
import shutil
import subprocess  # noqa: S404
import sys
import types
import zipfile
from pathlib import Path

import pytest
import yaml
from sqlalchemy import func, select
from tests.integration.test_integration_platform import active, cfg_dict, make, visible, who
from tests.platform_support import symlink as symlink_or_skip
from tests.platform_support import unavailable

from webmind.core.config import config_from_dict
from webmind.core.errors import ConfigurationError
from webmind.ingestion import parsers
from webmind.ingestion.connectors import filesystem as fsmod
from webmind.ingestion.connectors.base import PreviousState, ResourceRef
from webmind.ingestion.connectors.filesystem import (
    FileChanged,
    FilesystemConnector,
    FileTooLarge,
    LocalFileStore,
)
from webmind.ingestion.connectors.safe_open import posix_supported
from webmind.ingestion.parsers import parse_document
from webmind.storage.models import Chunk, EmbeddingCache, Resource

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = ROOT / "examples/file-repository"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


F = _load("file_repository_samples", EXAMPLE / "make_samples.py")  # the one place that writes sample documents

CMD = shutil.which("cmd") or "cmd"
ALL = ["**/*.pdf", "**/*.docx", "**/*.xlsx", "**/*.pptx", "**/*.md", "**/*.txt", "**/*.html"]
RULES = [
    {"pattern": "^public/", "access": {"visibility": "public"}},
    {"pattern": "^finance/", "access": {"visibility": "restricted", "roles": ["reviewer"]}},
    {"pattern": "^hr/", "access": {"visibility": "restricted", "roles": ["student"]}},
]


def src(path: Path, sid: str = "docs", **kw) -> dict:
    out = {
        "id": sid,
        "type": "filesystem",
        "path": str(path),
        "patterns": ALL,
        "exclude": ["drafts/*"],
        "access": {"visibility": "restricted", "roles": ["employee"]},
        "path_rules": RULES,
    }
    out.update(kw)
    return out


@pytest.fixture
def repo(demo_dir) -> Path:
    target = demo_dir / "repo"
    F.build(target)
    return target


def uris(rt, sid: str = "docs") -> set[str]:
    return set(active(rt, sid))


async def found(rt, who_, query: str) -> str:
    return " ".join(h.text.lower() for h in await rt.retriever.search(who_, query))


def one(reports):
    (r,) = reports
    return r


# ----------------------------------------------------------------------------------------------- parsers


def test_every_supported_format_is_parsed_with_its_structure():
    docx = parse_document(
        F.docx_bytes("Expense policy", [("Travel", "Flights need approval."), ("Meals", "Up to 30 EUR.")]),
        content_type=None,
        uri="a.docx",
    )
    assert docx.title == "Expense policy" and [s.heading for s in docx.sections] == ["Travel", "Meals"]
    xlsx = parse_document(
        F.xlsx_bytes({"Budget": [["Dept", "Amount"], ["Eng", 5]], "Hidden": [["secret"]]}, hidden=("Hidden",)),
        content_type=None,
        uri="b.xlsx",
    )
    assert [s.heading for s in xlsx.sections] == ["Budget"] and "Eng | 5" in xlsx.sections[0].text
    assert "secret" not in xlsx.text and any("hidden sheet" in w for w in xlsx.warnings)  # reported, not silent
    pptx = parse_document(
        F.pptx_bytes([("One", ["first body"], "speaker words"), ("Two", ["second body"], "")]),
        content_type=None,
        uri="c.pptx",
    )
    assert [s.heading for s in pptx.sections] == ["Slide 1: One", "Slide 2: Two"] and pptx.title == "One"
    assert "Notes: speaker words" in pptx.sections[0].text and pptx.sections[1].page == 2
    pdf = parse_document(F.pdf_bytes([["page one text"], ["page two text"]]), content_type=None, uri="d.pdf")
    assert [s.page for s in pdf.sections] == [1, 2] and "page two" in pdf.text
    assert parse_document(b"# T\n\nbody", content_type=None, uri="e.md").title == "T"
    assert parse_document(b"plain words", content_type=None, uri="f.txt").sections[0].text == "plain words"
    assert parse_document(b"<h1>H</h1><p>x</p>", content_type=None, uri="g.html").sections[0].heading == "H"


@pytest.mark.parametrize("name", ["bad.docx", "bad.xlsx", "bad.pptx", "bad.pdf"])
def test_corrupt_documents_fail_cleanly_without_echoing_content(name):
    good = {
        "bad.docx": F.docx_bytes("t", [("h", "body")]),
        "bad.xlsx": F.xlsx_bytes({"s": [["a"]]}),
        "bad.pptx": F.pptx_bytes([("t", ["b"], "")]),
        "bad.pdf": F.pdf_bytes([["hello"]]),
    }[name]
    for broken in (good[: len(good) // 2], b"not an office file at all " * 20, b""):
        with pytest.raises(ValueError, match="corrupt|unreadable|invalid|no slide|empty") as exc:
            parse_document(broken, content_type=None, uri=name)
        assert "not an office file" not in str(exc.value)


def test_a_decompression_bomb_and_xml_entities_are_refused():
    bomb = io.BytesIO()
    with zipfile.ZipFile(bomb, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("word/document.xml", b"0" * 5_000_000)
    with pytest.raises(ValueError, match="bomb"):
        parse_document(bomb.getvalue(), content_type=None, uri="x.docx")
    evil = io.BytesIO()
    with zipfile.ZipFile(evil, "w") as z:
        z.writestr("ppt/slides/slide1.xml", '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "boom">]><p:sld/>')
    with pytest.raises(ValueError, match="no slide could be read"):
        parse_document(evil.getvalue(), content_type=None, uri="x.pptx")


def test_partial_extraction_indexes_what_is_readable_and_says_what_is_not(monkeypatch):
    import pypdf

    original = pypdf._page.PageObject.extract_text
    calls = {"n": 0}

    def flaky(self, *a, **k):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("damaged page")
        return original(self, *a, **k)

    monkeypatch.setattr(pypdf._page.PageObject, "extract_text", flaky)
    doc = parse_document(F.pdf_bytes([["alpha one"], ["beta two"], ["gamma three"]]), content_type=None, uri="p.pdf")
    assert [s.page for s in doc.sections] == [1, 3] and any("1 page(s) could not be read" in w for w in doc.warnings)
    monkeypatch.setattr(parsers, "MAX_ROWS_PER_SHEET", 3)
    sheet = parse_document(F.xlsx_bytes({"S": [[i] for i in range(10)]}), content_type=None, uri="s.xlsx")
    assert any("truncated" in w for w in sheet.warnings) and "9" not in sheet.sections[0].text.split()


# ------------------------------------------------------------------------------------------- the store


def store(root: Path, patterns=None, exclude=(), **kw) -> LocalFileStore:
    return LocalFileStore(root, patterns or ALL, list(exclude), **kw)


def test_listing_rules_patterns_hidden_temporary_and_unsupported_files(tmp_path):
    for rel, text in {
        "a.md": "x",
        "sub/b.MD": "x",
        "sub/deep/c.txt": "x",
        ".hidden/d.md": "x",
        "sub/.e.md": "x",
        "~$lock.docx": "x",
        "img.png": "x",
        "drafts/f.md": "x",
    }.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text)
    listing = store(tmp_path, ["**/*.md", "**/*.txt", "**/*.png"], ["drafts/*"]).list()
    assert [e.path for e in listing.entries] == ["a.md", "sub/b.MD", "sub/deep/c.txt"]
    assert listing.skipped["hidden_or_temporary"] >= 3 and listing.unsupported[".png"] == 1
    root_only = store(tmp_path, ["*.md"]).list()
    assert [e.path for e in root_only.entries] == ["a.md"]  # `*.md` is not recursive, like the glob it always was


def test_paths_that_leave_the_repository_are_refused(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "ok.md").write_text("fine")
    (tmp_path / "secret.md").write_text("outside")
    s = store(root)
    for bad in ["../secret.md", "sub/../../secret.md", "/etc/passwd", "C:/Windows/win.ini", "a\x00b.md", "..", ""]:
        with pytest.raises(fsmod.FileRejected):
            s.read(bad, 1000)
    assert s.read("ok.md", 1000).content == b"fine"
    assert s.exists("../secret.md") is False


async def test_fetch_distinguishes_escape_attempts_from_files_that_are_simply_not_indexed(tmp_path):
    from webmind.core.config import FilesystemSourceConfig

    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    (root / "drafts").mkdir()
    (root / ".git/config.md").write_text("hidden")
    (root / "drafts/x.md").write_text("excluded")
    (root / "ok.md").write_text("fine")
    (tmp_path / "outside.md").write_text("TOP SECRET")
    cfg = FilesystemSourceConfig(id="d", type="filesystem", path=str(root), patterns=["**/*.md"], exclude=["drafts/*"])
    conn = FilesystemConnector(cfg, root, 10_000)

    async def status(uri: str):
        return await conn.fetch(ResourceRef(uri=uri), PreviousState())

    assert (await status("ok.md")).status == "ok"
    for gone in (".git/config.md", "drafts/x.md", "missing.md"):  # not indexed (any more): a deletion, not an attack
        assert (await status(gone)).status == "gone"
    for attack in ("../outside.md", "/etc/hostname", "C:/Windows/win.ini", "ok.md/../../outside.md"):
        result = await status(attack)
        assert result.status == "error" and result.content is None and "TOP SECRET" not in str(result.error)


def _symlink(link: Path, target: Path) -> None:
    symlink_or_skip(link, target)


def test_symlinks_inside_are_indexed_once_and_escapes_are_never_followed(tmp_path):
    root = tmp_path / "repo"
    (root / "docs").mkdir(parents=True)
    (root / ".git").mkdir()
    (root / "docs/real.md").write_text("real")
    (root / ".git/config.md").write_text("hidden")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.md").write_text("TOP SECRET")
    _symlink(root / "alias.md", root / "docs/real.md")  # a second name for a listed file: indexed once
    _symlink(root / "solo.md", root / "docs/real.md")
    _symlink(root / "leak.md", outside / "secret.md")  # file escape
    _symlink(root / "leakdir", outside)  # directory escape
    _symlink(root / "intohidden.md", root / ".git/config.md")
    _symlink(root / "innerdir", root / "docs")
    (root / "dangling-target.md").write_text("x")
    _symlink(root / "dangling.md", root / "dangling-target.md")
    (root / "dangling-target.md").unlink()
    listing = store(root).list()
    assert [e.path for e in listing.entries] == ["docs/real.md"]
    skipped = listing.skipped
    assert skipped["escaping_links"] == 2 and skipped["duplicate_links"] == 2
    assert skipped["links_to_hidden_files"] == 1 and skipped["broken_links"] >= 1
    assert "TOP SECRET" not in "".join(p.read_text() for p in root.glob("docs/*.md"))
    with pytest.raises(fsmod.FileRejected):
        store(root).read("leak.md", 1000)  # also refused at read time, whatever the listing said
    with pytest.raises(fsmod.FileRejected):
        store(root).read("intohidden.md", 1000)
    assert [e.path for e in store(root, follow_symlinks=False).list().entries] == ["docs/real.md"]
    assert store(root, follow_symlinks=False).list().skipped["symlinks"] >= 4


def test_link_decisions_are_made_on_the_resolved_target(tmp_path):
    """The same decisions as the real-symlink test above, without needing the privilege to create symlinks: each
    entry stands for a link whose resolved target is the given path."""
    root = tmp_path / "repo"
    (root / "docs").mkdir(parents=True)
    (root / ".git").mkdir()
    real, hidden = root / "docs/real.md", root / ".git/c.md"
    other = root / "data.bin"
    for p in (real, hidden, other, tmp_path / "outside.md"):
        p.write_text("x")
    st = store(root)
    out, links = fsmod.Listing(), []
    files = {"docs/real.md": fsmod.FileEntry("docs/real.md", 1, 1)}

    def link(rel: str, target: Path) -> None:
        st._note_link(types.SimpleNamespace(path=str(target)), rel, out, links)

    for rel, target in [
        ("a.md", real), ("b.md", real), ("esc.md", tmp_path / "outside.md"), ("hid.md", hidden),
        ("dir.md", root / "docs"), ("dead.md", root / "nope.md"), ("only.md", other), ("only2.md", other),
    ]:  # fmt: skip
        link(rel, target)
    st._resolve_links(links, files, out)
    assert sorted(files) == ["docs/real.md", "only.md"]  # a link to an unlisted file is indexed once, under one name
    assert dict(out.skipped) == {
        "escaping_links": 1, "symlinked_directories": 1, "broken_links": 1,
        "duplicate_links": 3, "links_to_hidden_files": 1,
    }  # fmt: skip
    off, none = fsmod.Listing(), []
    store(root, follow_symlinks=False)._note_link(types.SimpleNamespace(path=str(real)), "a.md", off, none)
    assert none == [] and off.skipped["symlinks"] == 1


@pytest.mark.skipif(sys.platform != "win32", reason="NTFS junctions are not symbolic links")
def test_a_windows_junction_to_another_folder_is_not_traversed(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "ok.md").write_text("fine")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.md").write_text("TOP SECRET")
    done = subprocess.run(  # noqa: S603
        [CMD, "/c", "mklink", "/J", str(root / "jn"), str(outside)], capture_output=True, text=True, check=False
    )
    if done.returncode != 0:
        unavailable("cannot create a junction here")
    (root / ".git").mkdir()
    (root / ".git/config.md").write_text("hidden")
    subprocess.run(  # noqa: S603
        [CMD, "/c", "mklink", "/J", str(root / "into-git"), str(root / ".git")], capture_output=True, check=False
    )
    listing = store(root).list()
    assert [e.path for e in listing.entries] == ["ok.md"]  # neither the escape nor the route into `.git` is walked
    assert listing.skipped["escaping_links"] == 1 and listing.skipped["symlinked_directories"] == 1
    with pytest.raises(fsmod.FileRejected):
        store(root).read("jn/secret.md", 1000)
    with pytest.raises(fsmod.FileRejected, match="hidden"):
        store(root).read("into-git/config.md", 1000)


@pytest.mark.skipif(sys.platform == "win32", reason="named pipes")
def test_special_files_are_never_opened(tmp_path):
    os.mkfifo(tmp_path / "pipe.txt")
    (tmp_path / "ok.txt").write_text("fine")
    listing = store(tmp_path).list()
    assert [e.path for e in listing.entries] == ["ok.txt"] and listing.skipped["special_files"] == 1
    with pytest.raises(fsmod.FileRejected):
        store(tmp_path).read("pipe.txt", 1000)


def test_a_file_that_changes_while_it_is_read_is_retried_then_refused(tmp_path, monkeypatch):
    (tmp_path / "a.txt").write_text("stable")
    s = store(tmp_path)
    real = os.fstat
    state = {"n": 0, "mode": "once"}

    def shifting(fd):
        st = real(fd)
        state["n"] += 1
        shift = state["n"] if state["mode"] == "always" else (1 if state["n"] == 2 else 0)  # n == 2: first "after"
        if not shift:
            return st
        return types.SimpleNamespace(
            st_mode=st.st_mode, st_size=st.st_size, st_mtime_ns=st.st_mtime_ns + shift, st_ino=st.st_ino
        )

    monkeypatch.setattr(fsmod.os, "fstat", shifting)
    assert s.read("a.txt", 1000).content == b"stable"  # the second attempt is consistent
    state.update(n=0, mode="always")
    with pytest.raises(FileChanged):
        s.read("a.txt", 1000)


def test_large_files_are_refused_before_and_while_reading(tmp_path):
    (tmp_path / "big.txt").write_bytes(b"x" * 5000)
    with pytest.raises(FileTooLarge, match="limit"):
        store(tmp_path).read("big.txt", 1000)


def test_non_utf8_and_control_character_names_are_skipped_not_indexed(tmp_path):
    if sys.platform == "win32":
        pytest.skip("Windows names are always valid text")
    (tmp_path / "ok.md").write_text("x")
    (tmp_path / "bad\nname.md").write_text("x")
    open(os.fsencode(tmp_path) + b"/\xff\xfe.md", "wb").close()  # noqa: SIM115
    listing = store(tmp_path).list()
    assert [e.path for e in listing.entries] == ["ok.md"] and listing.skipped["unusable_names"] == 2


# ------------------------------------------------------------------------------------ configuration


def test_configuration_validation(demo_dir, tmp_path):
    for bad in ["../x/*.md", "/etc/*", "C:/x/*.md"]:
        with pytest.raises(ConfigurationError, match="relative"):
            config_from_dict(cfg_dict(demo_dir, src(tmp_path, patterns=[bad])), base_dir=demo_dir)
    with pytest.raises(ConfigurationError, match="document_metadata"):
        config_from_dict(cfg_dict(demo_dir, src(tmp_path, document_metadata="everything")), base_dir=demo_dir)
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    data = cfg_dict(demo_dir, src(allowed))
    data["ingestion"] = {"file_roots": [str(allowed)]}
    config_from_dict(data, base_dir=demo_dir)
    data["sources"] = [src(tmp_path / "elsewhere")]
    with pytest.raises(ConfigurationError, match="outside the allowed repository roots"):
        config_from_dict(data, base_dir=demo_dir)
    data["sources"] = [src(allowed / ".." / "elsewhere")]  # traversal in the configured path itself
    with pytest.raises(ConfigurationError, match="outside the allowed repository roots"):
        config_from_dict(data, base_dir=demo_dir)


# ---------------------------------------------------------------------------------- real synchronization


async def test_a_directory_is_synchronized_and_retrieved_through_authorization(demo_dir, repo):
    rt = await make(demo_dir, cfg_dict(demo_dir, src(repo)), sync=False)
    try:
        r = one(await rt.sync("docs"))
        assert (r.status, r.new, r.errors, r.mode) == ("succeeded", 7, 0, "full")  # drafts/ is excluded
        assert uris(rt) == {
            "handbook/onboarding.md",
            "handbook/remote-work.txt",
            "public/faq.html",
            "public/product-overview.pptx",
            "finance/expense-policy.docx",
            "finance/budget-2026.xlsx",
            "hr/salary-bands.pdf",
        }
        assert r.diagnostics["files"] == 7 and r.diagnostics["formats"]["pptx"] == 1
        anon, emp = who(rt, "a", ["public"]), who(rt, "e", ["employee"])
        fin, hr = who(rt, "f", ["reviewer"]), who(rt, "h", ["student"])
        assert visible(rt, anon) == {"docs:public/faq.html", "docs:public/product-overview.pptx"}
        assert visible(rt, emp) == visible(rt, anon) | {"docs:handbook/onboarding.md", "docs:handbook/remote-work.txt"}
        assert "docs:finance/budget-2026.xlsx" in visible(rt, fin) and "docs:hr/salary-bands.pdf" not in visible(
            rt, fin
        )
        assert visible(rt, hr) == {"docs:hr/salary-bands.pdf"} | visible(rt, anon)
        # content of every format is searchable, and only by those allowed to read it
        assert "aurora" in await found(rt, anon, "Aurora analytics platform")
        assert "marketing" in await found(rt, fin, "Marketing amount budget")
        assert "marketing" not in await found(rt, emp, "Marketing amount budget")
        assert "finance director" in await found(rt, fin, "flights approval finance director")
        assert "band l5" in await found(rt, hr, "Senior engineer band")
        assert "band l5" not in await found(rt, fin, "Senior engineer band")
        assert "buddy" in await found(rt, emp, "buddy before lunch")
        assert "buddy" not in await found(rt, anon, "buddy before lunch")
        # nothing changed: nothing is read again
        r2 = one(await rt.sync("docs"))
        assert (r2.new, r2.changed, r2.not_modified, r2.deleted, r2.errors) == (0, 0, 7, 0, 0)
        assert r2.checkpoint is None  # change detection is stateless (per-file hints), see docs
    finally:
        await rt.close()


async def test_updates_renames_and_deletions(demo_dir, repo):
    rt = await make(demo_dir, cfg_dict(demo_dir, src(repo)), sync=False)
    try:
        await rt.sync("docs")
        emp = who(rt, "e", ["employee"])
        v1 = active(rt, "docs")["handbook/onboarding.md"].current_version
        (repo / "handbook/onboarding.md").write_text("# Onboarding\n\nNew colleagues now receive a parrot.\n")
        r = one(await rt.sync("docs"))
        assert (r.changed, r.new, r.deleted, r.unchanged) == (1, 0, 0, 0)
        assert active(rt, "docs")["handbook/onboarding.md"].current_version == v1 + 1
        assert "parrot" in await found(rt, emp, "colleagues parrot") and "buddy" not in await found(rt, emp, "buddy")
        # touched without a content change: re-read, recognised as unchanged, no new version
        os.utime(repo / "handbook/remote-work.txt", (1_800_000_000, 1_800_000_000))
        assert one(await rt.sync("docs")).unchanged == 1
        # rename: the old path is removed, the new one is indexed, nothing is embedded again
        with rt.db.session() as s:
            embedded = s.execute(select(func.count()).select_from(EmbeddingCache)).scalar()
        shutil.move(repo / "handbook/remote-work.txt", repo / "handbook/home-office.txt")
        r = one(await rt.sync("docs"))
        assert (r.new, r.deleted, r.changed) == (1, 1, 0) and r.diagnostics["renamed_detected"] == 1
        assert "handbook/remote-work.txt" not in uris(rt) and "handbook/home-office.txt" in uris(rt)
        with rt.db.session() as s:
            assert s.execute(select(func.count()).select_from(EmbeddingCache)).scalar() == embedded
        assert "three days" in await found(rt, emp, "three days remotely")
        # a rename into another folder takes that folder's access rules (never the old ones)
        shutil.move(repo / "hr/salary-bands.pdf", repo / "public/salary-bands.pdf")
        await rt.sync("docs")
        assert "docs:public/salary-bands.pdf" in visible(rt, who(rt, "a", ["public"]))
        assert "docs:hr/salary-bands.pdf" not in visible(rt, who(rt, "h", ["student"]))
        # deletion: gone from the index and from retrieval
        (repo / "finance/budget-2026.xlsx").unlink()
        r = one(await rt.sync("docs"))
        assert r.deleted == 1 and "finance/budget-2026.xlsx" not in uris(rt)
        assert "marketing" not in await found(rt, who(rt, "f", ["reviewer"]), "Marketing amount budget")
        with rt.db.session() as s:
            res = s.execute(select(Resource).where(Resource.uri == "finance/budget-2026.xlsx")).scalar_one()
            assert (
                res.status == "deleted"
                and s.execute(select(func.count()).where(Chunk.resource_id == res.id)).scalar() == 0
            )
    finally:
        await rt.close()


async def test_duplicate_discovery_indexes_each_file_once(demo_dir, repo):
    try:
        os.symlink(repo / "handbook/onboarding.md", repo / "handbook/alias.md")
        linked = True
    except (OSError, NotImplementedError):
        linked = False  # no privilege for symlinks here: the rest of the test still applies
    shutil.copy(repo / "handbook/onboarding.md", repo / "handbook/copy.md")  # same content, a different file
    rt = await make(
        demo_dir, cfg_dict(demo_dir, src(repo, patterns=ALL + ["handbook/*.md"])), sync=False
    )  # overlapping patterns
    try:
        r = one(await rt.sync("docs"))
        assert r.discovered == 8 and r.errors == 0
        assert {"handbook/onboarding.md", "handbook/copy.md"} <= uris(rt) and "handbook/alias.md" not in uris(rt)
        assert r.diagnostics.get("skipped", {}).get("duplicate_links", 0) == (1 if linked else 0)
        # each path is its own resource with its own access; identical content is not merged across paths
        assert len(active(rt, "docs")) == 8
    finally:
        await rt.close()


async def test_corrupt_and_unsupported_files_never_damage_the_index(demo_dir, repo):
    rt = await make(demo_dir, cfg_dict(demo_dir, src(repo, patterns=ALL + ["**/*.png", "**/*.bin"])), sync=False)
    try:
        await rt.sync("docs")
        good = (repo / "finance/expense-policy.docx").read_bytes()
        (repo / "finance/expense-policy.docx").write_bytes(good[: len(good) // 3])  # truncated copy of an indexed file
        (repo / "newbad.pdf").write_bytes(b"%PDF-1.4 garbage")
        (repo / "logo.png").write_bytes(b"\x89PNG")
        r = one(await rt.sync("docs"))
        assert r.status == "partial" and r.errors == 2 and r.skipped == 0 and r.deleted == 0
        assert any("expense-policy.docx" in e for e in r.error_samples) and "garbage" not in " ".join(r.error_samples)
        fin = who(rt, "f", ["reviewer"])
        assert "finance director" in await found(rt, fin, "flights approval finance director")  # still the old version
        assert "newbad.pdf" not in uris(rt) and "logo.png" not in uris(rt)
        assert r.diagnostics["unsupported"] == {".png": 1}
        (repo / "finance/expense-policy.docx").write_bytes(good)  # repaired: back to normal
        (repo / "newbad.pdf").unlink()
        r = one(await rt.sync("docs"))
        assert r.status == "succeeded" and r.errors == 0
        with rt.db.session() as s:
            assert (
                s.execute(select(Resource.error).where(Resource.uri == "finance/expense-policy.docx")).scalar() is None
            )
    finally:
        await rt.close()


async def test_partial_extraction_is_reported_and_still_indexed(demo_dir, repo, monkeypatch):
    import pypdf

    original = pypdf._page.PageObject.extract_text
    n = {"i": 0}

    def flaky(self, *a, **k):
        n["i"] += 1
        if n["i"] == 2:
            raise RuntimeError("damaged page")
        return original(self, *a, **k)

    monkeypatch.setattr(pypdf._page.PageObject, "extract_text", flaky)
    (repo / "hr/long.pdf").write_bytes(F.pdf_bytes([["first page words"], ["second page words"], ["third page words"]]))
    rt = await make(demo_dir, cfg_dict(demo_dir, src(repo, patterns=["hr/*.pdf"])), sync=False)
    try:
        r = one(await rt.sync("docs"))
        assert r.status == "succeeded" and r.warning_count >= 1
        assert any("hr/long.pdf" in w and "could not be read" in w for w in r.warnings)
        assert "third page" in await found(rt, who(rt, "h", ["student"]), "third page words")
    finally:
        await rt.close()


async def test_files_over_the_size_limit_are_reported_and_keep_their_indexed_version(demo_dir, repo):
    data = cfg_dict(demo_dir, src(repo, patterns=["**/*.txt"]))
    data["ingestion"] = {"max_document_bytes": 2048}
    rt = await make(demo_dir, data, sync=False)
    try:
        await rt.sync("docs")
        emp = who(rt, "e", ["employee"])
        (repo / "handbook/remote-work.txt").write_text("remote " + "padding " * 1000)
        r = one(await rt.sync("docs"))
        assert r.status == "partial" and r.errors == 1 and "limit" in r.error_samples[0]
        assert "three days" in await found(rt, emp, "three days remotely")  # the previous version is untouched
        checks = await FilesystemConnector.from_config(rt.cfg, rt.cfg.source("docs")).check()
        assert any(c.name == "size" and not c.ok for c in checks)
    finally:
        await rt.close()


class SlowFiles(FilesystemConnector):
    delay = 0.25

    async def fetch(self, ref, previous=None):
        await asyncio.sleep(self.delay)
        return await super().fetch(ref, previous)


async def test_an_interrupted_run_loses_nothing_and_the_next_run_completes(demo_dir, repo):
    rt = await make(demo_dir, cfg_dict(demo_dir, src(repo)), sync=False)
    try:
        await rt.sync("docs")
        (repo / "handbook/onboarding.md").write_text("# Onboarding\n\nEdited while interrupted: parrot.\n")
        (repo / "hr/salary-bands.pdf").unlink()  # a deletion the interrupted run must not apply
        (repo / "handbook/new.md").write_text("# New\n\nBrand new colleague note.\n")
        source = rt.cfg.source("docs")
        slow = SlowFiles(source, rt.cfg.resolve_path(source.path), rt.cfg.ingestion.max_document_bytes)
        task = asyncio.create_task(rt.sync_engine.sync_source(source, connector=slow))
        for _ in range(200):
            await asyncio.sleep(0.05)
            if (
                len(active(rt, "docs"))
                and "handbook/onboarding.md" in uris(rt)
                and active(rt, "docs")["handbook/onboarding.md"].current_version == 2
            ):
                break
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert "hr/salary-bands.pdf" in uris(rt)  # deletions wait for a complete listing
        assert checkpoint_none(rt)
        r = one(await rt.sync("docs"))  # recovery: continues from what is committed
        assert r.status == "succeeded" and r.deleted == 1 and r.errors == 0
        assert "hr/salary-bands.pdf" not in uris(rt) and "handbook/new.md" in uris(rt)
        # what the interrupted run committed (the edit and the new file) is not redone; the rest is recognised
        assert (r.new, r.changed) == (0, 0) and r.not_modified + r.unchanged == 7
    finally:
        await rt.close()


def checkpoint_none(rt) -> bool:
    from webmind.ingestion.sync import checkpoint_of

    return checkpoint_of(rt.db, rt.cfg.source("docs"), "default") is None


async def test_an_empty_or_vanished_repository_cannot_wipe_the_index(demo_dir, repo):
    rt = await make(demo_dir, cfg_dict(demo_dir, src(repo)), sync=False)
    try:
        await rt.sync("docs")
        moved = repo.parent / "repo-away"
        repo.rename(moved)
        r = one(await rt.sync("docs"))  # the directory is gone (unmounted share)
        assert r.status == "failed" and "not a directory" in r.error_samples[0] and len(active(rt, "docs")) == 7
        repo.mkdir()  # an empty mount point
        r = one(await rt.sync("docs"))
        assert r.status == "failed" and "refusing to delete" in r.error_samples[0] and len(active(rt, "docs")) == 7
        assert "allow_mass_deletion" in r.error_samples[0]
        repo.rmdir()
        moved.rename(repo)
        assert one(await rt.sync("docs")).status == "succeeded"
        for p in list((repo / "handbook").iterdir()) + list((repo / "finance").iterdir()):  # 4 of 7: not "most"
            p.unlink()
        assert one(await rt.sync("docs")).deleted == 4
    finally:
        await rt.close()
    data = cfg_dict(demo_dir, src(repo, allow_mass_deletion=True))
    rt = await make(demo_dir, data, sync=False)
    try:
        await rt.sync("docs")
        shutil.rmtree(repo)
        repo.mkdir()
        r = one(await rt.sync("docs"))
        assert r.status == "succeeded" and r.deleted == 3
    finally:
        await rt.close()


async def test_an_unreadable_folder_never_causes_deletions_beneath_it(demo_dir, repo, monkeypatch):
    rt = await make(demo_dir, cfg_dict(demo_dir, src(repo)), sync=False)
    try:
        await rt.sync("docs")
        (repo / "handbook/remote-work.txt").unlink()  # really gone, in a readable folder
        real = os.scandir

        finance_inode = (repo / "finance").stat().st_ino
        by_descriptor = []

        def scan(path="."):
            # directories are scanned through descriptors on POSIX (an int), through paths on Windows
            by_descriptor.append(isinstance(path, int))
            if (os.fstat(path).st_ino == finance_inode) if isinstance(path, int) else Path(path).name == "finance":
                raise PermissionError("denied")
            return real(path)

        monkeypatch.setattr(fsmod.os, "scandir", scan)
        r = one(await rt.sync("docs"))
        assert any(by_descriptor) == posix_supported()  # POSIX scans by descriptor, Windows by path: never a fallback
        assert r.status == "succeeded", r.error_samples
        assert r.diagnostics["complete_listing"] is False
        assert "finance/budget-2026.xlsx" in uris(rt) and "finance/expense-policy.docx" in uris(rt)
        assert "handbook/remote-work.txt" not in uris(rt) and r.deleted == 1  # confirmed individually
        monkeypatch.undo()
        (repo / "finance/budget-2026.xlsx").unlink()
        assert one(await rt.sync("docs")).deleted == 1
    finally:
        await rt.close()


# --------------------------------------------------------------------------------------- targeted syncs


async def test_targeted_syncs_cannot_reach_outside_or_hidden_files(demo_dir, repo):
    (repo.parent / "outside.md").write_text("# Outside\n\nTOP SECRET outside the repository.\n")
    (repo / ".git").mkdir()
    (repo / ".git/config.md").write_text("# Hidden\n\nhidden words\n")
    rt = await make(demo_dir, cfg_dict(demo_dir, src(repo)), sync=False)
    try:
        source = rt.cfg.source("docs")
        r = await rt.sync_engine.sync_source(
            source,
            uris=["../outside.md", "../repo/../outside.md", "/etc/hostname", ".git/config.md", "drafts/unfinished.md",
                  "handbook/onboarding.md", "missing.md", "C:/Windows/win.ini"],
        )  # fmt: skip
        assert uris(rt) == {"handbook/onboarding.md"} and r.new == 1
        assert r.errors >= 3 and all("TOP SECRET" not in e for e in r.error_samples)
        assert "top secret" not in await found(rt, who(rt, "x", ["admin"]), "TOP SECRET outside")
    finally:
        await rt.close()


# --------------------------------------------------------------------------------------- tenants and access


async def test_tenants_stay_isolated_and_nothing_in_a_file_selects_one(demo_dir, repo):
    (repo / "tenant-globex").mkdir()
    (repo / "tenant-globex/plan.md").write_text("# Plan\n\nglobex secret plan.\n\n<!-- tenant: globex -->\n")
    (repo / "claims.html").write_text(
        '<html><head><title>Claims</title><meta name="webmind:tenant" content="globex">'
        '<meta name="webmind:label:tenant" content="globex"></head><body><p>claims page words</p></body></html>'
    )
    data = cfg_dict(
        demo_dir,
        src(repo, "acme-docs", path_rules=[]),
        src(repo, "globex-docs", tenant="globex", path_rules=[], access={"visibility": "restricted", "roles": ["employee"]}),
    )  # fmt: skip
    data["security"]["tenants"] = {"default": {}, "globex": {}}
    rt = await make(demo_dir, data, sync=False)
    try:
        await rt.sync()
        a, g = who(rt, "a", ["employee"]), who(rt, "g", ["employee"], tenant="globex")
        assert visible(rt, a) and all(v.startswith("acme-docs:") for v in visible(rt, a))
        assert visible(rt, g) and all(v.startswith("globex-docs:") for v in visible(rt, g))
        assert {r.tenant_id for r in active(rt, "acme-docs").values()} == {"default"}  # claims in files changed nothing
        assert {r.tenant_id for r in active(rt, "globex-docs", "globex").values()} == {"globex"}
        assert active(rt, "globex-docs") == {}  # nothing of the globex source under the default tenant
        # the same path in two tenants is two resources: removing one tenant's source leaves the other's
        await rt.sync_engine.purge_source("globex", "globex-docs")
        assert visible(rt, a) and not visible(rt, g)
    finally:
        await rt.close()


@pytest.mark.parametrize("mode", ["trust", "narrow", "ignore"])
async def test_what_a_document_says_about_itself_is_limited_by_the_source(demo_dir, repo, mode):
    (repo / "handbook/claims.html").write_text(
        '<html><head><title>Claims</title><meta name="webmind:acl:users" content="alice">'
        '<meta name="webmind:label:dept" content="hr"></head><body><p>claims page words</p></body></html>'
    )
    (repo / "handbook/wide.html").write_text(
        '<html><head><title>Wide</title><meta name="webmind:acl:users" content="mallory">'
        '<meta name="webmind:label:dept" content="hr"></head><body><p>wide page words</p></body></html>'
    )
    (repo / "handbook/labelled.html").write_text(
        '<html><head><title>Labelled</title><meta name="webmind:label:dept" content="hr"></head>'
        "<body><p>labelled page words</p></body></html>"
    )
    data = cfg_dict(demo_dir, src(repo, patterns=["handbook/*.html"], document_metadata=mode, path_rules=[]))
    data["security"]["policies"] = [
        {"id": "dept-labelled", "effect": "allow", "subjects": {"roles": ["student"]},
         "conditions": [{"attribute": "department", "op": "eq", "label": "dept"}],
         "resources": {"sources": ["docs"]}}
    ]  # fmt: skip
    rt = await make(demo_dir, data, sync=False)
    try:
        await rt.sync("docs")
        alice = who(rt, "alice", ["employee"])
        bob = who(rt, "bob", ["employee"])
        mallory = who(rt, "mallory", ["public"])  # not an employee: the source rule does not admit this user
        hr_person = who(rt, "h", ["student"], department="hr")  # admitted only by the label-conditioned statement
        see = {n: visible(rt, p) for n, p in dict(alice=alice, bob=bob, mallory=mallory, hr=hr_person).items()}
        claims, wide, labelled = ("docs:handbook/" + n for n in ("claims.html", "wide.html", "labelled.html"))
        # an ACL in a document can only narrow what the source's own rule admits (and only where it is read)
        assert {claims, labelled} <= see["alice"] and (wide in see["alice"]) == (mode == "ignore")
        assert (claims in see["bob"]) == (mode == "ignore") and labelled in see["bob"]
        assert not see["mallory"]  # naming mallory in a file does not let her in
        # labels can feed a policy condition only where the operator trusts the source's documents with that
        assert see["hr"] == ({labelled} if mode == "trust" else set())
        with rt.db.session() as s:
            native = dict(s.query(Resource.uri, Resource.native).filter(Resource.connector_id == "docs").all())
        assert ("acl" in native["handbook/claims.html"]) == (mode != "ignore")
        assert ("labels" in native["handbook/claims.html"]) == (mode == "trust")
    finally:
        await rt.close()


async def test_names_and_folders_do_not_grant_access_and_loose_rules_are_flagged(demo_dir, repo):
    (repo / "hr/public").mkdir()
    (repo / "hr/public/pay.md").write_text("# Pay\n\nconfidential pay notes\n")
    (repo / "public-looking-secret.md").write_text("# Secret\n\nconfidential secret notes\n")
    data = cfg_dict(demo_dir, src(repo, patterns=["**/*.md"]))
    rt = await make(demo_dir, data, sync=False)
    try:
        await rt.sync("docs")
        anon = who(rt, "a", ["public"])
        assert "docs:hr/public/pay.md" not in visible(rt, anon)  # `^public/` is anchored: a nested folder is not it
        assert "docs:public-looking-secret.md" not in visible(rt, anon)
    finally:
        await rt.close()
    loose = src(repo, path_rules=[{"pattern": "public/", "access": {"visibility": "public"}}])
    cfg = config_from_dict(cfg_dict(demo_dir, loose), base_dir=demo_dir)
    checks = await FilesystemConnector.from_config(cfg, cfg.source("docs")).check()
    assert any(c.name == "access rules" and "not anchored" in c.detail for c in checks)
    rt = await make(demo_dir, cfg_dict(demo_dir, loose), sync=False)  # and the consequence is real for loose rules
    try:
        await rt.sync("docs")
        assert "docs:hr/public/pay.md" in visible(rt, who(rt, "a", ["public"]))
    finally:
        await rt.close()


# ------------------------------------------------------------------------------------------------ health


async def test_health_checks_describe_the_repository(demo_dir, repo, monkeypatch):
    (repo / "logo.png").write_bytes(b"\x89PNG")
    cfg = config_from_dict(cfg_dict(demo_dir, src(repo, patterns=ALL + ["**/*.png"])), base_dir=demo_dir)
    checks = {c.name: c for c in await FilesystemConnector.from_config(cfg, cfg.source("docs")).check()}
    assert checks["directory"].ok and "7 matching file(s)" in checks["directory"].detail
    assert "1 pptx" in checks["formats"].detail and checks["unsupported"].detail.endswith("1 .png")
    monkeypatch.setattr(parsers, "parser_available", lambda kind: kind != "xlsx")
    monkeypatch.setattr(fsmod, "parser_available", lambda kind: kind != "xlsx")
    checks = {c.name: c for c in await FilesystemConnector.from_config(cfg, cfg.source("docs")).check()}
    assert not checks["parsers"].ok and "webmind[xlsx]" in checks["parsers"].detail
    shutil.rmtree(repo)
    gone = await FilesystemConnector.from_config(cfg, cfg.source("docs")).check()
    assert len(gone) == 1 and not gone[0].ok and "not a directory" in gone[0].detail


# ------------------------------------------------------------------------------------------------- CLI


def run(*args: str, env: dict[str, str] | None = None, cwd: Path | None = None):
    return subprocess.run(  # noqa: S603
        [sys.executable, "-m", "webmind.cli.main", *args],
        capture_output=True, text=True, cwd=cwd, timeout=300, check=False, env={**os.environ, **(env or {})},
    )  # fmt: skip


def test_the_cli_workflow_configure_sync_inspect_update_remove(demo_dir, repo):
    data = cfg_dict(demo_dir)
    data["policy_model"] = 2
    config = demo_dir / "webmind.yaml"
    config.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    env = {"WEBMIND_JWT_SECRET": "x" * 40}
    c = ["--config", str(config)]

    def webmind(*args: str):
        return run(*args, *c, env=env, cwd=demo_dir)

    entry = src(repo)
    entry["path"] = "repo"
    (demo_dir / "docs.yaml").write_text(yaml.safe_dump(entry), encoding="utf-8")
    assert webmind("connectors", "add", "--from-file", str(demo_dir / "docs.yaml")).returncode == 0
    assert webmind("connectors", "validate").returncode == 0
    tested = webmind("connectors", "test", "--id", "docs")
    assert tested.returncode == 0 and "7 matching file(s)" in tested.stdout, tested.stdout + tested.stderr
    synced = webmind("sync", "--source", "docs")
    assert synced.returncode == 0 and "new=7" in synced.stdout, synced.stdout + synced.stderr
    status = json.loads(webmind("connectors", "status", "--id", "docs", "--json").stdout)[0]
    assert status["health"] == "ok" and status["resources"]["active"] == 7
    assert status["last_job"]["stats"]["diagnostics"]["formats"]["docx"] == 1
    (repo / "handbook/remote-work.txt").write_text("Remote work: five days a week now.")
    (repo / "finance/budget-2026.xlsx").unlink()
    again = webmind("sync", "--source", "docs")
    assert "changed=1" in again.stdout and "deleted=1" in again.stdout, again.stdout
    answer = webmind("ask", "remote work days", "--user", "e", "--role", "employee", "--json")
    assert answer.returncode == 0 and "five days" in answer.stdout.lower()
    denied = webmind("ask", "Senior engineer band", "--user", "e", "--role", "employee", "--json")
    assert "band L5" not in denied.stdout  # the HR folder stays closed to employees
    assert webmind("connectors", "remove", "--id", "docs", "--purge").returncode == 0
    quick = webmind(  # the one-line form: a directory and the formats to read
        "connectors", "add", "--id", "office", "--type", "filesystem", "--path", "repo",
        "--pattern", "**/*.docx", "--pattern", "**/*.pptx",
    )  # fmt: skip
    assert quick.returncode == 0, quick.stderr
    assert "new=2" in webmind("sync", "--source", "office").stdout  # one DOCX and one PPTX, nothing else


# ---------------------------------------------------------------------------------------------- example


def test_the_example_repository_runs_as_documented(tmp_path):
    work = tmp_path / "example"
    shutil.copytree(EXAMPLE, work, ignore=shutil.ignore_patterns("__pycache__", "data", "repository"))
    env = {"WEBMIND_JWT_SECRET": "x" * 40}
    made = run("make_samples.py", env=env, cwd=work)
    assert made.returncode == 0 or "make_samples" in made.stderr
    done = subprocess.run(  # noqa: S603
        [sys.executable, "make_samples.py"], capture_output=True, text=True, cwd=work, check=False
    )
    assert done.returncode == 0 and (work / "repository/hr/salary-bands.pdf").exists()
    c = ["--config", str(work / "webmind.yaml")]
    assert run("connectors", "validate", *c, env=env, cwd=work).returncode == 0
    synced = run("sync", "--source", "company-docs", *c, env=env, cwd=work)
    assert synced.returncode == 0 and "new=7" in synced.stdout and "errors=0" in synced.stdout, synced.stdout
    ok = run("ask", "Marketing budget amount", "--user", "f", "--role", "finance", "--json", *c, env=env, cwd=work)
    assert "budget-2026.xlsx" in ok.stdout
    no = run("ask", "Marketing budget amount", "--user", "e", "--role", "employee", "--json", *c, env=env, cwd=work)
    assert "budget-2026.xlsx" not in no.stdout


# ------------------------------------------------------------------------------------------------ PostgreSQL

PG_URL = os.environ.get("WEBMIND_TEST_POSTGRES_URL")


@pytest.mark.postgres
@pytest.mark.skipif(not PG_URL, reason="WEBMIND_TEST_POSTGRES_URL not set")
async def test_a_repository_synchronizes_into_a_postgresql_index(demo_dir, repo):
    import uuid

    from sqlalchemy import create_engine, text

    sid = f"files{uuid.uuid4().hex[:8]}"  # unique: the shared public tables may hold rows of earlier runs
    schema = f"files_{uuid.uuid4().hex[:10]}"
    admin = create_engine(PG_URL)
    with admin.begin() as c:
        c.execute(text(f'CREATE SCHEMA "{schema}"'))
        c.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
    data = cfg_dict(demo_dir, src(repo, sid))
    sep = "&" if "?" in PG_URL else "?"
    data["database"]["url"] = f"{PG_URL}{sep}options=-csearch_path%3D{schema},public"
    rt = await make(demo_dir, data, sync=False)
    try:
        r1 = one(await rt.sync(sid))
        assert (r1.status, r1.new, r1.errors) == ("succeeded", 7, 0)
        assert f"{sid}:public/faq.html" in visible(rt, who(rt, "a", ["public"]))
        shutil.move(repo / "handbook/remote-work.txt", repo / "handbook/home-office.txt")
        (repo / "finance/budget-2026.xlsx").unlink()
        r2 = one(await rt.sync(sid))
        assert (r2.new, r2.deleted, r2.not_modified) == (1, 2, 5)
    finally:
        await rt.sync_engine.purge_source("default", sid)
        await rt.close()
        with admin.begin() as c:
            c.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()
