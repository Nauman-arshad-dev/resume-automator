"""
Resume templates: render a tailored resume as PDF, Word (.docx) and preview images.

PDF designs are HTML/CSS templates in ./templates (Jinja2), printed to PDF by a
headless Chromium browser via Playwright. On Windows this uses the Microsoft
Edge that ships with the OS, so no browser download is needed; elsewhere it
uses Chrome, or Playwright's Chromium (`python -m playwright install chromium`).

Word output is a simplified single-column version that keeps the template's
font, alignment and accent colour (Word can't reproduce every CSS layout).
"""

from __future__ import annotations

import io
import re
from pathlib import Path

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Mm, Pt, RGBColor
from jinja2 import Environment, FileSystemLoader, select_autoescape
from markupsafe import Markup, escape

TEMPLATE_DIR = Path(__file__).with_name("templates")

# id -> display info. "ats": single-column layout that applicant tracking systems parse reliably.
# "font" / "align" are used for the simplified Word version.
TEMPLATES = {
    "classic": {"label": "Classic", "about": "Traditional serif, centered header", "accent": "#1F2937", "ats": True, "font": "Georgia", "align": "C"},
    "modern": {"label": "Modern", "about": "Clean sans-serif, bold accent headings", "accent": "#1F4E79", "ats": True, "font": "Arial", "align": "L"},
    "executive": {"label": "Executive", "about": "Dark header band, leadership style", "accent": "#14304D", "ats": True, "font": "Georgia", "align": "L"},
    "minimal": {"label": "Minimal", "about": "Airy, section labels in the margin", "accent": "#111111", "ats": False, "font": "Arial", "align": "L"},
    "compact": {"label": "Compact", "about": "Dense two-column skills, fits one page", "accent": "#7A1F2B", "ats": True, "font": "Arial", "align": "L"},
    "sidebar": {"label": "Sidebar", "about": "Colored sidebar with skills & education", "accent": "#24476B", "ats": False, "font": "Arial", "align": "L"},
    "timeline": {"label": "Timeline", "about": "Career on a vertical timeline", "accent": "#0E7C66", "ats": False, "font": "Arial", "align": "L"},
    "bold": {"label": "Bold", "about": "Big name, skill tags, side panel", "accent": "#D9480F", "ats": False, "font": "Arial", "align": "L"},
}
PAGE_SIZES = {"A4": "A4", "US Letter": "Letter"}
# label -> CSS font stack. All are standard fonts that ATS parsers and Word read reliably;
# the first family is used in the Word version. "" keeps the template's own fonts.
FONTS = {
    "Template default": "",
    "Arial": "Arial, Helvetica, sans-serif",
    "Calibri": "Calibri, Carlito, Arial, sans-serif",
    "Segoe UI": '"Segoe UI", "Helvetica Neue", Arial, sans-serif',
    "Trebuchet MS": '"Trebuchet MS", "Lucida Grande", Arial, sans-serif',
    "Verdana": "Verdana, Geneva, sans-serif",
    "Georgia": "Georgia, serif",
    "Cambria": "Cambria, Caladea, Georgia, serif",
    "Garamond": 'Garamond, "EB Garamond", "Times New Roman", serif',
    "Palatino": '"Palatino Linotype", Palatino, "Book Antiqua", serif',
    "Times New Roman": '"Times New Roman", Times, serif',
}
TEXT_SIZES = {"Small": 0.93, "Normal": 1.0, "Large": 1.07}  # scale factor; Small helps fit one page
MUTED_COLOR = (91, 97, 104)


class RenderError(Exception):
    """No browser available to print the PDF."""


PDF_HINT = ("PDF skipped: no headless browser was found. The .docx and Markdown files are complete. To enable PDF: "
            "pip install playwright, then install Microsoft Edge or Google Chrome, or run: "
            "python -m playwright install chromium")

# --------------------------------------------------------------------------- #
# Input clean-up: every renderer gets text Word, Chrome and ATS parsers accept
# --------------------------------------------------------------------------- #

