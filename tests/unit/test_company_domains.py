"""Resolving a company's domain at scale (FR-301, FR-303, FR-304, FR-305, CR-405).

The contact ladder cannot spell an address before it knows a domain, and this
module is what gives it one for the 867 companies that carry none.  Everything
here runs against a throwaway SQLite file with DNS and HTTP stubbed, because
the rules worth testing are refusals: that a domain is never spelled from a
subset of a one-word name, that a page which only carries its own title is not
evidence, that a one-identifying-word name is not confirmed off a generic
top-level domain - the shape every namesake in the corpus had - and that a
company whose ladder produces nothing is written down as unresolved rather than
given a domain somebody else owns.
"""

from __future__ import annotations

import asyncio
import base64
import os
import secrets
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import dns.resolver
import pytest
from dreamjob.config import get_settings
from dreamjob.db.connection import execute, insert_row, query_all, query_one, utcnow
from dreamjob.db.repositories import company_domains as repo
from dreamjob.pipeline import apply_contacts
from dreamjob.pipeline import company_domains as pipeline
from dreamjob.pipeline import email_validate as validation

_ENV_KEYS = (
    "DREAMJOB_DATA_DIR",
    "DREAMJOB_DB_PATH",
    "DREAMJOB_MASTER_KEY",
    "DREAMJOB_SESSION_SECRET",
    "DREAMJOB_ENV",
    "DEEPSEEK_API_KEY",
)


@pytest.fixture(autouse=True)
def isolated_db(tmp_path: Path) -> Iterator[None]:
    saved = {k: os.environ.get(k) for k in _ENV_KEYS}
    os.environ["DREAMJOB_DATA_DIR"] = str(tmp_path / "data")
    os.environ["DREAMJOB_DB_PATH"] = str(tmp_path / "data" / "test.db")
    os.environ["DREAMJOB_MASTER_KEY"] = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()
    os.environ["DREAMJOB_SESSION_SECRET"] = secrets.token_urlsafe(32)
    os.environ["DREAMJOB_ENV"] = "development"
    os.environ["DEEPSEEK_API_KEY"] = ""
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
# Fixtures
# ---------------------------------------------------------------------------


def _company(name: str, *, country: str = "BE", domain: str | None = None, **extra: Any) -> str:
    return insert_row(
        "company",
        {
            "name": name,
            "normalised_name": name.lower(),
            "domain": domain,
            "country": country,
            "collected_at": utcnow(),
            **extra,
        },
    )


def _vacancy(company_id: str, **extra: Any) -> str:
    return insert_row(
        "vacancy",
        {
            "company_id": company_id,
            "title": "Data Engineer",
            "country": "BE",
            "posted_at": utcnow(),
            "collected_at": utcnow(),
            **extra,
        },
    )


def _page(body: str, *, title: str = "", lang: str = "nl") -> str:
    return f"<html lang='{lang}'><head><title>{title}</title></head><body>{body}</body></html>"


#: Enough prose that a page counts as one, plus the Belgian marker the gate
#: looks for when a domain is not on the market's own top-level domain.
_PROSE = (
    "<p>Wij zijn een onderneming in Belgie met kantoren in Gent en Antwerpen. "
    "Bel ons op +32 9 123 45 67 of kom langs. " * 4
    + "</p>"
)


def _offline(monkeypatch: pytest.MonkeyPatch, *, mx: bool = True) -> None:
    monkeypatch.setattr(
        pipeline.validation,
        "_resolve_mx",
        lambda domain, timeout=5.0: validation.MXResult(
            has_mx=mx, hosts=["mx.test"] if mx else []
        ),
    )


class _Page:
    def __init__(self, text: str, status_code: int = 200, url: str = "") -> None:
        self.text = text
        self.status_code = status_code
        self.url = url

    @property
    def ok(self) -> bool:
        return 200 <= self.status_code < 300


