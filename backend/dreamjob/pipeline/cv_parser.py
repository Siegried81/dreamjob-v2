"""CV parser for DOCX and PDF uploads (FR-103, NFR-402, NFR-205).

A CV is free-form where a LinkedIn export is generated, so this module reads
it as a sequence of *labelled lines* - text plus the three signals that a CV
actually carries: whether the line is a heading, whether it opens with an
emphasised lead, and whether it is a bullet.  DOCX gives those signals exactly
(bold runs, list styles, table layout); PDF approximates them from font size
and weight.  One section builder then consumes either.

The result lands in the FR-102 schema defined by ``linkedin_pdf`` so that
``profile_intake`` can diff the two sources field by field.

Two details of the product owner's own CV drove the design and are covered by
the unit tests: it is a single-table layout whose header cell holds the
contact block, and the photograph lives at ``word/media/*.jpg`` rather than in
any paragraph - the apply phase needs that file on disk (FR-103).
"""

from __future__ import annotations

import logging
import re
import zipfile
from collections import Counter
from dataclasses import dataclass, replace
from itertools import pairwise
from pathlib import Path
from typing import Any

import pdfplumber

from dreamjob.pipeline.linkedin_pdf import (
    MONTH_YEAR_PATTERN,
    ParsedDocument,
    empty_profile,
    extract_photo,
    parse_date_range,
    year_of,
)

log = logging.getLogger(__name__)

# CV headings vary far more than LinkedIn's; map generously onto FR-102 keys.
_CV_HEADERS: dict[str, str] = {
    "profile": "summary",
    "summary": "summary",
    "professional summary": "summary",
    "about": "summary",
    "about me": "summary",
    "objective": "summary",
    "personal statement": "summary",
    "experience": "experience",
    "work experience": "experience",
    "professional experience": "experience",
    "employment": "experience",
    "employment history": "experience",
    "career history": "experience",
    "current training": "experience",
    "education": "education",
    "education training": "education",
    "academic background": "education",
    "skills": "top_skills",
    "skills capabilities": "top_skills",
    "core skills": "top_skills",
    "key skills": "top_skills",
    "technical skills": "top_skills",
    "core competencies": "top_skills",
    "areas of focus": "top_skills",
    "areas of expertise": "top_skills",
    "expertise": "top_skills",
    "languages": "languages",
    "language skills": "languages",
    "certifications": "certifications",
    "certificates": "certifications",
    "licenses certifications": "certifications",
    "training certifications": "certifications",
    "publications": "publications",
    "books": "publications",
    "papers": "publications",
    "projects": "projects",
    "selected projects": "projects",
    "side projects": "projects",
    "volunteering": "volunteering",
    "volunteer experience": "volunteering",
    "honors awards": "honors",
    "awards": "honors",
    "achievements": "honors",
    "interests": "interests",
    "hobbies": "interests",
    "references": "recommendations",
    "recommendations": "recommendations",
    "courses": "courses",
}

#: Words that name a section inside a longer heading ("TECHNICAL STACK &
#: LANGUAGES", "AI PROJECTS - ACADEMY, 2026").  Read in this order: a combined
#: skills and languages block is a skills block whose language line is labelled.
_HEADER_WORDS: tuple[tuple[str, str], ...] = (
    ("projects", "projects"),
    ("programming", "top_skills"),
    ("skills", "top_skills"),
    ("stack", "top_skills"),
    ("competencies", "top_skills"),
    ("experience", "experience"),
    ("education", "education"),
    ("certifications", "certifications"),
    ("publications", "publications"),
    ("languages", "languages"),
)
#: Words that may follow the section's own: "SKILLS SUMMARY", "AI PROJECTS 2026".
_HEADER_TAIL_RE = re.compile(
    r"(\s+(summary|overview|background|highlights|profile|history|set|tools|\d{4}))+$"
)