# XML 1.0 rejects these (python-docx raises "All strings must be XML compatible"); PDF text often has \x0c, \x0b
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ufffe\uffff\ud800-\udfff]")
_INVISIBLE = re.compile(r"[\u200b-\u200d\u2060\ufeff\u00ad]")  # zero-width spaces, BOM, soft hyphen
# A bullet glyph or dash typed at the start of a bullet: the templates add their own
_LEAD_BULLET = re.compile(r"^\s*(?:[•·▪▫●○◦‣⁃∙■□➢➤►▶✓✔\-–—*]|\d{1,2}[.)](?=\s))\s*")
_LIST_FIELDS = ("contact", "skills", "certifications", "languages")
_ENTRY_LISTS = {"experience": ("title", "company", "location", "dates", "bullets"),
                "projects": ("name", "bullets"), "education": ("degree", "school", "dates", "details")}


def clean_text(value, multiline: bool = False) -> str:
    """One field's text: no control or invisible characters, non-breaking spaces as spaces, no runs of spaces."""
    text = _INVISIBLE.sub("", _CONTROL.sub(" ", str(value if value is not None else ""))).replace("\u00a0", " ")
    if multiline:
        return "\n".join(re.sub(r"[ \t]{2,}", " ", ln).strip() for ln in text.splitlines()).strip()
    return re.sub(r"\s+", " ", text).strip()


def _clean_list(items, bullets: bool = False) -> list[str]:
    if isinstance(items, str):
        items = [items]
    out = []
    for item in items or []:
        text = clean_text(item)
        if bullets:
            text = _LEAD_BULLET.sub("", text).strip()
        if text:
            out.append(text)
    return out


def sanitize(resume: dict) -> dict:
    """A clean copy of a resume dict, with every field the templates use (missing ones empty)."""
    r = dict(resume or {})
    for key in ("name", "headline", "availability", "summary"):
        r[key] = clean_text(r.get(key), multiline=key == "summary")
    for key in _LIST_FIELDS:
        r[key] = _clean_list(r.get(key))
    for key, fields in _ENTRY_LISTS.items():
        entries = []
        for e in r.get(key) or []:
            if not isinstance(e, dict):
                continue
            e = {**e, **{f: (_clean_list(e.get(f), bullets=True) if f in ("bullets", "details")
                             else clean_text(e.get(f))) for f in fields}}
            if any(e[f] for f in fields):
                entries.append(e)
        r[key] = entries
    return r


# --------------------------------------------------------------------------- #
# Plain text and Markdown (no browser needed)
# --------------------------------------------------------------------------- #

def _sections_text(r: dict) -> list[tuple[str, list[str]]]:
    """(heading, lines) in reading order; bullet lines start with "• "."""
    out: list[tuple[str, list[str]]] = []
    if r["summary"]:
        out.append(("Summary", [r["summary"]]))
    if r["skills"]:
        out.append(("Skills", [(f"{g['label']}: " if g["label"] else "") + ", ".join(g["items"])
                               for g in _skill_groups(r["skills"])]))
    if r["experience"]:
        lines = []
        for j in r["experience"]:
            lines.append(" | ".join(x for x in (j["title"], j["company"], j["location"], j["dates"]) if x))
            lines += [f"• {b}" for b in j["bullets"]]
        out.append(("Experience", lines))
    if r["projects"]:
        lines = []
        for p in r["projects"]:
            lines.append(p["name"])
            lines += [f"• {b}" for b in p["bullets"]]
        out.append(("Projects", lines))
    if r["education"]:
        lines = []
        for e in r["education"]:
            lines.append(" | ".join(x for x in (e["degree"], e["school"], e["dates"]) if x))
            lines += [f"• {d}" for d in e["details"]]
        out.append(("Education", lines))
    if r["certifications"]:
        out.append(("Certifications", [f"• {c}" for c in r["certifications"]]))
    if r.get("languages"):
        out.append(("Languages", [", ".join(r["languages"])]))
    return out


def build_text(resume: dict) -> str:
    """The resume as plain text, laid out as an ATS reads a one-column PDF (used when no PDF can be printed)."""
    r = sanitize(resume)
    lines = [r["name"]] + [x for x in (r["headline"], " | ".join(r["contact"]), r["availability"]) if x]
    for heading, body in _sections_text(r):
        lines += ["", heading.upper()] + body
    return "\n".join(lines).strip() + "\n"


