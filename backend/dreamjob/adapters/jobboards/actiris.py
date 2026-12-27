"""Actiris adapter - the Brussels public employment service (FR-181, FR-183, FR-261).

Actiris is the public employment service of the Brussels-Capital Region and is
the best source of Brussels SME employers the product has: 25 of 25 sampled
offers named a *distinct* employer, where a commercial aggregator repeats the
same staffing agencies (docs/Data_Gathering_Plan.md 2.3).

Route (no key; the search the site's own offer page calls):

    POST https://www.actiris.brussels/api/Offer/GetAllOffers
         {"offreFilter": {"texte": ..., "keywordSearchType": "Titre",
                          "dateDerniereModification": ...},
          "pageOption": {"page": 1, "pageSize": 500, "from": 0}}
    -> {"total": n, "offers": [{"reference", "titreFr", "titreNl", ...}]}

    GET https://www.actiris.brussels/fr/citoyens/detail-offre-d-emploi/?reference=...
    -> a server-rendered advert page, in the advert's own language

The site publishes no ``robots.txt`` (404).  Its legal notice allows its
information to be used if the source is cited, and its offers only for offering
and looking for a job: every stored row links back to its Actiris page.

The search answers newest first and matches *any* word of a keyword ("project
manager" returns every manager), so the adapter keeps the titles that hold all
of them before it pays one request per advert.  A page of the plan item is then
one fixed slice of those offers, which is what makes it resumable.

Extraction is deterministic and language-independent wherever the page allows
it: the working time, place and occupation family are read off the ``icon-*``
classes rather than off the Dutch or French label next to them, and the
contract type is read off ``<main data-gtmContractType="CDD">``.  The employer
is the row of the "how to apply" table, which is the field the whole company
side of the knowledge base is built from.  ``llm_fallback`` is False: nothing
here needs a model, so collection costs 0 tokens (plan 6.9).
"""

from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime, timedelta
from html import unescape
from typing import Any
from urllib.parse import urljoin

from dreamjob.adapters.base import (
    AccessMethod,
    AdapterCapabilities,
    PlanItem,
    RawRecord,
    SourceType,
    ToSStatus,
    register_adapter,
)
from dreamjob.adapters.vacancy_source import (
    SourceUnavailable,
    VacancySourceAdapter,
    application_route,
    country_from_location,
    fte_percentage,
    html_to_text,
    keywords_from,
    normalise_contract_type,
    normalise_language,
    normalise_work_arrangement,
    parse_datetime,
    parse_salary_text,
    query_terms,
    requested_page,
    split_skills,
)
from dreamjob.pipeline.dedup import strip_accents

try:  # pragma: no cover - selectolax is a declared dependency
    # selectolax 1.0 dropped the Modest backend (selectolax.parser.HTMLParser);
    # the Lexbor parser exposes the same css/css_first/text/attributes API.
    from selectolax.lexbor import LexborHTMLParser as HTMLParser
except ImportError:  # pragma: no cover
    HTMLParser = None  # type: ignore[assignment]

log = logging.getLogger(__name__)

SEARCH = "https://www.actiris.brussels/api/Offer/GetAllOffers"
ADVERT = "https://www.actiris.brussels/fr/citoyens/detail-offre-d-emploi/?reference={reference}"
#: Adverts read per page of the plan item.  At 2 s a request, 25 adverts and
#: their searches fit the 90 s the collection worker gives one page; 50 do not.
OFFERS_PER_PAGE = 25
#: The site matches any word of a keyword, so "project manager" alone answers
#: about 1,000 offers over the 60 days.
#: shortcut: older matches past the 2,000 newest are not read (a warning says
#: so), page through the search if a campaign ever needs them.
SEARCH_SIZE = 2000
#: One search each, inside the same 90 s.
MAX_KEYWORDS = 10
#: The search also holds offers that were last touched months ago.
DEFAULT_MAX_AGE_DAYS = 60

