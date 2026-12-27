"""The search must look where the seeker is and for what they asked (FR-142, FR-144).

Three defects, all found in the live installation, all with the same effect: a
campaign collected the whole world and ranked it.

* ``location_matches`` accepted any record it could not place, so every ATS job
  without coordinates passed regardless of its country.
* ``propose_directives`` built a location with an area but no country list, so
  the country rule could never fire.
* ``propose_directives`` read the seniority level off the career *history*, so a
  request for hands-on individual-contributor work became a manager-to-VP
  search.

Each test below pins the corrected behaviour, and the first two pin the exact
failure that produced 43,400 opportunities from 9,000 km away.
"""

from __future__ import annotations

import pytest
from dreamjob.pipeline.directives import (
    DirectiveSetPayload,
    JobContentDirectives,
    LocationArea,
    LocationDirectives,
    ManagementScope,
    Seniority,
    WorkArrangement,
    WorkArrangementDirectives,
    location_matches,
    propose_directives,
    role_relevance,
)


def _directives(
    *,
    countries: list[str] | None = None,
    titles: list[str] | None = None,
    families: list[str] | None = None,
    must: list[str] | None = None,
    arrangements: list[WorkArrangement] | None = None,
) -> DirectiveSetPayload:
    return DirectiveSetPayload(
        name="test",
        job_content=JobContentDirectives(
            target_titles=titles if titles is not None else ["Backend Engineer"],
            function_families=families or [],
            must_have_skills=must or [],
        ),
        location=LocationDirectives(
            areas=[
                LocationArea(
                    label="Brussels, Belgium",
                    latitude=50.8467,
                    longitude=4.3525,
                    radius_km=35.0,
                    country_code="BE",
                )
            ],
            countries=countries if countries is not None else ["BE"],
        ),
        work_arrangement=WorkArrangementDirectives(
            arrangements=arrangements if arrangements is not None else [WorkArrangement.HYBRID]
        ),
    )


# ---------------------------------------------------------------------------
# FR-144: the country rule decides, and "unplaceable" is not "in scope"
# ---------------------------------------------------------------------------


def test_a_known_out_of_scope_country_is_rejected_without_coordinates():
    """A German job with no coordinates must not pass on being unplaceable."""
    d = _directives()
    assert location_matches(d, None, None, "DE") is False
    assert location_matches(d, None, None, "de") is False  # case-insensitive


def test_a_known_in_scope_country_is_accepted():
    assert location_matches(_directives(), None, None, "BE") is True


def test_a_record_with_neither_country_nor_coordinates_is_rejected():
    """This is the case that used to accept every job on earth."""
    assert location_matches(_directives(), None, None, None) is False


def test_the_defect_reproduces_when_the_country_list_is_empty():
    """The exact failure: an area-only directive accepted the whole world.

    ``countries`` empty made the country rule unreachable, and the unplaceable
    branch returned ``not countries`` -> True.
    """
    area_only = _directives(countries=[])
    assert location_matches(area_only, None, None, "DE") is False
    assert location_matches(area_only, None, None, "US") is False
    assert location_matches(area_only, None, None, None) is False


def test_a_nearby_record_with_coordinates_is_accepted():
    # ~5 km from the Brussels centre.
    assert location_matches(_directives(), 50.88, 4.35, None) is True


def test_a_distant_record_with_coordinates_is_rejected():
    # Paris.
    assert location_matches(_directives(), 48.8566, 2.3522, None) is False


def test_a_remote_role_passes_when_remote_is_accepted():
    """'Brussels or remote' must keep the remote roles that carry no place."""
    d = _directives(arrangements=[WorkArrangement.REMOTE])
    assert location_matches(d, None, None, None, remote=True) is True
    # ...but not when remote is not among the accepted arrangements.
    assert location_matches(_directives(), None, None, None, remote=True) is False


def test_no_location_directives_means_everything_passes():
    d = _directives(countries=[])
    d.location.areas = []
    d.location.home_location = None
    assert location_matches(d, None, None, "DE") is True