#: A skills category that says what is being learned is not a skill yet.
#: The whole label has to say so: "Machine Learning:" is a skill.
_LEARNING_RE = re.compile(
    r"((currently|now|still)\s+)?(learning|studying)(\s+(now|currently|next))?"
    r"|in progress|en cours( d.apprentissage)?",
    re.IGNORECASE,
)
_LANGUAGE_LEAD_RE = re.compile(r"^(languages?|langues?|talen|sprachen)\b", re.IGNORECASE)
#: Enough spoken languages to tell "Languages: French" from "Languages: Python".
_SPOKEN_RE = re.compile(
    r"\b(english|french|dutch|german|spanish|italian|portuguese|arabic|"
    r"russian|polish|turkish|romanian|ukrainian|greek|hungarian|bulgarian|czech|"
    r"croatian|serbian|albanian|swedish|danish|norwegian|finnish|luxembourgish|"
    r"chinese|mandarin|japanese|korean|hindi|urdu|persian|farsi|hebrew|"
    r"vietnamese|swahili|lingala|catalan|arabe|russe|polonais|turc|roumain|"
    r"portugais|chinois|grec|"
    r"anglais|fran[cç]ais|n[ée]erlandais|allemand|espagnol|italien|"
    r"engels|frans|nederlands|duits|spaans|englisch|franz[öo]sisch|deutsch)\b",
    re.IGNORECASE,
)

# "Role - Employer" written with a spaced long dash.
_DASH_SEP = re.compile(r"\s+[\u2013\u2014]\s+")

# A CV separates the fields of an entry with a padded middot; an unpadded one
# belongs to the field itself ("Business Unit Manager · Enterprise Content
# Management"), which is why the padded form is tried first.
_FIELD_SEP = re.compile(r"\s{2,}[·•|]\s{2,}|\s+[·•|]\s{2,}|\s{2,}[·•|]\s+")
_LOOSE_SEP = re.compile(r"\s*[·•|]\s*")
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_PHONE_RE = re.compile(
    r"(?:\+|00)[\d][\d\s().-]{6,}"
    r"|\b0\d{1,2}[\s./-]?\d{2}[\s./-]?\d{2}[\s./-]?\d{2}\b"
)
_URL_RE = re.compile(r"(?:https?://)?(?:[\w-]+\.)+[a-z]{2,}(?:/[\w./#?=%&+-]*)?", re.IGNORECASE)

_TRAILING_RANGE_RE = re.compile(
    rf"((?:{MONTH_YEAR_PATTERN})\s*[-‐-―−]\s*(?:(?:{MONTH_YEAR_PATTERN})|[A-Za-zÀ-ſ]+)\.?)\s*$",
    re.IGNORECASE,
)

#: Words that make a line a job rather than an employer, in the CV languages.
_ROLE_RE = re.compile(
    r"\b(manager|engineer|developer|consultant|analyst|scientist|director|officer|architect|"
    r"specialist|lead|head|coordinator|assistant|administrator|designer|technician|trainer|"
    r"teacher|clerk|intern|owner|founder|co-?founder|partner|president|chair(?:man|woman)?|"
    r"volunteer|supervisor|advisor|adviser|researcher|professor|lecturer|accountant|recruiter|"
    r"representative|secretary|programmer|tester|scrum master|ceo|cto|cfo|coo|"
    r"ing[ée]nieur|d[ée]veloppeu(?:r|se)|direct(?:eur|rice)|responsable|chef|analyste|"
    r"consultante|assistante|gestionnaire|formateur|formatrice|stagiaire|"
    r"ontwikkelaar|medewerker|beheerder|adviseur|stagiair|"
    r"entwickler(?:in)?|berater(?:in)?|leiter(?:in)?|"
    r"ingenier[oa]|desarrollador(?:a)?|gerente|jef[ea]|consultora?)\b",
    re.IGNORECASE,
)

_ENTRY_LIST_KEYS = (
    "certifications", "publications", "projects", "honors",
    "volunteering", "recommendations", "courses",
)


@dataclass
class CvLine:
    """One line of a CV plus the signals that identify its role."""

    text: str
    is_heading: bool = False
    is_bullet: bool = False
    lead: str = ""          # emphasised opening run, when there is one
    tail: str = ""          # the rest of the line after that lead


# ---------------------------------------------------------------------------
# DOCX
# ---------------------------------------------------------------------------


def _docx_paragraph_line(para: Any) -> CvLine | None:
    text = para.text.replace("\xa0", " ").strip()
    if not text:
        return None
    style = (para.style.name if para.style is not None else "") or ""
    runs = [r for r in para.runs if r.text.strip()]
    bold_lead, rest = "", text
    if runs and runs[0].bold:
        bold_lead = runs[0].text.strip()
        rest = text[len(runs[0].text) :].strip() if text.startswith(runs[0].text.strip()) else text
        for run in runs[1:]:
            if not run.bold:
                break
            bold_lead = f"{bold_lead} {run.text.strip()}".strip()
    all_bold = bool(runs) and all(r.bold for r in runs)
    is_bullet = "list" in style.lower() or text[0] in "-–—•*▪●◦‣·"
    # A CV heading is a short, fully emphasised, upper-case line.
    is_heading = (
        not is_bullet
        and all_bold
        and "\t" not in text
        and (
            (len(text) <= 48 and style.lower().startswith("heading"))
            or _is_upper_heading(text)
        )
    )
    return CvLine(
        text=re.sub(r"^[-–—•*▪●◦‣·]\s*", "", text),
        is_heading=is_heading,
        is_bullet=is_bullet,
        lead=bold_lead,
        tail=rest,
    )


