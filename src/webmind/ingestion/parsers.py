"""Document parsers: bytes → normalized :class:`ParsedDocument` with sections.

Sections keep their heading hierarchy and (where the source provides one) an anchor,
which powers navigation answers ("the Eligibility section of /admissions").
"""

from __future__ import annotations

import io
import re
import xml.etree.ElementTree as ET
import zipfile
from pathlib import PurePosixPath
from typing import Any

from bs4 import BeautifulSoup, Comment, NavigableString, Tag

from webmind.core.errors import ProviderNotInstalledError
from webmind.core.types import ParsedDocument, Section

_HEADINGS = {"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6}
_SKIP = {
    "script",
    "style",
    "noscript",
    "template",
    "svg",
    "iframe",
    "canvas",
    "nav",
    "footer",
    "aside",
    "button",
    "select",
    "input",
    "textarea",
    "form",
    "head",
}
_BLOCK = {
    "p",
    "div",
    "section",
    "article",
    "main",
    "header",
    "ul",
    "ol",
    "li",
    "table",
    "tr",
    "blockquote",
    "pre",
    "dl",
    "dt",
    "dd",
    "figure",
    "figcaption",
    "address",
    "details",
    "summary",
    "hr",
    "br",
}
_WS = re.compile(r"[ \t\r\f\v]+")
_BLANKS = re.compile(r"\n\s*\n+")

SUPPORTED_EXTENSIONS = {".html", ".htm", ".md", ".markdown", ".txt", ".pdf", ".docx", ".xlsx", ".pptx"}


def _clean(text: str) -> str:
    lines = [_WS.sub(" ", ln).strip() for ln in text.split("\n")]
    return _BLANKS.sub("\n\n", "\n".join(lines)).strip()


def parser_available(kind: str) -> bool:
    """Is the optional library that parses ``kind`` installed? (html, markdown, text and pptx need none.)"""
    import importlib.util

    module = {"pdf": "pypdf", "docx": "docx", "xlsx": "openpyxl"}.get(kind)
    return module is None or importlib.util.find_spec(module) is not None


def detect_kind(content_type: str | None, uri: str) -> str | None:
    ct = (content_type or "").split(";")[0].strip().lower()
    if ct in ("text/html", "application/xhtml+xml"):
        return "html"
    if ct == "application/pdf":
        return "pdf"
    if ct in ("text/markdown", "text/x-markdown"):
        return "markdown"
    if ct == "application/vnd.openxmlformats-officedocument.wordprocessingml.document":
        return "docx"
    if ct == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet":
        return "xlsx"
    if ct == "application/vnd.openxmlformats-officedocument.presentationml.presentation":
        return "pptx"
    suffix = PurePosixPath(uri.split("?")[0].split("#")[0]).suffix.lower()
    return {
        ".html": "html",
        ".htm": "html",
        ".md": "markdown",
        ".markdown": "markdown",
        ".txt": "text",
        ".pdf": "pdf",
        ".docx": "docx",
        ".xlsx": "xlsx",
        ".pptx": "pptx",
    }.get(suffix) or ("text" if ct.startswith("text/") else ("html" if suffix == "" and not ct else None))


# --------------------------------------------------------------------- HTML


class _HtmlWalker:
    def __init__(self) -> None:
        self.sections: list[Section] = []
        self.stack: list[tuple[int, str]] = []
        self.heading: str | None = None
        self.anchor: str | None = None
        self.buf: list[str] = []

    def flush(self) -> None:
        text = _clean("".join(self.buf))
        if text:
            self.sections.append(
                Section(
                    heading=self.heading,
                    heading_path=[h for _, h in self.stack],
                    anchor=self.anchor,
                    text=text,
                )
            )
        self.buf = []

    @staticmethod
    def _anchor_for(el: Tag) -> str | None:
        if el.get("id"):
            return str(el["id"])
        inner = el.find(lambda t: isinstance(t, Tag) and t.name == "a" and (t.get("id") or t.get("name")))
        if isinstance(inner, Tag):
            return str(inner.get("id") or inner.get("name"))
        parent = el.parent
        if isinstance(parent, Tag) and parent.get("id") and parent.name in ("section", "div", "article"):
            first = parent.find(list(_HEADINGS))
            if first is el:
                return str(parent["id"])
        return None

    def walk(self, node: Tag) -> None:
        for child in node.children:
            if isinstance(child, Comment):
                continue
            if isinstance(child, NavigableString):
                self.buf.append(str(child))
                continue
            if not isinstance(child, Tag):
                continue
            name = child.name
            if name in _SKIP or child.has_attr("data-webmind-ignore") or child.get("aria-hidden") == "true":
                continue
            if name in _HEADINGS:
                self.flush()
                level = _HEADINGS[name]
                title = _clean(child.get_text(" ", strip=True))
                while self.stack and self.stack[-1][0] >= level:
                    self.stack.pop()
                if title:
                    self.stack.append((level, title))
                self.heading = title or None
                self.anchor = self._anchor_for(child)
                continue
            if name == "br":
                self.buf.append("\n")
                continue
            if name == "li":
                self.buf.append("\n- ")
                self.walk(child)
                self.buf.append("\n")
                continue
            if name in ("td", "th"):
                self.walk(child)
                self.buf.append(" | ")
                continue
            block = name in _BLOCK
            if block:
                self.buf.append("\n")
            self.walk(child)
            if block:
                self.buf.append("\n")


_NATIVE_META = re.compile(r"^webmind:(acl:(users|groups)|label:([a-z0-9_.-]{1,64}))$", re.I)


def _native_metadata(soup: BeautifulSoup) -> dict[str, Any]:
    """Host-declared ACL and labels: <meta name="webmind:acl:groups" content="hr, finance">,
    <meta name="webmind:acl:users" content="u1,u2">, <meta name="webmind:label:dept" content="hr">.
    ACLs can only narrow access (policy model 2); labels are as trustworthy as the source's authors."""
    acl: dict[str, list[str]] = {}
    labels: dict[str, str] = {}
    for tag in soup.find_all("meta", attrs={"name": True}):
        m = _NATIVE_META.match(str(tag.get("name", "")).strip())
        if not m:
            continue
        content = str(tag.get("content", "")).strip()
        if m.group(2):
            values = sorted({v.strip() for v in content.split(",") if v.strip()})
            acl[m.group(2).lower()] = sorted(set(acl.get(m.group(2).lower(), [])) | set(values))
        else:
            labels[m.group(3).lower()] = content
    out: dict[str, Any] = {}
    if acl:
        out["acl"] = acl
    if labels:
        out["labels"] = labels
    return out


def parse_html(content: bytes | str) -> ParsedDocument:
    soup = BeautifulSoup(content, "html.parser")
    robots = soup.find("meta", attrs={"name": re.compile("^robots$", re.I)})
    noindex = bool(robots and "noindex" in str(robots.get("content", "")).lower())
    title_tag = soup.find("title")
    title = _clean(title_tag.get_text(" ", strip=True)) if title_tag else None
    desc_tag = soup.find("meta", attrs={"name": re.compile("^description$", re.I)})
    description = str(desc_tag.get("content")).strip() if desc_tag and desc_tag.get("content") else None
    canon = soup.find("link", rel=lambda v: v and "canonical" in v)
    canonical = str(canon.get("href")) if canon and canon.get("href") else None
    links = [str(a["href"]) for a in soup.find_all("a", href=True)]
    native = _native_metadata(soup)

    root = soup.find("main") or soup.find(attrs={"role": "main"}) or soup.find("article") or soup.body or soup
    walker = _HtmlWalker()
    walker.walk(root)  # type: ignore[arg-type]
    walker.flush()
    if not title:
        h1 = soup.find("h1")
        title = _clean(h1.get_text(" ", strip=True)) if h1 else None
    return ParsedDocument(
        title=title,
        description=description,
        sections=walker.sections,
        links=links,
        canonical_url=canonical,
        noindex=noindex,
        content_type="text/html",
        native=native,
    )


def extract_links(content: bytes) -> list[str]:
    soup = BeautifulSoup(content, "html.parser")
    return [str(a["href"]) for a in soup.find_all("a", href=True)]


# ----------------------------------------------------------------- Markdown

_MD_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_MD_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_MD_EMPH = re.compile(r"(\*\*|__|\*|_|`)")


def slugify(text: str) -> str:
    s = re.sub(r"[^\w\- ]", "", text.lower()).strip()
    return re.sub(r"\s+", "-", s)


def parse_markdown(content: bytes | str) -> ParsedDocument:
    text = content.decode("utf-8", errors="replace") if isinstance(content, bytes) else content
    if text.startswith("---\n"):  # strip YAML front matter
        end = text.find("\n---", 4)
        if end != -1:
            text = text[end + 4 :]
    sections: list[Section] = []
    stack: list[tuple[int, str]] = []
    heading: str | None = None
    buf: list[str] = []
    title: str | None = None
    in_fence = False

    def flush() -> None:
        body = _clean("\n".join(buf))
        if body:
            sections.append(
                Section(
                    heading=heading,
                    heading_path=[h for _, h in stack],
                    anchor=slugify(heading) if heading else None,
                    text=body,
                )
            )
        buf.clear()

    for line in text.splitlines():
        if line.strip().startswith("```"):
            in_fence = not in_fence
            buf.append(line)
            continue
        m = None if in_fence else _MD_HEADING.match(line)
        if m:
            flush()
            level, htext = len(m.group(1)), _MD_EMPH.sub("", _MD_LINK.sub(r"\1", m.group(2))).strip()
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, htext))
            heading = htext
            if level == 1 and title is None:
                title = htext
            continue
        buf.append(line if in_fence else _MD_EMPH.sub("", _MD_LINK.sub(r"\1", line)))
    flush()
    return ParsedDocument(title=title, sections=sections, content_type="text/markdown")