# ---------------------------------------------------------------------------
# FR-142: a role that is not the kind of work asked for is not an opportunity
# ---------------------------------------------------------------------------


def test_an_unrelated_role_is_out_of_scope():
    d = _directives()
    assert role_relevance(d, "Serveringspersonnel", "Hospitality") == "role_out_of_scope"
    assert role_relevance(d, "Childcare & Homework Tutor", "Education") == "role_out_of_scope"


def test_a_matching_title_is_in_scope():
    assert role_relevance(_directives(), "Senior Backend Engineer", "Engineering") is None


def test_a_matching_function_family_is_in_scope_even_with_an_odd_title():
    d = _directives(titles=[], families=["software engineering"])
    assert role_relevance(d, "Member of Technical Staff", "Software Engineering") is None


@pytest.mark.parametrize(
    ("skill", "body", "kept"),
    [
        ("SQL", "Maintain PostgreSQL databases.", True),
        ("SQL", "MySQL and PHP", True),
        ("SQL", "A sqlish dialect", False),
        ("PostgreSQL", "SQL Server", False),
        ("PostgreSQL", "MySQL and PHP", False),
        ("Machine learning", "You ship ML models.", True),
        ("NLP", "AI products", True),
        ("NLP", "J'ai un poste", False),
        ("AI", "Si je n'ai pas de permis", False),
        ("AI", "Je t\u2019ai vu, j'y ai cru", False),
        ("AI", "Vous suivez l'AI Act", True),
    ],
)
def test_a_skill_is_matched_under_its_other_names(skill: str, body: str, kept: bool):
    d = _directives(titles=[], must=[skill])
    assert (role_relevance(d, "Administrator", None, body) is None) is kept


@pytest.mark.parametrize(
    ("wanted", "title", "kept"),
    [
        ("Data Scientist", "Datamanager", True),
        ("Data Scientist", "Team Lead Datawarehouse & BI", True),
        ("Data Scientist", "Datawetenschapper", True),
        ("Data Scientist", "Analyste de données", True),
        ("Data Scientist", "Analista de datos", True),
        ("Data Scientist", "Datenanalyst (m/w/d)", True),
        ("Datamanager", "Data Manager", True),
        ("Software Engineer", "Softwareentwickler", True),
        ("Data Scientist", "Data Center Technician", False),
        ("Data Scientist", "Technicien centre de données", False),
        ("Data Scientist", "Técnico centro de datos", False),
        ("Data Scientist", "Techniker Rechenzentrum", False),
        ("Data Scientist", "Datacentertechnicus", False),
        ("Data Scientist", "Data Entry Clerk", False),
        ("Data Scientist", "Agent de saisie de données", False),
        ("Data Scientist", "Database Administrator", False),
        ("Data Scientist", "Administrateur de bases de données", False),
        ("Data Scientist", "Datenbankadministrator", False),
        ("Entwickler", "Datenbankentwickler", True),
        ("Database Engineer", "Datenbankengineer", True),
        ("Data Engineer", "Datenplattform", True),
        ("Data Center Manager", "Data Center Technician", True),
        ("Data Scientist", "Lead, Data Centre of Excellence", True),
        ("Account Manager", "Accountant", False),
        ("Product Owner", "Productiemedewerker", False),
    ],
)
def test_the_subject_of_a_title_is_read_in_five_languages(wanted: str, title: str, kept: bool):
    d = _directives(titles=[wanted], families=[], must=[])
    assert (role_relevance(d, title, None) is None) is kept


def test_a_skill_is_found_as_the_title_spells_it():
    d = _directives(titles=[], families=[], must=["Datawarehouse", "bases de données"])
    assert role_relevance(d, "Datawarehouse Medewerker", None) is None
    assert role_relevance(d, "Administrateur de bases de données", None) is None


def test_a_target_is_found_as_the_description_spells_it():
    d = _directives(titles=["Administrateur de bases de données"], families=[], must=[])
    body = "Vous êtes administrateur de nos bases de données."
    assert role_relevance(d, "Technicien IT", None, body) is None


