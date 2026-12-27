"""Generated application documents (FR-321..331, NFR-206, NFR-302, CR-405, RK-03).

Everything here runs against a throwaway SQLite file with no network and no
LLM: the environment fixture clears the provider key and records no
``llm_transfer`` consent, so every generator takes its deterministic path and
the tests assert on what the system produces when the model is unavailable -
which is also what CR-405 says it must still be safe to send.

The consistency tests work the other way round: they take a correctly generated
document and poison it the way a hallucinating model would, then assert the
validator refuses it.
"""

from __future__ import annotations

import base64
import os
import secrets
from collections.abc import Iterator
from pathlib import Path

import pytest
from dreamjob.config import get_settings
from fastapi import FastAPI
from fastapi.testclient import TestClient

_ENV_KEYS = (
    "DREAMJOB_DATA_DIR", "DREAMJOB_DB_PATH", "DREAMJOB_MASTER_KEY", "DREAMJOB_ENV",
    "DEEPSEEK_API_KEY", "DREAMJOB_LOCAL_LLM_BASE_URL",
)


@pytest.fixture(autouse=True)
def isolated_db(tmp_path: Path) -> Iterator[None]:
    saved = {k: os.environ.get(k) for k in _ENV_KEYS}
    os.environ["DREAMJOB_DATA_DIR"] = str(tmp_path / "data")
    os.environ["DREAMJOB_DB_PATH"] = str(tmp_path / "data" / "test.db")
    os.environ["DREAMJOB_MASTER_KEY"] = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()
    os.environ["DREAMJOB_ENV"] = "development"
    # No provider, so every generator must take its non-LLM path (NFR-104).
    os.environ["DEEPSEEK_API_KEY"] = ""
    os.environ["DREAMJOB_LOCAL_LLM_BASE_URL"] = ""
    get_settings.cache_clear()

    from dreamjob.db.migrator import migrate

    migrate()
    yield

    for key, value in saved.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    get_settings.cache_clear()


# ---------------------------------------------------------------------------
# Fixtures: one job seeker, one company, one vacancy, one speculative opening
# ---------------------------------------------------------------------------

SECTIONS = {
    "contact": {
        "name": "Stephane van der Aa",
        "headline": "Data & AI",
        "email": "you@example.com",
        "phone": "+32 470 11 22 33",
        "location": "Gent",
        "linkedin_url": "linkedin.com/in/svda",
        "websites": [],
    },
    "summary": "Twintig jaar ervaring in data en analytics.",
    "top_skills": ["Python", "SQL"],
    "languages": [{"language": "Nederlands", "level": "moedertaal"}],
    "experience": [
        {
            "company": "Acme N.V.", "title": "Head of Data", "start": "2019-05", "end": None,
            "current": True, "location": "Gent",
            "description": "Team van 12 opgebouwd.\nKosten met 30% verlaagd.",
        },
        {
            "company": "Beta BV", "title": "Lead Data Engineer", "start": "2014-01",
            "end": "2019-04", "location": "Antwerpen",
            "description": "Realtime pijplijn gebouwd.",
        },
    ],
    "education": [
        {"school": "Universiteit Gent", "degree": "MSc", "field": "Informatica",
         "start_year": "2003", "end_year": "2008", "description": None}
    ],
    "certifications": [{"title": "Azure Data Engineer", "start": "2022"}],
}


def _photo(tmp_path: Path) -> str:
    """A real JPEG, so the templates exercise the FR-322 photograph path."""
    from PIL import Image

    path = tmp_path / "photo.jpg"
    Image.new("RGB", (300, 300), (40, 60, 90)).save(path, "JPEG")
    return str(path)


def seed(photo_path: str | None = None) -> dict[str, str]:
    from dreamjob.db.connection import insert_row, to_json, utcnow

    now = utcnow()
    seeker = insert_row(
        "job_seeker",
        {"email": "you@example.com", "display_name": "Stephane van der Aa",
         "locale": "nl", "created_at": now, "updated_at": now},
    )
    version = insert_row(
        "profile_version",
        {"job_seeker_id": seeker, "version": 7, "sections": to_json(SECTIONS),
         "photo_path": photo_path, "source_note": "merged", "created_at": now},
    )
    for skill in ("Python", "SQL", "Databricks", "Teamleiding"):
        insert_row(
            "profile_skill",
            {"job_seeker_id": seeker, "profile_version_id": version, "raw_label": skill,
             "normalised_label": skill, "proficiency": 4},
        )
    directives = insert_row(
        "directive_set", {"job_seeker_id": seeker, "name": "Standaard", "created_at": now}
    )
    campaign = insert_row(
        "campaign",
        {"job_seeker_id": seeker, "directive_set_id": directives, "profile_version_id": version,
         "name": "Najaar", "created_at": now},
    )
    company = insert_row(
        "company",
        {"normalised_name": "zenith analytics", "name": "Zenith Analytics NV", "country": "BE",
         "domain": "zenith.example",
         "business_summary": "Zenith bouwt analytics software voor de zorgsector.",
         "size_fte": 180, "size_band": "100-250", "stage": "scaleup", "trajectory": "growing",
         "values_culture": to_json([{"name": "Ownership"}]),
         "collected_at": now, "refreshed_at": now, "source": "website"},
    )
    for index, (revenue, ebitda, headcount) in enumerate(
        [(8e6, 6e5, 80), (9.5e6, 8e5, 95), (11e6, 9e5, 120), (13.2e6, 1.1e6, 150),
         (15.8e6, 1.4e6, 180)]
    ):
        insert_row(
            "financial_year",
            {"company_id": company, "fiscal_year": 2020 + index, "currency": "EUR",
             "revenue": revenue, "ebitda": ebitda, "headcount_fte": headcount,
             "source": "NBB", "collected_at": now},
        )
    insert_row(
        "financial_analysis",
        {"company_id": company, "years_covered": to_json([2020, 2024]), "revenue_cagr": 0.18,
         "trajectory": "growing", "ability_to_pay": 78, "computed_at": now},
    )
    insert_row(
        "hiring_signal",
        {"company_id": company, "signal_type": "funding", "description": "Serie B",
         "occurred_at": "2026-07-02", "collected_at": now},
    )
    contact = insert_row(
        "contact",
        {"company_id": company, "full_name": "Els Peeters", "role_title": "CTO",
         "email": "els.peeters@zenith.example", "email_validation": "valid",
         "collected_at": now, "confidence": 0.9},
    )
    vacancy = insert_row(
        "vacancy",
        {"company_id": company, "title": "Head of Data",
         "description": "Wij zoeken een Head of Data.",
         "required_skills": to_json(["Python", "Databricks", "Teamleiding"]),
         "desirable_skills": to_json(["dbt"]), "location": "Gent", "language": "nl",
         "collected_at": now},
    )
    opportunity = insert_row(
        "opportunity",
        {"job_seeker_id": seeker, "campaign_id": campaign, "company_id": company,
         "vacancy_id": vacancy, "kind": "vacancy", "title": "Head of Data", "language": "nl",
         "selected": 1, "description": "Wij zoeken een Head of Data.",
         "required_skills": to_json(["Python", "Databricks", "Teamleiding"]),
         "created_at": now, "updated_at": now},
    )
    speculative = insert_row(
        "opportunity",
        {"job_seeker_id": seeker, "campaign_id": campaign, "company_id": company,
         "kind": "speculative", "title": "Director of Data Platform", "language": "nl",
         "selected": 1, "speculative_rationale": "Zenith groeit snel.", "plausibility": 0.62,
         "created_at": now, "updated_at": now},
    )
    return {
        "seeker": seeker, "campaign": campaign, "company": company, "contact": contact,
        "opportunity": opportunity, "speculative": speculative, "profile_version": version,
    }


def _inputs(ids: dict[str, str], key: str = "opportunity") -> dict:
    from dreamjob.db.repositories import applications as repo

    return repo.generation_inputs(ids["seeker"], ids[key])


# ---------------------------------------------------------------------------
# FR-322: templates, formats, languages, photograph
# ---------------------------------------------------------------------------


def test_template_registry_discovers_both_templates() -> None:
    from dreamjob.documents.templates import available, get_template

    keys = [t.key for t in available()]
    assert {"classic", "modern"} <= set(keys)
    assert keys[0] == "classic", "the default template must sort first"
    assert get_template("does-not-exist").TEMPLATE_KEY == "classic"


def test_cv_generation_without_llm(tmp_path: Path) -> None:
    """FR-322: DOCX and PDF, from the profile alone, with the photograph."""
    from docx import Document
    from dreamjob.documents.cv_generator import generate_cv

    ids = seed(photo_path=_photo(tmp_path))
    inputs = _inputs(ids)

    for template in ("classic", "modern"):
        result = generate_cv(
            inputs, output_dir=tmp_path / template, language="nl", template=template
        )
        assert result.template == template
        assert not result.tailored_by_llm
        docx_path, pdf_path = Path(result.docx_path), Path(result.pdf_path)
        assert docx_path.is_file() and pdf_path.is_file()
        assert pdf_path.stat().st_size > 3000

        document = Document(str(docx_path))
        text = "\n".join(p.text for p in document.paragraphs)
        text += "\n".join(
            cell.text for table in document.tables for row in table.rows for cell in row.cells
        )
        assert "Stephane van der Aa" in text
        assert "Acme N.V." in text
        # The CV must carry the photograph the profile holds (FR-322).
        assert any("image" in part.content_type for part in document.part.package.iter_parts())


def test_the_contact_line_prints_the_address_not_the_object() -> None:
    """FR-322: a website the profile holds reaches the CV as its address.

    ``linkedin_pdf``, ``cv_parser`` and the profile merge all write
    ``contact.websites`` as ``{"url": ..., "label": ...}``.  The CV header used
    to take ``str()`` of one of those, which printed a Python dict repr into
    the contact line of the document that gets attached and sent.
    """
    from dreamjob.db.connection import to_json, update_row
    from dreamjob.documents.cv_generator import build_base_document

    ids = seed()
    sections = {
        **SECTIONS,
        "contact": {
            **SECTIONS["contact"],
            "websites": [
                {"url": "www.linkedin.com/in/svda", "label": "LinkedIn"},
                {"url": "stepvda.example.com", "label": None},
                "plain.example.com",
            ],
        },
    }
    update_row("profile_version", ids["profile_version"], {"sections": to_json(sections)})

    document = build_base_document(_inputs(ids), language="nl")
    assert document.contact.websites == [
        "www.linkedin.com/in/svda",
        "stepvda.example.com",
        "plain.example.com",
    ]
    assert not any("{" in site for site in document.contact.websites)
    assert "label" not in " ".join(document.contact.websites)

    # ``linkedin_url`` is copied out of ``websites`` upstream, so the header
    # line must not print the same profile address twice.
    lines = document.contact.lines()
    assert lines.count("linkedin.com/in/svda") + lines.count("www.linkedin.com/in/svda") == 1
    assert len(lines) == len(set(line.casefold() for line in lines))