# ---------------------------------------------------------------- PDF / text


MAX_PDF_PAGES = 5000


def parse_pdf(content: bytes) -> ParsedDocument:
    """Text of every readable page. A page that cannot be extracted is skipped and reported in ``warnings``; a PDF
    that is corrupt, encrypted or has no readable page at all is an error (the index keeps its previous version)."""
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise ProviderNotInstalledError("pdf parser", "pdf") from exc
    try:
        reader = PdfReader(io.BytesIO(content))
        if reader.is_encrypted and not reader.decrypt(""):
            raise ValueError("the PDF is password-protected")
        pages = list(reader.pages[:MAX_PDF_PAGES])
        total_pages = len(reader.pages)
    except ValueError:
        raise
    except Exception as exc:  # pypdf raises many types for damaged files; never echo their text
        raise ValueError(f"the PDF is corrupt or unreadable ({type(exc).__name__})") from None
    title = None
    try:
        if reader.metadata and reader.metadata.title:
            title = str(reader.metadata.title).strip() or None
    except Exception:  # malformed metadata is common; ignore
        title = None
    sections: list[Section] = []
    warnings: list[str] = []
    failed: list[int] = []
    for i, page in enumerate(pages, start=1):
        try:
            text = _clean(page.extract_text() or "")
        except Exception:
            failed.append(i)
            continue
        if text:
            sections.append(Section(heading=f"Page {i}", anchor=f"page={i}", text=text, page=i))
    if failed and len(failed) == len(pages):
        raise ValueError("the PDF is corrupt: no page could be read")
    if failed:
        warnings.append(f"{len(failed)} page(s) could not be read and were skipped (first: {failed[0]})")
    if total_pages > MAX_PDF_PAGES:
        warnings.append(f"only the first {MAX_PDF_PAGES} of {total_pages} pages were read")
    if not title and sections:
        first_line = sections[0].text.split("\n", 1)[0].strip()
        title = first_line[:200] or None
    return ParsedDocument(title=title, sections=sections, content_type="application/pdf", warnings=warnings)