def test_asking_for_data_entry_does_not_ask_for_data_centres():
    d = _directives(titles=["Data Scientist"], families=[], must=["data entry"])
    assert role_relevance(d, "Data Entry Clerk", None) is None
    assert role_relevance(d, "Data Center Technician", None) == "role_out_of_scope"


@pytest.mark.parametrize("subject", ["Machine Learning", "Artificial Intelligence"])
def test_a_subject_of_two_words_in_the_body_is_enough(subject: str):
    """Its alias is one keyword, and one keyword in a body is an incidental word."""
    d = _directives(titles=[f"{subject} Engineer"])
    assert role_relevance(d, "Researcher", None, f"We build {subject.lower()} models.") is None
    assert role_relevance(d, "Researcher", None, "We like AI and ML.") == "role_out_of_scope"


@pytest.mark.parametrize("title", ["BI Engineers", "BI Engineering Lead", "BI Developers"])
def test_a_bi_title_is_data_and_analytics(title: str):
    from dreamjob.pipeline.opportunities import infer_function_family

    assert infer_function_family(title) == "data & analytics"


def test_a_must_have_skill_in_the_posting_is_in_scope():
    """An oddly titled role is still caught by the subjects it names."""
    d = _directives(must=["Python"])
    assert (
        role_relevance(d, "Founding Engineer", "Engineering", "We build with Python.") is None
    )


def test_no_titles_and_no_families_means_no_gate():
    d = _directives(titles=[], families=[])
    assert role_relevance(d, "Anything At All", "Whatever") is None


def test_a_compound_directive_target_title_still_matches_its_short_form():
    """Regression: the live autopilot set named its targets as prose.

    "Software Architect" is only 2 of the 5 words of "Hands-on Software
    Architect / Lead Engineer", so the 50% rule scored it out and - with
    function_families and must_have_skills both empty - the directive gate
    rejected the whole corpus, relevant titles included.
    """
    d = _directives(titles=["Hands-on Software Architect / Lead Engineer"], families=[], must=[])
    assert role_relevance(d, "Software Architect", None) is None
    assert role_relevance(d, "Software Engineer", None) is None
    assert role_relevance(d, "Senior Software Architect", "Software Engineering") is None


def test_a_declared_directive_synonym_matches_even_with_empty_families_and_skills():
    d = _directives(titles=["Hands-on Software Architect / Lead Engineer"], families=[], must=[])
    d.job_content.title_synonyms = ["Solution Architect"]
    assert role_relevance(d, "Solution Architect", None) is None


def test_a_degraded_directive_set_falls_back_to_target_title_keywords():
    d = _directives(titles=["Software Security Architect"], families=[], must=[])
    # One distinctive word of a target title in the vacancy title is enough...
    assert role_relevance(d, "Software Associate", None) is None
    # ...and two of them in the body are, where one mention could be noise.
    assert (
        role_relevance(d, "Founding Member", None, "Security is taken seriously in our software.")
        is None
    )


def test_a_degraded_directive_set_still_rejects_a_genuinely_unrelated_role():
    d = _directives(titles=["Software Security Architect"], families=[], must=[])
    assert (
        role_relevance(d, "Logistiek Medewerker", None, "Parcels are sorted and loaded.")
        == "role_out_of_scope"
    )
    assert role_relevance(d, "Kinesitherapeut(e)", "Healthcare") == "role_out_of_scope"
    # A single incidental mention in the body is not a scope signal.
    assert (
        role_relevance(d, "Office Manager", None, "Some security training is provided.")
        == "role_out_of_scope"
    )