class _Egress:
    """One canned page per domain; anything else answers 404."""

    def __init__(self, pages: dict[str, str]) -> None:
        self.pages = pages
        self.requested: list[str] = []

    async def fetch(self, url: str, **_: Any) -> _Page:
        self.requested.append(url)
        for key, body in self.pages.items():
            if key in url:
                return _Page(body, 200, url)
        return _Page("", 404, url)


def _resolve(company_id: str, egress: _Egress, **kwargs: Any) -> pipeline.DomainOutcome:
    company = repo.companies_without_domain(10)[0]
    assert company["company_id"] == company_id
    return asyncio.run(
        pipeline.resolve_company(company, egress=egress, use_register=False, **kwargs)
    )


# ---------------------------------------------------------------------------
# Spelling
# ---------------------------------------------------------------------------


def test_a_subset_of_a_one_word_name_is_never_spelled() -> None:
    """CR-405: ``recruitment.be`` and ``absolute.be`` belong to somebody else."""
    house = pipeline.spellings("HOUSE OF RECRUITMENT SOLUTIONS BV", "BE")
    assert "recruitment.be" not in house
    assert "recruitment.com" not in house
    assert house[0] == "houserecruitmentsolutions.be"

    absolute = pipeline.spellings("ABSOLUTE@WORK BV", "BE")
    assert "absolute.be" not in absolute
    assert "absolutework.be" in absolute


def test_generic_words_are_dropped_only_when_two_identifying_words_survive() -> None:
    isar = pipeline.spellings("ISAR Aerospace Technologies GmbH", "DE")
    assert "isaraerospace.de" in isar
    # "Quality" alone is a word, not an identity, so the subset is not offered.
    assert "quality.be" not in pipeline.spellings("Quality Jobs@work BV", "BE")


def test_german_names_are_spelled_the_way_german_writes_them() -> None:
    spellings = pipeline.spellings("Rügamer & Steiner Consulting GmbH", "DE")
    assert "ruegamer-steiner.de" in spellings
    assert "rugamer-steiner.de" in spellings


def test_the_market_top_level_domain_is_tried_before_com() -> None:
    spellings = pipeline.spellings("Hoorcentrum Aerts BV", "BE")
    assert spellings.index("hoorcentrumaerts.be") < spellings.index("hoorcentrumaerts.com")


def test_a_board_is_never_a_candidate() -> None:
    assert pipeline._employer_domain("arbeitnow.fr") == ""
    assert pipeline._employer_domain("youtube.com") == ""
    assert pipeline._employer_domain("gmail.com") == ""
    assert pipeline._employer_domain("acmedata.be") == "acmedata.be"


def test_boilerplate_hosts_and_prose_fragments_are_never_candidates() -> None:
    """FR-303: a host many companies shared, or an extraction fragment, is not an id.

    The backup stage adopted these as employer domains on the live corpus -
    ``any.in`` was a fragment of "at any point in", ``greenhouse.com`` and
    ``employinc.com`` were the ATS vendors, ``wikipedia.org`` and ``team.blue``
    were links in page chrome - and addresses were then spelled on them.
    """
    for host in (
        "any.in", "ive.er", "ion.for", "ional.of", "ion.and", "ive.of",
        "greenhouse.com", "employinc.com", "wikipedia.org", "team.blue",
        "bruxellesformation.be", "actiris.brussels", "esempio.com",
        "feather-insurance.com",
    ):
        assert pipeline._employer_domain(host) == "", host
        assert pipeline._employer_domain(f"jobs.{host}") == "", host
    assert pipeline._employer_domain("acmedata.be") == "acmedata.be"


# ---------------------------------------------------------------------------
# The gate
# ---------------------------------------------------------------------------


def test_a_derived_domain_needs_more_than_a_mail_exchanger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CR-405: MX plus a page that is somebody else's is a rejection."""
    _offline(monkeypatch)
    company_id = _company("Acme Data BV")
    _vacancy(company_id)
    egress = _Egress({"acmedata.be": _page(_PROSE, title="A different company entirely")})

    outcome = _resolve(company_id, egress)

    assert outcome.status == "unresolved"
    assert outcome.domain is None
    assert any(j.outcome == "rejected" for j in outcome.judged)