#: "Gecreëerd op 09 september 2026" / "Créé le 09 septembre 2026".
_STATED_DATE_RE = re.compile(r"(\d{1,2})\s+([^\W\d_]{3,12})\s+(\d{4})", re.UNICODE)
_MONTHS = {
    "januari": 1, "februari": 2, "maart": 3, "april": 4, "mei": 5, "juni": 6,
    "juli": 7, "augustus": 8, "september": 9, "oktober": 10, "november": 11,
    "december": 12,
    "janvier": 1, "fevrier": 2, "février": 2, "mars": 3, "avril": 4, "mai": 5,
    "juin": 6, "juillet": 7, "aout": 8, "août": 8, "septembre": 9, "octobre": 10,
    "novembre": 11, "decembre": 12, "décembre": 12,
    # English, for the site's /en/ pages; "april", "september", "november" and
    # "december" are spelled the same in Dutch and are already keys above.
    "january": 1, "february": 2, "march": 3, "may": 5, "june": 6, "july": 7,
    "august": 8, "october": 10,
}
#: ``<main data-gtmContractType="...">`` - the one contract statement on the
#: page that is not written in the page's own language.  The three codes below
#: are the ones eight sampled live offers used (CDD, CDI, INTERIM); an
#: unrecognised code falls through to the page's own wording.
_GTM_CONTRACT = {"cdd": "fixed_term", "cdi": "permanent", "interim": "interim"}
#: The "how to apply" table labels that name the employer, in all three of the
#: site's languages.
_EMPLOYER_LABELS = (
    "naam van de werkgever", "nom de l'employeur", "nom de l’employeur",
    "name of the employer",
)

#: What the page prints as the employer of an offer passed on by VDAB, Le Forem or
#: ADG when it names none ("offer from another region").
_NO_EMPLOYER = "offre d'une autre region"


def _word_pattern(word: str) -> re.Pattern[str]:
    """Match ``word`` at the start of a title word, so Dutch compounds count.

    "data" finds "Datawarehouse"; a word of three letters or fewer must be the
    whole word, or "ai" would find "aide" and "it" every "Italian".
    """
    end = r"(?!\w)" if len(word) <= 3 else ""
    return re.compile(rf"(?<!\w){re.escape(word)}{end}")


def _words(keyword: str) -> list[str]:
    """The words of ``keyword``, without the signs between them: "UX / UI" is two."""
    found = re.findall(r"[\w+#.]+", strip_accents(keyword).lower())
    return [word.rstrip(".") for word in found if re.search(r"\w", word)]