def test_the_directive_proposal_fills_families_and_skills_from_a_structural_composite():
    """Regression: a structural composite carries no competencies, and the
    catalogue cannot resolve its prose target titles, so the proposed set
    arrived with ``function_families: []`` and ``must_have_skills: []``.  The
    dream job still states both, and they are proposed from there (FR-147)."""
    composite = {
        "career_trajectory": [
            {"id": "career_trajectory:1", "text": "Independent Software Designer & Developer"}
        ],
        "core_competencies": [],
    }
    dream = {
        "statement": (
            "Back to designing and building software: object-oriented design, "
            "well-structured web applications, and the AI and data side. "
            "Security and privacy taken seriously."
        ),
        "target_roles": [{"title": "Hands-on Software Architect / Lead Engineer"}],
        "role_families": [
            {"family": "software engineering & architecture", "example_titles": ["Software Architect"]},
            {"family": "application security & privacy engineering", "example_titles": []},
        ],
        "responsibilities": [
            {"activity": "Shape and own the system architecture", "importance": "must"},
        ],
    }

    proposal = propose_directives(composite, dream, None)
    content = proposal.directives.job_content

    assert "software engineering & architecture" in content.function_families
    assert "application security & privacy engineering" in content.function_families
    assert {"object-oriented", "web application", "security", "privacy"} <= set(
        content.must_have_skills
    )
    assert (
        proposal.provenance["job_content.function_families"]
        == "dream_job_model.role_families"
    )
    assert proposal.provenance["job_content.must_have_skills"].startswith("dream_job_model")
    # ...and the gate now keeps the role the empty set had rejected.
    assert role_relevance(proposal.directives, "Software Architect", None) is None


def test_the_directive_proposal_infers_families_from_prose_target_titles():
    dream = {"target_roles": [{"title": "Hands-on Software Architect"}]}
    content = propose_directives(None, dream, None).directives.job_content
    assert "software engineering" in content.function_families


def test_the_directive_proposal_falls_back_to_profile_skills_when_silent():
    composite = {"core_competencies": []}
    profile = {"sections": {"top_skills": ["Python", "SQL"]}}
    content = propose_directives(composite, None, profile).directives.job_content
    assert content.must_have_skills == ["Python", "SQL"]


# ---------------------------------------------------------------------------
# The gate is actually applied when a vacancy becomes an opportunity
# ---------------------------------------------------------------------------


def _reject(record: dict, d: DirectiveSetPayload) -> str | None:
    from dreamjob.pipeline.opportunities import rejection_reason

    return rejection_reason(record, None, d)


def test_an_unrelated_role_never_becomes_an_opportunity():
    record = {
        "title": "Serveringspersonnel",
        "function_family": "Hospitality",
        "country": "NO",
        "work_arrangement": "onsite",
    }
    assert _reject(record, _directives()) == "role_out_of_scope"


def test_a_relevant_role_in_scope_survives_the_gate():
    record = {
        "title": "Senior Backend Engineer",
        "function_family": "Engineering",
        "country": "BE",
        "work_arrangement": "hybrid",
    }
    assert _reject(record, _directives()) is None


def test_a_relevant_role_out_of_country_is_rejected_on_location():
    record = {
        "title": "Senior Backend Engineer",
        "function_family": "Engineering",
        "country": "DE",
        "work_arrangement": "hybrid",
    }
    assert _reject(record, _directives()) == "outside_location_directives"


# ---------------------------------------------------------------------------
# FR-128 / FR-147: the directives follow the dream job, not the career history
# ---------------------------------------------------------------------------

_COMPOSITE = {
    "seniority": {
        "id": "seniority:1",
        "level": "director",
        "text": "Career reached director level; currently aiming at hands-on data and AI roles.",
    },
    "core_competencies": [{"id": "core_competencies:1", "text": "Software design"}],
    "career_trajectory": [
        {"id": "career_trajectory:1", "text": "Enterprise Strategy and Portfolio Director"}
    ],
}

_DREAM_JOB = {
    "target_roles": [{"title": "Senior Backend Engineer"}],
    "role_families": [{"family": "software engineering"}],
    "deal_breakers": [
        {"constraint": "Pure management responsibilities with no hands-on engineering"},
        {"constraint": "Business-unit leadership, pre-sales or strategy as the core mandate"},
    ],
    "implicit_preferences": [{"preference": "Hands-on; wants to write code and shape the architecture"}],
}

_PROFILE = {
    "sections": {"contact": {"location": "Brussels, Belgium"}},
}