def test_a_derived_domain_whose_page_names_the_company_is_confirmed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _offline(monkeypatch)
    company_id = _company("Acme Data BV")
    _vacancy(company_id)
    egress = _Egress({"acmedata.be": _page(f"<h1>Acme Data</h1>{_PROSE}", title="Acme Data")})

    outcome = _resolve(company_id, egress)

    assert outcome.status == "resolved"
    assert outcome.domain == "acmedata.be"
    assert outcome.source == pipeline.SOURCE_DERIVED


def test_a_page_that_is_only_a_title_is_not_evidence(monkeypatch: pytest.MonkeyPatch) -> None:
    """``konverthr.com`` answers 200 with its own name and nothing else."""
    _offline(monkeypatch)
    company_id = _company("Konvert HR NV")
    _vacancy(company_id)
    egress = _Egress({"konverthr": _page("", title="KonvertHR")})

    outcome = _resolve(company_id, egress)

    assert outcome.status == "unresolved"
    assert any("characters of text" in j.reason for j in outcome.judged)


def test_a_one_word_name_is_not_confirmed_off_a_generic_domain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ``adequat.eu`` rule: every namesake in the corpus had this shape."""
    _offline(monkeypatch)
    company_id = _company("Adéquat Belgium NV")
    _vacancy(company_id)
    # The page is titled exactly for the company and does show Belgium - and it
    # is a fencing shop.  Only the top-level domain separates the two.
    egress = _Egress({"adequat.eu": _page(_PROSE, title="Adéquat")})

    outcome = _resolve(company_id, egress)

    assert outcome.status == "unresolved"
    assert any("is not a BE domain" in j.reason for j in outcome.judged)


def test_a_one_word_name_is_confirmed_on_the_market_domain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _offline(monkeypatch)
    company_id = _company("Weerwerk VZW")
    _vacancy(company_id)
    egress = _Egress({"weerwerk.be": _page(_PROSE, title="Weerwerk")})

    outcome = _resolve(company_id, egress)

    assert outcome.status == "resolved"
    assert outcome.domain == "weerwerk.be"


def test_a_company_that_cannot_be_resolved_is_recorded_as_unresolved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _offline(monkeypatch, mx=False)
    company_id = _company("Nowhere Data Systems BV")
    _vacancy(company_id)

    report = asyncio.run(
        pipeline.resolve_domains(10, concurrency=2, use_register=False, egress=_Egress({}))
    )

    assert report.companies_resolved == 0
    assert report.companies_unresolved == 1
    row = repo.resolution_for(company_id)
    assert row is not None
    assert row["status"] == "unresolved"
    assert query_one("SELECT domain FROM company WHERE id = ?", (company_id,))["domain"] is None


# ---------------------------------------------------------------------------
# The rungs above derivation
# ---------------------------------------------------------------------------


def test_an_address_the_employer_published_is_taken_without_a_fetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _offline(monkeypatch)
    company_id = _company("Somewhere Else BV")
    _vacancy(company_id, description="Stuur je cv naar jobs@somewhere-else.be alstublieft.")
    egress = _Egress({})

    outcome = _resolve(company_id, egress)

    assert outcome.status == "resolved"
    assert outcome.domain == "somewhere-else.be"
    assert outcome.source == pipeline.SOURCE_VACANCY_TEXT
    assert egress.requested == []


def test_a_link_in_a_posting_is_a_candidate_and_not_a_verdict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A posting links partners and video as readily as it links its employer."""
    _offline(monkeypatch)
    company_id = _company("Partner Free Systems BV")
    _vacancy(company_id, description="Zie ook www.somebodyelse.be voor onze partner.")
    egress = _Egress({"somebodyelse.be": _page(_PROSE, title="Somebody Else")})

    outcome = _resolve(company_id, egress, derive=False)

    assert outcome.status == "unresolved"
    assert [j.outcome for j in outcome.judged] == ["rejected"]