def test_a_model_that_answers_with_a_list_still_produces_a_cv(tmp_path: Path) -> None:
    """NFR-104: a badly shaped answer costs the tailoring, not the package.

    ``generate_cv`` degrades on ``LLMError``/``ValueError``/``KeyError``/
    ``TypeError``.  A model that returns a bare JSON list used to raise
    ``AttributeError`` inside ``apply_tailoring`` instead, which is not in that
    tuple, so the whole package generation failed on one bad answer.
    """
    import pytest as _pytest
    from dreamjob.documents.cv_generator import apply_tailoring, build_base_document, generate_cv

    ids = seed()
    inputs = _inputs(ids)

    with _pytest.raises(ValueError, match="not an object"):
        apply_tailoring(build_base_document(inputs, language="nl"), ["headline", "summary"])

    class ListAnsweringClient:
        def complete_json(self, *args: object, **kwargs: object) -> object:
            return ["headline", "summary"]

    result = generate_cv(inputs, output_dir=tmp_path, language="nl", llm=ListAnsweringClient())
    assert Path(result.pdf_path).is_file()
    assert not result.tailored_by_llm
    assert any("Tailoring unavailable" in note for note in result.notes)


def _inputs_with(**sections: object) -> dict:
    from dreamjob.db.connection import to_json, update_row

    ids = seed()
    update_row(
        "profile_version", ids["profile_version"], {"sections": to_json({**SECTIONS, **sections})}
    )
    return _inputs(ids)


def _pdf_text(path: str) -> list[str]:
    import pdfplumber

    with pdfplumber.open(path) as pdf:
        return [page.extract_text() or "" for page in pdf.pages]


@pytest.mark.parametrize("template", ["classic", "modern"])
def test_a_long_cv_is_cut_to_two_pages_least_relevant_first(tmp_path: Path, template: str) -> None:
    """FR-322: the projects closest to the opening stay, and every position stays."""
    from docx import Document
    from dreamjob.documents.cv_generator import generate_cv

    filler = "Gebouwd, getest en opgeleverd met de klant. " * 14
    projects = [{"title": f"Project {n}", "detail": filler} for n in range(12)]
    projects.append({"title": "Databricks platform", "detail": f"Python op Databricks. {filler}"})
    result = generate_cv(
        _inputs_with(projects=projects), output_dir=tmp_path, language="nl", template=template
    )

    pages = _pdf_text(result.pdf_path)
    assert len(pages) == 2
    assert len(result.document.projects) == 13, "the stored document stays whole"
    assert result.document.projects[0].title == "Databricks platform"
    kept = [p.title for p in result.document.projects if p.title not in result.left_out]
    assert 3 <= len(kept) < 13
    assert [job.company for job in result.document.experience] == ["Acme N.V.", "Beta BV"]
    # The same text in both files.
    word = Document(result.docx_path)
    docx_text = "\n".join(p.text for p in word.paragraphs) + "\n".join(
        cell.text for table in word.tables for row in table.rows for cell in row.cells
    )
    for text in ("\n".join(pages), docx_text):
        assert "Python op Databricks." in text
        assert all(title in text for title in kept)
        assert not any(f"{title}\n" in text for title in result.left_out)


def test_long_descriptions_lose_no_words_unseen(tmp_path: Path) -> None:
    """What does not fit is cut by whole bullets and listed, never mid-sentence."""
    from dreamjob.documents.cv_generator import _clip, generate_cv, split_bullets

    sentence = "Built the nightly loads for every shop and checked them with the team. "
    assert split_bullets(sentence * 6 + "\nShort line.") == [sentence.strip()] * 6 + ["Short line."]
    assert len(split_bullets("\n".join(f"Task {n} done" for n in range(6)))) == 6
    assert _clip("One sentence. Another one", 16) == "One sentence."
    assert _clip("several plain words", 14) == "several plain"
    # A shortened title ends no sentence (EN, FR, NL, DE, ES).
    for title in ("Dr.", "Mme.", "Dhr.", "Hr.", "Sra."):
        named = f"I am {title} Doe and I teach. Then more words follow"
        assert _clip(named, len(named) - 1) == f"I am {title} Doe and I teach."
        assert _clip(named, 16).startswith(f"I am {title} Doe")

    job = {"title": "Engineer", "company": "Acme", "start": "2020-01", "end": "2021-01"}
    lines = [f"Line {n} " + "about the work done for the client " * 6 for n in range(40)]
    result = generate_cv(
        _inputs_with(experience=[{**job, "description": "\n".join(lines)}]),
        output_dir=tmp_path, language="en",
    )
    text = " ".join("\n".join(_pdf_text(result.pdf_path)).split())
    assert result.pages == 2 and result.left_out
    for line in lines:
        assert (line.strip() in result.left_out) != (" ".join(line.split()) in text)


def test_a_cv_that_cannot_reach_two_pages_says_so(tmp_path: Path) -> None:
    from dreamjob.documents.cv_generator import generate_cv

    projects = [{"title": f"Project {n}", "detail": "Short."} for n in range(5)]
    certificates = [{"title": f"Certificate number {n}", "detail": "x"} for n in range(200)]
    result = generate_cv(
        _inputs_with(projects=projects, certifications=certificates),
        output_dir=tmp_path, language="en",
    )
    assert result.pages == len(_pdf_text(result.pdf_path)) > 2
    assert result.as_dict()["pages"] == result.pages
    kept = [p.title for p in result.document.projects if p.title not in result.left_out]
    assert len(kept) == 3 and all(t in "".join(_pdf_text(result.pdf_path)) for t in kept)


def test_a_full_sidebar_does_not_push_the_name_to_page_two(tmp_path: Path) -> None:
    from dreamjob.documents.cv_generator import generate_cv

    skills = [f"Skill{n}x (a long list of tools, another tool, a third tool)" for n in range(24)]
    certificates = [{"title": f"Certificate number {n} of the academy"} for n in range(6)]
    result = generate_cv(
        _inputs_with(top_skills=skills, certifications=certificates),
        output_dir=tmp_path, language="en", template="modern",
    )
    pages = [" ".join(page.split()) for page in _pdf_text(result.pdf_path)]
    # Not the name: the footer of every page has it.
    assert result.document.experience[0].title in pages[0]
    assert all(f"Skill{n}x" in " ".join(pages) for n in range(24))


def test_older_positions_keep_their_bullets_when_cutting_them_gains_nothing(tmp_path: Path) -> None:
    from dreamjob.documents.cv_generator import generate_cv

    jobs = [
        {"company": f"Bank {n}", "title": "Clerk", "description": f"Task {n}a.\nTask {n}b."}
        for n in range(5)
    ]
    certificates = [{"title": f"Certificate number {n}", "detail": "x"} for n in range(200)]
    result = generate_cv(
        _inputs_with(experience=jobs, projects=[], certifications=certificates),
        output_dir=tmp_path, language="en",
    )
    assert result.pages > 2 and result.left_out == []
    assert "Task 4b." in "".join(_pdf_text(result.pdf_path))


def test_the_cv_carries_no_generation_stamp(tmp_path: Path) -> None:
    """The employer reads this file: no "Generated ... Profile version 7" on it."""
    from docx import Document
    from dreamjob.documents.cv_generator import generate_cv

    ids = seed()
    result = generate_cv(_inputs(ids), output_dir=tmp_path, language="en")
    footer = Document(result.docx_path).sections[0].footer.paragraphs[0].text
    assert footer == "Stephane van der Aa"
    assert "Profile version" not in "".join(_pdf_text(result.pdf_path))


def test_language_levels_and_page_pointers() -> None:
    """A level read from an uploaded CV is shown; "see page 2" of that CV is not."""
    from dreamjob.documents.cv_generator import build_base_document, split_bullets

    inputs = _inputs_with(languages=[{"language": "English", "proficiency": "C1"}])
    assert build_base_document(inputs, language="en").languages[0].line() == "English - C1"
    assert split_bullets("Nine projects (two for clients): see page 2.") == [
        "Nine projects (two for clients)."
    ]
    assert split_bullets("Built nine apps (details, see page 2).") == ["Built nine apps (details)."]
    assert split_bullets("Built nine apps (see page 2).") == ["Built nine apps."]
    kept = "Results: see page 4 of the annual report."
    assert split_bullets(kept) == [kept]


def test_the_model_orders_projects_but_cannot_write_them() -> None:
    from dreamjob.documents.cv_generator import apply_tailoring, build_base_document

    inputs = _inputs_with(projects=[{"title": t, "detail": f"{t} detail"} for t in "ABC"])
    document = build_base_document(inputs, language="en")
    document, _, _ = apply_tailoring(document, {"projects": [2, 2, 9, "x", 0]})
    assert [(p.title, p.detail) for p in document.projects] == [
        ("C", "C detail"), ("A", "A detail"), ("B", "B detail"),
    ]


def test_the_profiles_own_sentences_are_kept_in_their_language(tmp_path: Path) -> None:
    """A rewrite is for another language or for a revision, never for its own sake."""
    from dreamjob.documents.cv_generator import generate_cv

    class Rewriter:
        def complete_json(self, *args: object, **kwargs: object) -> dict:
            return {
                "headline": "Rewritten", "summary": "Rewritten.", "skills": ["SQL"],
                "experience": [{"index": 0, "include": True, "bullets": ["Rewritten."]}],
            }

    inputs = _inputs_with(
        summary="I build the data pipelines that the finance team works with every day, "
                "and I test them with the people who use them.",
        experience=[{**SECTIONS["experience"][0], "description": "Led the team of 12."}],
    )

    def written(**kwargs: object) -> tuple:
        cv = generate_cv(inputs, output_dir=tmp_path, llm=Rewriter(), **kwargs).document
        assert cv.skills[0] == "SQL"
        assert ("Python" in cv.skills) != ("instructions" in kwargs), "only a revision drops one"
        return cv.contact.headline, cv.summary, cv.experience[0].bullets

    assert written(language="en") == (
        "Data & AI",
        "I build the data pipelines that the finance team works with every day, "
        "and I test them with the people who use them.",
        ["Led the team of 12."],
    )
    rewritten = ("Rewritten", "Rewritten.", ["Rewritten."])
    assert written(language="nl") == rewritten
    assert written(language="en", instructions="Shorter") == rewritten