def _docx_lines(path: Path) -> tuple[list[CvLine], list[str]]:
    """Body lines in reading order, plus the header/contact block."""
    import docx  # noqa: PLC0415 - optional at import time, required here

    document = docx.Document(str(path))
    header_block: list[str] = []
    lines: list[CvLine] = []

    # The contact block of a table-layout CV sits in the first table.
    for table in document.tables:
        for row in table.rows:
            for cell in row.cells:
                for chunk in cell.text.splitlines():
                    chunk = chunk.replace("\xa0", " ").strip()
                    if chunk:
                        header_block.append(chunk)
        if header_block:
            break

    for para in document.paragraphs:
        line = _docx_paragraph_line(para)
        if line is not None:
            lines.append(line)
    return lines, header_block


def extract_docx_photo(path: Path) -> bytes | None:
    """Largest embedded image in ``word/media`` - the portrait, in practice."""
    try:
        with zipfile.ZipFile(path) as zf:
            media = [
                n for n in zf.namelist()
                if n.startswith("word/media/")
                and n.lower().endswith((".jpg", ".jpeg", ".png", ".gif", ".bmp"))
            ]
            if not media:
                return None
            best = max(media, key=lambda n: zf.getinfo(n).file_size)
            return zf.read(best)
    except (zipfile.BadZipFile, KeyError, OSError):
        log.debug("No embedded image in %s", path, exc_info=True)
        return None


# ---------------------------------------------------------------------------
# PDF
# ---------------------------------------------------------------------------


@dataclass
class _PdfLine:
    """One printed line, with the geometry that says whether it was wrapped."""

    text: str
    size: float
    lead: str       # the bold words it opens with
    tail: str       # what follows them
    bold: bool      # any bold word at all
    top: float
    left: float
    right: float
    first_word: float
    tabbed: bool    # a wide gap inside it: something is set at the right margin
    page: int


#: Baselines closer than this are one line: a tag set in a smaller font on the
#: title's line sits slightly lower than the title.
_SAME_LINE_PT = 3.0
#: Leading, in font sizes, above which a line starts a new paragraph.
_WRAP_LEADING = 1.4
_BULLET_RE = re.compile(r"^[-–—•*▪●◦‣·]\s+")


def _wide_gap(group: list[dict]) -> int | None:
    """Where text set at the right margin starts, usually the dates of an entry."""
    wide = [
        i for i, (a, b) in enumerate(pairwise(group), start=1)
        if b["x0"] - a["x1"] > 2 * float(a["size"])
    ]
    return wide[-1] if wide else None


def _page_lines(words: list[dict], page: int) -> list[_PdfLine]:
    """The printed lines of a page, with the geometry plain text extraction drops."""
    groups: list[list[dict]] = []
    for word in sorted(words, key=lambda w: w["top"]):
        if groups and word["top"] - groups[-1][0]["top"] <= _SAME_LINE_PT:
            groups[-1].append(word)
        else:
            groups.append([word])
    out: list[_PdfLine] = []
    for group in groups:
        group.sort(key=lambda w: w["x0"])
        text = " ".join(w["text"] for w in group).strip()
        # PDF text layers carry stray single glyphs (a rendered tab,
        # a bullet artefact); they carry no content.
        if len(text) < 2:
            continue
        gap = _wide_gap(group)
        if gap is not None:
            right = " ".join(w["text"] for w in group[gap:])
            if re.search(r"\b(19|20)\d{2}\b", right):
                # A tab, as a Word CV has there; ``_split_dates`` reads both.
                text = " ".join(w["text"] for w in group[:gap]) + "\t" + right
        flags = ["bold" in str(w.get("fontname", "")).lower() for w in group]
        split = next((i for i, flag in enumerate(flags) if not flag), len(flags))
        out.append(
            _PdfLine(
                text=text,
                size=round(max(float(w["size"]) for w in group), 2),
                lead=" ".join(w["text"] for w in group[:split]),
                tail=" ".join(w["text"] for w in group[split:]),
                bold=any(flags),
                top=float(group[0]["top"]),
                left=float(group[0]["x0"]),
                right=float(group[-1]["x1"]),
                first_word=float(group[0]["x1"]) - float(group[0]["x0"]),
                tabbed=gap is not None,
                page=page,
            )
        )
    return out