# ---------------------------------------------------------------------------
# What is written down
# ---------------------------------------------------------------------------


def test_the_pass_writes_the_domain_the_refusals_and_the_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _offline(monkeypatch)
    company_id = _company("Acme Data BV")
    _vacancy(company_id)
    _vacancy(company_id)
    egress = _Egress({"acmedata.be": _page(f"<h1>Acme Data</h1>{_PROSE}", title="Acme Data")})

    report = asyncio.run(
        pipeline.resolve_domains(10, concurrency=2, use_register=False, egress=egress)
    )

    assert report.companies_resolved == 1
    assert report.domains_written == 1
    assert report.vacancies_unlocked == 2
    assert report.candidates_rejected == report.candidates_judged - 1

    assert query_one("SELECT domain FROM company WHERE id = ?", (company_id,))[
        "domain"
    ] == "acmedata.be"
    resolution = repo.resolution_for(company_id)
    assert resolution["status"] == "resolved"
    assert resolution["source"] == pipeline.SOURCE_DERIVED
    assert resolution["gate_version"] == "v2"
    assert resolution["vacancy_count"] == 2

    judged = query_all(
        "SELECT domain, outcome FROM company_domain_candidate WHERE company_id = ?",
        (company_id,),
    )
    assert ("acmedata.be", "confirmed") in [(r["domain"], r["outcome"]) for r in judged]
    assert repo.summary()["companies_with_domain"] == 1


def test_an_identity_verdict_never_reaches_the_domain_keyed_probe_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FR-305: two companies can spell to one domain, and the answer differs.

    ``apply_domain_probe`` is keyed on the domain, so only what is true of the
    domain - it does not resolve, it did not answer - may be cached there.
    """
    _offline(monkeypatch)
    company_id = _company("Acme Data BV")
    _vacancy(company_id)
    egress = _Egress({"acmedata.be": _page(f"<h1>Acme Data</h1>{_PROSE}", title="Acme Data")})

    _resolve(company_id, egress)

    outcomes = {
        row["domain"]: row["outcome"]
        for row in query_all("SELECT domain, outcome FROM apply_domain_probe")
    }
    assert "acmedata.be" not in outcomes
    assert set(outcomes.values()) <= {"no_mx", "unreachable"}


def test_a_revoked_domain_is_never_handed_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """NFR-402: the gate took this domain away once; it does not return it."""
    _offline(monkeypatch)
    company_id = _company("Acme Data BV")
    _vacancy(company_id)
    egress = _Egress({"acmedata.be": _page(f"<h1>Acme Data</h1>{_PROSE}", title="Acme Data")})

    outcome = asyncio.run(
        pipeline.resolve_company(
            repo.companies_without_domain(10)[0],
            egress=egress,
            use_register=False,
            revoked={(company_id, "acmedata.be")},
        )
    )

    assert outcome.status == "unresolved"
    assert any(j.outcome == "revoked" for j in outcome.judged)


def test_a_published_address_off_the_company_domain_is_not_taken(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``student@work.be`` is the government's portal, not Natuurwerk's domain."""
    _offline(monkeypatch)
    company_id = _company("Natuurwerk VZW")
    _vacancy(
        company_id,
        description="Ben je student? Schrijf je in via student@work.be. Zie www.natuurwerk.be.",
    )
    egress = _Egress({"natuurwerk.be": _page(f"<h1>Natuurwerk</h1>{_PROSE}", title="Natuurwerk")})

    outcome = _resolve(company_id, egress)

    assert outcome.domain == "natuurwerk.be"
    assert not pipeline.names_the_company("work.be", "Natuurwerk VZW")
    assert pipeline.names_the_company("absolutejobs.be", "ABSOLUTE@WORK BV")


def test_an_acronym_is_not_spelled_into_a_three_letter_domain() -> None:
    """``prs.com`` is titled "PRS" and belongs to somebody else entirely."""
    assert "prs.com" not in pipeline.spellings("P.R.S. NV", "BE")
    assert "prs.be" not in pipeline.spellings("P.R.S. NV", "BE")