# ------------------------------------------------------------ Office Open XML (docx, xlsx, pptx)

MAX_ZIP_MEMBERS = 20_000
MAX_ZIP_BYTES = 250 * 1024 * 1024  # expanded size of all members
MAX_ZIP_RATIO = 200  # per member larger than 1 MB
MAX_XML_BYTES = 64 * 1024 * 1024


def open_office_zip(content: bytes, what: str) -> zipfile.ZipFile:
    """The archive of an Office file, after refusing zip bombs and corrupt archives (the file is untrusted)."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(content))
    except zipfile.BadZipFile:
        raise ValueError(f"the {what} file is corrupt (not a valid Office archive)") from None
    infos = zf.infolist()
    if len(infos) > MAX_ZIP_MEMBERS:
        raise ValueError(f"the {what} file has too many parts ({len(infos)})")
    if sum(i.file_size for i in infos) > MAX_ZIP_BYTES:
        raise ValueError(f"the {what} file expands to more than {MAX_ZIP_BYTES // (1024 * 1024)} MB")
    for i in infos:
        if i.file_size > 1_000_000 and i.compress_size and i.file_size / i.compress_size > MAX_ZIP_RATIO:
            raise ValueError(f"the {what} file looks like a decompression bomb")
    return zf


def _xml(zf: zipfile.ZipFile, name: str) -> ET.Element:
    try:
        info = zf.getinfo(name)
    except KeyError:
        raise ValueError(f"missing part {name}") from None
    if info.file_size > MAX_XML_BYTES:
        raise ValueError(f"part {name} is too large")
    data = zf.read(name)
    if b"<!DOCTYPE" in data or b"<!ENTITY" in data:  # no DTDs in Office XML: refuse entity tricks
        raise ValueError(f"part {name} contains a DTD")
    try:
        return ET.fromstring(data)  # noqa: S314 - DTDs/entities refused above, so no entity-expansion attacks
    except ET.ParseError:
        raise ValueError(f"part {name} is not valid XML") from None


_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_P = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
_R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"
MAX_SLIDES = 2000


def _paragraphs(root: ET.Element) -> list[str]:
    out = []
    for para in root.iter(f"{_A}p"):
        text = "".join(t.text or "" for t in para.iter(f"{_A}t")).strip()
        if text:
            out.append(text)
    return out


def _rels(zf: zipfile.ZipFile, name: str) -> dict[str, str]:
    try:
        root = _xml(zf, name)
    except ValueError:
        return {}
    return {r.get("Id", ""): r.get("Target", "") for r in root.iter(f"{_REL}Relationship")}


def _resolve_part(base: str, target: str) -> str:
    parts = base.split("/")[:-1]
    for seg in target.split("/"):
        if seg == "..":
            if parts:
                parts.pop()
        elif seg and seg != ".":
            parts.append(seg)
    return "/".join(parts)


def parse_pptx(content: bytes) -> ParsedDocument:
    """Slide titles, text and speaker notes, in presentation order (standard library only)."""
    zf = open_office_zip(content, "PPTX")
    order: list[str] = []
    try:  # the canonical order: presentation.xml's slide list resolved through its relationships
        pres = _xml(zf, "ppt/presentation.xml")
        rels = _rels(zf, "ppt/_rels/presentation.xml.rels")
        for sld in pres.iter(f"{_P}sldId"):
            target = rels.get(sld.get(f"{_R}id", ""))
            if target:
                order.append(_resolve_part("ppt/presentation.xml", target))
    except ValueError:
        order = []
    if not order:
        numbered = [n for n in zf.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)]
        order = sorted(numbered, key=lambda n: int(re.findall(r"\d+", n)[-1]))
    order = [n for n in order if n in zf.namelist()]
    if not order:
        raise ValueError("the PPTX file contains no slides")
    warnings: list[str] = []
    if len(order) > MAX_SLIDES:
        warnings.append(f"only the first {MAX_SLIDES} of {len(order)} slides were read")
        order = order[:MAX_SLIDES]
    sections: list[Section] = []
    first_title: str | None = None
    unreadable = 0
    for number, name in enumerate(order, start=1):
        try:
            root = _xml(zf, name)
            title_parts: list[str] = []
            body: list[str] = []
            for sp in root.iter(f"{_P}sp"):
                ph = sp.find(f"{_P}nvSpPr/{_P}nvPr/{_P}ph")
                paras = _paragraphs(sp)
                if ph is not None and ph.get("type") in ("title", "ctrTitle"):
                    title_parts += paras
                else:
                    body += paras
            for tbl in root.iter(f"{_A}tbl"):  # table cells are in graphicFrame, outside p:sp
                body += [" | ".join(_paragraphs(row)) for row in tbl.iter(f"{_A}tr") if _paragraphs(row)]
            notes: list[str] = []
            for target in _rels(zf, name.replace("slides/", "slides/_rels/") + ".rels").values():
                part = _resolve_part(name, target)
                if "notesSlide" in part and part in zf.namelist():
                    notes = [t for t in _paragraphs(_xml(zf, part)) if not t.isdigit()]
        except ValueError:
            unreadable += 1
            continue
        title = " ".join(title_parts) or None
        first_title = first_title or title
        text = "\n".join(body)
        if notes:
            text += ("\n\n" if text else "") + "Notes: " + " ".join(notes)
        if title or text.strip():
            sections.append(
                Section(
                    heading=f"Slide {number}: {title}" if title else f"Slide {number}",
                    anchor=f"slide={number}",
                    text=text.strip() or (title or ""),
                    page=number,
                )
            )
    if unreadable:
        warnings.append(f"{unreadable} slide(s) could not be read and were skipped")
    if unreadable == len(order):
        raise ValueError("the PPTX file is corrupt: no slide could be read")
    core_title = None
    try:
        core = _xml(zf, "docProps/core.xml")
        el = core.find("{http://purl.org/dc/elements/1.1/}title")
        core_title = (el.text or "").strip() if el is not None else None
    except ValueError:
        pass
    return ParsedDocument(
        title=core_title or first_title,
        sections=sections,
        content_type="application/vnd.openxmlformats-officedocument.presentationml.presentation",
        warnings=warnings,
    )


MAX_SHEETS = 100
MAX_ROWS_PER_SHEET = 5000
MAX_CELLS = 250_000


def parse_xlsx(content: bytes) -> ParsedDocument:
    """One section per visible sheet: its rows as ``a | b | c`` lines (cached formula results, not formulas). Bounded:
    large sheets are truncated and hidden sheets are skipped, both reported in ``warnings``."""
    try:
        import openpyxl
    except ImportError as exc:
        raise ProviderNotInstalledError("xlsx parser", "xlsx") from exc
    open_office_zip(content, "XLSX")
    try:
        wb = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    except Exception as exc:
        raise ValueError(f"the XLSX file is corrupt or unreadable ({type(exc).__name__})") from None
    sections: list[Section] = []
    warnings: list[str] = []
    cells = 0
    try:
        hidden = [ws.title for ws in wb.worksheets if ws.sheet_state != "visible"]
        sheets = [ws for ws in wb.worksheets if ws.sheet_state == "visible"][:MAX_SHEETS]
        if hidden:
            warnings.append(f"{len(hidden)} hidden sheet(s) were not indexed")
        for ws in sheets:
            lines: list[str] = []
            truncated = False
            for n, row in enumerate(ws.iter_rows(values_only=True), start=1):
                if n > MAX_ROWS_PER_SHEET or cells >= MAX_CELLS:
                    truncated = True
                    break
                values = ["" if v is None else (v.isoformat() if hasattr(v, "isoformat") else str(v)) for v in row]
                cells += len(values)
                if any(v.strip() for v in values):
                    lines.append(" | ".join(v.strip() for v in values).rstrip(" |"))
            if truncated:
                warnings.append(f"sheet '{ws.title}' was truncated after {len(lines)} non-empty rows")
            if lines:
                sections.append(Section(heading=ws.title, anchor=f"sheet={ws.title}", text="\n".join(lines)))
        title = (wb.properties.title or "").strip() or None if wb.properties else None
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"the XLSX file is corrupt or unreadable ({type(exc).__name__})") from None
    finally:
        wb.close()
    return ParsedDocument(
        title=title,
        sections=sections,
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        warnings=warnings,
    )


def parse_docx(content: bytes) -> ParsedDocument:
    try:
        import docx  # python-docx
    except ImportError as exc:
        raise ProviderNotInstalledError("docx parser", "docx") from exc
    open_office_zip(content, "DOCX")
    try:
        d = docx.Document(io.BytesIO(content))
    except Exception as exc:
        raise ValueError(f"the DOCX file is corrupt or unreadable ({type(exc).__name__})") from None
    sections: list[Section] = []
    stack: list[tuple[int, str]] = []
    heading: str | None = None
    buf: list[str] = []
    title = (d.core_properties.title or "").strip() or None

    def flush() -> None:
        body = _clean("\n".join(buf))
        if body:
            sections.append(Section(heading=heading, heading_path=[h for _, h in stack], text=body))
        buf.clear()

    for para in d.paragraphs:
        style = (para.style.name or "") if para.style is not None else ""
        m = re.match(r"Heading (\d)", style)
        if m and para.text.strip():
            flush()
            level = int(m.group(1))
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, para.text.strip()))
            heading = para.text.strip()
            title = title or heading
        else:
            buf.append(para.text)
    flush()
    return ParsedDocument(title=title, sections=sections, content_type="application/docx")


def parse_text(content: bytes | str) -> ParsedDocument:
    text = content.decode("utf-8", errors="replace") if isinstance(content, bytes) else content
    body = _clean(text)
    title = body.split("\n", 1)[0][:200] if body else None
    return ParsedDocument(title=title, sections=[Section(text=body)] if body else [], content_type="text/plain")


def parse_document(content: bytes, *, content_type: str | None, uri: str) -> ParsedDocument | None:
    """Parse ``content``; returns None for unsupported content types."""
    kind = detect_kind(content_type, uri)
    if kind == "html":
        return parse_html(content)
    if kind == "markdown":
        return parse_markdown(content)
    if kind == "pdf":
        return parse_pdf(content)
    if kind == "docx":
        return parse_docx(content)
    if kind == "xlsx":
        return parse_xlsx(content)
    if kind == "pptx":
        return parse_pptx(content)
    if kind == "text":
        return parse_text(content)
    return None
