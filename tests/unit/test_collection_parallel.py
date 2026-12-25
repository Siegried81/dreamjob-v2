"""Collection runs several rate-limit buckets at once, and counts honestly.

Every test here pins a defect from ``docs/Data_Gathering_Plan.md`` sections 2.4,
3 and 5.2 (items N5 and N7):

* the page loop was strictly serial and grouped by adapter, so a campaign's
  wall-clock was the *sum* of its per-domain waits - 5.5 h for a campaign
  NFR-103 gives four hours;
* per-tenant ATS vendors have one host per customer, so nothing kept the
  product from opening ten connections to one vendor (Recruitee answered 429 to
  11 of 56 such requests);
* requests were attributed to a plan item by diffing the egress client's global
  counters, which is only true while exactly one item runs at a time;
* a board that answered 404 produced an empty record list, and an empty record
  list was written down as ``done, 0 records, 0 errors``;
* a board's postings named their employer but never created one, so
  ``max_companies`` measured nothing and 38 companies carried ``source = NULL``
  in breach of FR-166;
* nothing ever removed a stored body, so a weekly refresh orphaned ~8 GB a year.

Nothing here touches the network: ``EgressClient.fetch`` is replaced by a
canned answer and the adapters are stubs in the normal registry.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from dreamjob.adapters.base import (
    AdapterCapabilities,
    NormalisedRecord,
    PlanItem,
    RawRecord,
    SourceAdapter,
    SourceType,
    register_adapter,
)
from dreamjob.config import get_settings
from dreamjob.db.connection import execute, insert_row, query_all, query_one, upsert_row, utcnow
from dreamjob.db.migrator import migrate
from dreamjob.db.repositories import campaigns as campaign_repo
from dreamjob.db.repositories import knowledge as kb_repo
from dreamjob.egress.client import EgressClient, FetchResult
from dreamjob.jobs.runner import JobContext, runner
from dreamjob.pipeline import collection


@pytest.fixture()
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("DREAMJOB_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("DREAMJOB_DB_PATH", str(tmp_path / "data" / "test.db"))
    get_settings.cache_clear()
    get_settings()
    migrate()
    yield
    get_settings.cache_clear()


@pytest.fixture()
def no_network(monkeypatch):
    """Every fetch answers 200 with an empty body, without leaving the process."""

    async def _fetch(self, url, **kwargs):
        return _answer(url, 200)

    monkeypatch.setattr(EgressClient, "fetch", _fetch)


def _answer(url: str, status: int) -> FetchResult:
    return FetchResult(
        url=url,
        status_code=status,
        text="{}",
        content=b"{}",
        headers={},
        from_cache=False,
        raw_document_id=None,
        content_hash="",
    )


# ---------------------------------------------------------------------------
# Fixtures: a job seeker, a campaign, a catalogue row, a run
# ---------------------------------------------------------------------------


def _seeker() -> str:
    return insert_row(
        "job_seeker",
        {"email": "buckets@example.com", "display_name": "Buckets",
         "created_at": utcnow(), "updated_at": utcnow()},
    )


def _campaign(seeker_id: str, **overrides) -> str:
    directive_id = insert_row(
        "directive_set",
        {"job_seeker_id": seeker_id, "name": "Buckets", "created_at": utcnow(),
         "job_content": {"target_titles": ["Data Engineer"]},
         "location": {"countries": ["BE"]}},
    )
    profile_id = insert_row(
        "profile_version",
        {"job_seeker_id": seeker_id, "version": 1, "sections": {}, "created_at": utcnow()},
    )
    return campaign_repo.create_campaign(
        seeker_id,
        {"name": "Buckets", "directive_set_id": directive_id, "profile_version_id": profile_id,
         "caps": {"max_pages": 50, "max_pages_per_source": 3}, **overrides},
    )


def _catalogue(adapter_key: str, **overrides) -> None:
    row = {
        "adapter_key": adapter_key,
        "display_name": adapter_key,
        "source_type": "job_board",
        "coverage_countries": ["BE"],
        "coverage_industries": [],
        "query_capabilities": AdapterCapabilities(pagination=False).__dict__,
        "access_method": "api",
        "rate_limit_rps": 0.5,
        "cost_per_call_eur": 0.0,
        "tos_status": "permitted",
        "enabled": 1,
        "requires_ack": 0,
        "updated_at": utcnow(),
    }
    row.update(overrides)
    upsert_row("source_catalogue", row, ["adapter_key"])


def _plan_item(campaign_id: str, adapter_key: str, query: dict, pages: int = 1) -> str:
    return campaign_repo.insert_plan_item(
        campaign_id,
        {"adapter_key": adapter_key, "native_query": query, "estimated_pages": pages,
         "created_at": utcnow()},
    )


def _run(campaign_id: str, seeker: str, checkpoint: dict | None = None) -> str:
    job_id = runner.create(collection.JOB_KIND, campaign_id=campaign_id, job_seeker_id=seeker)
    ctx = JobContext(job_id=job_id, campaign_id=campaign_id, job_seeker_id=seeker,
                     checkpoint=checkpoint or {})
    asyncio.run(collection.collection_worker(ctx))
    return job_id


def _items(campaign_id: str) -> dict[str, dict]:
    return {i["adapter_key"]: i for i in campaign_repo.list_plan_items(campaign_id)}


def _outcome(item: dict) -> dict:
    return ((item.get("caps") or {}).get("outcome")) or {}


# ---------------------------------------------------------------------------
# Stub adapters
# ---------------------------------------------------------------------------


class _Base(SourceAdapter):
    capabilities = AdapterCapabilities(pagination=False)

    def plan(self, directives, composite_profile, caps):
        return []

    async def fetch(self, item: PlanItem) -> list[RawRecord]:
        return []

    def parse(self, raw: RawRecord) -> list[dict]:
        return [dict(raw.meta)]

    def normalise(self, parsed: dict, raw: RawRecord) -> NormalisedRecord | None:
        return NormalisedRecord(entity_type="vacancy", data=dict(parsed))


class _Gate:
    """Two adapters that only finish if they are running at the same time."""

    alpha: asyncio.Event
    beta: asyncio.Event

    @classmethod
    def reset(cls) -> None:
        cls.alpha = asyncio.Event()
        cls.beta = asyncio.Event()


@register_adapter
class _Alpha(_Base):
    key = "par.alpha"
    display_name = "Alpha"
    source_type = SourceType.JOB_BOARD
    API = "https://alpha.test/jobs"
    requests = 3

    async def fetch(self, item: PlanItem) -> list[RawRecord]:
        _Gate.alpha.set()
        await asyncio.wait_for(_Gate.beta.wait(), 5.0)
        for n in range(type(self).requests):
            await self.egress.fetch(f"{self.API}?p={n}")
        return [RawRecord(url=self.API, content="{}", meta={"title": "Alpha Engineer"})]


@register_adapter
class _Beta(_Base):
    key = "par.beta"
    display_name = "Beta"
    source_type = SourceType.JOB_BOARD
    API = "https://beta.test/jobs"
    requests = 1

    async def fetch(self, item: PlanItem) -> list[RawRecord]:
        _Gate.beta.set()
        await asyncio.wait_for(_Gate.alpha.wait(), 5.0)
        for n in range(type(self).requests):
            await self.egress.fetch(f"{self.API}?p={n}")
        return [RawRecord(url=self.API, content="{}", meta={"title": "Beta Engineer"})]


@register_adapter
class _Tenant(_Base):
    """A per-tenant ATS: one host per customer, one rate limit for the vendor."""

    key = "par.tenant"
    display_name = "Tenant ATS"
    source_type = SourceType.ATS
    vendor = "recruitee"
    capabilities = AdapterCapabilities(pagination=False, company_lookup=True)
    API = "https://{slug}.recruitee.com/api/offers/"
    live = 0
    peak = 0

    @classmethod
    def slugs_of(cls, item) -> list[str]:
        query = item.native_query if hasattr(item, "native_query") else (
            item.get("native_query") or {}
        )
        slug = str((query or {}).get("slug") or "")
        return [slug] if slug else []

    @classmethod
    def has_slug(cls, item) -> bool:
        return bool(cls.slugs_of(item))

    async def fetch(self, item: PlanItem) -> list[RawRecord]:
        cls = type(self)
        cls.live += 1
        cls.peak = max(cls.peak, cls.live)
        try:
            slug = self.slugs_of(item)[0]
            for _ in range(3):
                await asyncio.sleep(0)  # any real request yields to the loop
            await self.egress.fetch(self.API.format(slug=slug))
            # Two postings whose employer is spelled two ways: one board, one
            # company, however inconsistently the board names its owner.
            return [
                RawRecord(url=self.API.format(slug=slug), content="{}",
                          meta={"title": title, "company_name_raw": name})
                for title, name in (
                    (f"Engineer at {slug}", f"{slug} NV"),
                    (f"Analyst at {slug}", f"{slug.upper()} N.V."),
                )
            ]
        finally:
            cls.live -= 1


@register_adapter
class _DeadBoard(_Base):
    """A company-lookup source whose endpoint answers 404 and says nothing."""

    key = "par.dead"
    display_name = "Dead Board"
    source_type = SourceType.DIRECTORY
    capabilities = AdapterCapabilities(pagination=False, company_lookup=True)
    API = "https://dead.test/api/companies"

    async def fetch(self, item: PlanItem) -> list[RawRecord]:
        result = await self.egress.fetch(self.API)
        return [] if not result.ok else [RawRecord(url=self.API, content="{}", meta={})]


@register_adapter
class _Aggregator(_Base):
    """An aggregator in the shape of EURES: an employer name, no board."""

    key = "par.aggregator"
    display_name = "Aggregator"
    source_type = SourceType.JOB_BOARD
    API = "https://europa.test/eures"

    async def fetch(self, item: PlanItem) -> list[RawRecord]:
        await self.egress.fetch(self.API)
        return [
            RawRecord(url=self.API, content="{}",
                      meta={"title": title, "company_name_raw": "Zephyr Logistics NV",
                            "country": "BE"})
            for title in ("Data Engineer", "Data Analyst")
        ]


@register_adapter
class _Site(_Aggregator):
    """A paginated per-company source that names an employer on every page."""

    key = "par.site"
    source_type = SourceType.WEBSITE
    capabilities = AdapterCapabilities(pagination=True)


@register_adapter
class _Pager(_Base):
    """A paginated board that names an employer nobody has seen on every page."""

    key = "par.pager"
    display_name = "Pager"
    source_type = SourceType.JOB_BOARD
    capabilities = AdapterCapabilities(pagination=True)
    API = "https://pager.test/jobs"
    EMPLOYERS = ("Alder", "Birch", "Cedar", "Dogwood", "Elm", "Fir", "Ginkgo", "Hazel", "Ivy",
                 "Juniper", "Kapok", "Larch")
    served = 0

    async def fetch(self, item: PlanItem) -> list[RawRecord]:
        await self.egress.fetch(self.API)
        name = self.EMPLOYERS[type(self).served]
        type(self).served += 1
        return [RawRecord(url=self.API, content="{}",
                          meta={"title": f"{name} Engineer", "company_name_raw": f"{name} NV",
                                "country": "BE"})]


@register_adapter
class _HalfDead(_Base):
    """A source one of whose two boards is gone: it still returns the other."""

    key = "par.half"
    display_name = "Half Dead"
    source_type = SourceType.JOB_BOARD
    API = "https://half.test/boards"

    async def fetch(self, item: PlanItem) -> list[RawRecord]:
        records = []
        for name in ("gone", "live"):
            result = await self.egress.fetch(f"{self.API}/{name}")
            if result.ok:
                records.append(
                    RawRecord(url=result.url, content="{}", meta={"title": f"Engineer ({name})"})
                )
        return records


@pytest.fixture(autouse=True)
def _reset_stubs():
    _Gate.reset()
    _Tenant.live = 0
    _Tenant.peak = 0
    _Pager.served = 0
    yield


# ---------------------------------------------------------------------------
# N5: buckets (FR-182, NFR-103)
# ---------------------------------------------------------------------------


def test_a_per_tenant_vendor_is_one_bucket_however_many_subdomains_it_has():
    """A vendor sees one client IP whatever the tenant host is (plan section 2.2)."""
    item = {"adapter_key": "ats.recruitee", "native_query": {"slug": "acme"}}
    assert collection._bucket_for(item, _Tenant()) == "*.recruitee.com"

    class _Personio(_Tenant):
        vendor = "personio"

    class _Teamtailor(_Tenant):
        vendor = "teamtailor"

    class _Workday(_Tenant):
        vendor = "workday"

    assert collection._bucket_for(item, _Personio()) == "*.jobs.personio.de"
    assert collection._bucket_for(item, _Teamtailor()) == "*.teamtailor.com"
    assert collection._bucket_for(item, _Workday()) == "*.myworkdayjobs.com"

    # A shared-host vendor is bucketed by its host, so two boards of it are
    # sequential against that host and parallel to everything else.
    assert collection._bucket_for({"adapter_key": "par.alpha"}, _Alpha()) == "alpha.test"
    # A plan item that names its own URL is bucketed by that URL's host.
    crawl = {"adapter_key": "website.crawler", "native_query": {"url": "https://acme.be/jobs"}}
    assert collection._bucket_for(crawl, _Base()) == "acme.be"
    # And a source whose host cannot be known stays as serial as it is today.
    assert collection._bucket_for({"adapter_key": "x.y"}, _Base()) == "adapter:x.y"


def test_sources_in_different_buckets_run_at_the_same_time(db, no_network):
    """NFR-103: the wall-clock is the longest bucket, not the sum of them.

    Each adapter waits for the other to start.  Under the serial loop this test
    cannot pass at all: the first source would wait five seconds for a source
    that only runs after it has finished.
    """
    seeker = _seeker()
    campaign_id = _campaign(seeker)
    for key in ("par.alpha", "par.beta"):
        _catalogue(key)
        _plan_item(campaign_id, key, {"queries": ["data"]})

    _run(campaign_id, seeker)

    items = _items(campaign_id)
    assert items["par.alpha"]["status"] == "done", items["par.alpha"]["last_error"]
    assert items["par.beta"]["status"] == "done", items["par.beta"]["last_error"]

    # ... and each item was charged its own requests, not the run's.  The old
    # measure diffed the client's global counters, so with two sources in flight
    # Beta's single request was reported as four.
    assert _outcome(items["par.alpha"])["requests"] == 3
    assert _outcome(items["par.beta"])["requests"] == 1


def test_two_boards_of_one_vendor_never_run_at_the_same_time(db, no_network):
    """Recruitee answered 429 to 11 of 56 requests spread over 10 tenants."""
    seeker = _seeker()
    campaign_id = _campaign(seeker)
    _catalogue("par.tenant", source_type="ats")
    for slug in ("alpha", "beta", "gamma"):
        _plan_item(campaign_id, "par.tenant", {"slug": slug})

    _run(campaign_id, seeker)

    assert _Tenant.peak == 1, f"{_Tenant.peak} boards of one vendor were read at once"
    assert len(query_all("SELECT id FROM vacancy")) == 6, "all three boards were read"


# ---------------------------------------------------------------------------
# N7: honest accounting (FR-185, NFR-403)
# ---------------------------------------------------------------------------


def test_a_source_whose_endpoint_answers_404_is_not_recorded_as_done(db, monkeypatch):
    """A refused request is a failure, not a source with nothing to offer."""

    async def _fetch(self, url, **kwargs):
        return _answer(url, 404)

    monkeypatch.setattr(EgressClient, "fetch", _fetch)
    seeker = _seeker()
    campaign_id = _campaign(seeker)
    _catalogue("par.dead", source_type="directory")
    _plan_item(campaign_id, "par.dead", {"companies": ["acme"]})

    _run(campaign_id, seeker)

    item = _items(campaign_id)["par.dead"]
    assert item["status"] == "failed", "a 404 that returned no rows is not 'done'"
    assert item["error_count"] == 1
    assert "HTTP 404" in (item["last_error"] or "")
    assert _outcome(item)["refused"] == 1
    assert _outcome(item)["requests"] == 1
    assert campaign_repo.get_campaign(campaign_id, seeker)["status"] == "failed"


# ---------------------------------------------------------------------------
# Company rows (FR-166, FR-186, DR-101)
# ---------------------------------------------------------------------------


def test_a_board_creates_the_company_whose_board_it_is(db, no_network):
    """FR-186: ``max_companies`` cannot measure companies nothing creates."""
    seeker = _seeker()
    campaign_id = _campaign(seeker)
    _catalogue("par.tenant", source_type="ats")
    _plan_item(campaign_id, "par.tenant", {"slug": "acme"})

    _run(campaign_id, seeker)

    companies = query_all("SELECT * FROM company")
    assert len(companies) == 1, "two spellings of one employer are one company"
    company = companies[0]
    assert (company["ats_vendor"], company["ats_slug"]) == ("recruitee", "acme"), (
        "the identity is the board, which is what the next campaign can read again"
    )
    # FR-166: 38 companies carried source = NULL because nothing recorded who
    # produced them.
    assert company["source"] == "par.tenant"
    provenance = kb_repo.provenance_for("company", company["id"])
    # The company-enrichment pass records its own provenance for the same
    # company (FR-341), so the board's row is no longer necessarily first. What
    # FR-166 requires is that the board that produced the company is recorded
    # and attributed to the plan item - not that it heads the list.
    board_rows = [p for p in provenance if p["adapter_key"] == "par.tenant"]
    assert board_rows, "the board that produced the company is recorded"
    assert board_rows[0]["source_plan_item_id"]

    vacancies = query_all("SELECT company_id FROM vacancy")
    assert len(vacancies) == 2
    assert {v["company_id"] for v in vacancies} == {company["id"]}

    # FR-185/FR-186: the run reports the company it collected for, which is
    # the number ``max_companies`` bounds and which used to be zero always.
    finished = query_one(
        "SELECT detail FROM audit_event WHERE action = 'campaign.collection_finished'"
    )
    assert '"companies": 1' in finished["detail"]


def test_a_board_whose_company_is_already_known_is_not_duplicated(db, no_network):
    """DR-101: the board identity resolves to the company that already runs it."""
    seeker = _seeker()
    campaign_id = _campaign(seeker)
    _catalogue("par.tenant", source_type="ats")
    known = kb_repo.insert_company(
        {"name": "Acme Group", "normalised_name": "acme group", "country": "BE",
         "ats_vendor": "recruitee", "ats_slug": "acme", "source": "seed",
         "collected_at": utcnow()}
    )
    _plan_item(campaign_id, "par.tenant", {"slug": "acme"})

    _run(campaign_id, seeker)

    assert [c["id"] for c in query_all("SELECT id FROM company")] == [known]
    assert {v["company_id"] for v in query_all("SELECT company_id FROM vacancy")} == {known}


# ---------------------------------------------------------------------------
# Hygiene: indexes and the orphan sweep (FR-183, DR-102)
# ---------------------------------------------------------------------------


def test_migration_093_indexes_the_scans_collection_repeats_per_row(db):
    """Without these the unresolved-company scan costs 18 ms per new vacancy."""
    names = {
        r["name"]
        for r in query_all("SELECT name FROM sqlite_master WHERE type = 'index'")
    }
    assert "idx_vacancy_company_name" in names
    assert "idx_prov_type_created" in names
    assert "idx_company_ats_board" in names


def _document(name: str, *, days_old: int, **overrides) -> str:
    settings = get_settings()
    path = settings.raw_dir / f"{name}.html"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("<html/>", encoding="utf-8")
    fetched = (datetime.now(UTC) - timedelta(days=days_old)).isoformat(timespec="seconds")
    values = {
        "url": f"https://example.test/{name}",
        "content_type": "text/html",
        "content_hash": name,
        "storage_path": str(path.relative_to(settings.abs_data_dir)),
        "byte_size": 7,
        "http_status": 200,
        "fetched_at": fetched,
    }
    values.update(overrides)
    return insert_row("raw_document", values)


def test_orphaned_raw_documents_are_pruned_after_the_retention_window(db):
    """~160 MB a week is orphaned by a weekly refresh and nothing evicted it."""
    settings = get_settings()
    orphan = _document("orphan", days_old=40)
    cited = _document("cited", days_old=40)
    recent = _document("recent", days_old=1)
    cached = _document("cached", days_old=40)
    kb_repo.record_provenance("vacancy", "v1", raw_document_id=cited, adapter_key="x")
    upsert_row(
        "http_cache",
        {"url_hash": "h", "url": "https://example.test/cached",
         "body_path": str(settings.raw_dir / "cached.html"), "status_code": 200,
         "fetched_at": utcnow(), "expires_at": "2099-01-01T00:00:00+00:00"},
        ["url_hash"],
    )

    assert collection.prune_raw_documents("campaign-1") == 1

    remaining = {r["id"] for r in query_all("SELECT id FROM raw_document")}
    assert orphan not in remaining, "nothing referred to it and it was 40 days old"
    assert remaining == {cited, recent, cached}
    assert not Path(settings.raw_dir / "orphan.html").exists(), "the body went with the row"
    assert Path(settings.raw_dir / "cached.html").exists(), (
        "a body a live cache entry still serves is not an orphan"
    )
    audit = query_one("SELECT detail FROM audit_event WHERE action = 'raw_document.pruned'")
    assert audit and '"documents": 1' in audit["detail"]


def test_a_refusal_is_still_counted_when_the_rest_of_the_page_worked(db, monkeypatch):
    """FR-185: a source that half answered is not a source that answered.

    The records it did collect are kept - dropping them would throw away
    requests already spent - but the 404 is counted against the plan item and
    named in its last error, instead of vanishing because something else on the
    same page succeeded.
    """

    async def _fetch(self, url, **kwargs):
        return _answer(url, 404 if url.endswith("/gone") else 200)

    monkeypatch.setattr(EgressClient, "fetch", _fetch)
    seeker = _seeker()
    campaign_id = _campaign(seeker)
    _catalogue("par.half")
    _plan_item(campaign_id, "par.half", {"queries": ["data"]})

    _run(campaign_id, seeker)

    item = _items(campaign_id)["par.half"]
    assert item["status"] == "done", "the board that answered was collected"
    assert item["records_collected"] == 1
    assert item["error_count"] == 1, "the board that did not answer was counted"
    assert "HTTP 404" in (item["last_error"] or "")
    assert _outcome(item)["refused"] == 1
    assert _outcome(item)["state"] == "succeeded"


def test_an_aggregators_employer_becomes_a_company_with_a_source(db, no_network):
    """FR-166: 38 companies carried ``source = NULL`` because nothing said who
    produced them.  An employer named on an advert is still a company, and the
    row it creates records the adapter and the plan item that found it."""
    seeker = _seeker()
    campaign_id = _campaign(seeker)
    _catalogue("par.aggregator")
    _plan_item(campaign_id, "par.aggregator", {"queries": ["data"]})

    _run(campaign_id, seeker)

    companies = query_all("SELECT * FROM company")
    assert len(companies) == 1
    assert companies[0]["name"] == "Zephyr Logistics NV"
    assert companies[0]["source"] == "par.aggregator", "no company row may be sourceless"
    assert {v["company_id"] for v in query_all("SELECT company_id FROM vacancy")} == {
        companies[0]["id"]
    }
    assert kb_repo.provenance_for("company", companies[0]["id"])


def _company_item(campaign_id: str, adapter_key: str, stage: int, pages: int = 1, **query) -> None:
    campaign_repo.insert_plan_item(
        campaign_id,
        {"adapter_key": adapter_key, "native_query": query, "estimated_pages": pages,
         "caps": {"stage": stage}, "created_at": utcnow()},
    )


def _capped_plan(seeker: str, **caps) -> str:
    """Four boards of three pages, then the websites and ATS boards of companies A to C."""
    campaign_id = _campaign(seeker, caps={"max_pages_per_source": 3, "max_companies": 2, **caps})
    paged = AdapterCapabilities(pagination=True).__dict__
    _catalogue("par.pager", query_capabilities=paged)
    _catalogue("par.site", source_type="website", query_capabilities=paged)
    _catalogue("par.tenant", source_type="ats")
    for n in range(4):
        _plan_item(campaign_id, "par.pager", {"queries": [f"data {n}"]}, pages=3)
    for name in "abc":
        _company_item(campaign_id, "par.site", campaign_repo.STAGE_DEEPEN, 2, company_id=name)
        _company_item(campaign_id, "par.tenant", campaign_repo.STAGE_HARVEST,
                      company_id=name, slug=name)
    return campaign_id


def _by_company(campaign_id: str) -> dict[tuple[str, str], dict]:
    return {
        (i["adapter_key"], i["native_query"]["company_id"]): i
        for i in campaign_repo.list_plan_items(campaign_id)
        if "company_id" in i["native_query"]
    }


def _stats(job_id: str) -> dict:
    row = query_one("SELECT checkpoint FROM job_run WHERE id = ?", (job_id,))
    return json.loads(row["checkpoint"])["stats"]


def test_the_company_cap_counts_the_companies_visited(db, no_network):
    """FR-186: the boards name twelve employers, and the cap of two still opens
    two companies, each with its website and its board."""
    seeker = _seeker()
    campaign_id = _capped_plan(seeker, max_pages=100)

    stats = _stats(_run(campaign_id, seeker))

    status = {k: i["status"] for k, i in _by_company(campaign_id).items()}
    assert status == {
        ("par.site", "a"): "done", ("par.tenant", "a"): "done",
        ("par.site", "b"): "done", ("par.tenant", "b"): "done",
        ("par.site", "c"): "planned", ("par.tenant", "c"): "planned",
    }
    left = _by_company(campaign_id)["par.tenant", "c"]
    assert left["last_error"] == "not started: max_companies (FR-186)"
    assert stats["companies_visited"] == 2 and stats["company_cap_hit"]
    assert _Pager.served == 12, "every search is still run"


def test_pages_a_closed_company_source_reserved_go_back_to_the_search(db, no_network):
    """FR-186: the page cap is spent in full, and is not blamed for the company cap."""
    seeker = _seeker()
    campaign_id = _capped_plan(seeker, max_pages=16)

    assert _stats(_run(campaign_id, seeker))["pages"] == 16
    assert _by_company(campaign_id)["par.site", "c"]["last_error"] == (
        "not started: max_companies (FR-186)"
    )


def test_a_resumed_run_counts_the_companies_already_visited(db, no_network):
    """NFR-401: an interrupted attempt's visits are read back from its pages."""
    seeker = _seeker()
    campaign_id = _capped_plan(seeker, max_pages=100)
    opened = _by_company(campaign_id)["par.site", "c"]["id"]

    _run(campaign_id, seeker, checkpoint={"completed": {opened: 1}})

    status = {k: i["status"] for k, i in _by_company(campaign_id).items()}
    assert status["par.site", "c"] == status["par.tenant", "c"] == "done"
    assert status["par.site", "b"] == status["par.tenant", "b"] == "planned"