def test_a_skill_is_matched_without_its_bracket_and_none_is_lost() -> None:
    """The model said "Python"; the CV of an AI engineer went out without it."""
    from dreamjob.documents.cv_generator import apply_tailoring, build_base_document

    inputs = _inputs_with(top_skills=[*(f"Tool {n}" for n in range(12)), "Python (pandas, XGBoost)"])
    document = build_base_document(inputs, language="en")
    everything = set(document.skills)
    document, notes, _ = apply_tailoring(document, {"skills": ["Python", "python", "Rust"]})
    assert document.skills[0] == "Python (pandas, XGBoost)"
    assert set(document.skills) == everything
    assert len(notes) == 1 and "Rust" in notes[0]


def test_text_too_short_to_recognise_is_not_taken_for_english() -> None:
    from dreamjob.documents.cv_generator import _keeps_own_words, build_base_document

    inputs = _inputs_with(summary="Pipelines de données.", experience=[])
    assert not _keeps_own_words(build_base_document(inputs, language="en"), None)


def test_a_tool_in_a_bracket_is_a_skill_the_profile_lists() -> None:
    """The note said "not a skill the profile lists" of a library it does list."""
    from dreamjob.documents.cv_generator import apply_tailoring, build_base_document

    skills = ["Tool", "Python (pandas, SQL)", "RAG (Qdrant / FAISS)", "SQL"]
    document = build_base_document(_inputs_with(top_skills=skills), language="en")
    document, notes, _ = apply_tailoring(document, {"skills": ["FAISS", "pandas", "SQL", "Rust"]})
    assert document.skills[:3] == ["RAG (Qdrant / FAISS)", "Python (pandas, SQL)", "SQL"]
    assert notes == ["Dropped 'Rust': not a skill the profile lists."]


def test_a_short_skill_name_the_opening_asks_for_comes_first() -> None:
    from dreamjob.documents.cv_generator import build_base_document

    inputs = _inputs_with(top_skills=[*(f"Tool {n}" for n in range(30)), "R"])
    inputs["opportunity"] = {**inputs["opportunity"], "required_skills": ["R"]}
    assert build_base_document(inputs, language="en").skills[0] == "R"


def test_an_old_position_loses_its_text_but_never_its_line() -> None:
    from dreamjob.documents.cv_generator import apply_tailoring, build_base_document

    jobs = [{**SECTIONS["experience"][1], "company": f"Employer {n}"} for n in range(5)]
    inputs = _inputs_with(experience=jobs)
    document = build_base_document(inputs, language="nl")
    answer = {"experience": [{"index": n, "include": False} for n in (0, 4)]}
    document, _, shortened = apply_tailoring(document, answer)
    assert [job.company for job in document.experience] == [job["company"] for job in jobs]
    assert document.experience[0].bullets, "a recent position keeps its text"
    assert document.experience[4].bullets == []
    assert shortened == ["Lead Data Engineer - Employer 4"]
    document = build_base_document(inputs, language="nl")
    document, _, shortened = apply_tailoring(document, answer, own_words=True)
    assert document.experience[4].bullets and not shortened


def test_a_prompt_carries_the_advert_once_and_no_score_workings() -> None:
    from dreamjob.documents._llm import opening_blob

    blob = opening_blob({
        "opportunity": {"title": "Engineer", "description": "The advert.", "score_detail": "x"},
        "vacancy": {"description": "The advert.", "posted_at": "2026-12-01", "raw_document_id": "r",
                    "is_remote": False, "language": None},
    })
    assert "_id" not in blob and "null" not in blob and '"is_remote": false' in blob
    assert blob.count("The advert.") == 1 and "score_detail" not in blob
    assert "2026-12-01" in blob


def test_cv_language_follows_the_opportunity() -> None:
    """FR-322 / NFR-501: nl, fr, en and de all produce localised headings."""
    from dreamjob.documents.cv_generator import build_base_document

    ids = seed()
    inputs = _inputs(ids)
    expected = {"nl": "Werkervaring", "fr": "Expérience professionnelle",
                "en": "Experience", "de": "Berufserfahrung"}
    for language, heading in expected.items():
        document = build_base_document(inputs, language=language)
        assert document.section_label("experience") == heading
        assert document.experience[0].period(language)


def test_do_not_disclose_is_absolute(tmp_path: Path) -> None:
    """FR-106: a flagged field never reaches the document, photograph included."""
    from dreamjob.db.connection import insert_row, utcnow
    from dreamjob.documents.cv_generator import build_base_document

    ids = seed(photo_path=_photo(tmp_path))
    for field_path in ("contact.phone", "photo", "experience.1"):
        insert_row(
            "disclosure_flag",
            {"job_seeker_id": ids["seeker"], "field_path": field_path,
             "do_not_disclose": 1, "created_at": utcnow()},
        )
    document = build_base_document(_inputs(ids), language="nl")

    assert document.contact.phone is None
    assert document.photo_path is None
    assert [job.company for job in document.experience] == ["Acme N.V."]
    assert "+32 470" not in document.plain_text()


def test_do_not_disclose_never_reaches_the_model_payload() -> None:
    """FR-106 is absolute: a flagged field must not leave for the model either."""
    from dreamjob.documents.consistency import profile_facts
    from dreamjob.documents.cv_generator import Disclosure

    ids = seed()
    inputs = _inputs(ids)
    inputs["do_not_disclose"] = {"contact.phone"}
    version = dict(inputs["profile_version"])
    sections = dict(version["sections"])
    sections["contact"] = {**(sections.get("contact") or {}), "phone": "+32 470 11 22 33"}
    version["sections"] = sections
    inputs["profile_version"] = version

    facts = profile_facts(inputs)
    assert "470 11 22 33" not in facts.corpus

    redacted = Disclosure({"contact.phone"}).redact(sections)
    assert "phone" not in redacted["contact"]


@pytest.mark.parametrize("flag", ["projects.0", "projects[0]", "/sections/projects/0"])
def test_one_flagged_item_of_a_list_never_reaches_the_model(tmp_path: Path, flag: str) -> None:
    """FR-106: a flag on one project was stored as "projects.0" and looked up as "projects[0]"."""
    from dreamjob.documents.motivation import generate_motivation

    sent: list[str] = []

    class Reader:
        def complete_json(self, task: str, system: str, user: str, **kwargs: object) -> dict:
            sent.append(user)
            return {}

    inputs = _inputs_with(
        projects=[{"title": "Secret client", "detail": "Hidden."}, {"title": "Radar", "detail": "Open."}],
        languages=[{"language": "Dutch"}, {"language": "Swahili"}],
    )
    inputs["do_not_disclose"] = {flag, "languages.1", "projects.1.detail"}
    generate_motivation(inputs, output_dir=tmp_path, language="en", llm=Reader())
    assert "Radar" in sent[0] and "Dutch" in sent[0]
    assert not any(word in sent[0] for word in ("Secret client", "Hidden.", "Swahili", "Open."))


def test_a_flag_covers_the_field_in_the_cv_and_in_its_prompt() -> None:
    """FR-106: with a position the flag is about one item, without it about every item."""
    from dreamjob.documents.cv_generator import _payload, build_base_document

    inputs = _inputs_with(
        projects=[{"title": "Radar", "detail": "Hidden A."}, {"title": "Ledger", "detail": "Hidden B."}],
        publications=[{"title": "Hidden title", "detail": "x"}],
        languages=[{"language": "Dutch", "proficiency": "B1"}, {"language": "French", "proficiency": "C2"}],
        top_skills=["Python", "Fortran"],
    )
    inputs["skills"] = [{"raw_label": "Fortran", "normalised_label": "Fortran (language)"}]
    inputs["do_not_disclose"] = {
        "projects.detail", "publications.0.title", "languages.0.proficiency", "top_skills.1",
    }
    document = build_base_document(inputs, language="en")
    assert [p.title for p in document.projects] == ["Radar", "Ledger"]
    assert [(x.language, x.level) for x in document.languages] == [("Dutch", None), ("French", "C2")]
    for text in (document.plain_text(), str(_payload(document))):
        assert not any(word in text for word in ("Hidden", "B1", "Fortran"))

    inputs["do_not_disclose"] = {"projects.1.detail"}
    details = {p.title: p.detail for p in build_base_document(inputs, language="en").projects}
    assert details == {"Radar": "Hidden A.", "Ledger": None}


def test_a_flagged_skill_stays_out_of_every_document(tmp_path: Path) -> None:
    """FR-106: the normalised skills repeat the stated ones, under another name at times."""
    from dreamjob.documents.briefing import _profile_summary
    from dreamjob.documents.consistency import profile_facts
    from dreamjob.documents.motivation import generate_motivation

    sent: list[str] = []

    class Reader:
        def complete_json(self, task: str, system: str, user: str, **kwargs: object) -> dict:
            sent.append(user)
            return {}

    inputs = _inputs_with(top_skills=["Python", "Fortran", "k8s"], experience=[
        {"title": "Hidden title", "company": "Acme"},
    ])
    inputs["skills"] = [
        {"raw_label": "Fortran", "normalised_label": "Fortran"},
        {"raw_label": "kubernetes", "normalised_label": "Kubernetes"},
        {"raw_label": "Python", "normalised_label": "Python"},
    ]
    inputs["do_not_disclose"] = {"top_skills.1", "top_skills.2", "experience.0.title"}
    generate_motivation(inputs, output_dir=tmp_path, language="en", llm=Reader())
    for text in (sent[0], _profile_summary(inputs), profile_facts(inputs).corpus):
        assert "python" in text.lower()
        assert not any(w in text.lower() for w in ("fortran", "kubernetes", "hidden title"))