def test_seniority_follows_the_dream_job_not_the_history():
    proposal = propose_directives(_COMPOSITE, _DREAM_JOB, _PROFILE)
    content = proposal.directives.job_content
    # The history said director; the dream job says senior. The dream job wins.
    assert content.seniority_min in (Seniority.MEDIOR, Seniority.SENIOR, Seniority.LEAD)
    assert content.seniority_max is not Seniority.VP
    assert content.seniority_max is not Seniority.DIRECTOR
    assert proposal.provenance["job_content.seniority_max"].startswith("dream_job_model")


def test_a_hands_on_request_does_not_propose_the_management_track():
    proposal = propose_directives(_COMPOSITE, _DREAM_JOB, _PROFILE)
    assert proposal.directives.job_content.management_scope is ManagementScope.INDIVIDUAL_CONTRIBUTOR
    assert "hands-on" in proposal.provenance["job_content.management_scope"]


def test_the_location_carries_a_country_so_the_country_rule_can_fire():
    proposal = propose_directives(_COMPOSITE, _DREAM_JOB, _PROFILE)
    assert proposal.directives.location.countries == ["BE"]


def test_the_history_still_decides_when_the_dream_job_is_silent():
    """The fallback is unchanged: no dream job, no contradiction to resolve."""
    proposal = propose_directives(_COMPOSITE, None, _PROFILE)
    # composite said director -> manager..vp, as before.
    assert proposal.directives.job_content.seniority_max is Seniority.VP


@pytest.mark.parametrize(
    ("title", "body", "expected"),
    [
        ("Accountant", "Je rapporteert aan de Finance Manager.", None),
        ("Network Engineer", "Vous serez responsable de la conception.", None),
        ("Data Engineer", "Je bouwt mee aan een intern dataplatform.", None),
        ("Data Architect", "Je werkt nauw samen met de Chief Data Officer.", None),
        ("Service Desk Engineer", "We zoeken een Medior engineer.", "medior"),
        ("Data Analyst", "Poste ouvert aux profils débutants.", "junior"),
        ("Finance Manager", "Junior profiles welcome.", "manager"),
        ("Data Internship", None, "intern"),
        ("Staff Data Scientist", None, "principal"),
        ("Marketing Assistant", "This is a 6-month internship.", "intern"),
    ],
)
def test_a_body_does_not_lend_the_job_someone_elses_level(
    title: str, body: str | None, expected: str | None
) -> None:
    """A level named in the body usually describes someone other than the hire."""
    from dreamjob.pipeline.opportunities import infer_seniority

    assert infer_seniority(title, body) == expected


@pytest.mark.parametrize(
    ("location", "expected"),
    [("Bordeaux", "FR"), ("Schaerbeek", "BE"), ("Malines", "BE"), ("Europe", "BE"),
     ("EU", "BE"), ("UK", "GB"), (None, "BE"), ("Hoboken", "BE")],
)
def test_the_adverts_town_outranks_the_employers_country(
    monkeypatch, location: str | None, expected: str
) -> None:
    """The employer's country is only the fallback, for a town nobody can place."""
    from dreamjob.pipeline import locate
    from dreamjob.pipeline.opportunities import normalise_vacancy

    # Placing the row on the map reads the database, and is not what is tested.
    monkeypatch.setattr(locate, "place_now", lambda record, company: record)
    record = normalise_vacancy({"title": "AI Engineer", "location": location}, {"country": "BE"})
    assert record["country"] == expected


@pytest.mark.parametrize(
    ("location", "expected"),
    [
        ("Saint-Gilles-Croix-de-Vie", None),
        ("Saint-Josse-sur-Mer", None),
        ("Mons-en-Barœul", None),
        ("Saint-Josse-ten-Noode", "BE"),
        ("Woluwe-Saint-Lambert", "BE"),
        ("Berchem-Sainte-Agathe", "BE"),
    ],
)
def test_a_french_compound_town_is_not_the_belgian_one_it_starts_with(
    location: str, expected: str | None
) -> None:
    from dreamjob.adapters.vacancy_source import country_from_location

    assert country_from_location(location) == expected