def test_a_board_found_past_the_cap_is_planned_and_says_why(db, no_network):
    """FR-186: a board the run's own discovery found is not dropped in silence."""
    seeker = _seeker()
    campaign_id = _capped_plan(seeker, max_pages=100)
    insert_row("company", {"id": "d", "name": "Delta NV", "normalised_name": "delta",
                           "collected_at": utcnow(), "ats_vendor": "recruitee",
                           "ats_slug": "delta"})

    _run(campaign_id, seeker)

    found = _by_company(campaign_id)["par.tenant", "d"]
    assert found["status"] == "planned"
    assert found["last_error"] == "not started: max_companies (FR-186)"


def test_boards_that_hire_in_the_target_country_are_opened_first(db, no_network):
    """FR-164, FR-186: their places are held, from the websites read first as well."""
    seeker = _seeker()
    campaign_id = _campaign(seeker, caps={"max_pages": 100, "max_companies": 3})
    execute("UPDATE directive_set SET company_type = ?", (json.dumps(
        {"include_companies": [{"name": "E", "ats_vendor": "recruitee", "ats_slug": "e"}]}),))
    _catalogue("par.pager", source_type="ats")
    _catalogue("par.tenant", source_type="ats")
    _catalogue("par.site", source_type="website")
    for name in "ac":
        _company_item(campaign_id, "par.site", campaign_repo.STAGE_DEEPEN,
                      company_id=name, slug=name)
    for name in "abcd":
        insert_row("company", {"id": name, "name": name, "normalised_name": name,
                               "collected_at": utcnow()})
        _company_item(campaign_id, "par.pager" if name in "ab" else "par.tenant",
                      campaign_repo.STAGE_HARVEST, company_id=name, slug=name)
    for name in "bd":
        insert_row("vacancy", {"company_id": name, "title": "Data Engineer", "country": "BE",
                               "collected_at": utcnow()})

    _company_item(campaign_id, "par.tenant", campaign_repo.STAGE_HARVEST, slug="e")

    _run(campaign_id, seeker)

    opened = {i["native_query"]["slug"] for i in campaign_repo.list_plan_items(campaign_id)
              if i["status"] != "planned"}
    assert opened == {"b", "d", "e"}


