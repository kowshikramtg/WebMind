"""Build the sample document tree of this example (`python make_samples.py [target-dir]`, default ./repository).

Also used by WebMind's own tests as the one place that knows how to write small, valid PDF / DOCX / XLSX / PPTX
files. DOCX needs `python-docx`, XLSX needs `openpyxl`, PDF needs `reportlab` (all optional; PPTX is written with the
standard library only). Files whose library is missing are skipped.
"""

from __future__ import annotations

import io
import sys
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape


def docx_bytes(title: str, sections: list[tuple[str, str]]) -> bytes:
    import docx

    d = docx.Document()
    d.core_properties.title = title
    for heading, body in sections:
        d.add_heading(heading, level=1)
        d.add_paragraph(body)
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


def xlsx_bytes(sheets: dict[str, list[list[object]]], hidden: tuple[str, ...] = ()) -> bytes:
    import openpyxl

    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for name, rows in sheets.items():
        ws = wb.create_sheet(name)
        for row in rows:
            ws.append(row)
        if name in hidden:
            ws.sheet_state = "hidden"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def pdf_bytes(pages: list[list[str]]) -> bytes:
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    for lines in pages:
        y = 800
        for line in lines:
            c.drawString(60, y, line)
            y -= 18
        c.showPage()
    c.save()
    return buf.getvalue()


def pptx_bytes(slides: list[tuple[str, list[str], str]]) -> bytes:
    """``slides``: (title, body lines, speaker notes). A minimal but valid presentation (standard library only)."""
    ns = (
        'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
    )

    def para(text: str) -> str:
        return f"<a:p><a:r><a:t>{escape(text)}</a:t></a:r></a:p>"

    def slide(title: str, body: list[str]) -> str:
        return (
            f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><p:sld {ns}><p:cSld><p:spTree>'
            f'<p:sp><p:nvSpPr><p:cNvPr id="2" name="Title"/><p:cNvSpPr/><p:nvPr><p:ph type="title"/></p:nvPr></p:nvSpPr>'
            f"<p:txBody>{para(title)}</p:txBody></p:sp>"
            f'<p:sp><p:nvSpPr><p:cNvPr id="3" name="Body"/><p:cNvSpPr/><p:nvPr><p:ph idx="1"/></p:nvPr></p:nvSpPr>'
            f"<p:txBody>{''.join(para(b) for b in body)}</p:txBody></p:sp>"
            "</p:spTree></p:cSld></p:sld>"
        )

    def notes(text: str) -> str:
        return (
            f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><p:notes {ns}><p:cSld><p:spTree>'
            f'<p:sp><p:nvSpPr><p:cNvPr id="2" name="Notes"/><p:cNvSpPr/><p:nvPr><p:ph type="body" idx="1"/></p:nvPr>'
            f"</p:nvSpPr><p:txBody>{para(text)}</p:txBody></p:sp></p:spTree></p:cSld></p:notes>"
        )

    rel_ns = "http://schemas.openxmlformats.org/package/2006/relationships"
    odr = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/'
            'content-types"><Default Extension="xml" ContentType="application/xml"/><Default Extension="rels" '
            'ContentType="application/vnd.openxmlformats-package.relationships+xml"/></Types>',
        )
        z.writestr(
            "_rels/.rels",
            f'<?xml version="1.0"?><Relationships xmlns="{rel_ns}"><Relationship Id="rId1" '
            f'Type="{odr}/officeDocument" Target="ppt/presentation.xml"/></Relationships>',
        )
        ids = "".join(f'<p:sldId id="{256 + i}" r:id="rId{i + 1}"/>' for i in range(len(slides)))
        z.writestr(
            "ppt/presentation.xml",
            f'<?xml version="1.0"?><p:presentation {ns}><p:sldIdLst>{ids}</p:sldIdLst></p:presentation>',
        )
        rels = "".join(
            f'<Relationship Id="rId{i + 1}" Type="{odr}/slide" Target="slides/slide{i + 1}.xml"/>'
            for i in range(len(slides))
        )
        z.writestr(
            "ppt/_rels/presentation.xml.rels",
            f'<?xml version="1.0"?><Relationships xmlns="{rel_ns}">{rels}</Relationships>',
        )
        for i, (title, body, note) in enumerate(slides, start=1):
            z.writestr(f"ppt/slides/slide{i}.xml", slide(title, body))
            if note:
                z.writestr(
                    f"ppt/slides/_rels/slide{i}.xml.rels",
                    f'<?xml version="1.0"?><Relationships xmlns="{rel_ns}"><Relationship Id="rId1" '
                    f'Type="{odr}/notesSlide" Target="../notesSlides/notesSlide{i}.xml"/></Relationships>',
                )
                z.writestr(f"ppt/notesSlides/notesSlide{i}.xml", notes(note))
    return buf.getvalue()


def build(target: Path) -> list[Path]:
    """The sample tree: public handbook and FAQ, a finance folder and an HR folder (restricted by the example's
    path rules), and a draft folder that the example excludes."""
    files: dict[str, bytes | str] = {
        "handbook/onboarding.md": (
            "# Onboarding\n\nNew colleagues receive a laptop on day one and meet their buddy before lunch.\n\n"
            "## First week\n\nComplete the security training and request access to the shared drive.\n"
        ),
        "handbook/remote-work.txt": "Remote work policy\n\nYou may work remotely up to three days a week with manager approval.\n",
        "public/faq.html": (
            "<html><head><title>FAQ</title></head><body><h1>Frequently asked questions</h1>"
            "<p>The office is open from 8 to 18 on weekdays.</p></body></html>"
        ),
        "drafts/unfinished.md": "# Draft\n\nNot for indexing.\n",
    }
    for rel, content in files.items():
        p = target / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8") if isinstance(content, str) else p.write_bytes(content)
    made = [target / r for r in files]

    def put(rel: str, build_fn) -> None:  # noqa: ANN001
        try:
            data = build_fn()
        except ImportError as exc:
            print(f"skipped {rel}: {exc.name} is not installed", file=sys.stderr)
            return
        p = target / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        made.append(p)

    put("public/product-overview.pptx", lambda: pptx_bytes([
        ("Product overview", ["Aurora is our analytics platform", "Launched in 2024"], "Mention the pilot customers."),
        ("Roadmap", ["Q1: dashboards", "Q2: forecasting"], ""),
    ]))  # fmt: skip
    put("finance/expense-policy.docx", lambda: docx_bytes("Expense policy", [
        ("Travel", "Flights above 500 EUR need approval from the finance director."),
        ("Meals", "Meals are reimbursed up to 30 EUR per day."),
    ]))  # fmt: skip
    put("finance/budget-2026.xlsx", lambda: xlsx_bytes({
        "Budget": [["Department", "Amount"], ["Engineering", 1200000], ["Marketing", 450000]],
        "Notes": [["Approved by the board in November"]],
    }))  # fmt: skip
    put(
        "hr/salary-bands.pdf",
        lambda: pdf_bytes([["Salary bands 2026", "Senior engineer: band L5", "Staff engineer: band L6"]]),
    )
    return made


if __name__ == "__main__":
    out = Path(sys.argv[1] if len(sys.argv) > 1 else "repository")
    for path in build(out):
        print(path)