@pytest.mark.parametrize(
    ("location", "expected"),
    [("France, Belgium", "FR"), ("Bruxelles, Belgique", "BE"), ("Gent", "BE"), (None, "FR"),
     ("Berlin, Amsterdam", "FR"), ("Gent, Antwerpen", "BE"), ("Paris, Belgium", "BE"),
     ("Belfast, Northern Ireland, United Kingdom", "GB"), ("Belfast, Northern Ireland", "GB"),
     ("Dublin, Ireland", "IE"), ("Atlanta, Georgia, US", "US"), ("join us", "FR"),
     ("Remote (US/EU)", "FR"), ("Remote (US or anywhere)", "FR"),
     ("Germany, Brazil", "FR"), ("Duitsland, Brazilië", "FR"), ("Deutschland, Japan", "FR"),
     ("Allemagne, Brésil", "FR"), ("Alemania, México", "FR"), ("Remote (India/Japan)", "FR"),
     ("Berlin, Hamburg, Spanien", "FR"), ("Albuquerque, New Mexico, USA", "US"),
     ("Paris, Texas, United States", "US"), ("Saint-Gilles", "FR"),
     ("1060 Saint-Gilles", "BE"), ("Saint-Gilles, Bruxelles", "BE")],
)
def test_a_hiring_area_of_several_countries_is_not_one_of_them(
    location: str | None, expected: str
) -> None:
    """The employer's country stands, as when the advert says nothing."""
    from dreamjob.pipeline.opportunities import normalise_vacancy

    assert normalise_vacancy({"title": "x", "location": location}, {"country": "FR"})[
        "country"] == expected


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("<p><strong>Standorte:</strong> Frankfurt | Berlin (Hybrid) | "
         "<strong>Practice Area:</strong> Finance</p>", "DE"),
        ("Location: London (hybrid)", "GB"),
        ("Lieu : Lyon", "FR"),
        ("<h3>Location:</h3><p>Berlin</p>", "DE"),
        ("Standplaats: Utrecht", "NL"),
        ("Ubicación: Madrid, España", "ES"),
        ("Location: Germany or Brazil", "BE"),
        ("Location: Remote", "BE"),
        ("Our location in Berlin: a great office", "BE"),
        ("We serve clients in Germany.", "BE"),
        # The label starts within the part that is read, the place ends after it.
        ("x" * 1483 + "\nLocation: Paris, Texas, United States", "US"),
        ("x" * 1600 + "\nLocation: Berlin", "BE"),
        # Markup counts towards that part, though it is gone from the text.
        ("<b></b>" * 300 + "<p>We build.</p><p>Location: Berlin</p>", "BE"),
    ],
)
def test_an_advert_without_a_place_is_read_before_the_employer_decides(
    body: str, expected: str
) -> None:
    from dreamjob.pipeline.opportunities import normalise_vacancy

    record = normalise_vacancy({"title": "x", "description": body}, {"country": "BE"})
    assert record["country"] == expected
    stated = normalise_vacancy(
        {"title": "x", "description": body, "location": "Gent"}, {"country": "FR"}
    )
    assert stated["country"] == "BE", "the source's own location field comes first"


def test_a_list_of_towns_is_not_the_one_foreign_country_in_it() -> None:
    from dreamjob.adapters.vacancy_source import country_from_location

    assert country_from_location("Berlin, Hamburg, München, Spanien") == "DE"
    assert country_from_location("Dublin, Ohio, United States") == "US"
    american = "Berlin, Connecticut; Hamburg, New York; United States"
    assert country_from_location(american) == "US"
    assert country_from_location("Dublin, OH") == "US"
    # New York is a town of the list here, not the state Paris is in.
    assert country_from_location("Paris, New York, London") == "FR"
    assert country_from_location("Berlin, DE") == "DE"
    assert country_from_location("Amsterdam, NH") == "NL"
    assert country_from_location("London, Virginia Water") == "GB"