def _hiring_company(name: str, adverts: int, **columns) -> None:
    insert_row("company", {"id": name, "name": name, "normalised_name": name,
                           "collected_at": utcnow(), **columns})
    for _ in range(adverts):
        insert_row("vacancy", {"company_id": name, "title": "Data Engineer", "country": "BE",
                               "collected_at": utcnow()})


def test_held_places_go_to_named_companies_then_to_the_most_adverts(db, no_network):
    """FR-164, FR-186: more candidates than places, so their rank decides."""
    seeker = _seeker()
    campaign_id = _campaign(seeker, caps={"max_pages": 100, "max_companies": 2})
    execute("UPDATE directive_set SET company_type = ?", (json.dumps(
        {"include_companies": [{"name": "Named NV", "domain": "https://www.named.example"}]}),))
    _catalogue("par.pager", source_type="ats")
    _catalogue("par.tenant", source_type="ats")
    for name, adverts in {"a": 1, "b": 1, "c": 3}.items():
        _hiring_company(name, adverts)
    _hiring_company("n", 0, domain="named.example")
    for name in "abcn":
        _company_item(campaign_id, "par.pager" if name in "ab" else "par.tenant",
                      campaign_repo.STAGE_HARVEST, company_id=name, slug=name)

    _run(campaign_id, seeker)

    opened = {i["native_query"]["slug"] for i in campaign_repo.list_plan_items(campaign_id)
              if i["status"] != "planned"}
    assert opened == {"c", "n"}