def test_a_link_whose_page_calls_itself_the_company_is_taken(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _offline(monkeypatch)
    company_id = _company("Knowbe4")
    _vacancy(company_id, description="Lees meer op www.knowbe4.com over ons.")
    egress = _Egress({"knowbe4.com": _page(f"<h1>KnowBe4</h1>{_PROSE}", title="KnowBe4")})

    outcome = _resolve(company_id, egress, derive=False)

    assert outcome.status == "resolved"
    assert outcome.source == pipeline.SOURCE_VACANCY_LINK


# ---------------------------------------------------------------------------
# A DNS that does not answer
# ---------------------------------------------------------------------------


def _dns(monkeypatch: pytest.MonkeyPatch, mx: Exception, a: Exception) -> None:
    """Make every MX and A question fail with the given errors."""

    def _fail(self: Any, name: str, rdtype: str, **_: Any) -> None:
        raise mx if rdtype == "MX" else a

    monkeypatch.setattr(dns.resolver.Resolver, "resolve", _fail)


@pytest.mark.parametrize(
    ("mx", "a", "inconclusive"),
    [
        (dns.resolver.LifetimeTimeout, dns.resolver.LifetimeTimeout, True),
        (dns.resolver.NoNameservers, dns.resolver.NoNameservers, True),
        (dns.resolver.LifetimeTimeout, dns.resolver.NoAnswer, True),
        (dns.resolver.NoAnswer, dns.resolver.LifetimeTimeout, True),
        (dns.resolver.LifetimeTimeout, dns.resolver.NXDOMAIN, False),
        (dns.resolver.NXDOMAIN, dns.resolver.LifetimeTimeout, False),
        (dns.resolver.NXDOMAIN, dns.resolver.NXDOMAIN, False),
        (dns.resolver.NoAnswer, dns.resolver.NoAnswer, False),
    ],
)
def test_only_an_answer_says_a_domain_has_no_mail(
    monkeypatch: pytest.MonkeyPatch, mx: type, a: type, inconclusive: bool
) -> None:
    _dns(monkeypatch, mx(), a())

    result = validation.mx_for("astek.example")

    assert not result.has_mx
    assert result.inconclusive is inconclusive
    assert result.refusal == ("unreachable" if inconclusive else "no_mx")
    # Only a real answer is remembered.
    assert (query_one("SELECT 1 FROM email_domain_state") is None) is inconclusive


def test_an_address_is_not_invalid_because_the_dns_was_silent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _dns(monkeypatch, dns.resolver.LifetimeTimeout(), dns.resolver.LifetimeTimeout())

    assert validation.validate("an.peeters@astek.example").result == validation.UNKNOWN
    # Not sendable either, shared mailbox or not (the dispatcher takes valid and risky).
    assert validation.validate("jobs@astek.example").result == validation.UNKNOWN

    # And asked again as soon as the DNS answers, not when the cache expires.
    _offline(monkeypatch)
    again = validation.validate("jobs@astek.example", allow_smtp=False)
    assert (again.result, again.from_cache) == (validation.RISKY, False)


@pytest.mark.parametrize(
    ("error", "days", "walked"),
    [
        (dns.resolver.LifetimeTimeout, 4, True),
        (dns.resolver.LifetimeTimeout, 1, False),
        (dns.resolver.NXDOMAIN, 4, False),
    ],
)
def test_a_company_the_dns_did_not_answer_for_is_walked_again(
    monkeypatch: pytest.MonkeyPatch, error: type, days: int, walked: bool
) -> None:
    """The second pass finds the domain the first one could not look up."""
    company_id = _company("Weerwerk Gent BV")
    _vacancy(company_id)
    pages = {"weerwerkgent.be": _page(f"<h1>Weerwerk Gent</h1>{_PROSE}", title="Weerwerk Gent")}

    def walk() -> pipeline.DomainPassReport:
        return asyncio.run(
            pipeline.resolve_domains(10, use_register=False, egress=_Egress(pages))
        )

    _dns(monkeypatch, error(), error())
    assert walk().companies_unresolved == 1

    long_ago = (datetime.now(UTC) - timedelta(days=days)).isoformat(timespec="seconds")
    execute("UPDATE company_domain_resolution SET resolved_at = ?", (long_ago,))
    execute("UPDATE apply_domain_probe SET last_probed_at = ?", (long_ago,))
    _offline(monkeypatch)

    report = walk()

    assert report.companies_visited == int(walked)
    assert report.companies_resolved == int(walked)


def test_a_timeout_stored_as_no_mail_is_walked_again() -> None:
    """Rows written before the distinction existed say ``no_mx``."""
    company_id = _company("Weerwerk Gent BV")
    _vacancy(company_id)
    repo.record_resolution({"company_id": company_id, "company_name": "x", "status": "unresolved"})
    repo.record_candidates(
        company_id,
        [{"domain": "weerwerkgent.be", "outcome": "no_mx",
          "reason": "LifetimeTimeout/LifetimeTimeout"}],
    )

    assert repo.companies_without_domain(10) == []
    assert repo.companies_without_domain(10, unanswered_before="2999-01-01")
    # A refresh limited to older verdicts takes it as well.
    refresh = {"include_resolved": True, "resolved_before": "2000-01-01"}
    assert repo.companies_without_domain(10, **refresh) == []
    assert repo.companies_without_domain(10, unanswered_before="2999-01-01", **refresh)


@pytest.mark.parametrize(
    ("outcome", "evidence", "fresh"),
    [
        ("no_mx", "LifetimeTimeout/LifetimeTimeout", False),
        ("no_mx", "LifetimeTimeout/NXDOMAIN", True),
        ("no_mx", "NXDOMAIN/NXDOMAIN", True),
        ("unreachable", "HTTP 503", False),
        ("rejected", "LifetimeTimeout is named on the page", True),
    ],
)
def test_a_stored_timeout_is_trusted_for_days_not_a_month(
    outcome: str, evidence: str, fresh: bool
) -> None:
    """Rows written before the distinction existed say ``no_mx`` for a timeout."""
    five_days_ago = (datetime.now(UTC) - timedelta(days=5)).isoformat(timespec="seconds")
    row = {"outcome": outcome, "evidence": evidence, "last_probed_at": five_days_ago}

    assert apply_contacts.probe_is_fresh(row) is fresh


def _silent_verdict(company_id: str, days: int, reason: str) -> None:
    """A company refused ``days`` ago, for this reason."""
    repo.record_resolution({"company_id": company_id, "company_name": "x", "status": "unresolved"})
    repo.record_candidates(
        company_id, [{"domain": "weerwerkgent.be", "outcome": "unreachable", "reason": reason}]
    )
    long_ago = (datetime.now(UTC) - timedelta(days=days)).isoformat(timespec="seconds")
    execute("UPDATE company_domain_resolution SET resolved_at = ?", (long_ago,))


def test_companies_never_judged_come_before_the_ones_asked_again() -> None:
    """Name servers that are down for good must not fill a limited pass."""
    silent = _company("Weerwerk Gent BV")
    _vacancy(silent)
    _vacancy(silent, title="Second posting")
    _silent_verdict(silent, 4, "NoNameservers/NoNameservers")
    new = _company("Nieuw Bedrijf BV")
    _vacancy(new)

    rows = repo.companies_without_domain(10, unanswered_before="2999-01-01")

    assert [row["company_id"] for row in rows] == [new, silent]
    # A refresh judges the old verdicts again, so they don't wait behind the new.
    rows = repo.companies_without_domain(10, include_resolved=True, resolved_before="2999-01-01")
    assert [row["company_id"] for row in rows] == [silent, new]


@pytest.mark.parametrize(
    ("days", "reason", "found"),
    [
        (4, "NoNameservers/NoNameservers", True),
        (4, "DNS lookup failed", True),
        (1, "NoNameservers/NoNameservers", False),
        (4, "NXDOMAIN/NXDOMAIN", False),
    ],
)
def test_the_contact_pass_asks_again_after_a_silent_dns(
    monkeypatch: pytest.MonkeyPatch, days: int, reason: str, found: bool
) -> None:
    company_id = _company("Weerwerk Gent BV")
    _vacancy(company_id)
    _silent_verdict(company_id, days, reason)
    _offline(monkeypatch)
    pages = {"weerwerkgent.be": _page(f"<h1>Weerwerk Gent</h1>{_PROSE}", title="Weerwerk Gent")}

    domain, _, _ = asyncio.run(
        apply_contacts.derived_domain(
            {"company_id": company_id, "company_name": "Weerwerk Gent BV", "country": "BE"},
            egress=_Egress(pages),
        )
    )

    assert domain == ("weerwerkgent.be" if found else "")


@pytest.mark.parametrize("module", ["ladder", "candidates", "contacts"])
def test_an_old_silence_is_not_answered_from_the_mx_cache(
    monkeypatch: pytest.MonkeyPatch, module: str
) -> None:
    """An older row can hold a timeout as "no mail" for a week in the MX cache."""
    four_days_ago = (datetime.now(UTC) - timedelta(days=4)).isoformat(timespec="seconds")
    domain = "weerwerkgent.be"
    company_id = _company("Weerwerk Gent BV")
    validation.repo.save_domain_state(
        domain, {"has_mx": 0, "mx_hosts": [], "mx_checked_at": four_days_ago}
    )
    pipeline.apply_repo.record_domain_probe(
        domain, "no_mx", company_id=company_id, evidence="LifetimeTimeout/LifetimeTimeout"
    )
    execute("UPDATE apply_domain_probe SET last_probed_at = ?", (four_days_ago,))
    monkeypatch.setattr(
        validation, "_resolve_mx",
        lambda d: validation.MXResult(has_mx=True, hosts=[f"mail.{d}"]),
    )
    page = _page(f"<h1>Weerwerk Gent</h1>{_PROSE}", title="Weerwerk Gent")
    egress = _Egress({domain: page})

    if module == "contacts":
        verdict = asyncio.run(
            apply_contacts.confirm_domain(domain, "Weerwerk Gent BV", egress=egress)
        )
        assert verdict.outcome == "confirmed"
    elif module == "ladder":
        company = {"company_id": company_id, "company_name": "Weerwerk Gent BV"}
        verdict = asyncio.run(
            pipeline.judge(domain, company, source="x", market="BE", egress=egress)
        )
        assert verdict.outcome != "no_mx"
    else:
        outcome = pipeline.DomainOutcome(company_id, "Weerwerk Gent BV", 1)
        live = asyncio.run(
            pipeline._with_mail_exchanger([(domain, "x", "")], company_id, outcome)
        )
        assert [item[0] for item in live] == [domain]


@pytest.mark.parametrize(
    ("days", "reason", "selected"),
    [
        (4, "LifetimeTimeout/LifetimeTimeout", True),
        (1, "LifetimeTimeout/LifetimeTimeout", False),
        (4, "NXDOMAIN/NXDOMAIN", False),
    ],
)
def test_the_contact_passes_select_a_company_the_dns_did_not_answer_for(
    days: int, reason: str, selected: bool
) -> None:
    from dreamjob.db.repositories import apply as apply_repo

    company_id = _company("Weerwerk Gent BV")
    _vacancy(company_id)
    _silent_verdict(company_id, days, reason)
    apply_repo.record_resolution(company_id, {"status": "unreachable"})
    execute(
        "UPDATE apply_contact_resolution SET resolved_at = ?",
        ((datetime.now(UTC) - timedelta(days=days)).isoformat(timespec="seconds"),),
    )

    def ids(rows: list[dict[str, Any]]) -> list[str]:
        return [row["company_id"] for row in rows]

    expected = [company_id] if selected else []
    assert ids(apply_repo.companies_needing_contact(10)) == expected
    assert ids(
        apply_repo.companies_needing_contact(
            10, include_resolved=True, resolved_before="2000-01-01"
        )
    ) == expected
    assert ids(apply_repo.all_companies_for_contact(10)) == expected

    # A company never looked at goes first, even with fewer vacancies.
    _vacancy(company_id, title="Second posting")
    new = _company("Nieuw Bedrijf BV")
    _vacancy(new)
    assert ids(apply_repo.companies_needing_contact(10, order="vacancies")) == [new, *expected]


def test_a_mail_exchanger_found_after_a_silence_is_not_asked_for_twice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The second question of one pass could time out and lose the answer."""
    answers = [
        validation.MXResult(has_mx=True, hosts=["mail.weerwerkgent.be"]),
        validation.MXResult(has_mx=False, error="LifetimeTimeout", inconclusive=True),
    ]
    monkeypatch.setattr(validation, "_resolve_mx", lambda _d: answers.pop(0))

    first = validation.mx_for("weerwerkgent.be", recheck_negative=True)
    second = validation.mx_for("weerwerkgent.be", recheck_negative=True)

    assert first.has_mx and second.has_mx and second.from_cache


@pytest.mark.parametrize(
    ("days", "has_mx", "selected", "verdict"),
    [(4, True, True, "risky"), (4, False, True, None), (1, True, False, "risky")],
)
def test_a_contact_the_dns_was_silent_for_is_checked_again(
    monkeypatch: pytest.MonkeyPatch, days: int, has_mx: bool, selected: bool, verdict: str | None
) -> None:
    from dreamjob.db.repositories import apply as apply_repo
    from dreamjob.db.repositories import contacts as contacts_repo

    company_id = _company("Weerwerk Gent BV")
    _vacancy(company_id)
    _dns(monkeypatch, dns.resolver.LifetimeTimeout(), dns.resolver.LifetimeTimeout())
    silent = validation.validate("jobs@weerwerkgent.be")
    contact_id, _ = contacts_repo.upsert_contact(
        {
            "company_id": company_id,
            "email": "jobs@weerwerkgent.be",
            "email_validation": silent.result,
            "email_validation_detail": silent.detail,
            "shareable": 1,
        }
    )
    apply_repo.record_resolution(company_id, {"status": "reachable"})
    execute(
        "UPDATE apply_contact_resolution SET resolved_at = ?",
        ((datetime.now(UTC) - timedelta(days=days)).isoformat(timespec="seconds"),),
    )

    # One campaign's private address is not one the ladder can check again.
    execute("UPDATE contact SET shareable = 0, owning_campaign_id = 'other'")
    assert apply_repo.companies_needing_contact(10) == []
    execute("UPDATE contact SET shareable = 1, owning_campaign_id = NULL")

    expected = [company_id] if selected else []
    for rows in (
        apply_repo.companies_needing_contact(10),
        apply_repo.all_companies_for_contact(10),
    ):
        assert [row["company_id"] for row in rows] == expected

    _offline(monkeypatch)
    monkeypatch.setattr(
        validation, "_resolve_mx",
        lambda d: validation.MXResult(has_mx=has_mx, hosts=[f"mail.{d}"] if has_mx else []),
    )
    # Another page checked the address first: the stored contact still learns it.
    validation.validate("jobs@weerwerkgent.be", allow_smtp=False)
    checked_at = "2026-01-02T03:04:05+00:00"
    execute("UPDATE email_validation_cache SET checked_at = ?", (checked_at,))
    outcome = asyncio.run(
        apply_contacts.resolve_company(
            {"company_id": company_id, "company_name": "Weerwerk Gent BV"},
            egress=_Egress({}),
        )
    )

    stored = query_one("SELECT * FROM contact WHERE id = ?", (contact_id,))
    assert stored["email_validation"] == (verdict or "invalid")
    assert stored["email_validated_at"] == checked_at, "the date of the check, not of the copy"
    assert (outcome.status == "reachable") is has_mx
    if has_mx:
        assert outcome.validation == verdict
        assert apply_repo.companies_needing_contact(10) == []
