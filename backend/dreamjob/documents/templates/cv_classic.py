"""Classic CV template: single column, reverse-chronological (FR-322).

The conservative option, and the default: a centred name block with the
photograph beside it, a rule under every section heading, and one column of
experience.  It is the shape an ATS parses most reliably and the shape a
Belgian or Dutch hiring manager expects, which is why it is the fallback the
registry resolves to.
"""

from __future__ import annotations

from pathlib import Path

from docx.enum.text import WD_TAB_ALIGNMENT
from reportlab.lib import colors
from reportlab.lib.units import mm
from reportlab.platypus import Image, Paragraph, Table, TableStyle

from dreamjob.documents.pdf_builder import (
    HorizontalRule,
    PdfBuilder,
    cv_stylesheet,
    escape,
)
from dreamjob.documents.templates import CvDocument
from dreamjob.documents.templates._docx import (
    borderless,
    bullet,
    cell_margins,
    new_document,
    para,
    rule,
)

TEMPLATE_KEY = "classic"
DISPLAY_NAME = "Classic"
DESCRIPTION = (
    "Single column, reverse-chronological, photograph beside the name block. "
    "The most ATS-tolerant of the templates."
)

PHOTO_WIDTH_MM = 28.0


# ---------------------------------------------------------------------------
# DOCX
# ---------------------------------------------------------------------------


def render_docx(cv: CvDocument, path: str | Path) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    document = new_document(margin_cm=1.5)
    accent = cv.accent

    _docx_header(document, cv, accent)

    if cv.summary:
        _docx_heading(document, cv.section_label("summary"), accent)
        para(document, cv.summary, size=9)

    if cv.skills:
        _docx_heading(document, cv.section_label("skills"), accent)
        para(document, " · ".join(cv.skills), size=9)

    if cv.experience:
        _docx_heading(document, cv.section_label("experience"), accent)
        for job in cv.experience:
            _docx_dated(document, _title(job.title, job.company), _when(cv, job))
            for line in job.bullets:
                bullet(document, line, size=9)

    if cv.projects:
        _docx_heading(document, cv.section_label("projects"), accent)
        for project in cv.projects:
            _docx_dated(document, project.title, project.date or "")
            if project.detail:
                para(document, project.detail, size=9, space_after=1)

    if cv.education:
        _docx_heading(document, cv.section_label("education"), accent)
        for study in cv.education:
            _docx_dated(document, _title(study.line(), study.school), study.period(cv.language))
            if study.detail:
                para(document, study.detail, size=9, space_after=1)

    if cv.languages:
        _docx_heading(document, cv.section_label("languages"), accent)
        para(document, " · ".join(entry.line() for entry in cv.languages), size=9)

    for key, entries in cv.entry_sections():
        _docx_heading(document, cv.section_label(key), accent)
        for entry in entries:
            text = entry.title
            if entry.date:
                text = f"{text} ({entry.date})"
            bullet(document, text, size=9)
            if entry.detail:
                para(document, entry.detail, size=8.5, colour="#5b6b7c")

    _docx_footer(document, cv)
    document.save(str(target))
    return target


def _pt(value: float):  # noqa: ANN202 - thin alias, keeps the layout code readable
    from docx.shared import Pt  # noqa: PLC0415

    return Pt(value)


def _title(role: str | None, place: str | None) -> str:
    """One line for role and place, so the Word and PDF titles cannot differ."""
    return "  |  ".join(p for p in (role, place) if p)


def _when(cv: CvDocument, job) -> str:
    """What goes at the right margin of a job: a line of its own costs a page."""
    return " · ".join(p for p in (job.location, job.period(cv.language)) if p)


def _docx_dated(document, title: str, when: str) -> None:
    """A bold title with its dates at the right margin, on one line."""
    line = para(document, title, size=9.5, bold=True, space_before=3, space_after=0)
    line.paragraph_format.keep_with_next = True
    if when:
        section = document.sections[0]
        width = section.page_width - section.left_margin - section.right_margin
        line.paragraph_format.tab_stops.add_tab_stop(width, WD_TAB_ALIGNMENT.RIGHT)
        line.add_run(f"\t{when}").font.size = _pt(8.5)


def _docx_heading(document, text: str, accent: str) -> None:
    paragraph = para(
        document, text.upper(), size=10, bold=True, colour=accent,
        space_before=6, space_after=2,
    )
    rule(paragraph, accent)


def _docx_header(document, cv: CvDocument, accent: str) -> None:
    contact_lines = cv.contact.lines()
    if cv.has_photo():
        table = document.add_table(rows=1, cols=2)
        borderless(table)
        left, right = table.rows[0].cells
        cell_margins(left, left=0.0)
        cell_margins(right, right=0.0)
        left.width = _cm(12.5)
        right.width = _cm(3.5)
        _docx_identity(left, cv, accent, contact_lines)
        photo_paragraph = right.paragraphs[0]
        photo_paragraph.alignment = 2  # right
        photo_paragraph.add_run().add_picture(str(cv.photo_path), width=_cm(3.0))
    else:
        _docx_identity(document, cv, accent, contact_lines)
    rule(para(document, size=4, space_after=2), accent, size=12)