def test_a_local_board_the_harvest_will_plan_keeps_its_place(db, no_network):
    """The websites are read first and would use the only place up."""
    seeker = _seeker()
    campaign_id = _campaign(seeker, caps={"max_pages": 100, "max_companies": 1})
    _catalogue("par.site", source_type="website")
    _catalogue("par.tenant", source_type="ats")
    _hiring_company("local", 1, ats_vendor="recruitee", ats_slug="local")
    _company_item(campaign_id, "par.site", campaign_repo.STAGE_DEEPEN, company_id="other")

    _run(campaign_id, seeker)

    opened = {i["adapter_key"] for i in campaign_repo.list_plan_items(campaign_id)
              if i["status"] != "planned"}
    assert opened == {"par.tenant"}


def test_a_site_of_a_company_not_stored_yet_counts_as_a_visit(db, no_network):
    seeker = _seeker()
    campaign_id = _campaign(seeker, caps={"max_pages": 100, "max_companies": 2})
    _catalogue("par.site", source_type="website")
    for name in "abc":
        _company_item(campaign_id, "par.site", campaign_repo.STAGE_DEEPEN,
                      url=f"https://{name}.example")

    _run(campaign_id, seeker)

    states = [i["status"] for i in campaign_repo.list_plan_items(campaign_id)]
    assert states.count("planned") == 1