def build_markdown(resume: dict) -> str:
    """The resume as Markdown: easy to read in chat, paste into a form, or open in any editor."""
    r = sanitize(resume)
    md = lambda t: re.sub(r"([\\`*_\[\]<>])", r"\\\1", t)  # noqa: E731 — escape Markdown syntax
    lines = [f"# {md(r['name'])}"]
    if r["headline"]:
        lines += ["", f"**{md(r['headline'])}**"]
    if r["contact"]:
        lines += ["", " · ".join(md(c) for c in r["contact"])]
    if r["availability"]:
        lines += ["", f"*{md(r['availability'])}*"]

    def entries(heading: str, items: list[tuple[str, str, list[str]]]) -> None:
        lines.extend(["", f"## {heading}"])
        for head, sub, bullets in items:
            lines.extend(["", f"**{md(head)}**" + (f" · {md(sub)}" if sub else "")])
            if bullets:
                lines.append("")
                lines.extend(f"- {md(b)}" for b in bullets)

    if r["summary"]:
        lines += ["", "## Summary", "", md(r["summary"])]
    if r["skills"]:
        lines += ["", "## Skills", ""]
        lines += [f"- " + (f"**{md(g['label'])}:** " if g["label"] else "") + md(", ".join(g["items"]))
                  for g in _skill_groups(r["skills"])]
    if r["experience"]:
        entries("Experience", [(j["title"], " · ".join(x for x in (j["company"], j["location"], j["dates"]) if x),
                                j["bullets"]) for j in r["experience"]])
    if r["projects"]:
        entries("Projects", [(p["name"], "", p["bullets"]) for p in r["projects"]])
    if r["education"]:
        entries("Education", [(e["degree"] or e["school"], " · ".join(x for x in ((e["school"] if e["degree"] else ""),
                                                                                   e["dates"]) if x),
                               e["details"]) for e in r["education"]])
    if r["certifications"]:
        lines += ["", "## Certifications", ""] + [f"- {md(c)}" for c in r["certifications"]]
    if r.get("languages"):
        lines += ["", "## Languages", "", md(", ".join(r["languages"]))]
    return "\n".join(lines).strip() + "\n"


def _rgb(hex_color: str) -> tuple[int, int, int]:
    h = hex_color.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


# --------------------------------------------------------------------------- #
# HTML (Jinja2)
# --------------------------------------------------------------------------- #

_EMAIL = re.compile(r"^[\w.+-]+@[\w-]+(\.[\w-]+)+$")
_URL = re.compile(r"^(https?://)?(www\.)?[\w-]+(\.[\w-]+)+(/\S*)?$", re.IGNORECASE)


def _link(item: str) -> Markup:
    """Contact item as a clickable link when it is an email address or URL."""
    text = item.strip()
    if _EMAIL.match(text):
        return Markup('<a href="mailto:{0}">{0}</a>').format(text)
    if _URL.match(text) and "." in text.split("/")[0]:
        href = text if text.lower().startswith("http") else f"https://{text}"
        return Markup('<a href="{0}">{1}</a>').format(href, text)
    return escape(text)


def _split_items(text: str) -> list[str]:
    """Split "a, b (c, d); e" on commas/semicolons that are not inside brackets."""
    items, depth, cur = [], 0, ""
    for ch in text:
        depth += ch in "([{"
        depth -= ch in ")]}"
        if ch in ",;" and depth <= 0:
            items.append(cur)
            cur = ""
        else:
            cur += ch
    items.append(cur)
    return [i.strip() for i in items if i.strip()]


def _skill_groups(skills: list[str]) -> list[dict]:
    """["Backend: Node.js, Java", "Git"] -> [{label: "Backend", items: [...]}, {label: "", items: ["Git"]}]"""
    groups, loose = [], []
    for s in skills:
        label, sep, rest = s.partition(":")
        if sep and rest.strip() and len(label) <= 40 and "(" not in label:
            groups.append({"label": label.strip(), "items": _split_items(rest)})
        else:
            loose.extend(_split_items(s))
    if loose:
        groups.append({"label": "", "items": loose})
    return groups