def _is_wrapped(previous: _PdfLine, line: _PdfLine, margin: float) -> bool:
    """Whether ``line`` is the rest of ``previous``, broken only by the page width.

    The test is the typesetter's own: the first word of the second line would
    not have fitted at the end of the first.  A line that opens a bullet or a
    bold title never continues, and neither does the text under a title line or
    under a line that ends with a date at the right margin.
    """
    dated = previous.tabbed or _TRAILING_RANGE_RE.search(previous.text)
    if dated or _BULLET_RE.match(line.text):
        return False
    title = bool(previous.lead) and not previous.tail
    if title != (bool(line.lead) and not line.tail) or (line.lead and not title):
        return False
    if _is_upper_heading(previous.text) or abs(previous.size - line.size) > 1.5:
        return False
    space = 0.3 * previous.size
    if previous.right + space + line.first_word + 1.0 < margin:
        return False
    if previous.page != line.page:
        return line.text[:1].islower()
    return line.top - previous.top <= _WRAP_LEADING * previous.size


def _is_dated_entry(bullet: _PdfLine, line: _PdfLine) -> bool:
    """Whether a line under a bullet is the next job, not the end of the bullet.

    It ends with dates, and it is not set in under the text of the bullet.
    """
    dated = line.tabbed or _TRAILING_RANGE_RE.search(line.text)
    return bool(
        dated
        and _BULLET_RE.match(bullet.text)
        and line.left <= bullet.left + 1.0
        and not line.text[:1].islower()
    )


def _join_wrapped(lines: list[_PdfLine], page_width: float) -> list[_PdfLine]:
    """Paragraphs, not printed lines: a wrapped sentence is one piece of text."""
    # A page of short lines has no line that reaches the margin to measure it by.
    margin = max([0.75 * page_width, *(ln.right for ln in lines)])
    out: list[_PdfLine] = []
    last: _PdfLine | None = None    # the printed line above, for its geometry
    for line in lines:
        if (
            last is not None
            and _is_wrapped(last, line, margin)
            and not _is_dated_entry(out[-1], line)
        ):
            whole = out[-1]
            glue = "" if re.search(r"\w-$", whole.text) else " "
            whole.text += glue + line.text
            if whole.tail:
                whole.tail += glue + line.text
            elif whole.lead:
                whole.lead += glue + line.text
            # Judged by its own right edge, but as part of the paragraph it is in.
            last = replace(line, lead=whole.lead, tail=whole.tail)
        else:
            out.append(replace(line))
            last = line
    return out


def _pdf_lines(path: Path) -> tuple[list[CvLine], list[str], str]:
    lines: list[CvLine] = []
    raw: list[str] = []
    printed: list[_PdfLine] = []
    with pdfplumber.open(str(path)) as pdf:
        page_width = float(pdf.pages[0].width) if pdf.pages else 0.0
        for number, page in enumerate(pdf.pages):
            raw.append(page.extract_text() or "")
            printed += _page_lines(page.extract_words(extra_attrs=["size", "fontname"]), number)

    body_size = Counter(ln.size for ln in printed).most_common(1)[0][0] if printed else 10.0
    records = _join_wrapped(printed, page_width)
    # A PDF CV has no table cell to hold the contact block: everything above
    # the first section heading is the header.
    first_heading = next(
        (
            i
            for i, ln in enumerate(records)
            if _normalise(ln.text) in _CV_HEADERS
            or (i and ln.bold and _is_upper_heading(ln.text) and _section_key(ln.text))
        ),
        min(len(records), 6),
    )
    header_block = [ln.text for ln in records[:first_heading]]
    for line in records[first_heading:]:
        text = line.text
        is_bullet = bool(_BULLET_RE.match(text))
        is_heading = not is_bullet and (
            # An employer in bold capitals is not a section, unless it is set larger.
            (
                line.bold
                and _is_upper_heading(text)
                and (_section_key(text) is not None or line.size > body_size + 0.5)
            )
            or (
                len(text) <= 48
                and (
                    line.size > body_size + 1.5
                    or (line.size > body_size + 0.5 and _normalise(text) in _CV_HEADERS)
                )
            )
        )
        lines.append(
            CvLine(
                text=re.sub(r"^[-–—•*▪●◦‣·]\s*", "", text),
                is_heading=is_heading,
                is_bullet=is_bullet,
                lead="" if is_bullet else line.lead,
                tail="" if is_bullet else line.tail,
            )
        )
    return lines, header_block, "\n".join(raw)