def test_a_run_the_company_cap_cut_short_is_partial():
    stats = collection.CollectionStats(records=5)
    assert collection._run_outcome(stats) == "completed"
    stats.company_cap_hit = True
    assert collection._run_outcome(stats) == "partial"
    stats.records = 0
    assert collection._run_outcome(stats) == "partial", "nothing found and nothing broken"
    stats.errors = 1
    assert collection._run_outcome(stats) == "failed"


def _opened(campaign_id: str) -> int:
    return sum(i["status"] != "planned" for i in campaign_repo.list_plan_items(campaign_id))


def test_a_company_opened_before_a_crash_keeps_its_place(db, no_network, monkeypatch):
    """NFR-401: neither a finished source nor a first page cut short frees a place."""
    seeker = _seeker()
    campaign_id = _campaign(seeker, caps={"max_pages": 100, "max_companies": 1})
    _catalogue("par.site", source_type="website")
    _company_item(campaign_id, "par.site", campaign_repo.STAGE_DEEPEN, company_id="a")
    job_id = runner.create(collection.JOB_KIND, campaign_id=campaign_id, job_seeker_id=seeker)
    ctx = JobContext(job_id=job_id, campaign_id=campaign_id, job_seeker_id=seeker, checkpoint={})

    async def crash(*args, **kwargs):
        raise RuntimeError("power cut")

    with monkeypatch.context() as patch:
        patch.setattr(collection, "_run_unit", crash)
        with pytest.raises(RuntimeError):
            asyncio.run(collection.collection_worker(ctx))
    row = query_one("SELECT checkpoint FROM job_run WHERE id = ?", (job_id,))
    execute("UPDATE source_plan_item SET status = 'done'")
    _company_item(campaign_id, "par.site", campaign_repo.STAGE_DEEPEN, company_id="b")

    stats = _stats(_run(campaign_id, seeker, checkpoint=json.loads(row["checkpoint"])))

    assert _by_company(campaign_id)["par.site", "b"]["status"] == "planned"
    assert stats["companies_visited"] == 1