@register_adapter
class ActirisAdapter(VacancySourceAdapter):
    key = "board.actiris"
    display_name = "Actiris (Brussels public employment service)"
    source_type = SourceType.JOB_BOARD
    access_method = AccessMethod.HTTP
    coverage_countries = ["BE"]
    tos_status = ToSStatus.PERMITTED
    rate_limit_rps = 0.5
    llm_fallback = False
    base_confidence = 0.85
    legal_notes = (
        "Public employment service of the Brussels-Capital Region; public-sector "
        "information, no key required. The site has no robots.txt. Its legal notice "
        "allows use for looking for a job, with the source cited."
    )
    capabilities = AdapterCapabilities(
        keyword_search=True,
        location_filter=False,
        company_lookup=False,
        pagination=True,
        max_results_per_query=OFFERS_PER_PAGE,
    )

    # -- plan (FR-162, FR-186) ----------------------------------------------
    def plan(self, directives: dict, composite_profile: dict, caps: dict) -> list[PlanItem]:
        keywords = keywords_from(directives, composite_profile)
        pages = max(1, int(caps.get("max_pages_per_source") or 2))
        # One item for the whole search: collection re-issues it once per page
        # with its own ``page``, so items that differ only by page would all
        # read page 1 (see :func:`requested_page`).
        return [
            PlanItem(
                adapter_key=self.key,
                native_query={
                    "offers_per_page": OFFERS_PER_PAGE,
                    "max_age_days": DEFAULT_MAX_AGE_DAYS,
                    "keywords": keywords,
                },
                rationale=(
                    "Actiris is the Brussels public employment service; its offers "
                    "name distinct SME employers that no ATS board carries. "
                    f"Up to {pages * OFFERS_PER_PAGE} offers whose title matches, "
                    "newest first"
                ),
                estimated_pages=pages,
                # one search per keyword plus one advert per offer, at 2 s each
                estimated_seconds=2 * (OFFERS_PER_PAGE + max(1, len(keywords))) * pages,
                caps={"max_records": OFFERS_PER_PAGE * pages},
            )
        ]

    # -- fetch (IR-102, FR-182, FR-185) -------------------------------------
    async def fetch(self, item: PlanItem) -> list[RawRecord]:
        query = self.native_query(item)
        per_page = int(query.get("offers_per_page") or OFFERS_PER_PAGE)
        per_page = max(1, min(OFFERS_PER_PAGE, per_page))
        page = requested_page(query) or 1
        max_age = int(query.get("max_age_days") or DEFAULT_MAX_AGE_DAYS)

        found: dict[str, dict[str, Any]] = {}
        keywords = query_terms(query)[:MAX_KEYWORDS] or [""]
        for keyword in keywords:
            for offer in await self._search(keyword, max_age):
                found.setdefault(str(offer["reference"]), offer)
        if 0 < self.fetch_outcome.ok < len(keywords):
            # A page is a slice of every search together: with one missing, the
            # slices move and the next pages skip offers.
            raise SourceUnavailable(f"[{self.key}] {self.fetch_outcome.summary()}")
        # Newest first, then the highest reference, so a page is the same slice
        # whichever keyword found an offer first.
        offers = sorted(
            found.values(),
            key=lambda o: (str(o.get("dateModification") or "")[:10], str(o["reference"])),
            reverse=True,
        )
        window = offers[(page - 1) * per_page : page * per_page]
        if not window:
            log.info("[%s] page %d is past the end of %d offers", self.key, page, len(offers))
            # Every search answered, in a form still understood: not a broken parser.
            self.record_stated_empty(self.fetch_outcome.ok)
            return self.settle([])

        records: list[RawRecord] = []
        for offer in window:
            url = ADVERT.format(reference=offer["reference"])
            advert = await self._get(url)
            if advert is None:
                continue
            records.append(
                RawRecord(
                    url=url,
                    content=advert.text,
                    content_type="text/html",
                    raw_document_id=advert.raw_document_id,
                    meta={
                        "lastmod": offer.get("dateModification"),
                        # The advert page often shows the postcode alone, or nothing.
                        "place": " - ".join(
                            str(v) for v in (
                                offer.get("codePostal"),
                                offer.get("communeFr") or offer.get("communeNl"),
                            ) if v
                        ),
                        "country": offer.get("codePays"),
                    },
                )
            )
        if not records:
            # Every advert was asked for and none answered: that is a broken
            # source, not a page with nothing on it (FR-185).
            raise SourceUnavailable(f"[{self.key}] {self.fetch_outcome.summary()}")
        return self.settle(records)

    async def _search(self, keyword: str, max_age_days: int) -> list[dict[str, Any]]:
        """The recent offers whose Dutch or French title holds every word of ``keyword``."""
        since = (datetime.now(UTC) - timedelta(days=max_age_days)).date().isoformat()
        answer = await self._get(
            SEARCH,
            method="POST",
            json={
                "offreFilter": {
                    "texte": keyword,
                    "keywordSearchType": "Titre",
                    "dateDerniereModification": since,
                },
                "pageOption": {"page": 1, "pageSize": SEARCH_SIZE, "from": 0},
            },
            headers={"Accept": "application/json"},
        )
        if answer is None:
            return []
        try:
            body = json.loads(answer.text)
            offers = list(body["offers"])
        except (ValueError, KeyError, TypeError) as exc:
            raise SourceUnavailable(f"[{self.key}] the search no longer answers offers") from exc
        if offers and not any(
            o.get("reference") and (o.get("titreFr") or o.get("titreNl")) for o in offers
        ):
            raise SourceUnavailable(f"[{self.key}] the offers have no reference or title any more")
        if (body.get("total") or 0) > len(offers):
            log.warning(
                "[%s] %r: only the %d newest of %s offers were read",
                self.key, keyword, len(offers), body["total"],
            )
        words = [_word_pattern(word) for word in _words(keyword)]
        return [
            offer for offer in offers
            if offer.get("reference") and any(
                all(word.search(strip_accents(unescape(offer.get(title) or "")).lower())
                    for word in words)
                for title in ("titreFr", "titreNl")
            )
        ]

    # -- parse (FR-183) -----------------------------------------------------
    def parse(self, raw: RawRecord) -> list[dict]:
        if HTMLParser is None:  # pragma: no cover - declared dependency
            raise RuntimeError(
                f"[{self.key}] selectolax is required to parse Actiris advert pages"
            )
        tree = HTMLParser(raw.content)
        main = tree.css_first("main#main-content") or tree.css_first("main")
        if main is None:
            return []
        title_node = main.css_first(".bloc-title h1") or main.css_first("h1")
        title = title_node.text(strip=True) if title_node else ""
        if not title:
            return []

        facts = self._facts(main)
        place = raw.meta.get("place") or facts.get("place") or None
        table = self._apply_table(main)
        description = self._description(main)
        # The French page also carries the adverts that exist in Dutch only.
        language = normalise_language(None, description)

        employer = next(
            (v for label, v in table.items() if label in _EMPLOYER_LABELS), ""
        ) or next(iter(table.values()), "")
        if strip_accents(employer).lower().replace("’", "'") == _NO_EMPLOYER:
            employer = ""
        apply_url = self._apply_url(main, raw.url)
        channel, target = application_route(apply_url, description)
        required, desirable = split_skills(description)
        salary_min, salary_max, currency = parse_salary_text(description[:6000])
        # The page states the contract twice - once as a language-neutral code
        # on <main>, once as a Dutch/French phrase - and the advert body says
        # it a third time, less reliably. They are read in that order.
        contract = (
            _GTM_CONTRACT.get(self._attr(main, "data-gtmContractType").lower())
            or normalise_contract_type(facts.get("contract"))
            or normalise_contract_type(description[:2000])
        )

        return [
            {
                "company_name_raw": employer or None,
                "title": title,
                "function_family": facts.get("occupation"),
                "description": description,
                "required_skills": required,
                "desirable_skills": desirable,
                "location": place,
                # <main data-gtmCountry="België"> is the page's own statement;
                # BE is the fallback because Actiris is the Brussels PES and
                # its coverage is declared as BE.
                "country": country_from_location(
                    self._attr(main, "data-gtmCountry"), raw.meta.get("country"), place
                ) or "BE",
                "work_arrangement": normalise_work_arrangement(description[:2000]),
                "contract_type": contract,
                "fte_percentage": fte_percentage(facts.get("working_time"))
                or fte_percentage(description[:1500]),
                "salary_min": salary_min,
                "salary_max": salary_max,
                "salary_currency": currency,
                "posted_at": self._stated_date(main) or parse_datetime(raw.meta.get("lastmod")),
                "language": language,
                "application_channel": channel,
                "application_target": target,
                "source_url": raw.url,
            }
        ]

    # -- page readers -------------------------------------------------------
    @staticmethod
    def _attr(node: Any, name: str) -> str:
        """One attribute of a node, however the parser cased its name.

        HTML attribute names are case-insensitive and the page writes
        ``data-gtmContractType``; the parser hands it back lowercased, so an
        exact-key lookup silently found nothing and the language-neutral
        contract and country statements were never read.
        """
        wanted = name.lower()
        for key, value in (node.attributes or {}).items():
            if key.lower() == wanted and value:
                return str(value)
        return ""

    @staticmethod
    def _facts(main: Any) -> dict[str, str]:
        """The four ``<ul class="picto">`` facts, keyed by their icon.

        The label next to each icon is Dutch on ``/nl/`` and French on ``/fr/``;
        the icon class is the same on both, so reading the icon is what keeps
        one parser working for both halves of the site.
        """
        icons = {
            "icon-place": "place",
            "icon-clock": "working_time",
            "icon-support": "contract",
            "icon-objectif": "occupation",
        }
        facts: dict[str, str] = {}
        for item in main.css("ul.picto li"):
            icon = item.css_first("i")
            classes = (icon.attributes.get("class") or "") if icon else ""
            key = next((v for k, v in icons.items() if k in classes), None)
            text_node = item.css_first("span.text")
            if key is None or text_node is None:
                continue
            whole = " ".join(text_node.text().split())
            # The label is the <span> *inside* <span class="text">; asking the
            # node itself for "span" returns that same node, so the label
            # swallowed the whole line and every fact came out empty.
            label_node = next(
                (child for child in text_node.iter() if child.tag == "span"), None
            )
            label = " ".join(label_node.text().split()) if label_node else ""
            if label and whole.startswith(label):
                value = whole[len(label) :]
            elif ":" in whole:
                value = whole.split(":", 1)[1]
            else:
                value = whole
            value = value.strip().strip(":").strip()
            if value:
                facts[key] = value
        return facts

    @staticmethod
    def _description(main: Any) -> str:
        blocks = [node.html or "" for node in main.css(".bloc-emploi__text")]
        return html_to_text("".join(blocks))

    @staticmethod
    def _apply_table(main: Any) -> dict[str, str]:
        """The "how to apply" table as ``{lowercased label: value}``."""
        table: dict[str, str] = {}
        for row in main.css("table.bloc-emploi__table tr"):
            cells = row.css("td")
            if len(cells) < 2:
                continue
            label = " ".join(cells[0].text().split()).lower().rstrip(":").strip()
            value = " ".join(cells[1].text().split()).strip()
            if label and label not in table:
                table[label] = value
        return table

    @staticmethod
    def _apply_url(main: Any, page_url: str) -> str:
        for link in main.css("table.bloc-emploi__table a"):
            href = (link.attributes.get("href") or "").strip()
            if href and not href.startswith("javascript:"):
                return urljoin(page_url, href)
        return ""

    @staticmethod
    def _stated_date(main: Any) -> str | None:
        """"Gecreëerd op 09 september 2026" -> an ISO timestamp."""
        state = main.css_first("p.state") or main.css_first(".info-under-title")
        if state is None:
            return None
        match = _STATED_DATE_RE.search(" ".join(state.text().split()))
        if not match:
            return None
        month = _MONTHS.get(match.group(2).lower())
        if not month:
            return None
        try:
            return datetime(
                int(match.group(3)), month, int(match.group(1)), tzinfo=UTC
            ).isoformat(timespec="seconds")
        except ValueError:
            return None