def test_a_locked_pdf_leaves_the_previous_pair_in_place(tmp_path: Path, monkeypatch) -> None:
    from dreamjob.documents import templates

    files = [(tmp_path / f"new{s}", tmp_path / f"cv{s}") for s in (".docx", ".pdf")]
    for new, target in files:
        new.write_text("new")
        target.write_text("old")
    move = templates.os.replace

    def locked(source: Path, target: Path) -> None:
        if Path(source).name == "cv.pdf":
            raise PermissionError("open in a viewer")
        move(source, target)

    monkeypatch.setattr(templates.os, "replace", locked)
    with pytest.raises(PermissionError):
        templates._publish(files)
    assert [target.read_text() for _new, target in files] == ["old", "old"]


def test_a_failed_render_leaves_the_previous_cv_in_place(tmp_path: Path, monkeypatch) -> None:
    from dreamjob.documents.cv_generator import generate_cv
    from dreamjob.documents.templates import get_template

    folder = tmp_path / "package"
    ids = seed()
    generate_cv(_inputs(ids), output_dir=folder, language="en")
    before = {p.name: p.read_bytes() for p in folder.iterdir()}

    def broken(cv: object, path: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(get_template(None), "render_docx", broken)
    with pytest.raises(OSError, match="disk full"):
        generate_cv(_inputs(ids), output_dir=folder, language="nl")
    assert {p.name: p.read_bytes() for p in folder.iterdir()} == before


def test_a_long_run_of_spaces_is_read_once() -> None:
    import time

    from dreamjob.documents.cv_generator import split_bullets

    started = time.perf_counter()
    split_bullets("Worked" + " " * 40_000 + "on pipelines.")
    assert time.perf_counter() - started < 2, "the time grows with the square of the spaces"
    assert split_bullets("Built it , see page 3.") == ["Built it."]
    assert split_bullets("Built it (see page 3) fast") == ["Built it fast"]


# ---------------------------------------------------------------------------
# FR-322 / RK-03: the factual-consistency validator
# ---------------------------------------------------------------------------


def _report(document, ids, key: str = "opportunity"):
    from dreamjob.db.repositories import applications as repo
    from dreamjob.documents import consistency

    return consistency.run_checks(
        document,
        _inputs(ids, key),
        repo.provenance_corpus(ids["seeker"], ids[key]),
        use_judge=False,
    )


def test_untailored_cv_passes_its_own_check() -> None:
    from dreamjob.documents.cv_generator import build_base_document

    ids = seed()
    report = _report(build_base_document(_inputs(ids), language="nl"), ids)
    assert report.status == "pass", [f.as_dict() for f in report.findings]
    assert report.leak_status == "pass", [f.as_dict() for f in report.leaks]
    assert report.claims_checked > 10


@pytest.mark.parametrize(
    ("mutate", "kind"),
    [
        (lambda d: setattr(d.experience[0], "company", "Globex International"), "employer"),
        (lambda d: setattr(d.experience[0], "title", "Chief Executive Officer"), "title"),
        (lambda d: setattr(d.experience[1], "start", "2011-03"), "period"),
        (lambda d: setattr(d.education[0], "school", "Harvard Business School"), "education"),
        (lambda d: d.skills.append("Kubernetes"), "skill"),
        (lambda d: setattr(d, "summary", "Ik leidde een team van 45 mensen."), "figure"),
    ],
)
def test_consistency_rejects_unsupported_claims(mutate, kind: str) -> None:
    """RK-03: each of these is a hallucination the deterministic checks must catch."""
    from dreamjob.documents.cv_generator import build_base_document

    ids = seed()
    document = build_base_document(_inputs(ids), language="nl")
    mutate(document)
    report = _report(document, ids)

    assert report.status == "fail"
    assert kind in {f.kind for f in report.findings}
    assert all(f.signal == "deterministic" for f in report.findings)


def test_normalised_skills_count_as_profile_facts() -> None:
    """FR-107 skills live in their own table; prose citing one is not a claim."""
    from dreamjob.documents.cv_generator import build_base_document

    ids = seed()
    document = build_base_document(_inputs(ids), language="nl")
    document.summary = "Werkt dagelijks met Databricks en Python."
    report = _report(document, ids)

    assert report.status == "pass", [f.as_dict() for f in report.findings]
    assert "Databricks" not in {f.claim for f in report.findings}


def test_judge_findings_only_fail_on_unsupported_figures_or_names() -> None:
    """RK-03: the judge is a signal.  Only a mechanical miss fails a document."""
    from dreamjob.documents.consistency import profile_facts, unsupported_tokens

    facts = profile_facts(_inputs(seed()))

    # A paraphrase of profile material has nothing the profile lacks.
    assert unsupported_tokens("Geeft leiding aan een team van 12 bij Acme N.V.", facts) == []
    # A fabricated employer and a fabricated figure do.
    assert "Globex International" in unsupported_tokens("Werkte bij Globex International.", facts)
    assert "45" in unsupported_tokens("Leidde 45 mensen.", facts)


def test_the_judge_cannot_fail_a_package_on_its_own() -> None:
    """FR-322/RK-03: a bare judge ``high`` with nothing mechanically missing is capped.

    The severity cap used ``min`` over a most-severe-first map, so ``high``
    stayed high and a model that disliked the tone could block a dispatch on
    its own - the invariant this module states.
    """
    from dreamjob.documents.consistency import judge, profile_facts

    facts = profile_facts(_inputs(seed()))

    class Dislikes:
        def complete_json(self, *args: object, **kwargs: object) -> object:
            return {
                "unsupported": [
                    {"quote": "a great fit for the team", "severity": "high", "why": "tone"}
                ]
            }

    findings, error = judge("I am a great fit for the team.", facts, Dislikes())

    assert error is None
    assert findings, "the finding is still reported"
    assert findings[0].severity == "medium", "but it cannot fail the document"


class _Judge:
    """Answers per part, and keeps what it was sent."""

    def __init__(self, **answers: object) -> None:
        self.answers, self.sent = answers, {}

    def complete_json(self, task: str, system: str, user: str, **kwargs: object) -> object:
        untrusted = dict(kwargs["untrusted"])
        part = "email" if "email" in untrusted else "cv"
        self.sent[part] = untrusted
        answer = self.answers.get(part, [])
        if isinstance(answer, Exception):
            raise answer
        return {"unsupported": answer}


def _judged_report(llm: _Judge, email: str = "", **changes: object):
    from dreamjob.db.repositories import applications as repo
    from dreamjob.documents.consistency import run_checks
    from dreamjob.documents.cv_generator import build_base_document

    ids = seed()
    inputs = {**_inputs(ids), **changes}
    return run_checks(
        build_base_document(inputs, language="nl"), inputs,
        repo.provenance_corpus(ids["seeker"], ids["opportunity"]),
        extra_parts={"email": email} if email else None, llm=llm,
    )


def test_the_judge_reads_the_email_too() -> None:
    """The e-mail is what leaves the machine, so it is read as the CV is."""
    claim = "built pipelines for many banking clients"
    llm = _Judge(email=[{"quote": claim, "severity": "high", "why": "One client."}])
    report = _judged_report(llm, f"Subject\nI have {claim}.")

    assert claim in llm.sent["email"]["email"] and set(llm.sent) == {"cv", "email"}
    doubts = [f for f in report.findings if f.signal == "llm_judge"]
    assert [(f.locus, f.claim, f.severity) for f in doubts] == [("email", claim, "medium")]
    assert report.judge_ran and report.status == "pass"


def test_a_figure_the_opening_states_does_not_fail_the_email() -> None:
    """The judge accepts in the e-mail what ``check_free_text`` accepts there."""
    from dreamjob.documents.consistency import judge, profile_facts

    facts = profile_facts(_inputs(seed()))
    quote = "the 87 people you mention"
    llm = _Judge(email=[{"quote": quote, "severity": "high"}])

    allowed, _ = judge(quote, facts, llm, part="email", allow_figures={"87"})
    refused, _ = judge(quote, facts, llm, part="email")
    assert (allowed[0].severity, refused[0].severity) == ("medium", "high")


def test_a_misquote_by_the_judge_is_dropped() -> None:
    """A name only the judge wrote must not fail the package, nor a prefix of a real one."""
    llm = _Judge(email=[
        {"quote": "built agents with LangChain", "severity": "high"},
        {"quote": "built agents with Lang", "severity": "high"},
        {"quote": "built agents ... for many clients", "severity": "medium"},
    ])
    report = _judged_report(llm, "Subject\nI built agents with LangGraph for many clients.")

    assert [f.claim for f in report.findings if f.signal == "llm_judge"] == [
        "built agents ... for many clients"
    ]
    assert report.status == "pass"


def test_an_email_too_long_for_the_judge_is_not_called_read() -> None:
    """Its end was never sent, so a doubt found there earlier must not be cleared."""
    from dreamjob.documents.consistency import JUDGE_LIMIT

    llm = _Judge()
    report = _judged_report(llm, "Subject\n" + "word " * (JUDGE_LIMIT // 5))
    assert len(llm.sent["email"]["email"]) == JUDGE_LIMIT
    assert (report.judge_ran, report.as_dict()["judged"]) == (False, ["cv"])
    assert "only the first" in report.judge_error


def test_a_long_quote_is_kept_whole() -> None:
    """Shortened, it would still match after the end of the sentence was corrected."""
    from dreamjob.documents.consistency import quoted_in

    quote = "I worked " + "for many clients " * 25 + "in banking"
    report = _judged_report(
        _Judge(email=[{"quote": quote, "severity": "medium"}]), f"Subject\n{quote}."
    )
    claim = next(f.claim for f in report.findings if f.signal == "llm_judge")
    assert claim == quote
    assert not quoted_in(claim, quote.replace("in banking", "in insurance"))


def test_a_judge_that_read_only_half_says_so() -> None:
    from dreamjob.llm.client import LLMError

    report = _judged_report(_Judge(email=LLMError("too large")), "Subject\nText.")

    assert not report.judge_ran
    assert report.judge_error.startswith("email: ")


def test_the_judge_is_not_given_the_composite_as_proof() -> None:
    """A model wrote it, so a claim it invented would vouch for itself."""
    claim = "ran production at Globex"
    llm = _Judge(email=[{"quote": claim, "severity": "medium"}])
    report = _judged_report(
        llm, f"Subject\nI {claim}.", composite={"narrative": f"I {claim}."}
    )

    assert "Acme" in llm.sent["cv"]["profile"]
    assert "Globex" not in llm.sent["cv"]["profile"]
    assert claim in [f.claim for f in report.findings if f.signal == "llm_judge"]


def test_the_judge_is_not_sent_the_lines_the_system_wrote() -> None:
    """The internship terms are the seeker's own choice, not a claim to doubt."""
    from dreamjob.db.repositories import applications as repo
    from dreamjob.documents.consistency import run_checks
    from dreamjob.documents.cv_generator import build_base_document

    ids, llm = seed(), _Judge()
    inputs = _inputs(ids)
    corpus = repo.provenance_corpus(ids["seeker"], ids["opportunity"])
    corpus["boilerplate"] = "I am looking for an internship of 6 months."
    run_checks(
        build_base_document(inputs, language="en"), inputs, corpus, llm=llm,
        extra_parts={"email": f"Subject\nMy own line.\n\n{corpus['boilerplate']}"},
    )

    assert "My own line." in llm.sent["email"]["email"]
    assert "6 months" not in llm.sent["email"]["email"]


def test_an_edit_keeps_the_doubts_on_sentences_it_did_not_change() -> None:
    """Saving re-checks without a model: a typo fixed elsewhere answers no doubt."""
    from dreamjob.db.repositories import applications as repo
    from dreamjob.documents import package as package_module

    ids = seed()
    package = package_module.generate(ids["seeker"], ids["opportunity"], actor="test")
    kept, gone = "veel klanten in de bank", "twee projecten in productie"
    report = package["consistency_report"]
    report["findings"] = [
        {"kind": "judge", "locus": "email", "claim": claim, "severity": "high",
         "detail": "", "evidence": None, "signal": "llm_judge"}
        for claim in (kept, gone)
    ]
    repo.update_package(package["id"], ids["seeker"], {"consistency_report": report})

    edited = package_module.edit(
        ids["seeker"], package["id"], {"email_body": f"Beste Els,\n\nIk had {kept}.\n"}
    )
    doubts = [
        (f["claim"], f["severity"]) for f in edited["consistency_report"]["findings"]
        if f["signal"] == "llm_judge"
    ]
    assert doubts == [(kept, "high")]
    assert edited["consistency_status"] == "fail"


def test_a_part_the_judge_has_just_cleared_gets_no_old_doubts() -> None:
    """A refused e-mail call says nothing about the CV the model did read."""
    from dreamjob.db.repositories import applications as repo
    from dreamjob.documents import package as package_module
    from dreamjob.documents.templates import from_dict
    from dreamjob.llm.client import LLMError

    ids = seed()
    package = package_module.generate(ids["seeker"], ids["opportunity"], actor="test")
    cv = from_dict(package["generation_notes"]["cv_document"]).plain_text()
    old = {"kind": "judge", "severity": "medium", "detail": "", "evidence": None,
           "signal": "llm_judge"}
    quotes = {
        part: next(line for line in text.splitlines() if len(line.split()) > 3)
        for part, text in (("cv", cv), ("email", package["email_body"]))
    }
    report = package["consistency_report"]
    report["findings"] = [{**old, "locus": k, "claim": v} for k, v in quotes.items()]
    package = repo.update_package(
        package["id"], ids["seeker"], {"consistency_report": report}
    )

    checked = package_module.run_consistency(
        ids["seeker"], package, llm=_Judge(email=LLMError("429"))
    )
    assert [
        f["locus"] for f in checked["consistency_report"]["findings"]
        if f["signal"] == "llm_judge"
    ] == ["email"]


def test_a_german_name_the_free_text_check_accepts_does_not_escalate() -> None:
    """Both checks try again without the noun German puts before a name."""
    from dreamjob.documents.consistency import profile_facts, unsupported_tokens

    facts = profile_facts(_inputs(seed()))
    text = "Ich bewerbe mich um die Position Head of Growth bei Ihnen."
    assert unsupported_tokens(text, facts, language="de") != []
    assert unsupported_tokens(text, facts, allow={"Head of Growth"}, language="de") == []


@pytest.mark.parametrize(
    ("answer", "claims", "complaint"),
    [
        ({}, [], "no readable list"),
        ({"issues": [{"quote": "Led 45 people"}]}, [], "no readable list"),
        ({"unsupported": "none"}, [], "no readable list"),
        ({"unsupported": []}, [], None),
        ({"unsupported": None}, [], "no readable list"),
        ({"unsupported": [{"quote": "Led 45 people", "why": ["x"]}]}, ["Led 45 people"], None),
        ({"unsupported": ["Led 45 people"]}, [], "1 of 1"),
        (
            {"unsupported": [{"quote": "Led 45 people", "severity": "HUGE", "why": None}, {"why": "?"}]},
            ["Led 45 people"],
            "1 of 2",
        ),
    ],
)
def test_a_judge_answer_that_cannot_be_read_is_not_an_all_clear(answer, claims, complaint) -> None:
    from dreamjob.documents.consistency import judge, profile_facts

    class Answers:
        def complete_json(self, *args: object, **kwargs: object) -> object:
            return answer

    findings, error = judge("Led 45 people.", profile_facts(_inputs(seed())), Answers())

    assert [f.claim for f in findings] == claims
    assert error is None if complaint is None else complaint in error


@pytest.mark.parametrize(
    ("text", "figures"),
    [
        ("Lowered p95 latency on S3 and EC2 for B2B clients", set()),
        ("Python3.11, p99.9, OAuth2.0, v2.5", set()),
        ("SEK450.000, eur45.000, AED500, x10", {"450000", "45000", "500", "10"}),
        ("ISK450000, KES120000", {"450000", "120000"}),
        ("RS232, PHP8", set()),
        ("GHS07 pictogram, GHS700 budget, GHS1.200", {"700", "1200"}),
        ("La couverture passe de 23 % à 95 %", {"23", "95"}),
        ("EUR45.000 budget, €30 per dag, 25.000 Entwickler", {"45000", "30", "25000"}),
        ("10x sneller, 40+ Kunden, 24/7", {"10", "40", "24", "7"}),
    ],
)
def test_a_number_inside_a_technical_name_is_not_a_figure(text: str, figures: set[str]) -> None:
    from dreamjob.documents.consistency import digits

    assert digits(text) == figures


def test_the_judge_tolerates_a_bare_json_array() -> None:
    """complete_json returns whatever parsed; a list must degrade, not raise."""
    from dreamjob.documents.consistency import judge, profile_facts

    facts = profile_facts(_inputs(seed()))

    class AnswersAList:
        def complete_json(self, *args: object, **kwargs: object) -> object:
            return ["not", "an", "object"]

    findings, error = judge("CV text", facts, AnswersAList())

    assert findings == []
    assert error is not None


def test_judge_allows_the_company_and_role_the_application_is_for() -> None:
    """FR-322: the judge and check_free_text must agree about one name.

    A tailored CV names its target, and ``check_free_text`` is given that name
    in ``allow``.  Escalating the judge's quote on the same name would fail the
    package on a word the sibling check just permitted - and would let the
    judge fail a document on its own, which this module forbids.
    """
    from dreamjob.documents.consistency import profile_facts, unsupported_tokens

    facts = profile_facts(_inputs(seed()))
    quote = "This background fits the Senior Fullstack Engineer role at Solactive."
    allow = {"Solactive", "Senior Fullstack Engineer"}

    assert unsupported_tokens(quote, facts) != []  # without the set, it escalates
    assert unsupported_tokens(quote, facts, allow=allow) == []
    # The allowance is narrow: another employer is still caught.
    assert "Globex International" in unsupported_tokens(
        "Werkte bij Globex International.", facts, allow=allow
    )


def test_judge_does_not_read_a_skill_headline_as_an_invented_name() -> None:
    """E2E_1500 section 8.8: 46 of 70 packages failed on CV headline prose.

    The judge escalated maximal runs of capitalised words - "Enterprise
    Architecture Expertise", "Data-Driven Product Experience" - because words
    like *Expertise* are not in the profile.  A real employer name still fails.
    """
    from dreamjob.documents.consistency import profile_facts, unsupported_tokens

    facts = profile_facts(_inputs(seed()))
    for headline in (
        "Enterprise Architecture Expertise",
        "Data-Driven Product Experience",
        "Software Engineer & Technical Leader",
        "German and English",
        "Jahren Erfahrung",
    ):
        assert unsupported_tokens(headline, facts) == [], headline
    assert "Globex International" in unsupported_tokens(
        "Werkte bij Globex International.", facts
    )


def test_a_generator_evidence_path_is_not_a_leaked_domain() -> None:
    """NFR-206: "company.name 'Acme NV'" is provenance, not a leaked host.

    ``company.name`` ends in a real TLD, so the domain scan read the citation as
    a leak and hard-blocked the package with no override.
    """
    from dreamjob.documents.consistency import build_provenance, is_internal_path, scan_leakage

    assert is_internal_path("company.name")
    assert is_internal_path("opening.description")
    assert is_internal_path("employer_kind.verdict")
    assert is_internal_path("dream_fit_detail.unknown")
    assert not is_internal_path("acme.com")

    provenance = build_provenance({"profile_version": {"sections": {}}, "seeker": {}})
    findings = scan_leakage(
        {"motivation": "Fit: company.name 'The Stepstone Group Belgium NV'."}, provenance
    )
    assert not [f for f in findings if f.kind == "leak_domain"]


def test_a_field_path_is_not_written_into_the_document() -> None:
    """A reader must not be shown the generator's own keys (FR-322 quality)."""
    from dreamjob.documents.motivation import _human_evidence

    rendered = _human_evidence(
        "company.name 'The Stepstone Group Belgium NV'; dream_fit_detail.unknown: x; "
        "employer_kind.verdict"
    )
    assert "company.name" not in rendered
    assert "dream_fit_detail" not in rendered
    assert "employer_kind" not in rendered
    assert "The Stepstone Group Belgium NV" in rendered


@pytest.mark.parametrize(
    "phrase",
    [
        "België", "Nederlands", "ERP-ervaring", "SAP-functionaliteit",
        "ERP-implementatie", "Document Management-oplossingen", "AI-analyselaag",
        "ECM-businessunit", "HR-technologieportefeuille", "ERP-kennis",
    ],
)
def test_ordinary_capitalised_terms_are_not_leaks(phrase: str) -> None:
    """NFR-206 noise: a Dutch/technical word is not leaked material.

    The scan reported "België", "Nederlands" and "ERP-ervaring" as untraceable,
    burying the findings that matter.
    """
    from dreamjob.documents.consistency import _is_generic_entity

    assert _is_generic_entity(phrase)


@pytest.mark.parametrize("phrase", ["Globex International", "Acme NV", "Jan Peeters"])
def test_a_distinctive_name_is_still_a_leak(phrase: str) -> None:
    from dreamjob.documents.consistency import _is_generic_entity

    assert not _is_generic_entity(phrase)


def test_judge_escalation_honours_german_noun_capitalisation() -> None:
    """FR-322: in German, a capitalised word is a noun, not a name.

    ``capitalised_phrases`` already knows this - "German capitalises every noun,
    so there a run has to be more than one word ... otherwise the scan would
    report most of the document" - and ``check_free_text`` passes the document's
    language so it applies.  ``unsupported_tokens`` did not, so the judge
    escalation read *Erfahrung*, *Systeme* and *Entwickler* as invented
    employers and failed German CVs by construction.
    """
    from dreamjob.documents.consistency import profile_facts, unsupported_tokens

    facts = profile_facts(_inputs(seed()))
    german = "Ein Jahrzehnt Erfahrung mit verteilten Systemen und Kern-APIs für Entwickler."

    flagged_as_english = unsupported_tokens(german, facts)
    flagged_as_german = unsupported_tokens(german, facts, language="de")
    assert len(flagged_as_german) < len(flagged_as_english)
    for ordinary_noun in ("Systemen", "Entwickler", "Kern-APIs"):
        assert ordinary_noun not in flagged_as_german

    # A real employer is still caught, in German too.
    assert "Globex International GmbH" in unsupported_tokens(
        "Arbeitete bei Globex International GmbH.", facts, language="de"
    )


def test_leak_scan_flags_another_persons_details() -> None:
    """NFR-206: content that is not this job seeker's must be reported."""
    from dreamjob.documents.cv_generator import build_base_document

    ids = seed()
    document = build_base_document(_inputs(ids), language="nl")
    document.contact.email = "someone.else@othercompany.com"
    report = _report(document, ids)

    assert report.leak_status == "fail"
    kinds = {f.kind for f in report.leaks}
    assert "leak_identity" in kinds
    assert "leak_email" in kinds


def test_leak_scan_allows_the_company_only_where_it_belongs() -> None:
    """The email may name the employer it is addressed to; the CV may not."""
    from dreamjob.db.repositories import applications as repo
    from dreamjob.documents import consistency

    ids = seed()
    provenance = consistency.build_provenance(
        repo.provenance_corpus(ids["seeker"], ids["opportunity"])
    )
    text = "Ik schrijf u over Zenith Analytics NV."

    assert consistency.scan_leakage({"email": text}, provenance, with_context={"email"}) == []
    assert consistency.scan_leakage({"cv": text}, provenance, with_context=set())


def test_leak_scan_does_not_read_a_span_of_years_as_a_phone_number() -> None:
    """NFR-206: a date is not a leaked telephone number.

    ``2015-2017`` reduces to eight digits, which the phone pattern accepted -
    and a ``leak_phone`` finding is high severity, so ``leak_scan_status``
    failed and FR-324 refused approval with *no* override.  Every CV and
    motivation document dates its experience this way.
    """
    from dreamjob.db.repositories import applications as repo
    from dreamjob.documents import consistency

    ids = seed()
    provenance = consistency.build_provenance(
        repo.provenance_corpus(ids["seeker"], ids["opportunity"])
    )
    for dated in ("Lead engineer 2015-2017 at Acme.", "Studied there (2015–2017).", "1999-2024"):
        leaks = consistency.scan_leakage({"cv": dated}, provenance, with_context=set())
        assert not [f for f in leaks if f.kind == "leak_phone"], dated

    # A real number is still reported.
    leaks = consistency.scan_leakage({"cv": "Reach me on +32 471 12 34 56."}, provenance,
                                     with_context=set())
    assert [f for f in leaks if f.kind == "leak_phone"]


# ---------------------------------------------------------------------------
# FR-329 / FR-330: the two job-seeker documents
# ---------------------------------------------------------------------------


def test_briefing_without_llm(tmp_path: Path) -> None:
    """FR-329: every named section, the five-year figures, and charts."""
    from dreamjob.documents.briefing import generate_briefing
    from pypdf import PdfReader

    ids = seed()
    result = generate_briefing(_inputs(ids), output_dir=tmp_path, language="nl")
    assert not result.used_llm

    reader = PdfReader(result.path)
    text = "\n".join(page.extract_text() or "" for page in reader.pages)
    for heading in (
        "Bedrijfsprofiel", "Financiële analyse over vijf jaar", "Aanwervingssignalen",
        "Concurrenten", "De opening", "Waarschijnlijke gespreksonderwerpen", "Vragen om zelf",
    ):
        assert heading in text, f"{heading!r} missing from the briefing"
    assert "2024" in text and "15.80M EUR" in text
    # FR-329 asks for charts; reportlab draws them as vector content, so the
    # page carries drawing operators rather than an embedded image.
    assert "Omzet en resultaat" in text
    # FR-331: date and data versions on every page.
    assert "Profielversie 7" in text
    assert "Alleen voor de werkzoekende" in text


def test_briefing_is_regenerable_on_demand(tmp_path: Path) -> None:
    """FR-329: refreshable just before an interview, over the same path."""
    from dreamjob.documents.briefing import generate_briefing

    ids = seed()
    inputs = _inputs(ids)
    first = generate_briefing(inputs, output_dir=tmp_path, language="nl")
    second = generate_briefing(inputs, output_dir=tmp_path, language="nl")
    assert first.path == second.path
    assert Path(second.path).is_file()


def test_speculative_requirements_come_from_the_rationale(tmp_path: Path) -> None:
    """FR-330: a speculative opening still gets a requirement-by-requirement map."""
    from dreamjob.documents.motivation import generate_motivation, requirements

    ids = seed()
    inputs = _inputs(ids, "speculative")
    assert requirements(inputs) == ["Zenith groeit snel."]

    result = generate_motivation(inputs, output_dir=tmp_path, language="nl")
    assert [r["requirement"] for r in result.content["why_fit_job"]] == ["Zenith groeit snel."]
    assert Path(result.path).is_file()


def test_motivation_fallback_without_llm(tmp_path: Path) -> None:
    """FR-330: every requirement gets a row, and the ones with no evidence say so."""
    from dreamjob.documents.motivation import generate_motivation, requirements

    ids = seed()
    inputs = _inputs(ids)
    result = generate_motivation(inputs, output_dir=tmp_path, language="nl")

    assert not result.used_llm
    assert Path(result.path).is_file()
    rows = result.content["why_fit_job"]
    assert {r["requirement"] for r in rows} == set(requirements(inputs))
    strengths = {r["requirement"]: r["strength"] for r in rows}
    assert strengths["Python"] == "strong"
    assert strengths["dbt"] == "gap"
    assert "gap" in {r["strength"] for r in rows}
    assert result.as_dict()["gaps"] == ["dbt"]


# ---------------------------------------------------------------------------
# FR-321 / FR-323 / NFR-302: the introduction email
# ---------------------------------------------------------------------------


def test_speculative_email_asserts_no_vacancy() -> None:
    """FR-323: a spontaneous application proposes a role, it does not answer an ad."""
    from dreamjob.documents.cv_generator import build_base_document
    from dreamjob.documents.intro_email import compose_email, vacancy_assertions

    ids = seed()
    inputs = _inputs(ids, "speculative")
    document = build_base_document(inputs, language="nl")
    draft = compose_email(inputs, document, language="nl")

    assert draft.speculative
    assert draft.assertions == []
    assert "Spontane sollicitatie" in draft.subject
    assert "Director of Data Platform" in draft.body
    assert vacancy_assertions("Naar aanleiding van uw vacature schrijf ik u.", "nl")
    assert vacancy_assertions("I am applying for the advertised position.", "en")


def test_every_email_carries_the_objection_sentence() -> None:
    """NFR-302: legitimate interest requires a route to object, in every email."""
    from dreamjob.documents.cv_generator import build_base_document
    from dreamjob.documents.intro_email import OBJECTION_SENTENCE, compose_email

    ids = seed()
    for key in ("opportunity", "speculative"):
        inputs = _inputs(ids, key)
        for language in ("nl", "fr", "en", "de"):
            document = build_base_document(inputs, language=language)
            body = compose_email(inputs, document, language=language).body
            assert OBJECTION_SENTENCE[language] in body
            assert body.count(OBJECTION_SENTENCE[language]) == 1


def test_invented_figures_in_the_email_block_dispatch() -> None:
    """RK-03 names the CV *and* the email, and the email is what gets sent.

    A figure that is in neither the profile nor the opening is a hallucination
    wherever it appears, so the deterministic check runs over the email body as
    well and an edit that introduces one re-opens the gate (CR-405).
    """
    from dreamjob.documents import package as package_module

    ids = seed()
    package = package_module.generate(ids["seeker"], ids["opportunity"], actor="test")
    assert package["consistency_status"] == "pass"

    edited = package_module.edit(
        ids["seeker"],
        package["id"],
        {
            "email_body": "Beste Els Peeters,\n\nBij Acme N.V. verhoogde ik de omzet met "
            "480% en dat sinds 1997.\n\nMet vriendelijke groet,\nStephane van der Aa\n",
        },
    )
    assert edited["consistency_status"] == "fail"
    invented = {
        finding["claim"]
        for finding in (edited["consistency_report"] or {})["findings"]
        if finding["locus"] == "email" and finding["severity"] == "high"
    }
    assert {"480", "1997"} <= invented
    assert package_module.approve(ids["seeker"], [edited["id"]], actor="test")["approved"] == []


def test_ids_and_timestamps_lend_no_figures() -> None:
    """A random id or the clock must not vouch for an invented number.

    Seeded rows get uuid4 ids, and any of them can hold the digit runs ``480``
    or ``1997`` the test above invents.  These ids always do.  A timestamp
    keeps its date, which a letter may quote, and loses its time.
    """
    from dreamjob.documents.consistency import opening_figures

    opening = {
        "id": "3fa480b1997c4e2d9a0b1c2d3e4f5a6b",
        "company_id": "3fa480b1-997c-4e2d-9a0b-1c2d3e4f5a6b",
        "created_at": "2026-12-06T14:03:21+00:00",
        "deadline": "2027-01-15",
        "title": "Data analyst, 3 years, team of 12",
    }
    figures = opening_figures(opening)
    assert not {"480", "1997", "14", "21"} & figures, figures
    assert {"3", "12", "2027", "2026"} <= figures


def test_a_letter_may_quote_a_reference_that_looks_hex() -> None:
    """Only the id shapes the app writes are dropped, not every string of hex letters.

    A Belgian IBAN with its spaces removed, ``BE68539007547034``, is all hex
    characters; a letter quoting it must not be reported as inventing it.
    """
    from dreamjob.documents.consistency import (
        check_free_text,
        opening_figures,
        profile_facts,
        text_of,
    )

    opening = {"iban": "BE68539007547034", "ref": "DE89370400440532013000"}
    assert all(value in text_of(opening) for value in opening.values())
    findings, _ = check_free_text(
        [("email", f"The references are {opening['iban']} and {opening['ref']}.")],
        profile_facts(_inputs(seed())), allow_figures=opening_figures(opening),
    )
    assert not [f for f in findings if f.kind == "figure"], findings


@pytest.mark.parametrize("language", ["en", "nl", "fr", "de"])
@pytest.mark.parametrize("opening", ["opportunity", "speculative"])
def test_generated_material_passes_its_own_checks(language: str, opening: str) -> None:
    """A scan that cries wolf over the system's own wording is worse than none.

    The greeting, the attachment line, the sign-off, the NFR-302 objection
    sentence and the month names in a date range are written by this package,
    not by a model, so none of them may be reported as content of unknown
    origin - in any of the four content languages (NFR-206, NFR-501).
    """
    from dreamjob.documents import package as package_module

    package = package_module.generate(
        (ids := seed())["seeker"],
        ids[opening],
        package_module.GenerationOptions(language=language),
        actor="test",
    )
    report = package["consistency_report"] or {}
    assert package["consistency_status"] == "pass", report.get("findings")
    assert package["leak_scan_status"] == "pass", report.get("leaks")
    assert package_module.approval_blockers(package) == []


# ---------------------------------------------------------------------------
# FR-321 / FR-324: the package
# ---------------------------------------------------------------------------


def test_package_generates_four_artefacts_and_attaches_only_the_cv(tmp_path: Path) -> None:
    from dreamjob.documents import package as package_module

    ids = seed(photo_path=_photo(tmp_path))
    package = package_module.generate(ids["seeker"], ids["opportunity"], actor="test")

    for key in ("cv_docx_path", "cv_pdf_path", "briefing_pdf_path", "motivation_pdf_path"):
        assert package[key] and Path(package[key]).is_file(), key
    assert package["email_subject"] and package["email_body"]
    assert package["consistency_status"] == "pass"
    assert package["leak_scan_status"] == "pass"
    # FR-331: the versions the documents were generated from.
    assert package["profile_version_id"] == ids["profile_version"]
    assert package["company_snapshot_at"]

    # FR-321: (b) and (c) are never sent.
    attachments = package_module.dispatch_attachments(package)
    assert [Path(a).name for a in attachments] == ["cv.pdf"]
    assert package["briefing_pdf_path"] not in attachments
    assert package["motivation_pdf_path"] not in attachments
    with pytest.raises(package_module.NeverSent):
        package_module.document_path(package, "briefing", for_dispatch=True)
    with pytest.raises(package_module.NeverSent):
        package_module.document_path(package, "motivation", for_dispatch=True)
    assert package_module.document_path(package, "cv_pdf").is_file()


def test_consistency_failure_blocks_approval_until_overridden() -> None:
    """FR-322: nothing is offered for dispatch before the check passes."""
    from dreamjob.db.repositories import applications as repo
    from dreamjob.documents import package as package_module

    ids = seed()
    package = package_module.generate(ids["seeker"], ids["opportunity"], actor="test")
    notes = dict(package["generation_notes"])
    notes["cv_document"]["experience"][0]["company"] = "Globex International"
    repo.update_package(package["id"], ids["seeker"], {"generation_notes": notes})
    package = package_module.run_consistency(
        ids["seeker"], repo.get_package(package["id"], ids["seeker"])
    )
    assert package["consistency_status"] == "fail"

    blockers = package_module.approval_blockers(package)
    assert [b["kind"] for b in blockers] == ["consistency"]
    assert blockers[0]["overridable"] is True

    refused = package_module.approve(ids["seeker"], [package["id"]], actor="t")
    assert refused["approved"] == []

    accepted = package_module.approve(
        ids["seeker"], [package["id"]], actor="t", override_reason="Checked by hand"
    )
    assert accepted["approved"] == [package["id"]]
    assert repo.get_package(package["id"], ids["seeker"])["status"] == "approved"


def test_an_approved_override_survives_to_the_send_paths() -> None:
    """FR-322/FR-324: the recorded reason is on the row, not only in the audit.

    Approval offered an override and both send paths refused it, so an
    overridden package could never actually be sent (E2E_1500 section 8.7).
    """
    from dreamjob.db.repositories import applications as repo
    from dreamjob.documents import package as package_module
    from dreamjob.documents.package import GenerationOptions

    ids = seed()
    package = package_module.generate(ids["seeker"], ids["opportunity"], actor="test")
    notes = dict(package["generation_notes"])
    notes["cv_document"]["experience"][0]["company"] = "Globex International"
    repo.update_package(package["id"], ids["seeker"], {"generation_notes": notes})
    package = package_module.run_consistency(
        ids["seeker"], repo.get_package(package["id"], ids["seeker"])
    )
    assert package["consistency_status"] == "fail"

    package_module.approve(
        ids["seeker"], [package["id"]], actor="t", override_reason="Checked by hand"
    )
    approved = repo.get_package(package["id"], ids["seeker"])
    assert approved["status"] == "approved"
    assert approved["consistency_override"] == "Checked by hand"

    # A regeneration is a fresh check, and the old reason does not answer it.
    package_module.generate(
        ids["seeker"],
        ids["opportunity"],
        GenerationOptions(instructions="redo"),
        package_id=package["id"],
        actor="t",
    )
    regenerated = repo.get_package(package["id"], ids["seeker"])
    assert regenerated["status"] == "draft"
    assert not regenerated.get("consistency_override")


def test_leak_failure_cannot_be_overridden() -> None:
    """NFR-206: a leak is never a judgement call."""
    from dreamjob.db.repositories import applications as repo
    from dreamjob.documents import package as package_module

    ids = seed()
    package = package_module.generate(ids["seeker"], ids["opportunity"], actor="test")
    repo.update_package(package["id"], ids["seeker"], {"leak_scan_status": "fail"})
    package = repo.get_package(package["id"], ids["seeker"])

    blockers = package_module.approval_blockers(package)
    assert any(b["kind"] == "leak" and not b["overridable"] for b in blockers)
    result = package_module.approve(
        ids["seeker"], [package["id"]], actor="t", override_reason="I insist"
    )
    assert result["approved"] == []


def test_bulk_approval_requires_a_summary_and_records_it() -> None:
    """FR-324: bulk approval states what goes to whom, and it is audited."""
    from dreamjob.db.connection import query_all
    from dreamjob.documents import package as package_module

    ids = seed()
    first = package_module.generate(ids["seeker"], ids["opportunity"], actor="test")
    second = package_module.generate(ids["seeker"], ids["speculative"], actor="test")
    package_ids = [first["id"], second["id"]]

    with pytest.raises(package_module.NotApprovable):
        package_module.approve(ids["seeker"], package_ids, actor="t")

    summary = package_module.bulk_summary(ids["seeker"], package_ids)
    assert summary["count"] == 2
    assert summary["recipients"] == ["els.peeters@zenith.example"]
    assert summary["blocked"] == []

    result = package_module.approve(
        ids["seeker"], package_ids, actor="tester", summary="Two applications to Zenith"
    )
    assert sorted(result["approved"]) == sorted(package_ids)

    events = query_all(
        "SELECT detail FROM audit_event WHERE action = 'application_package.approve'"
    )
    assert len(events) == 1
    assert "Two applications to Zenith" in events[0]["detail"]
    assert "els.peeters@zenith.example" in events[0]["detail"]


def test_editing_reopens_an_approved_package() -> None:
    """FR-324: an edit is a new draft, re-checked before it can be approved again."""
    from dreamjob.documents import package as package_module

    ids = seed()
    package = package_module.generate(ids["seeker"], ids["opportunity"], actor="test")
    package_module.approve(ids["seeker"], [package["id"]], actor="t")

    edited = package_module.edit(
        ids["seeker"], package["id"], {"email_body": "Beste Els,\n\nKorte vraag.\n"}
    )
    assert edited["status"] == "draft"
    assert edited["approved_at"] is None
    assert "Korte vraag" in edited["email_body"]


def test_briefing_refresh_survives_a_sent_package() -> None:
    """FR-329: refreshed just before an interview, which is after dispatch."""
    from dreamjob.db.repositories import applications as repo
    from dreamjob.documents import package as package_module

    ids = seed()
    package = package_module.generate(ids["seeker"], ids["opportunity"], actor="test")
    repo.update_package(package["id"], ids["seeker"], {"status": "sent"})

    refreshed = package_module.generate(
        ids["seeker"], ids["opportunity"],
        package_module.GenerationOptions(parts=("briefing",)),
        package_id=package["id"], actor="test",
    )
    assert refreshed["status"] == "sent", "a briefing refresh must not withdraw a dispatch"
    assert Path(refreshed["briefing_pdf_path"]).is_file()

    with pytest.raises(package_module.GenerationError):
        package_module.generate(
            ids["seeker"], ids["opportunity"],
            package_module.GenerationOptions(parts=("cv", "email")),
            package_id=package["id"], actor="test",
        )


def test_retemplating_keeps_the_facts(tmp_path: Path) -> None:
    """FR-322: another template is a different layout, not a regeneration."""
    from dreamjob.documents import package as package_module
    from dreamjob.documents.templates import from_dict

    ids = seed(photo_path=_photo(tmp_path))
    package = package_module.generate(
        ids["seeker"], ids["opportunity"], package_module.GenerationOptions(cv_template="classic"),
        actor="test",
    )
    before = from_dict(package["generation_notes"]["cv_document"])

    updated = package_module.regenerate_cv_only(ids["seeker"], package["id"], template="modern")
    after = from_dict(updated["generation_notes"]["cv_document"])

    assert updated["cv_template"] == "modern"
    assert Path(updated["cv_pdf_path"]).is_file()
    assert [j.company for j in after.experience] == [j.company for j in before.experience]
    assert after.skills == before.skills


def test_generation_degrades_without_consent(tmp_path: Path) -> None:
    """CR-410: with no transfer consent recorded, no profile data reaches the API."""
    from dreamjob.documents import package as package_module

    ids = seed()
    client, reason = package_module.llm_for(ids["seeker"], None)
    assert client is None
    assert "consent" in reason.lower()

    package = package_module.generate(ids["seeker"], ids["opportunity"], actor="test")
    degradation = " ".join(package["generation_notes"].get("degradation") or [])
    assert "consent" in degradation.lower()


# ---------------------------------------------------------------------------
# The API surface (FR-324, FR-331, FR-344)
# ---------------------------------------------------------------------------


def _client(seeker_id: str, email: str = "you@example.com") -> TestClient:
    """Only this slice's router, with authentication stubbed to one job seeker."""
    from dreamjob.api.deps import CurrentSeeker, current_seeker
    from dreamjob.api.routers import applications as router_module

    app = FastAPI()
    app.include_router(router_module.router, prefix="/api/applications")
    app.dependency_overrides[current_seeker] = lambda: CurrentSeeker(
        id=seeker_id, email=email, display_name="Test", is_admin=False, locale="nl"
    )
    return TestClient(app)


def test_api_generate_preview_and_download() -> None:
    ids = seed()
    client = _client(ids["seeker"])

    templates = client.get("/api/applications/templates").json()
    assert {t["key"] for t in templates["cv"]} >= {"classic", "modern"}
    assert templates["never_sent"] == ["briefing", "motivation"]

    # background=False asks for the synchronous form; the browser asks for the
    # job (see the assertion below), because minutes of model calls behind a
    # spinner read as a hang.
    created = client.post(
        "/api/applications/generate",
        json={
            "opportunity_ids": [ids["opportunity"]],
            "cv_template": "classic",
            "background": False,
        },
    )
    assert created.status_code == 200, created.text
    body = created.json()
    assert body["mode"] == "inline"
    package_id = body["package"]["id"]
    assert body["package"]["attachments"] == ["cv.pdf"]

    assert client.get(f"/api/applications/{package_id}").status_code == 200
    resolved = client.get(f"/api/applications/by-opportunity/{ids['opportunity']}").json()
    assert resolved["id"] == package_id

    for kind, media in (("cv_pdf", "application/pdf"), ("briefing", "application/pdf")):
        response = client.get(f"/api/applications/{package_id}/documents/{kind}")
        assert response.status_code == 200, kind
        assert response.headers["content-type"] == media
    assert client.get(f"/api/applications/{package_id}/documents/nope").status_code == 404

    edited = client.patch(
        f"/api/applications/{package_id}", json={"email_subject": "Sollicitatie Zenith"}
    )
    assert edited.status_code == 200
    assert edited.json()["email_subject"] == "Sollicitatie Zenith"

    listing = client.get("/api/applications/").json()
    assert listing["counts"] == {"draft": 1}


def test_api_bulk_approval_requires_a_summary() -> None:
    ids = seed()
    client = _client(ids["seeker"])
    packages = [
        client.post(
            "/api/applications/generate",
            json={"opportunity_ids": [opportunity], "background": False},
        ).json()["package"]["id"]
        for opportunity in (ids["opportunity"], ids["speculative"])
    ]

    refused = client.post("/api/applications/approve", json={"package_ids": packages})
    assert refused.status_code == 400
    assert "summary" in refused.json()["detail"].lower()

    summary = client.post(
        "/api/applications/approval-summary", json={"package_ids": packages}
    ).json()
    assert summary["count"] == 2
    assert summary["recipients"] == ["els.peeters@zenith.example"]

    approved = client.post(
        "/api/applications/approve",
        json={"package_ids": packages, "summary": "Two applications to Zenith"},
    )
    assert approved.status_code == 200
    assert sorted(approved.json()["approved"]) == sorted(packages)


def test_api_refuses_another_seekers_package() -> None:
    """FR-344: a package is only ever reachable by the job seeker who owns it."""
    from dreamjob.db.connection import insert_row, utcnow

    ids = seed()
    package_id = (
        _client(ids["seeker"])
        .post(
            "/api/applications/generate",
            json={"opportunity_ids": [ids["opportunity"]], "background": False},
        )
        .json()["package"]["id"]
    )
    intruder = insert_row(
        "job_seeker",
        {"email": "other@example.com", "display_name": "Other", "locale": "en",
         "created_at": utcnow(), "updated_at": utcnow()},
    )
    other = _client(intruder, "other@example.com")

    assert other.get(f"/api/applications/{package_id}").status_code == 404
    assert other.get(f"/api/applications/{package_id}/documents/cv_pdf").status_code == 404
    assert other.get("/api/applications/").json()["packages"] == []


def test_a_request_refused_as_too_large_is_retried_with_a_shorter_answer() -> None:
    from dreamjob.documents._llm import MAX_OUTPUT_TOKENS, complete_json
    from dreamjob.llm.client import RequestTooLarge

    class Groq:
        def __init__(self) -> None:
            self.asked: list[int] = []

        def request_token_ceiling(self, task: str) -> int:
            return 8_000

        def complete_json(self, task: str, system: str, user: str, **kwargs: int) -> dict:
            self.asked.append(kwargs["max_tokens"])
            if len(user) // 4 + kwargs["max_tokens"] > 8_000:
                raise RequestTooLarge("413")
            return {"ok": True}

    groq = Groq()
    assert complete_json(groq, "generate.motivation", "", "u" * 20_000) == {"ok": True}
    assert groq.asked == [MAX_OUTPUT_TOKENS, 2_200]
    groq = Groq()
    with pytest.raises(RequestTooLarge):
        complete_json(groq, "generate.motivation", "", "u" * 28_000)
    assert len(groq.asked) == 1, "no room for an answer, so no second refusal"


def test_a_shorter_answer_that_is_cut_off_still_goes_to_the_chat_model() -> None:
    from dreamjob.documents._llm import MAX_OUTPUT_TOKENS, complete_json
    from dreamjob.llm.client import RequestTooLarge, TruncatedResponse

    class Groq:
        def request_token_ceiling(self, task: str) -> int:
            return 8_000

        def complete_json(self, task: str, system: str, user: str, **kwargs: object) -> dict:
            if kwargs["max_tokens"] == MAX_OUTPUT_TOKENS:
                raise RequestTooLarge("413")
            if kwargs.get("prefer_strong") is not False:
                raise TruncatedResponse("cut off")
            return {"ok": True}

    assert complete_json(Groq(), "generate.motivation", "", "u" * 20_000) == {"ok": True}


def test_the_motivation_prompt_carries_the_projects_and_the_cv_skills(tmp_path: Path) -> None:
    from dreamjob.documents.motivation import generate_motivation

    class Reader:
        user = ""

        def complete_json(self, task: str, system: str, user: str, **kwargs: object) -> dict:
            self.user = user
            return {}

    inputs = _inputs_with(
        projects=[{"title": "Ledger search", "detail": "RAG with FastAPI and Docker."}, "Radar"],
        top_skills=["Terraform"],
        languages=[{"language": "Dutch", "proficiency": "B1"}],
    )
    reader = Reader()
    generate_motivation(inputs, output_dir=tmp_path, language="en", llm=reader)
    assert "RAG with FastAPI and Docker." in reader.user and "Terraform" in reader.user
    assert '"Dutch"' in reader.user and '"Radar"' in reader.user


def test_a_non_breaking_hyphen_prints_as_a_hyphen() -> None:
    from dreamjob.documents.pdf_builder import escape

    assert escape("real\u2011time") == "real-time"


@pytest.mark.parametrize(
    ("summary", "expected"),
    [
        ("Ten years in the Benelux tech\nscene, mostly Go.\n\nHobby: chess.",
         "Ten years in the Benelux tech scene, mostly Go."),
        ("One whole sentence. " + "Word " * 100, "One whole sentence."),
        ("I build back ends.\n- Built APIs\n- Led a team", "I build back ends."),
        ("- Built APIs\n- Led a team", "- Built APIs"),
        ("I build back ends.\n\u2014 Built APIs\n\u2014 Led a team", "I build back ends."),
        ("I build back ends.\n\u00b7 Built APIs\n\u00b7 Led a team", "I build back ends."),
        ("I build back ends.\n-Built APIs\n-Led a team", "I build back ends."),
        ("I build back ends.\n\u2022dbt models", "I build back ends."),
        ("I moved a cloud\n-based stack and cut costs by\n-5 % a year.",
         "I moved a cloud-based stack and cut costs by -5 % a year."),
        ("I build back ends.\n1. Built APIs\n2. Led a team", "I build back ends."),
        ("Ich leite das Team seit dem\n1. März 2020.", "Ich leite das Team seit dem 1. März 2020."),
        ("Ich leite das Team seit dem\n1. März 2020.\n\n1. Built APIs\n2. Led a team",
         "Ich leite das Team seit dem 1. März 2020."),
        ("I build back ends.\n1. Marketing\n\n2. Sales", "I build back ends."),
        ("I build back ends.\n1. August Health rollout\n2. Sales", "I build back ends."),
        ("I cut costs by\n20. Then I led a team.", "I cut costs by 20. Then I led a team."),
    ],
)
def test_the_plain_email_quotes_the_first_paragraph_of_the_summary(
    summary: str, expected: str
) -> None:
    """A LinkedIn PDF wraps its lines; a wrap is not the end of a paragraph."""
    from dreamjob.documents.intro_email import _fallback_body
    from dreamjob.documents.templates import CvDocument

    inputs = {"opportunity": {"title": "Engineer"}, "company": {"name": "Zenith"}}
    body = _fallback_body(inputs, CvDocument(summary=summary), "en", speculative=False)
    assert body.split("\n\n")[1] == expected