def test_one_slug_at_two_vendors_is_two_companies(db, no_network, monkeypatch):
    monkeypatch.setattr(_Pager, "vendor", "lever", raising=False)
    monkeypatch.setattr(_Pager, "source_type", SourceType.ATS)
    seeker = _seeker()
    campaign_id = _campaign(seeker, caps={"max_pages": 100, "max_companies": 1})
    for key in ("par.pager", "par.tenant"):
        _catalogue(key, source_type="ats")
        _company_item(campaign_id, key, campaign_repo.STAGE_HARVEST, slug="acme")

    _run(campaign_id, seeker)

    assert _opened(campaign_id) == 1


def test_the_site_and_board_of_a_named_company_are_one_visit(db, no_network):
    """FR-143, FR-186: it is not stored yet, so nothing but its name links the two."""
    seeker = _seeker()
    campaign_id = _campaign(seeker, caps={"max_pages": 100, "max_companies": 1})
    execute("UPDATE directive_set SET company_type = ?", (json.dumps({"include_companies": [
        {"name": "A", "domain": "a.example", "ats_vendor": "recruitee", "ats_slug": "a"}]}),))
    _catalogue("par.site", source_type="website")
    _catalogue("par.tenant", source_type="ats")
    _company_item(campaign_id, "par.site", campaign_repo.STAGE_DEEPEN, url="https://a.example")
    _company_item(campaign_id, "par.tenant", campaign_repo.STAGE_HARVEST, slug="a")

    stats = _stats(_run(campaign_id, seeker))

    assert _opened(campaign_id) == 2
    assert stats["companies_visited"] == 1 and not stats["company_cap_hit"]