# ---------------------------------------------------------------------------
# Section building
# ---------------------------------------------------------------------------


def _normalise(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]+", " ", text.lower())).strip()


def _section_key(text: str) -> str | None:
    """The FR-102 section a heading opens, or None for one the schema lacks.

    The section word has to close its part of the heading: "AI PROJECTS - ACADEMY"
    names a section, "CUSTOMER EXPERIENCE MANAGER" and "FULL STACK DEVELOPER" a job.
    """
    whole = _normalise(text)
    if whole in _CV_HEADERS:
        return _CV_HEADERS[whole]
    names = {word for word, _ in _HEADER_WORDS}
    words: set[str] = set()
    for part in re.split(r"[^\w\s-]|\s-+\s|\band\b", text.lower().replace("full-stack", "")):
        part = re.split(r" (?:of|in|for|at|with) ", _normalise(part).replace("full stack", ""))[0]
        found = _HEADER_TAIL_RE.sub("", part).split()
        if found and found[-1] in names:
            words.update(found)
    return next((key for word, key in _HEADER_WORDS if word in words), None)


def _is_upper_heading(text: str) -> bool:
    """A capitals-only line; a long one counts only when it names a section."""
    return (
        text == text.upper()
        and any(ch.isalpha() for ch in text)
        and (len(text) <= 48 or (len(text) <= 80 and _section_key(text) is not None))
    )


def _split_fields(text: str) -> list[str]:
    parts = [p.strip() for p in _FIELD_SEP.split(text) if p.strip()]
    if len(parts) < 2:
        parts = [p.strip() for p in _LOOSE_SEP.split(text) if p.strip()]
    return parts


def _split_role(text: str) -> list[str]:
    """``_split_fields`` for a job or a study, which may use a long dash instead."""
    parts = _split_fields(text)
    if len(parts) == 1:
        parts = [p.strip() for p in _DASH_SEP.split(text, maxsplit=1) if p.strip()]
    return parts


def _split_dates(text: str) -> tuple[str, str | None]:
    """A CV puts the date range after a tab or at the end of the entry line."""
    if "\t" in text:
        head, _, tail = text.partition("\t")
        return head.strip(), tail.strip() or None
    m = _TRAILING_RANGE_RE.search(text)
    if m:
        return text[: m.start()].strip(" ,;·•|"), m.group(1).strip()
    return text.strip(), None


def _split_place(dates: str | None) -> tuple[str | None, str | None]:
    """The place out of "Brussels · Jan 2020 - Mar 2022", as our own CV prints it."""
    m = re.fullmatch(r"(.+?)\s*[·•|]\s*([^·•|]+)", dates or "")
    if m and parse_date_range(m.group(2)) is not None:
        return m.group(1), m.group(2)
    return None, dates


def _read_contact(header_block: list[str], doc: ParsedDocument) -> None:
    contact = doc.sections["contact"]
    for i, line in enumerate(header_block):
        email = _EMAIL_RE.search(line)
        if email and not contact["email"]:
            contact["email"] = email.group(0)
            doc.confidence("contact.email", 0.95)
        phone = _PHONE_RE.search(line)
        if phone and not contact["phone"]:
            contact["phone"] = phone.group(0).strip()
            doc.confidence("contact.phone", 0.9)
        for url in _URL_RE.findall(_EMAIL_RE.sub(" ", line)):
            url = url.rstrip(".,;")
            if "@" in url:
                continue
            if "linkedin.com/in/" in url.lower() and not contact["linkedin_url"]:
                contact["linkedin_url"] = url
                doc.confidence("contact.linkedin_url", 0.92)
            if url not in [w["url"] for w in contact["websites"]]:
                contact["websites"].append({"url": url, "label": None})
        if i == 0 and not contact["name"]:
            contact["name"] = line.strip()
            doc.confidence("contact.name", 0.9)
        elif i == 1 and not contact["headline"]:
            contact["headline"] = line.strip()
            doc.confidence("contact.headline", 0.85)
        elif not contact["location"]:
            first = re.split(r"\s*[|·•]\s*", line)[0].strip()
            if re.fullmatch(
                r"[A-Za-zÀ-ſ .'’-]{2,40}(?:,\s*[A-Za-zÀ-ſ .'’-]{2,40}|\s*\(\d{4,5}\))", first
            ):
                contact["location"] = first
                doc.confidence("contact.location", 0.8)


