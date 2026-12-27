"""Tailored CV generation (FR-321, FR-322, FR-106, CR-405, RK-03).

The generator runs in three steps, and the order is the grounding guarantee:

1. **Assemble the base document** from the job seeker's own profile version,
   with the FR-106 do-not-disclose paths applied.  Nothing else may enter the
   ``CvDocument`` after this point: employers, job titles, dates, schools,
   degrees and skill labels are copied from the profile and are never taken
   from a model response.
2. **Tailor it** for the opportunity.  The model receives the *already
   filtered* base document - so a suppressed field cannot reach the provider
   (CR-410) - plus the opportunity text as untrusted data (NFR-205), and
   returns a selection, an ordering and rephrased bullets.
3. **Apply the tailoring** field by field.  When the profile is already in the
   language of the CV, its own sentences are kept and only the selection and the
   ordering are taken.  Otherwise only ``headline``, ``summary``, experience
   ``bullets`` and the skill and project *ordering* are taken from the response.
   An experience index the model invents is dropped, and a skill the profile
   does not list is discarded rather than added.

What survives step 3 is still model prose, so ``documents.consistency`` checks
every claim in it against the profile before the package may be dispatched
(FR-322, RK-03).

With no LLM configured, or with the campaign's token budget exhausted, the base
document is what ships: fewer words, the same facts, nothing invented
(NFR-104, CR-405).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dreamjob.adapters.vacancy_source import detect_language
from dreamjob.db.connection import utcnow
from dreamjob.documents._llm import complete_json
from dreamjob.documents.pdf_builder import DocumentMeta, meta_from_inputs, normalise_language
from dreamjob.documents.templates import (
    DEFAULT_TEMPLATE,
    MAX_BULLETS,
    CvContact,
    CvDocument,
    CvEducation,
    CvEntry,
    CvExperience,
    CvLanguage,
    CvTarget,
    available,
    render,
)
from dreamjob.llm.client import BudgetExhausted, LLMClient, LLMError, flag_path
from dreamjob.pipeline.enrichment import load_prompt
from dreamjob.pipeline.skills import normalise_skill

log = logging.getLogger(__name__)

PROMPT_NAME = "tailored_cv"
MAX_SKILLS = 24
ENOUGH_SKILLS = 12
#: What the model reads of a project: enough to rank it, not the whole text.
PROJECT_EXCERPT_CHARS = 280
#: A paragraph longer than this is printed as one bullet per sentence.
MAX_BULLET_CHARS = 320
MAX_SUMMARY_CHARS = 1200
MAX_HEADLINE_CHARS = 120

_BULLET_PREFIX = re.compile(r"^\s*[-*•–—▪·]+\s*")
#: A pointer into the layout of the CV that was uploaded, not of this one.
#: Its bracket goes only when nothing else is in it, and "see page 4 of the
#: report" is part of the sentence.
_POINTER = r"(?:see|voir|zie|siehe) (?:page|pagina|Seite) \d+"
#: Each look-behind starts a run of spaces once, or a long run costs its square.
_PAGE_POINTER = re.compile(
    rf"(?<!\s)\s*\(\s*{_POINTER}\s*\)|(?<![\s:,;])[\s:,;]*\b{_POINTER}(?=\s*(?:[.,;:)]|$))", re.I
)
#: Shortened words a name, a figure or an example follows, in the five languages:
#: their full stop ends no sentence.
_SHORTENED = (
    "Dr", "dr", "Mr", "Mrs", "Ms", "Prof", "prof", "St", "M", "MM", "Mme", "Mlle",
    "Dhr", "dhr", "Mevr", "mevr", "Mw", "mw", "Ir", "ir", "Ing", "ing", "Drs", "drs",
    "Sr", "Sra", "Dra", "Hr", "Fr", "Dipl", "e.g", "i.e", "z.B", "z. B", "p.ex", "p. ex",
    "bijv", "bzw", "vs", "ca",
)
_SENTENCE_SPLIT = re.compile(
    r"(?<=[.!?])" + "".join(rf"(?<!\b{re.escape(word)}\.)" for word in _SHORTENED)
    + r"\s+(?=[A-ZÀ-ÖØ-Þ0-9])"
)


# ---------------------------------------------------------------------------
# FR-106: do-not-disclose
# ---------------------------------------------------------------------------


class Disclosure:
    """Field paths the job seeker marked 'do not disclose' (FR-106).

    Paths are dotted paths into ``profile_version.sections``.  A blocked
    container blocks everything under it, so flagging ``contact`` removes the
    whole contact block rather than only a field literally named ``contact``.
    A path without a list position ("projects.detail") covers every item.
    """

    def __init__(self, paths: set[str] | None = None):
        self.paths = {flag_path(str(p)) for p in (paths or set()) if str(p).strip()}

    def blocked(self, path: str) -> bool:
        candidate = flag_path(path)
        every_item = re.sub(r"\.\d+(?=\.|$)", "", candidate)
        return any(
            f"{spelling}.".startswith(f"{blocked}.")
            for blocked in self.paths
            for spelling in (candidate, every_item)
        )

    def photo_blocked(self) -> bool:
        return any(
            self.blocked(key)
            for key in ("photo", "photo_path", "contact.photo", "profile.photo", "picture")
        )

    def filter_text(self, path: str, value: Any) -> str | None:
        if value is None or self.blocked(path):
            return None
        text = str(value).strip()
        return text or None

    def redact(self, sections: dict | None) -> dict:
        """A copy of ``sections`` with every blocked path removed.

        FR-106 is absolute: a flagged field must not reach an external model
        either, not just the rendered document.  The CV generator filtered the
        document it built but the motivation prompt and the consistency judge
        sent the raw sections, so a flagged phone or photo path left the
        building on every generation.
        """
        def walk(node: Any, prefix: str) -> Any:
            if isinstance(node, dict):
                out: dict[str, Any] = {}
                for key, value in node.items():
                    path = f"{prefix}.{key}" if prefix else str(key)
                    if self.blocked(path):
                        continue
                    out[key] = walk(value, path)
                return out
            if isinstance(node, list):
                return [
                    walk(item, f"{prefix}.{index}")
                    for index, item in enumerate(node)
                    if not self.blocked(f"{prefix}.{index}")
                ]
            return node

        return walk(sections or {}, "")


def open_profile(inputs: dict[str, Any]) -> tuple[dict[str, Any], list[dict]]:
    """The profile sections and the normalised skills, without what FR-106 withholds.

    The normalised skills are made from the stated ones, so a flagged skill would
    come back through them, under its own name or the taxonomy's.
    """
    stated = (inputs.get("profile_version") or {}).get("sections") or {}
    sections = Disclosure(set(inputs.get("do_not_disclose") or set())).redact(stated)
    rows = inputs.get("skills") or []
    withheld = set(_labels(stated)) - set(_labels(sections))
    if withheld:
        names = {label.lower() for label in withheld}
        names |= {m.normalised_label.lower() for m in map(normalise_skill, withheld) if m}
        rows = [
            row for row in rows
            if not names & {
                str(row.get(key) or "").strip().lower()
                for key in ("normalised_label", "raw_label")
            }
        ]
    return sections, rows


# ---------------------------------------------------------------------------
# Result
# ---------------------------------------------------------------------------


@dataclass
class CvResult:
    document: CvDocument
    template: str
    docx_path: str
    pdf_path: str
    tailored_by_llm: bool = False
    notes: list[str] = field(default_factory=list)
    shortened_positions: list[str] = field(default_factory=list)
    #: Projects and lines of the document that two pages had no room for.
    left_out: list[str] = field(default_factory=list)
    #: Pages of the PDF; more than ``MAX_PAGES`` when no further cut could help.
    pages: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "template": self.template,
            "cv_docx_path": self.docx_path,
            "cv_pdf_path": self.pdf_path,
            "tailored_by_llm": self.tailored_by_llm,
            "notes": self.notes,
            "shortened_positions": self.shortened_positions,
            "left_out": self.left_out,
            "pages": self.pages,
        }


def templates() -> list[dict[str, str]]:
    """The configurable template set offered in the UI (FR-322)."""
    return [
        {"key": t.key, "display_name": t.display_name, "description": t.description}
        for t in available()
    ]


# ---------------------------------------------------------------------------
# Step 1: the base document, straight from the profile
# ---------------------------------------------------------------------------


def build_base_document(
    inputs: dict[str, Any],
    *,
    language: str,
    accent: str = "#1f5f8b",
    meta: DocumentMeta | None = None,
) -> CvDocument:
    """The profile, filtered for FR-106 and shaped for a template.  No model."""
    language = normalise_language(language)
    disclosure = Disclosure(set(inputs.get("do_not_disclose") or set()))
    version = inputs.get("profile_version") or {}
    # Redacted once, here: a field a section builder starts to read is covered too.
    sections, skill_rows = open_profile(inputs)
    seeker = inputs.get("seeker") or {}
    opportunity = inputs.get("opportunity") or {}
    company = inputs.get("company") or {}

    document = CvDocument(
        language=language,
        contact=_contact(sections, seeker, disclosure),
        summary=_summary(sections, inputs, disclosure),
        experience=_experience(sections),
        education=_education(sections),
        skills=_skills(sections, skill_rows),
        languages=_languages(sections),
        photo_path=_photo(version, disclosure),
        accent=accent,
        target=CvTarget(
            company_name=str(company.get("name") or opportunity.get("company_name") or ""),
            role_title=str(opportunity.get("title") or ""),
            speculative=str(opportunity.get("kind") or "") == "speculative",
        ),
        meta=meta
        or meta_from_inputs(
            inputs,
            title="Curriculum vitae",
            subtitle=str(opportunity.get("title") or ""),
            language=language,
            generated_at=utcnow(),
            seeker_only=False,
        ),
    )
    for key in ("certifications", "publications", "projects", "honors", "volunteering",
                "courses"):
        setattr(document, key, _entries(sections, key))
    _rank_for_opportunity(document, inputs)
    return document


def _rank_for_opportunity(document: CvDocument, inputs: dict[str, Any]) -> None:
    """Put the skills and projects this opening asks for first.

    Counted, not judged: the words a skill or a project shares with the opening,
    those of its title and skill lists counting three times.  The order decides
    what survives the cut to two pages, so it has to exist without a model.
    """
    # Imported here: ``motivation`` imports ``Disclosure`` from this module.
    from dreamjob.documents.motivation import _terms  # noqa: PLC0415

    opportunity = inputs.get("opportunity") or {}
    vacancy = inputs.get("vacancy") or {}
    listed = [
        str(label).strip()
        for key in ("required_skills", "desirable_skills")
        for label in (opportunity.get(key) or vacancy.get(key) or [])
    ]
    names = {label.casefold() for label in listed}
    asked = _terms(" ".join([str(opportunity.get("title") or ""), *listed]))
    mentioned = _terms(str(opportunity.get("description") or vacancy.get("description") or ""))

    def relevance(text: str) -> float:
        """Shared words, set against the length so a long text does not win by size."""
        words = _terms(text)
        score = 3 * len(words & asked) + len(words & (mentioned - asked))
        return score / len(words) ** 0.5 if words else 0.0

    def skill_relevance(label: str) -> tuple[bool, float]:
        """By name first: "R" and "C#" are too short to be counted as words."""
        return label.split(" (")[0].casefold() in names, relevance(label)

    # Both sorts are stable, so ties keep the profile's own order.
    document.skills = sorted(document.skills, key=skill_relevance, reverse=True)[:MAX_SKILLS]
    document.projects.sort(
        key=lambda p: relevance(f"{p.title} {p.detail or ''}"), reverse=True
    )


def _website_urls(entries: Any) -> list[str]:
    """The address of each site, as the header line prints it.

    Every producer of ``contact.websites`` writes ``{"url": ..., "label": ...}``:
    ``linkedin_pdf``, ``cv_parser`` and the ``profile_intake`` merge all read
    ``w["url"]``.  Taking ``str(w)`` of one of those puts a Python dict
    repr - ``{'url': '...', 'label': 'LinkedIn'}`` - in the contact line of the
    CV that gets attached and sent, which is what it did before this.  A bare
    string is still accepted, because an edited profile may hold one.
    """
    out: list[str] = []
    for entry in entries or []:
        url = str(entry.get("url") or "") if isinstance(entry, Mapping) else str(entry)
        url = url.strip()
        if url and url not in out:
            out.append(url)
    return out


def _contact(sections: dict, seeker: dict, disclosure: Disclosure) -> CvContact:
    block = sections.get("contact") or {}
    if disclosure.blocked("contact"):
        return CvContact(name=str(seeker.get("display_name") or ""))
    websites = (
        [] if disclosure.blocked("contact.websites") else _website_urls(block.get("websites"))
    )
    return CvContact(
        name=disclosure.filter_text("contact.name", block.get("name"))
        or str(seeker.get("display_name") or ""),
        headline=disclosure.filter_text("contact.headline", block.get("headline")) or "",
        email=disclosure.filter_text("contact.email", block.get("email"))
        or (None if disclosure.blocked("contact.email") else seeker.get("email")),
        phone=disclosure.filter_text("contact.phone", block.get("phone")),
        location=disclosure.filter_text("contact.location", block.get("location")),
        linkedin_url=disclosure.filter_text("contact.linkedin_url", block.get("linkedin_url")),
        websites=websites,
    )


def _summary(sections: dict, inputs: dict, disclosure: Disclosure) -> str | None:
    if disclosure.blocked("summary"):
        # FR-106 is a decision about the summary, and the composite narrative is
        # derived from the same profile: substituting it shipped the suppressed
        # content anyway.  The narrative is still used when the summary is not
        # blocked and the section is simply empty.
        return None
    text = str(sections.get("summary") or "").strip()
    if text:
        return _clip(text, MAX_SUMMARY_CHARS)
    # The composite narrative is the job seeker's own, reviewed text (FR-125).
    narrative = (inputs.get("composite") or {}).get("narrative")
    return _clip(str(narrative), MAX_SUMMARY_CHARS) if narrative else None


def _clip(text: str, limit: int) -> str:
    """At most ``limit`` characters, ending on a whole sentence, or else a whole word."""
    text = text.strip()
    if len(text) <= limit:
        return text
    ends = [m.start() for m in _SENTENCE_SPLIT.finditer(text) if m.start() <= limit]
    return text[: ends[-1]] if ends else text[: limit + 1].rsplit(None, 1)[0][:limit]


def split_bullets(text: str | None) -> list[str]:
    """Turn a free-text position description into bullets without losing a word.

    How many fit is known only once the page is laid out, so the two-page cut
    removes them, and says which.
    """
    if not text:
        return []
    lines = [
        _BULLET_PREFIX.sub("", _PAGE_POINTER.sub("", line)).strip()
        for line in str(text).splitlines()
        if line.strip()
    ]
    single = len(lines) <= 1
    return [
        piece.strip()
        for line in lines
        for piece in (
            _SENTENCE_SPLIT.split(line) if single or len(line) > MAX_BULLET_CHARS else [line]
        )
        if len(piece.strip()) > 2
    ]


def _text(value: Any) -> str | None:
    return (str(value).strip() or None) if value is not None else None


def _experience(sections: dict) -> list[CvExperience]:
    out: list[CvExperience] = []
    for entry in sections.get("experience") or []:
        company = _text(entry.get("company")) or ""
        title = _text(entry.get("title")) or ""
        if not company and not title:
            continue
        out.append(
            CvExperience(
                company=company,
                title=title,
                start=_text(entry.get("start")),
                end=_text(entry.get("end")),
                current=bool(entry.get("current")),
                location=_text(entry.get("location")),
                bullets=split_bullets(_text(entry.get("description"))),
            )
        )
    return out


def _education(sections: dict) -> list[CvEducation]:
    return [
        CvEducation(
            school=school,
            degree=_text(entry.get("degree")),
            field_of_study=_text(entry.get("field")),
            start_year=_text(entry.get("start_year")),
            end_year=_text(entry.get("end_year")),
            detail=_text(entry.get("description")),
        )
        for entry in sections.get("education") or []
        if (school := _text(entry.get("school")))
    ]


def _labels(sections: dict) -> list[str]:
    """The skills the profile states, as it words them."""
    return [str(s).strip() for s in (sections.get("top_skills") or []) if str(s).strip()]


def _skills(sections: dict, skill_rows: list[dict]) -> list[str]:
    labels = _labels(sections)
    if len(labels) < ENOUGH_SKILLS:
        # FR-107 normalised skills, strongest first (the repository already orders).
        # Some are inferred from prose, so a CV with a full list of its own keeps it.
        labels += [
            str(row.get("normalised_label") or row.get("raw_label") or "").strip()
            for row in skill_rows
        ]
    seen: set[str] = set()
    out: list[str] = []
    for label in labels:
        key = label.lower()
        if label and key not in seen:
            seen.add(key)
            out.append(label)
    return out


def _languages(sections: dict) -> list[CvLanguage]:
    out: list[CvLanguage] = []
    for entry in sections.get("languages") or []:
        if isinstance(entry, str):
            out.append(CvLanguage(entry.strip()))
        elif isinstance(entry, dict):
            name = str(entry.get("language") or entry.get("name") or "").strip()
            if name:
                # The parsers write ``proficiency``; an edited profile may hold ``level``.
                level = str(entry.get("level") or entry.get("proficiency") or "").strip()
                out.append(CvLanguage(name, level or None))
    return out


def _entries(sections: dict, key: str) -> list[CvEntry]:
    out: list[CvEntry] = []
    for entry in sections.get(key) or []:
        if isinstance(entry, str):
            title = entry.strip()
            detail, date = None, None
        else:
            title = str(entry.get("title") or "").strip()
            detail = _text(entry.get("detail"))
            date = entry.get("start") or entry.get("end") or entry.get("date")
        if title:
            out.append(CvEntry(title=title, detail=detail, date=str(date) if date else None))
    return out


def _photo(version: dict, disclosure: Disclosure) -> str | None:
    """FR-106: the photograph is one of the fields most often suppressed."""
    if disclosure.photo_blocked():
        return None
    path = version.get("photo_path")
    if not path:
        return None
    return str(path) if Path(str(path)).is_file() else None


# ---------------------------------------------------------------------------
# Step 2: tailoring (FR-321, NFR-205)
# ---------------------------------------------------------------------------


def _payload(document: CvDocument) -> dict[str, Any]:
    """What the model is allowed to see: the base document, nothing more."""
    return {
        "headline": document.contact.headline,
        "summary": document.summary,
        "experience": [
            {
                "index": index,
                "company": job.company,
                "title": job.title,
                "period": job.period(document.language),
                "location": job.location,
                "description": job.bullets,
            }
            for index, job in enumerate(document.experience)
        ],
        "education": [
            {"school": e.school, "degree": e.line(), "period": e.period(document.language)}
            for e in document.education
        ],
        "skills": document.skills,
        "languages": [entry.line() for entry in document.languages],
        "certifications": [e.title for e in document.certifications],
        "publications": [e.title for e in document.publications],
        "projects": [
            {"index": index, "title": e.title, "about": (e.detail or "")[:PROJECT_EXCERPT_CHARS]}
            for index, e in enumerate(document.projects)
        ],
    }


def tailor(
    document: CvDocument,
    inputs: dict[str, Any],
    llm: LLMClient,
    *,
    instructions: str | None = None,
) -> dict[str, Any]:
    """Ask the model for a selection and a rephrasing.  Raises on LLM failure."""
    import json  # noqa: PLC0415 - only needed on the LLM path

    opportunity = inputs.get("opportunity") or {}
    vacancy = inputs.get("vacancy") or {}
    company = inputs.get("company") or {}
    speculative = str(opportunity.get("kind") or "") == "speculative"

    prompt = load_prompt(PROMPT_NAME)
    system, user = prompt.render(
        language=document.language,
        role_title=opportunity.get("title") or "",
        company_name=company.get("name") or opportunity.get("company_name") or "",
        speculative_note=(
            ", a speculative opening that has not been advertised" if speculative else ""
        ),
        profile_json=json.dumps(_payload(document), ensure_ascii=False, indent=1),
    )
    if instructions:
        user += (
            "\n\nThe job seeker asked for this revision, and it takes precedence over "
            "style guidance above but never over the grounding rules:\n"
            + str(instructions)[:2000]
        )

    opening_text = "\n\n".join(
        str(part)
        for part in (
            opportunity.get("title"),
            opportunity.get("description") or vacancy.get("description"),
            opportunity.get("speculative_rationale"),
            _join(vacancy.get("required_skills")),
            _join(vacancy.get("desirable_skills")),
        )
        if part
    )
    return complete_json(
        llm,
        "generate.cv",
        system,
        user,
        untrusted={"opportunity": opening_text},
        entity_type="opportunity",
        entity_id=opportunity.get("id"),
        prompt_template=prompt.name,
        prompt_version=prompt.version,
        schema_hint=(
            '{"headline": str, "summary": str, "experience": '
            '[{"index": int, "include": bool, "bullets": [str]}], '
            '"projects": [int], "skills": [str], "notes": [str]}'
        ),
    )


def _join(value: Any) -> str:
    if isinstance(value, list):
        return ", ".join(str(v) for v in value if v)
    return str(value or "")


# ---------------------------------------------------------------------------
# Step 3: apply, field by field
# ---------------------------------------------------------------------------


def _keeps_own_words(document: CvDocument, instructions: str | None) -> bool:
    """Whether the job seeker's sentences go in the CV as they wrote them.

    A rewrite is for a CV in another language than the profile, or for a revision
    they asked for.  Otherwise it only adds risk: the claims it bends ("Azure" and
    "CI/CD" into "CI/CD on Azure") are made of true words, so no check stops them.
    """
    written = [
        document.contact.headline,
        document.summary or "",
        *(b for job in document.experience for b in job.bullets),
    ]
    # Text too short to recognise counts as another language, not as English.
    return (
        not instructions
        and detect_language(" ".join(written), default="") == document.language
    )


def apply_tailoring(
    document: CvDocument,
    tailoring: dict[str, Any],
    *,
    own_words: bool = False,
    revision: bool = False,
) -> tuple[CvDocument, list[str], list[str]]:
    """Merge a model response into the base document.  Facts are never taken.

    ``own_words`` keeps the headline, the summary and the bullets of the profile
    where it has them, and takes only what the model selected and ordered.  Older
    positions keep their text too: the two-page cut removes it when room is short.
    The skills it does not name follow the ones it does, except in a ``revision``,
    where leaving one out may be what the job seeker asked for.
    """
    if not isinstance(tailoring, Mapping):
        # A model that answers with a bare list - the JSON is valid, the shape
        # is not - used to raise AttributeError here, which is not in the tuple
        # :func:`generate_cv` degrades on, so one bad answer failed the whole
        # package instead of producing the untailored CV (NFR-104).
        raise ValueError(
            f"the tailoring response is a {type(tailoring).__name__}, not an object"
        )
    notes = [str(n).strip() for n in (tailoring.get("notes") or []) if str(n).strip()]
    shortened: list[str] = []

    headline = str(tailoring.get("headline") or "").strip()
    if headline and not (own_words and document.contact.headline):
        document.contact.headline = _clip(headline, MAX_HEADLINE_CHARS)
    summary = str(tailoring.get("summary") or "").strip()
    if summary and not (own_words and document.summary):
        document.summary = _clip(summary, MAX_SUMMARY_CHARS)

    by_index: dict[int, dict] = {}
    for entry in tailoring.get("experience") or []:
        if not isinstance(entry, dict):
            continue
        try:
            index = int(entry.get("index"))
        except (TypeError, ValueError):
            continue
        if 0 <= index < len(document.experience):
            by_index[index] = entry
        else:
            notes.append(f"Ignored a tailored position with no profile equivalent (index {index}).")

    kept: list[CvExperience] = []
    for index, job in enumerate(document.experience):
        entry = by_index.get(index)
        if entry is None:
            kept.append(job)
            continue
        if entry.get("include") is False and index >= 3 and not own_words:
            # Title and dates stay: a hole in the history is worse than a dull line.
            shortened.append(f"{job.title} - {job.company}".strip(" -"))
            job.bullets = []
            kept.append(job)
            continue
        bullets = [
            _BULLET_PREFIX.sub("", str(b)).strip()
            for b in (entry.get("bullets") or [])
            if str(b).strip()
        ]
        if not (own_words and job.bullets):
            job.bullets = bullets[:MAX_BULLETS] or job.bullets
        kept.append(job)
    document.experience = kept

    # A skill the model returns must already be in the profile (FR-107, CR-405).
    # "Python" and "pandas" both name "Python (pandas, scikit-learn)"; a skill
    # listed under its own name wins over one found in another's bracket.
    profile_skills = {
        tool.strip().lower(): s
        for s in reversed(document.skills)
        for tool in re.split(r"[,/()]", s.partition("(")[2])
        if tool.strip()
    }
    profile_skills |= {s.split("(")[0].strip().lower(): s for s in reversed(document.skills)}
    profile_skills |= {s.lower(): s for s in document.skills}
    ordered: list[str] = []
    for skill in tailoring.get("skills") or []:
        match = profile_skills.get(str(skill).strip().lower())
        if match:
            ordered += [match] if match not in ordered else []
        elif str(skill).strip():
            notes.append(f"Dropped '{str(skill).strip()}': not a skill the profile lists.")
    if ordered:
        rest = [] if revision else [s for s in document.skills if s not in ordered]
        document.skills = (ordered + rest)[:MAX_SKILLS]

    # Only the order is taken; the text of a project stays the job seeker's own.
    chosen: list[int] = []
    for value in tailoring.get("projects") or []:
        if isinstance(value, int) and 0 <= value < len(document.projects) and value not in chosen:
            chosen.append(value)
    others = [index for index in range(len(document.projects)) if index not in chosen]
    document.projects = [document.projects[index] for index in chosen + others]

    return document, notes, shortened


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def generate_cv(
    inputs: dict[str, Any],
    *,
    output_dir: Path | str,
    language: str | None = None,
    template: str | None = None,
    llm: LLMClient | None = None,
    instructions: str | None = None,
    basename: str = "cv",
    meta: DocumentMeta | None = None,
) -> CvResult:
    """Produce the tailored CV in DOCX and PDF (FR-321(a), FR-322)."""
    opportunity = inputs.get("opportunity") or {}
    seeker = inputs.get("seeker") or {}
    content_language = normalise_language(
        language or opportunity.get("language") or seeker.get("locale")
    )
    document = build_base_document(inputs, language=content_language, meta=meta)

    notes: list[str] = []
    shortened: list[str] = []
    tailored = False
    if llm is not None:
        try:
            document, notes, shortened = apply_tailoring(
                document,
                tailor(document, inputs, llm, instructions=instructions),
                own_words=_keeps_own_words(document, instructions),
                revision=bool(instructions),
            )
            tailored = True
        except BudgetExhausted:
            # NFR-104: the untailored CV is a worse CV, not a failed run.
            notes.append("Token budget exhausted; the CV is the profile without tailoring.")
        except (LLMError, ValueError, KeyError, TypeError) as exc:
            log.warning("CV tailoring failed for opportunity %s: %s", opportunity.get("id"), exc)
            notes.append(f"Tailoring unavailable ({exc.__class__.__name__}); untailored CV.")

    directory = Path(output_dir)
    template_key = template or DEFAULT_TEMPLATE
    rendered = render(
        document,
        template_key,
        directory / f"{basename}.docx",
        directory / f"{basename}.pdf",
    )
    return CvResult(
        document=document,
        template=rendered["template"],
        docx_path=rendered["docx_path"],
        pdf_path=rendered["pdf_path"],
        tailored_by_llm=tailored,
        notes=notes,
        shortened_positions=shortened,
        left_out=rendered["left_out"],
        pages=rendered["pages"],
    )