def _found_by_its_site(monkeypatch) -> None:
    """Every ``par.site`` item stores Zephyr, its website and its board."""
    fetch = _Site.fetch

    async def find(self, item):
        if not query_one("SELECT id FROM company WHERE id = 'z'"):
            insert_row("company", {
                "id": "z", "name": "Zephyr Logistics NV", "normalised_name": "zephyr logistics",
                "domain": "zephyr.example", "country": "BE", "ats_vendor": "recruitee",
                "ats_slug": "zephyr", "collected_at": "2999-01-01"})
        return await fetch(self, item)

    monkeypatch.setattr(_Site, "fetch", find)


@pytest.mark.parametrize(("url", "key"), [
    ("https://zephyr.example", "zephyr.example"),
    ("https://zephyr.recruitee.com", "recruitee/zephyr"),
])
def test_a_company_stored_during_the_run_is_not_counted_again(
    db, no_network, monkeypatch, url, key
):
    """Its site was opened under its address; its board comes with the new id."""
    _found_by_its_site(monkeypatch)
    seeker = _seeker()
    campaign_id = _campaign(seeker, caps={"max_pages": 100, "max_companies": 1})
    _catalogue("par.site", source_type="website")
    _catalogue("par.tenant", source_type="ats")
    _company_item(campaign_id, "par.site", campaign_repo.STAGE_DEEPEN, url=url)

    saved = []
    save = JobContext.save_checkpoint
    monkeypatch.setattr(JobContext, "save_checkpoint", lambda self, **kw: (
        saved.append(json.loads(json.dumps(kw))), save(self, **kw))[1])
    stats = _stats(_run(campaign_id, seeker))

    assert _by_company(campaign_id)["par.tenant", "z"]["status"] == "done"
    assert stats["companies_visited"] == 1
    first_page = next(s for s in saved if s.get("completed"))
    assert first_page["stats"]["same_company"]["z"] == key, "survives a crash"