_env = Environment(loader=FileSystemLoader(TEMPLATE_DIR), autoescape=select_autoescape(["html"]),
                   trim_blocks=True, lstrip_blocks=True)
_env.filters["link"] = _link
_env.filters["skill_groups"] = _skill_groups


def _style_override(font: str, size: str) -> Markup:
    """CSS appended after the template's own: the chosen font and text size."""
    css = ""
    if stack := FONTS.get(font):
        css += f":root {{ --sans: {stack}; --serif: {stack}; }} "
    if (zoom := TEXT_SIZES.get(size, 1.0)) != 1.0:
        css += f"body {{ zoom: {zoom}; }}"
    return Markup(css)  # built only from the fixed tables above


def build_html(resume: dict, template: str = "classic", accent: str | None = None, page: str = "A4",
               font: str = "", size: str = "Normal", tag: str = "") -> str:
    resume = sanitize(resume)
    html = _env.get_template(f"{template}.html").render(
        r=resume, accent=accent or TEMPLATES[template]["accent"], page_size=PAGE_SIZES[page],
        style_override=_style_override(font, size),
    )
    if tag:  # a small draft tag at the bottom of every page (fixed elements repeat on each printed page)
        mark = (f'<div style="position:fixed;bottom:3mm;right:6mm;font:7pt sans-serif;color:#999">'
                f'{escape(tag)}</div>')
        html = html.replace("</body>", mark + "</body>") if "</body>" in html else html + mark
    return html


# --------------------------------------------------------------------------- #
# PDF (headless browser)
# --------------------------------------------------------------------------- #

def _launch(playwright):
    errors = []
    for channel in (None, "msedge", "chrome"):  # Playwright's Chromium, then installed browsers
        try:
            return playwright.chromium.launch(channel=channel) if channel else playwright.chromium.launch()
        except Exception as e:  # browser not installed in this location
            errors.append(f"{channel or 'chromium'}: {str(e).splitlines()[0]}")
    raise RenderError(
        "No browser found to create the PDF. Install Microsoft Edge or Google Chrome, "
        "or run:  python -m playwright install chromium\n" + "\n".join(errors)
    )