def _docx_identity(container, cv: CvDocument, accent: str, contact_lines: list[str]) -> None:
    para(container, cv.contact.name, size=20, bold=True, colour=accent, space_after=1)
    if cv.contact.headline:
        para(container, cv.contact.headline, size=11, colour="#5b6b7c", space_after=3)
    if contact_lines:
        para(container, "  ·  ".join(contact_lines), size=8.5, colour="#5b6b7c")


def _cm(value: float):  # noqa: ANN202
    from docx.shared import Cm  # noqa: PLC0415

    return Cm(value)


def _docx_footer(document, cv: CvDocument) -> None:
    paragraph = document.sections[0].footer.paragraphs[0]
    paragraph.text = cv.meta.footer_line()
    for run in paragraph.runs:
        run.font.size = _pt(7)


# ---------------------------------------------------------------------------
# PDF
# ---------------------------------------------------------------------------


def render_pdf(cv: CvDocument, path: str | Path) -> Path:
    accent = colors.HexColor(cv.accent)
    builder = PdfBuilder(cv.meta, accent=accent, margins_mm=15)
    styles = builder.styles = cv_stylesheet(accent)

    identity: list = [
        Paragraph(escape(cv.contact.name), styles["title"]),
    ]
    if cv.contact.headline:
        identity.append(Paragraph(escape(cv.contact.headline), styles["subtitle"]))
    contact_lines = cv.contact.lines()
    if contact_lines:
        identity.append(
            Paragraph("  ·  ".join(escape(line) for line in contact_lines), styles["note"])
        )

    if cv.has_photo():
        photo = Image(
            str(cv.photo_path), width=PHOTO_WIDTH_MM * mm, height=PHOTO_WIDTH_MM * mm,
            kind="proportional",
        )
        header = Table(
            [[identity, photo]],
            colWidths=[builder.content_width - PHOTO_WIDTH_MM * mm - 6 * mm,
                       PHOTO_WIDTH_MM * mm + 6 * mm],
            hAlign="LEFT",
        )
        header.setStyle(
            TableStyle(
                [
                    ("VALIGN", (0, 0), (0, 0), "TOP"),
                    ("VALIGN", (1, 0), (1, 0), "TOP"),
                    ("ALIGN", (1, 0), (1, 0), "RIGHT"),
                    ("LEFTPADDING", (0, 0), (-1, -1), 0),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                    ("TOPPADDING", (0, 0), (-1, -1), 0),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
                ]
            )
        )
        builder.story.append(header)
    else:
        builder.story.extend(identity)

    builder.story.append(HorizontalRule(colour=accent, thickness=1.2))

    if cv.summary:
        builder.h1(cv.section_label("summary"))
        builder.para(cv.summary)

    if cv.skills:
        builder.h1(cv.section_label("skills"))
        builder.para(" · ".join(cv.skills))

    if cv.experience:
        builder.h1(cv.section_label("experience"))
        for job in cv.experience:
            builder.keep_together(lambda sub, job=job: _pdf_job(sub, cv, job))

    if cv.projects:
        builder.h1(cv.section_label("projects"))
        for project in cv.projects:
            builder.keep_together(lambda sub, project=project: _pdf_project(sub, project))

    if cv.education:
        builder.h1(cv.section_label("education"))
        for study in cv.education:
            builder.keep_together(lambda sub, study=study: _pdf_study(sub, cv, study))

    if cv.languages:
        builder.h1(cv.section_label("languages"))
        builder.para(" · ".join(entry.line() for entry in cv.languages))

    for key, entries in cv.entry_sections():
        # A heading stranded at the foot of a page reads as a missing section.
        builder.keep_together(
            lambda sub, key=key, entries=entries: _pdf_entries(sub, cv, key, entries)
        )

    return builder.build(path)


def _pdf_entries(sub: PdfBuilder, cv: CvDocument, key: str, entries) -> None:
    sub.h1(cv.section_label(key))
    sub.bullets([f"{e.title} ({e.date})" if e.date else e.title for e in entries])


def _pdf_dated(sub: PdfBuilder, title: str, when: str) -> None:
    """A bold title with its dates at the right margin, on one line."""
    heading = Paragraph(escape(title), sub.styles["h2"])
    if not when:
        sub.story.append(heading)
        return
    dates = Paragraph(f'<para align="right">{escape(when)}</para>', sub.styles["note"])
    width = 48 * mm
    # A platypus frame keeps 6 points of its own on each side.
    row = Table(
        [[heading, dates]], colWidths=[sub.content_width - 12 - width, width], hAlign="LEFT"
    )
    row.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 3),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 1),
            ]
        )
    )
    sub.story.append(row)


def _pdf_job(sub: PdfBuilder, cv: CvDocument, job) -> None:
    _pdf_dated(sub, _title(job.title, job.company), _when(cv, job))
    sub.bullets(job.bullets)


def _pdf_project(sub: PdfBuilder, project) -> None:
    """One project, drawn apart so it can be kept whole on a page."""
    _pdf_dated(sub, project.title, project.date or "")
    sub.para(project.detail)


def _pdf_study(sub: PdfBuilder, cv: CvDocument, study) -> None:
    """One study, drawn apart so it can be kept whole on a page."""
    _pdf_dated(sub, _title(study.line(), study.school), study.period(cv.language))
    sub.para(study.detail)