def _flush_prose(buffer: list[str], target: dict[str, Any], key: str) -> None:
    text = "\n".join(buffer).strip()
    if text:
        target[key] = ((target.get(key) or "") + "\n" + text).strip()


def _read_experience_entry(line: CvLine) -> dict[str, Any]:
    head, dates = _split_dates(line.text)
    place, dates = _split_place(dates)
    parts = _split_role(head)
    title = parts[0] if parts else head
    company = parts[1] if len(parts) > 1 else None
    location = parts[2] if len(parts) > 2 else place
    rng = parse_date_range(dates) if dates else None
    return {
        "company": company, "title": title, "start": rng.start if rng else None,
        "end": rng.end if rng else None, "current": bool(rng and rng.current),
        "location": location, "description": None,
        "duration_raw": dates, "company_duration": None,
    }


def _read_education_entry(line: CvLine) -> dict[str, Any]:
    head, dates = _split_dates(line.text)
    place, dates = _split_place(dates)
    parts = _split_role(head)
    rng = parse_date_range(dates) if dates else None
    return {
        "school": parts[1] if len(parts) > 1 else (parts[0] if parts else head),
        "degree": parts[0] if len(parts) > 1 else None,
        "field": None,
        "location": parts[2] if len(parts) > 2 else place,
        "start_year": year_of(rng.start) if rng else None,
        "end_year": year_of(rng.end) if rng else None,
        "description": None,
    }


def _is_job_title(text: str, following: str) -> bool:
    """A job title in bold capitals, with its employer and dates on the next line.

    "MANAGER, CUSTOMER EXPERIENCE" also reads as a heading.  It is a title when
    the dated line has an employer only; under "OTHER EXPERIENCE" that line names
    the job as well.  A project may be dated the same way, so a title that ends in
    another section's word has to open with something else, as in "SENIOR
    CONSULTANT - SAP PROJECTS".
    """
    head, dates = _split_dates(following)
    if parse_date_range(dates or "") is None or _normalise(text) in _CV_HEADERS:
        return False
    key = _section_key(text)
    if key is None:
        return True
    opening = re.split(r",|\s[-–—]\s", text)[0]
    return len(_split_role(head)) < 2 and (
        key == "experience" or (opening != text and _section_key(opening) is None)
    )


def _names_employer_only(title: str, line: CvLine, following: CvLine) -> bool:
    """Whether the dated line under a job title is its employer, not another job.

    "ACME CONSULTING" above "Data Analyst" has the same shape, so the words decide,
    and only under a title in bold with the next line plain: two lines set alike are
    two entries.
    """
    head, dates = _split_dates(following.text)
    return (
        bool(line.lead) and not line.tail and not following.lead and not following.is_bullet
        and parse_date_range(dates or "") is not None
        and len(_split_role(head)) == 1
        and bool(_ROLE_RE.search(title))
        and not _ROLE_RE.search(head)
    )