def html_to_pdfs(htmls: list[str]) -> list[bytes]:
    """Print several HTML documents to PDF with a single browser launch."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = _launch(p)
        try:
            page = browser.new_page()
            pdfs = []
            for html in htmls:
                page.set_content(html, wait_until="load")
                pdfs.append(page.pdf(prefer_css_page_size=True, print_background=True))
            return pdfs
        finally:
            browser.close()


def build_pdf(resume: dict, template: str = "classic", accent: str | None = None, page: str = "A4",
              font: str = "", size: str = "Normal", tag: str = "") -> bytes:
    return html_to_pdfs([build_html(resume, template, accent, page, font, size, tag)])[0]


def build_all_pdfs(resume: dict, page: str = "A4") -> dict[str, bytes]:
    """Every template with its default accent colour (for the design gallery)."""
    pdfs = html_to_pdfs([build_html(resume, t, None, page) for t in TEMPLATES])
    return dict(zip(TEMPLATES, pdfs))


def pdf_page_images(pdf_bytes: bytes, scale: float = 1.5, max_pages: int | None = None) -> list[bytes]:
    """PNG image of each PDF page, for previews."""
    import pypdfium2 as pdfium

    doc = pdfium.PdfDocument(pdf_bytes)
    try:
        images = []
        for i in range(len(doc) if max_pages is None else min(len(doc), max_pages)):
            buf = io.BytesIO()
            doc[i].render(scale=scale).to_pil().save(buf, format="PNG")
            images.append(buf.getvalue())
        return images
    finally:
        doc.close()


def pdf_page_count(pdf_bytes: bytes) -> int:
    import pypdfium2 as pdfium

    doc = pdfium.PdfDocument(pdf_bytes)
    try:
        return len(doc)
    finally:
        doc.close()


# --------------------------------------------------------------------------- #
# Word (.docx) — simplified single-column version of the chosen template
# --------------------------------------------------------------------------- #

def _bottom_border(paragraph, color: str) -> None:
    p_pr = paragraph._p.get_or_add_pPr()
    borders = OxmlElement("w:pBdr")
    bottom = OxmlElement("w:bottom")
    for key, val in {"w:val": "single", "w:sz": "6", "w:space": "1", "w:color": color.lstrip("#")}.items():
        bottom.set(qn(key), val)
    borders.append(bottom)
    p_pr.append(borders)


def docx_font(template: str, font: str = "") -> str:
    stack = FONTS.get(font)
    return stack.split(",")[0].strip().strip('"') if stack else TEMPLATES[template]["font"]


def build_docx(resume: dict, path, template: str = "classic", accent: str | None = None, page: str = "A4",
               font: str = "", size: str = "Normal") -> None:
    """path may be a file path or a writable binary stream (e.g. io.BytesIO)."""
    resume = sanitize(resume)
    t = TEMPLATES[template]
    accent = accent or t["accent"]
    accent_color = RGBColor(*_rgb(accent))
    muted = RGBColor(*MUTED_COLOR)
    align = WD_ALIGN_PARAGRAPH.CENTER if t["align"] == "C" else WD_ALIGN_PARAGRAPH.LEFT

    doc = Document()
    normal = doc.styles["Normal"]
    normal.font.name = docx_font(template, font)
    normal.font.size = Pt(round(10 * TEXT_SIZES.get(size, 1.0), 1))
    for section in doc.sections:
        section.page_width, section.page_height = (Mm(210), Mm(297)) if page == "A4" else (Inches(8.5), Inches(11))
        section.top_margin = section.bottom_margin = Pt(40)
        section.left_margin = section.right_margin = Pt(50)

    def heading(title: str) -> None:
        p = doc.add_paragraph()
        p.paragraph_format.space_before = Pt(10)
        p.paragraph_format.space_after = Pt(3)
        run = p.add_run(title.upper())
        run.bold = True
        run.font.size = Pt(11)
        run.font.color.rgb = accent_color
        _bottom_border(p, accent)
        p.paragraph_format.keep_with_next = True  # never a heading alone at the bottom of a page

    def entry(left: str, right: str = "", sub: str = "") -> None:
        p = doc.add_paragraph()
        p.paragraph_format.space_before = Pt(4)
        p.paragraph_format.space_after = Pt(0)
        p.paragraph_format.keep_with_next = True  # the role line stays with its first bullet
        p.add_run(left).bold = True
        if right:
            p.add_run(f"  |  {right}")
        if sub:
            s = doc.add_paragraph()
            s.paragraph_format.keep_with_next = True
            s.paragraph_format.space_after = Pt(1)
            run = s.add_run(sub)
            run.italic = True
            run.font.color.rgb = muted

    def bullets(items: list[str]) -> None:
        for item in items:
            p = doc.add_paragraph(item, style="List Bullet")
            p.paragraph_format.space_after = Pt(1)
            p.paragraph_format.keep_together = True  # a bullet never splits across two pages

    name = doc.add_paragraph()
    name.alignment = align
    name.paragraph_format.space_after = Pt(0)
    run = name.add_run(resume["name"])
    run.bold = True
    run.font.size = Pt(22)
    run.font.color.rgb = accent_color

    if resume["headline"]:
        headline = doc.add_paragraph()
        headline.alignment = align
        headline.paragraph_format.space_after = Pt(0)
        headline.add_run(resume["headline"]).bold = True
    if resume["contact"]:
        contact = doc.add_paragraph()
        contact.alignment = align
        contact.add_run("  |  ".join(resume["contact"])).font.color.rgb = muted
    if resume.get("availability"):
        line = doc.add_paragraph()
        line.alignment = align
        line.add_run(resume["availability"]).italic = True

    if resume["summary"]:
        heading("Summary")
        doc.add_paragraph(resume["summary"])
    if resume["skills"]:
        heading("Skills")
        for group in _skill_groups(resume["skills"]):
            p = doc.add_paragraph()
            p.paragraph_format.space_after = Pt(1)
            if group["label"]:
                p.add_run(f"{group['label']}: ").bold = True
            p.add_run(", ".join(group["items"]))
    if resume["experience"]:
        heading("Experience")
        for job in resume["experience"]:
            entry(job["title"], job["dates"], " – ".join(x for x in (job["company"], job["location"]) if x))
            bullets(job["bullets"])
    if resume["projects"]:
        heading("Projects")
        for proj in resume["projects"]:
            entry(proj["name"])
            bullets(proj["bullets"])
    if resume["education"]:
        heading("Education")
        for edu in resume["education"]:
            entry(edu["degree"], edu["dates"], edu["school"])
            bullets(edu["details"])
    if resume["certifications"]:
        heading("Certifications")
        bullets(resume["certifications"])
    if resume.get("languages"):
        heading("Languages")
        doc.add_paragraph(" · ".join(resume["languages"]))

    doc.save(path)


# --------------------------------------------------------------------------- #
# Cover letter (same header, accent colour, font and size as the resume)
# --------------------------------------------------------------------------- #

def _today() -> str:
    from datetime import date
    return date.today().strftime("%d %B %Y").lstrip("0")


def clean_letter(letter: dict) -> dict:
    """A cover letter dict ({greeting, paragraphs, closing}) with clean text and no empty paragraphs."""
    letter = letter or {}
    return {"greeting": clean_text(letter.get("greeting")), "closing": clean_text(letter.get("closing")),
            "paragraphs": _clean_list(letter.get("paragraphs"))}


def build_cover_text(resume: dict, letter: dict) -> str:
    """The cover letter as plain text, ready to paste into an application form or email."""
    r, letter = sanitize(resume), clean_letter(letter)
    lines = [r["name"]] + [x for x in (" | ".join(r["contact"]),) if x] + ["", _today(), ""]
    if letter["greeting"]:
        lines += [letter["greeting"], ""]
    for para in letter["paragraphs"]:
        lines += [para, ""]
    lines += [letter["closing"] or "Kind regards,", r["name"]]
    return "\n".join(lines).strip() + "\n"


def build_cover_pdf(resume: dict, letter: dict, accent: str, page: str = "A4", font: str = "",
                    size: str = "Normal") -> bytes:
    resume, letter = sanitize(resume), clean_letter(letter)
    html = _env.get_template("cover_letter.html").render(
        r=resume, letter=letter, today=_today(), accent=accent, page_size=PAGE_SIZES[page],
        style_override=_style_override(font, size),
    )
    return html_to_pdfs([html])[0]


def build_cover_docx(resume: dict, letter: dict, path, template: str, accent: str, page: str = "A4",
                     font: str = "", size: str = "Normal") -> None:
    resume, letter = sanitize(resume), clean_letter(letter)
    doc = Document()
    normal = doc.styles["Normal"]
    normal.font.name = docx_font(template, font)
    normal.font.size = Pt(round(10.5 * TEXT_SIZES.get(size, 1.0), 1))
    for section in doc.sections:
        section.page_width, section.page_height = (Mm(210), Mm(297)) if page == "A4" else (Inches(8.5), Inches(11))
        section.top_margin = section.bottom_margin = section.left_margin = section.right_margin = Mm(20)

    run = doc.add_paragraph().add_run(resume["name"])
    run.bold = True
    run.font.size = Pt(20)
    run.font.color.rgb = RGBColor(*_rgb(accent))
    if resume["headline"]:
        doc.add_paragraph().add_run(resume["headline"]).bold = True
    if resume["contact"]:
        contact = doc.add_paragraph()
        contact.add_run("  |  ".join(resume["contact"])).font.color.rgb = RGBColor(*MUTED_COLOR)
    if resume.get("availability"):
        doc.add_paragraph().add_run(resume["availability"]).italic = True
    _bottom_border(doc.paragraphs[-1], accent)
    doc.add_paragraph(_today())
    for text in [letter["greeting"], *letter["paragraphs"]]:
        if text:
            doc.add_paragraph(text).paragraph_format.space_after = Pt(8)
    doc.add_paragraph(letter["closing"] or "Kind regards,")
    doc.add_paragraph().add_run(resume["name"]).bold = True
    doc.save(path)