@pytest.mark.parametrize(
    ("title", "body", "kept"),
    [
        ("AI Engineer", None, True),
        ("Senior ML Engineer", None, True),
        ("Data Analyst", None, True),
        ("Artificial Intelligence Engineer", None, True),
        ("Ingénieur IA", None, True),
        ("GenAI Developer", None, True),
        ("Gen-AI Engineer", None, True),
        ("NLP Engineer", None, True),
        ("Machine-Learning Engineer", None, True),
        ("Deep Learning Engineer", None, True),
        ("A.I. Engineer", None, True),
        ("Researcher", "Join our data scientists.", True),
        ("Founding Engineer", "You bring AI and data to our product.", True),
        ("Electrical Engineer", None, False),
        ("Project Engineer", None, False),
        ("IT Engineer", None, False),
        ("Chauffeur", "J'ai besoin de vos data.", False),
        ("Chauffeur CE", "Daily deliveries. We protect your personal data.", False),
    ],
)
def test_a_short_word_of_the_target_title_is_what_tells_the_role_apart(
    title: str, body: str | None, kept: bool
) -> None:
    """ "AI engineer" asks for AI: "engineer" alone, or "ai" inside "daily", is no match."""
    d = _directives(titles=["AI engineer", "AI/ML engineer", "Data Scientist genai"],
                    families=[], must=[])
    assert (role_relevance(d, title, None, body) is None) is kept


def test_a_target_made_of_generic_words_still_matches():
    d = _directives(titles=["Engineering Manager"], families=[], must=[])
    assert role_relevance(d, "Engineering Manager Benelux", None) is None
    assert role_relevance(d, "Manager", None) is None


@pytest.mark.parametrize(
    ("target", "title", "kept"),
    [
        ("HR Manager", "Sales Manager", False),
        ("HR Manager", "Manager HR (m/f/x)", True),
        ("HR Manager", "HR Business Partner", True),
        ("HR Lead", "Senior HR Advisor", True),
        ("IT Engineer", "Electrical Engineer", False),
        ("IT Engineer", "IT Systems Engineer", True),
        ("C# Developer", "PHP Developer", False),
        ("C# Developer", "Senior C# .NET Developer", True),
        ("R&D Engineer", "Sales Engineer", False),
        ("Director of Engineering", "Engineering Director", True),
        ("Manager (m/f/x)", "Sales Manager", True),
    ],
)
def test_a_target_told_apart_by_a_word_of_one_or_two_letters(target, title, kept):
    d = _directives(titles=[target], families=[], must=[])
    assert (role_relevance(d, title, None) is None) is kept


def test_a_french_target_is_not_matched_on_its_generic_noun():
    d = _directives(titles=["Ingénieur IA"], families=[], must=[])
    assert role_relevance(d, "Ingénieur en intelligence artificielle", None) is None
    assert role_relevance(d, "Ingénieur électrique", None) == "role_out_of_scope"


def test_short_wanted_terms_are_matched_as_whole_words():
    skill = _directives(titles=["AI engineer"], families=[], must=["AI"])
    assert role_relevance(skill, "Chauffeur", None, "Daily deliveries") == "role_out_of_scope"
    assert role_relevance(skill, "Chauffeur", None, "J'ai 5 ans de route") == "role_out_of_scope"
    assert role_relevance(skill, "Chauffeur", None, "Une équipe IA") is None
    llm = _directives(titles=["AI engineer"], families=[], must=["LLM"])
    assert role_relevance(llm, "Founder", None, "We build LLMs") is None
    title = _directives(titles=["ML engineer"], families=[], must=[])
    assert role_relevance(title, "HTML Engineer", None) == "role_out_of_scope"
    bare = _directives(titles=["AI"], families=[], must=[])
    assert role_relevance(bare, "Aide soignant", None) == "role_out_of_scope"


def test_a_target_is_found_inside_a_dutch_compound_title():
    d = _directives(titles=["Ontwikkelaar"], families=[], must=[])
    assert role_relevance(d, "Softwareontwikkelaar", None) is None


def test_a_bi_engineer_works_in_data():
    from dreamjob.pipeline.opportunities import infer_function_family

    assert infer_function_family("Senior BI Engineer") == "data & analytics"