def _build_sections(lines: list[CvLine], doc: ParsedDocument) -> None:
    section = "summary"
    recognised: list[str] = []
    entry: dict[str, Any] | None = None
    bullets: list[str] = []
    prose: list[str] = []
    unknown_title: str | None = None
    # When a section sets its titles in bold, which its first entry shows, a plain
    # line without a date is text about the entry above it, not a new entry.
    styled = False
    # A few bold words in the first entry are weaker proof than a title all in
    # bold: "**AWS** Practitioner" can stand above a plain "Scrum Master".
    partly = False

    def continues(line: CvLine) -> bool:
        """Whether a line belongs to the entry above; the layout is all there is to tell."""
        if entry is None or line.is_bullet:
            return entry is not None
        if not styled or line.lead or _split_dates(line.text)[1] is not None:
            return False
        reads_as_text = line.text.endswith((".", ";", ":", "!", "?")) or len(line.text) > 80
        return section == "experience" or not partly or reads_as_text

    def close_entry() -> None:
        nonlocal entry, bullets
        if entry is not None:
            body = "\n".join(bullets).strip()
            if "school" in entry:
                entry["description"] = body or None
            elif "detail" in entry:
                entry["detail"] = ((entry.get("detail") or "") + "\n" + body).strip() or None
            else:
                entry["description"] = body or None
        entry, bullets = None, []

    def close_section() -> None:
        nonlocal prose, unknown_title
        close_entry()
        if prose:
            if section == "summary":
                _flush_prose(prose, doc.sections, "summary")
            elif section == "other" and unknown_title:
                doc.sections["other"][unknown_title] = "\n".join(prose).strip()
            prose = []
        unknown_title = None

    title_above = False     # the entry is a title whose employer and dates come next
    for line, following in zip(lines, [*lines[1:], None], strict=True):
        if entry is None:
            styled, partly = bool(line.lead), bool(line.lead and line.tail)
        if line.is_heading and not (
            section == "experience"
            and following is not None
            and not following.is_heading
            and _is_job_title(line.text, following.text)
        ):
            close_section()
            key = _section_key(line.text)
            if key is None:
                section, unknown_title = "other", line.text.strip()
            else:
                section = key
                recognised.append(key)
            continue

        if section == "summary":
            prose.append(line.text)
            doc.confidence("summary", 0.9)
            continue

        if section == "experience":
            if line.is_bullet or continues(line):
                bullets.append(line.text)
            elif title_above and entry is not None:
                employer = _read_experience_entry(line)
                entry.update({**employer, "company": employer["title"], "title": entry["title"]})
            else:
                close_entry()
                entry = _read_experience_entry(line)
                doc.sections["experience"].append(entry)
            title_above = (
                following is not None
                and not bullets
                and not (entry["company"] or entry["duration_raw"])
                and _names_employer_only(entry["title"], line, following)
            )
            continue

        if section == "education":
            # A bullet, or a sentence, continues the study above it; anything
            # else starts a new one.
            if entry is not None and (continues(line) or line.text.endswith((".", ";"))):
                bullets.append(line.text)
            else:
                close_entry()
                entry = _read_education_entry(line)
                doc.sections["education"].append(entry)
            continue

        if section == "top_skills":
            _read_skill_line(line, doc)
            continue

        if section == "languages":
            _read_language_line(line, doc)
            continue

        if section == "interests":
            doc.sections["interests"].append(line.text)
            continue

        if section in _ENTRY_LIST_KEYS:
            if continues(line):
                bullets.append(line.text)
            else:
                close_entry()
                head, dates = _split_dates(line.text)
                parts = _split_fields(head)
                rng = parse_date_range(dates) if dates else None
                entry = {
                    "title": parts[0] if parts else head,
                    "detail": " · ".join(parts[1:]) or None,
                    "start": rng.start if rng else None,
                    "end": rng.end if rng else None,
                }
                doc.sections[section].append(entry)
            continue

        prose.append(line.text)

    close_section()
    if not recognised:
        # No heading was recognised at all: hand the whole document to the LLM.
        doc.unsegmented["whole document"] = "\n".join(ln.text for ln in lines)

    for i, _ in enumerate(doc.sections["experience"]):
        doc.confidence(f"experience.{i}.company", 0.85)
        doc.confidence(f"experience.{i}.title", 0.88)
        doc.confidence(f"experience.{i}.dates", 0.8)
    for i, _ in enumerate(doc.sections["education"]):
        doc.confidence(f"education.{i}.school", 0.85)


def _read_skill_line(line: CvLine, doc: ParsedDocument) -> None:
    """A CV skills line is either one skill, or a category and its members."""
    text = line.text
    categorised = bool(line.lead and line.tail)
    body = line.tail if categorised else text
    if categorised and _LANGUAGE_LEAD_RE.match(line.lead) and _SPOKEN_RE.search(body):
        # "Languages: Python, SQL, English" mixes the two kinds.
        items = _split_outside_parens(body)
        spoken = [i for i in items if _SPOKEN_RE.search(i) or re.search(r"\b[ABC][12]\b", i)]
        for item in spoken:
            _read_language_line(CvLine(text=item), doc)
        body = ", ".join(i for i in items if i not in spoken)
    if categorised and _LEARNING_RE.fullmatch(line.lead.strip(" :")):
        doc.sections["other"].setdefault("learning", []).append(body)
        return
    # A bullet written as a sentence is an "area of focus", not a skill label;
    # splitting it on commas would manufacture labels nothing can normalise.
    if not categorised and len(body.split()) >= 7 and body.rstrip().endswith("."):
        doc.sections["other"].setdefault("areas_of_focus", [])
        doc.sections["other"]["areas_of_focus"].append(text)
        return
    for chunk in _split_outside_parens(body):
        label = chunk.strip(" .;")
        if 1 < len(label) <= 80:
            doc.sections["top_skills"].append(label)
    idx = len(doc.sections["top_skills"]) - 1
    if idx >= 0:
        doc.confidence(f"top_skills.{idx}", 0.8)