def test_a_board_the_harvest_refuses_holds_no_place(db, no_network):
    """Its vendor is disabled, so the website gets the place and nothing is cut short."""
    seeker = _seeker()
    campaign_id = _campaign(seeker, caps={"max_pages": 100, "max_companies": 1})
    _catalogue("par.site", source_type="website")
    _catalogue("par.tenant", source_type="ats", enabled=0)
    _hiring_company("local", 1, ats_vendor="recruitee", ats_slug="local")
    _company_item(campaign_id, "par.site", campaign_repo.STAGE_DEEPEN, company_id="other")

    stats = _stats(_run(campaign_id, seeker))

    assert _opened(campaign_id) == 1 and not stats["company_cap_hit"]


def test_a_board_beyond_the_page_budget_holds_no_place(db, no_network, monkeypatch):
    """One page for two sources: the board already planned will take it."""
    held = []
    blocks = collection._company_cap_blocks
    monkeypatch.setattr(collection, "_company_cap_blocks", lambda unit, stats, caps: (
        held.append(set(stats.held)), blocks(unit, stats, caps))[1])
    seeker = _seeker()
    campaign_id = _campaign(seeker, caps={"max_pages": 1, "max_companies": 2})
    _catalogue("par.tenant", source_type="ats")
    _hiring_company("local", 1, ats_vendor="recruitee", ats_slug="local")
    _company_item(campaign_id, "par.tenant", campaign_repo.STAGE_HARVEST,
                  company_id="other", slug="other")

    _run(campaign_id, seeker)

    assert held and not any("local" in places for places in held)
    assert ("par.tenant", "local") not in _by_company(campaign_id)


def test_a_site_opened_after_the_harvest_still_has_its_board_read(db, no_network, monkeypatch):
    """The place held for a board is released when the harvest cannot plan it."""
    _found_by_its_site(monkeypatch)
    expand, calls = collection._expand_harvest_stage, []

    async def first_plans_nothing(*args, **kwargs):
        calls.append(1)
        return await expand(*args, **{**kwargs, "budget": 0} if len(calls) == 1 else kwargs)

    monkeypatch.setattr(collection, "_expand_harvest_stage", first_plans_nothing)
    seeker = _seeker()
    campaign_id = _campaign(seeker, caps={"max_pages": 100, "max_companies": 1})
    _catalogue("par.site", source_type="website")
    _catalogue("par.tenant", source_type="ats")
    _hiring_company("local", 1, ats_vendor="recruitee", ats_slug="local")
    _company_item(campaign_id, "par.site", campaign_repo.STAGE_DEEPEN,
                  url="https://zephyr.example")

    _run(campaign_id, seeker)

    assert _by_company(campaign_id)["par.tenant", "z"]["status"] == "done"


def test_an_empty_second_page_does_not_excuse_an_unreadable_first():
    outcome = collection.ItemOutcome(pages=2, stated_empty=1)
    assert outcome.state() == "extracted_nothing"
    outcome.stated_empty = 2
    assert outcome.state() == "no_matches"