def _split_outside_parens(text: str) -> list[str]:
    """Split a skills line on separators, keeping bracketed lists intact."""
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    for ch in text:
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth = max(0, depth - 1)
        if depth == 0 and ch in ",;•":
            parts.append("".join(buf))
            buf = []
            continue
        buf.append(ch)
    parts.append("".join(buf))
    out: list[str] = []
    for part in parts:
        out.extend(p for p in re.split(r"\s{2,}", part) if p.strip())
    return out


def _level(text: str) -> str:
    """``native`` in lower case, a CEFR level ("C1") in capitals."""
    text = text.strip()
    return text.upper() if len(text) == 2 else text.lower()


_LANGUAGE_LEVEL_RE = re.compile(
    r"([A-Za-zÀ-ſ]{3,20})\s*[:(]?\s*"
    r"(native|bilingual|fluent|full professional|professional|working|"
    r"elementary|basic|beginner|intermediate|advanced|mother tongue|"
    r"moedertaal|courant|maternelle|[abc][12])\b\)?",
    re.IGNORECASE,
)


def _read_language_line(line: CvLine, doc: ParsedDocument) -> None:
    text = line.text
    found = doc.sections["languages"]
    if _LANGUAGE_LEVEL_RE.search(text):
        # One space, or a level set in its own column is cut from its language.
        for item in _split_outside_parens(re.sub(r"\s+", " ", text)):
            pairs = _LANGUAGE_LEVEL_RE.findall(item)
            found += [
                {"language": language.title(), "proficiency": _level(proficiency)}
                for language, proficiency in pairs
            ]
            # Beside a level, only a language name is a language: "C1, spoken daily".
            found += [
                {"language": name.group(0).title(), "proficiency": None}
                for name in _SPOKEN_RE.finditer(_LANGUAGE_LEVEL_RE.sub(" ", item))
            ]
        doc.confidence(f"languages.{len(found) - 1}.language", 0.85)
        return
    for chunk in re.split(r"[,;/]|\s{2,}", text):
        label = chunk.strip(" .;")
        if 2 < len(label) <= 30:
            doc.sections["languages"].append({"language": label, "proficiency": None})


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def parse_cv(cv_path: str | Path) -> ParsedDocument:
    """Parse a DOCX or PDF CV into the FR-102 profile schema (FR-103)."""
    path = Path(cv_path)
    doc = ParsedDocument(source="cv", sections=empty_profile())
    suffix = path.suffix.lower()
    if suffix == ".docx":
        lines, header_block = _docx_lines(path)
        doc.raw_text = "\n".join(header_block + [ln.text for ln in lines])
        doc.photo = extract_docx_photo(path)
    elif suffix == ".pdf":
        lines, header_block, raw = _pdf_lines(path)
        doc.raw_text = raw
        doc.photo = extract_photo(path)
    elif suffix in {".doc", ".rtf", ".odt"}:
        raise ValueError(
            f"{suffix} is not supported; export the CV as .docx or .pdf and upload it again."
        )
    else:
        raise ValueError(f"Unsupported CV format {suffix!r}: upload a .pdf or .docx file.")

    _read_contact(header_block, doc)
    _build_sections(lines, doc)
    if not doc.sections["experience"]:
        doc.warnings.append("No experience entries were recognised in the CV.")
        doc.unsegmented["whole document"] = doc.raw_text
    return doc


def save_photo(photo: bytes, seeker_id: str, uploads_dir: Path) -> str:
    """Write the portrait to ``data/uploads/<seeker>/photo.jpg`` (FR-103).

    The apply phase reads it back from ``profile_version.photo_path``, so the
    file name is stable and the extension follows the actual bytes.
    """
    ext = ".jpg"
    if photo[:8] == b"\x89PNG\r\n\x1a\n":
        ext = ".png"
    elif photo[:6] in (b"GIF87a", b"GIF89a"):
        ext = ".gif"
    target_dir = uploads_dir / seeker_id
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"photo{ext}"
    target.write_bytes(photo)
    return str(target)
