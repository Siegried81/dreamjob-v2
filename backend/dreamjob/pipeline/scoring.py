"""Opportunity scoring, the dream-job fit meter and weight learning.

Requirements: FR-281 (configurable weighted score), FR-282 (explainable),
FR-283 (comparable), FR-284 (manual order wins), FR-285 (learn from feedback),
FR-383 (dream-job fit meter), NFR-305 and CR-405 (advisory only).

**Every sub-score that can be computed, is computed.**  Skill overlap, seniority
band distance, location distance against the directive radius, size-band and
stage membership, financial ratios, contact validation state - all of these are
arithmetic over data already in the database.  Only two things go to the LLM:
the semantic match between the opportunity and the dream job model, and the
one-paragraph rationale (FR-282).

That split is deliberate, and it is what makes the ranking usable:

* **Reproducible** - re-running the scorer on unchanged data produces the same
  numbers, so a seeker who re-ranks after a re-collection can trust that a
  moved opportunity moved because the data moved.
* **Cheap** - one LLM call per opportunity instead of seven, which is what
  keeps a 1 000-vacancy campaign inside the NFR-104 token budget.
* **Explainable** - a deterministic sub-score can be traced to the exact
  comparison that produced it, and each one carries its reasons in
  ``score_detail`` (FR-282).  An LLM number can only be explained by asking it
  again.

A campaign now collects far more than it used to - the gathering plan sizes
one campaign at ~93 000 opportunities (docs/Data_Gathering_Plan.md N11) - and
one scoring call is ~10 000 tokens, so scoring every row with the model would
cost ~100 M tokens and the default 2 M budget would degrade after roughly two
hundred of them.  :func:`score_campaign` therefore ranks in **two stages**:

1. **Deterministic pre-rank over the whole corpus.**  Every opportunity is
   scored with the arithmetic above and written to the database.  No tokens, no
   cap, reproducible (FR-281).
2. **LLM scoring of the top N only** (``DREAMJOB_LLM_SCORED_LIMIT``, 500 by
   default) for the semantic dream fit and the written rationale (FR-282).

The rest keep their deterministic scores, and the report says so out loud:
how many were pre-ranked, how many reached the model, how many carry
deterministic scores only, and how many were not looked at at all.  A cut
nobody is told about reads as "we looked at everything" when we did not, which
is why :class:`ScoringReport` carries a ``coverage`` block (NFR-104, FR-282).

The score is advisory (NFR-305, CR-405).  Nothing here decides anything: it
orders a list, and every decision - to keep, to reject, to re-order, to apply -
stays with the job seeker (FR-284).

Scores are stored on a 0-100 scale in ``opportunity.score`` and the
``score_*`` columns.  ``opportunity.plausibility`` keeps FR-262's own 0-1
scale; ``score_plausibility`` is its 0-100 projection.
"""

from __future__ import annotations

import heapq
import json
import logging
import math
import re
from collections.abc import Collection, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from dreamjob.config import get_settings
from dreamjob.db.connection import from_json, utcnow
from dreamjob.db.repositories import campaigns as campaign_repo
from dreamjob.db.repositories import opportunities as repo
from dreamjob.llm.client import BudgetExhausted, LLMClient, LLMError, redact
from dreamjob.pipeline import compensation as comp_mod
from dreamjob.pipeline import directives as dir_mod
from dreamjob.pipeline import employer_product as emp_mod
from dreamjob.pipeline import semantic as semantic_mod
from dreamjob.pipeline.enrichment import load_prompt
from dreamjob.pipeline.geocode import haversine_km
from dreamjob.pipeline.opportunities import KIND_SPECULATIVE

log = logging.getLogger(__name__)

PROMPT_NAME = "score_rationale"

#: N11 (docs/Data_Gathering_Plan.md 5.2): how many pre-ranked opportunities earn
#: an LLM call when the setting is absent.  500 x ~10k tokens is ~5 M tokens, so
#: a campaign that wants the whole corpus scored semantically has to say so and
#: pay for it (NFR-104).
DEFAULT_LLM_SCORED_LIMIT = 500

#: The pre-rank reads the corpus in pages so that 93 000 opportunities never sit
#: in memory at once.
PRERANK_PAGE_SIZE = 500

#: FR-281's component list, and the default weights.  A job seeker's own
#: weights live in ``scoring_weights`` and override these (FR-285).
DEFAULT_WEIGHTS: dict[str, float] = {
    "profile_fit": 0.22,
    "dream_fit": 0.22,
    "directive_fit": 0.18,
    "company": 0.14,
    "compensation": 0.10,
    "plausibility": 0.08,
    "reachability": 0.06,
}

COMPONENTS: tuple[str, ...] = tuple(DEFAULT_WEIGHTS)

#: Column each component writes to.
COMPONENT_COLUMNS: dict[str, str] = {
    "profile_fit": "score_profile_fit",
    "dream_fit": "score_dream_fit",
    "directive_fit": "score_directive_fit",
    "company": "score_company",
    "compensation": "score_compensation",
    "plausibility": "score_plausibility",
    "reachability": "score_reachability",
}

#: FR-285 keeps learned weights inside this band of the default, so feedback
#: tilts the ranking without ever letting one component decide it alone.
WEIGHT_FLOOR_FACTOR = 0.3
WEIGHT_CEILING_FACTOR = 2.5
MIN_FEEDBACK_PER_SIDE = 3

TRAJECTORY_SCORES: dict[str, float] = {
    "growing": 1.0,
    "stable": 0.65,
    "volatile": 0.45,
    "restructuring": 0.30,
    "declining": 0.15,
}

_WORD_RE = re.compile(r"[a-z0-9+#.]{3,}")
_STOPWORDS = frozenset(
    {
        "and", "the", "with", "for", "from", "into", "our", "you", "your", "are", "will",
        "who", "that", "this", "have", "has", "not", "all", "can", "new", "job", "role",
        "team", "work", "working", "years", "experience", "company", "about", "een",
        "van", "met", "voor", "les", "des", "pour", "dans", "nous", "vous",
        # Filler that turned unrelated adverts into dream-job matches: a culture
        # cue about "technology treated as someone else's problem" was violated
        # by any advert containing both words, and an administrative post "met"
        # a responsibility because it said "part" and "well".
        "part", "stay", "well", "value", "values", "current", "problem", "problems",
        "real", "rather", "only", "still", "also", "more", "than", "other", "need",
        "make", "take", "good", "great", "people", "day", "daily", "way", "ways",
        "what", "where", "when", "which", "their", "them", "they", "been", "being",
        "some", "such", "very", "just", "like", "within", "across", "per",
    }
)

#: What an unassessed piece of evidence counts as: neither a match nor a miss.
#: ``_weighted`` used to drop unknowns and renormalise over what was left, so a
#: posting that said almost nothing scored higher than one that said a lot - an
#: administrative vacancy listing one matching skill reached 100% profile fit,
#: and a machinist's advert with one "met" criterion out of 39 reached 75% dream
#: fit.  Counting the unknowns at a neutral value keeps CR-405 (missing is never
#: a violation) without letting silence outrank evidence.
NEUTRAL = 0.5

#: Laplace-style shrinkage for skill overlap: ``k`` pseudo-skills at ``prior``.
#: One required skill out of one is weak evidence; nine out of twelve is not.
SKILL_PRIOR = 0.3
SKILL_PRIOR_WEIGHT = 2.0

#: The parts of the profile-fit sub-score.  The advert's own text carries the
#: most weight because it is the part that is always there; the structured
#: skill lists are often empty.  An unknown part counts as :data:`NEUTRAL`, so
#: these weights are also what gap analysis converts "points lost" with.
PROFILE_FIT_PARTS: dict[str, float] = {
    "required_skill_overlap": 0.30,
    "desirable_skill_overlap": 0.08,
    "posting_skill_evidence": 0.32,
    "seniority_score": 0.18,
    "domain_score": 0.12,
}

#: Words a skill label is written with in a profile but abbreviated to in an
#: advert.  Matching is by token set, so without these "Large language models"
#: never meets "LLM" and "Retrieval-augmented generation" never meets "RAG".
SKILL_ALIASES: dict[str, tuple[str, ...]] = {
    "large language models": ("llm", "llms"),
    "retrieval-augmented generation": ("rag",),
    "generative ai": ("genai", "gen ai"),
    "artificial intelligence": ("ai",),
    "machine learning": ("ml",),
    "postgresql": ("postgres",),
    "natural language processing": ("nlp",),
    "object-oriented design": ("object oriented", "ood", "oop"),
    "application security": ("appsec", "secure coding", "owasp"),
    "amazon web services": ("aws",),
    "microsoft azure": ("azure",),
    "vector databases": ("vector database", "vector search", "pgvector"),
    "user experience design": ("ux",),
}

#: Words that say how senior or where, not what the job is; dropped before a
#: title is compared with the target roles.
_TITLE_NOISE = frozenset(
    {
        "senior", "junior", "medior", "mid", "level", "experienced", "ervaren", "confirmé",
        "genders", "remote", "hybrid", "freelance", "interim", "m/f/d", "f/m/d", "m/w/d",
        "f/m/x", "m/v/x", "h/f", "brussel", "brussels", "bruxelles", "belgium", "belgique",
        "belgië", "via",
    }
)

#: Dutch and French title words mapped onto the English the dream model writes
#: in, so a Brussels "ontwikkelaar" is not scored as unrelated to "developer".
_TITLE_TRANSLATIONS: dict[str, str] = {
    "ontwikkelaar": "developer",
    "développeur": "developer",
    "developpeur": "developer",
    "développeuse": "developer",
    "ingenieur": "engineer",
    "ingénieur": "engineer",
    "architecte": "architect",
    "informaticien": "developer",
    "programmeur": "developer",
    "logiciel": "software",
    "beveiliging": "security",
    "sécurité": "security",
    "securite": "security",
}


def _tokens(*texts: Any) -> set[str]:
    joined = " ".join(str(t) for t in texts if t).lower()
    return {w for w in _WORD_RE.findall(joined) if w not in _STOPWORDS}


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def _string_leaves(value: Any, depth: int = 0) -> list[str]:
    """Every string *value* inside a nested block, without its keys.

    ``company.values_culture`` is a JSON object whose keys (``stated_values``,
    ``job_ad_language``) would otherwise match a dream-job cue by accident and
    turn "nothing is recorded" into a match.
    """
    if depth > 4:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for v in value.values() for s in _string_leaves(v, depth + 1)]
    if isinstance(value, list):
        return [s for v in value for s in _string_leaves(v, depth + 1)]
    return []


# ---------------------------------------------------------------------------
# Sub-score container
# ---------------------------------------------------------------------------


@dataclass
class SubScore:
    """One component of FR-281, with the reasons FR-282 shows next to it."""

    value: float | None
    reasons: list[str] = field(default_factory=list)
    detail: dict[str, Any] = field(default_factory=dict)
    method: str = "deterministic"

    def as_dict(self) -> dict[str, Any]:
        return {
            "value": None if self.value is None else round(self.value, 4),
            "score": None if self.value is None else round(self.value * 100, 1),
            "reasons": self.reasons,
            "detail": self.detail,
            "method": self.method,
        }


def _weighted(parts: list[tuple[float, float | None]]) -> float | None:
    """Combine ``(weight, value)`` pairs, renormalising over what is known."""
    known = [(w, v) for w, v in parts if v is not None and w > 0]
    if not known:
        return None
    total = sum(w for w, _ in known)
    return sum(w * v for w, v in known) / total


def _weighted_neutral(parts: list[tuple[float, float | None]]) -> float | None:
    """Like :func:`_weighted`, but an unknown part counts as :data:`NEUTRAL`.

    Used where dropping a part would *reward* the row for the missing
    evidence.  ``None`` only when nothing at all is known.
    """
    if not any(v is not None and w > 0 for w, v in parts):
        return None
    return _weighted([(w, NEUTRAL if v is None else v) for w, v in parts])


# ---------------------------------------------------------------------------
# Weights (FR-281 configurable, FR-285 learned)
# ---------------------------------------------------------------------------


def normalise_weights(weights: dict[str, float] | None) -> dict[str, float]:
    """Fill in missing components from the defaults and normalise to sum 1."""
    merged = {**DEFAULT_WEIGHTS}
    for key, value in (weights or {}).items():
        if key in DEFAULT_WEIGHTS:
            try:
                merged[key] = max(0.0, float(value))
            except (TypeError, ValueError):
                continue
    total = sum(merged.values())
    if total <= 0:
        return dict(DEFAULT_WEIGHTS)
    return {k: v / total for k, v in merged.items()}


def normalise_within_band(weights: dict[str, float]) -> dict[str, float]:
    """Normalise to sum 1 while keeping each weight inside its FR-285 band.

    Clamping first and normalising after is not enough: the division moves
    every weight again, and one component at its ceiling with the rest at
    their floor came out at 3.2 times its default.  So a weight that leaves
    its band is pinned to the edge, and only the free weights are rescaled to
    fill what is left, until none moves.  The bands always admit a solution:
    the floors sum to 0.3 and the ceilings to 2.5.
    """
    low = {k: b * WEIGHT_FLOOR_FACTOR for k, b in DEFAULT_WEIGHTS.items()}
    high = {k: b * WEIGHT_CEILING_FACTOR for k, b in DEFAULT_WEIGHTS.items()}
    current = normalise_weights(weights)
    pinned: dict[str, float] = {}
    for _ in range(len(DEFAULT_WEIGHTS) + 1):
        free = {k: v for k, v in current.items() if k not in pinned}
        room = 1.0 - sum(pinned.values())
        total = sum(free.values())
        if total > 0:
            free = {k: v * room / total for k, v in free.items()}
        moved = False
        for key, value in free.items():
            if value < low[key] or value > high[key]:
                pinned[key] = min(high[key], max(low[key], value))
                moved = True
        current = {**free, **pinned}
        if not moved:
            break
    return current


def load_weights(job_seeker_id: str) -> dict[str, float]:
    stored = repo.get_weights(job_seeker_id)
    return normalise_weights((stored or {}).get("weights"))


def save_weights(
    job_seeker_id: str, weights: dict[str, float], learned_from: Any = None
) -> dict[str, float]:
    normalised = normalise_weights(weights)
    repo.save_weights(job_seeker_id, normalised, learned_from)
    return normalised


# ---------------------------------------------------------------------------
# Scoring context
# ---------------------------------------------------------------------------


@dataclass
class ScoringContext:
    """Everything the scorer reads, loaded once per campaign rather than per row."""

    job_seeker_id: str
    campaign_id: str
    weights: dict[str, float]
    directives: dir_mod.DirectiveSet | None = None
    composite: dict[str, Any] = field(default_factory=dict)
    dream: dict[str, Any] = field(default_factory=dict)
    profile_skills: set[str] = field(default_factory=set)
    do_not_disclose: set[str] = field(default_factory=set)
    language: str = "en"
    #: The seeker's skills as matchable terms: label -> its token-set spellings.
    skill_terms: dict[str, list[frozenset[str]]] = field(default_factory=dict)
    #: Token sets of every title the seeker is aiming at (dream model + directives).
    role_titles: list[frozenset[str]] = field(default_factory=list)
    _term_weights: dict[str, float] | None = None
    _companies: dict[str, dict] = field(default_factory=dict)
    _company_scores: dict[str, SubScore] = field(default_factory=dict)
    _reachability: dict[str, dict] = field(default_factory=dict)
    _employer_tags: dict[str, emp_mod.EmployerTag] = field(default_factory=dict)
    _advisory: dict[str, Any] | None = None
    #: ``False`` until read; then the dream-job vector, or ``None`` when the
    #: semantic term is off or unavailable for this run.
    _dream_vector: list[float] | None | bool = False

    @property
    def advisory(self) -> dict[str, Any]:
        """This campaign's Glassdoor snapshots, read once per run (FR-265).

        They are campaign-scoped rather than shared knowledge base, so the
        employer-review signal has to be handed them explicitly; without this
        the rating would be read from a table only a browser run can fill and
        would be ``None`` for every employer.
        """
        if self._advisory is None:
            self._advisory = comp_mod.campaign_advisory(self.campaign_id)
        return self._advisory

    @property
    def term_weights(self) -> dict[str, float]:
        """How distinctive each of the seeker's skills is, read once per run.

        Inverse document frequency over the vacancy corpus: "Teamwork" or
        "Sales" appears in a large share of adverts and says little about fit,
        "FastAPI" or "Retrieval-augmented generation" appears in a few hundred
        and says a lot.  Without a corpus every term weighs the same.
        """
        if self._term_weights is None:
            # Phrase search needs the words in their written order, which the
            # token sets in ``skill_terms`` no longer carry.
            total, counts = repo.vacancy_term_frequencies(
                {label: [list(s) for s in _term_spellings(label)] for label in self.skill_terms}
            )
            self._term_weights = {
                label: (
                    math.log((total + 1) / (counts[label] + 1)) if total and label in counts
                    else 1.0
                )
                for label in self.skill_terms
            }
        return self._term_weights

    @property
    def dream_vector(self) -> list[float] | None:
        """The dream job, embedded once per run, or ``None`` (see :func:`embedding_relevance`)."""
        if self._dream_vector is False:
            self._dream_vector = _embed_dream(self)
        return self._dream_vector  # type: ignore[return-value]

    def company(self, company_id: str | None) -> dict | None:
        if not company_id:
            return None
        if company_id not in self._companies:
            self._companies[company_id] = repo.get_company(company_id) or {}
        return self._companies[company_id] or None

    def employer_tag(self, opportunity: dict) -> emp_mod.EmployerTag:
        """Is the company on this row the employer, or the intermediary?

        The verdict is a shared knowledge-base fact about the *company*, so it
        is read once per employer per run like the other company inputs; the
        posting's own on-behalf clause is then applied on top, which is cheap
        and cannot be cached per company because it is a property of the
        advert (proposal section 2.2).
        """
        company_id = (opportunity or {}).get("company_id") or ""
        base = self._employer_tags.get(company_id)
        if base is None:
            base = emp_mod.tag_for_company(
                company_id or None,
                job_seeker_id=self.job_seeker_id,
                company=self.company(company_id) or {},
            )
            self._employer_tags[company_id] = base
        return emp_mod.apply_posting(base, opportunity)

    def company_score(
        self, company_id: str | None, tag: emp_mod.EmployerTag | None = None
    ) -> SubScore:
        """FR-281 company attractiveness, computed once per company per run.

        A pre-rank over a whole campaign (N11) meets the same employer on
        dozens of openings, and the sub-score is a pure function of that
        employer's rows - financial analysis, hiring signals, review summary -
        none of which change while the run is in flight.  Reading them once per
        company instead of once per opportunity is the difference between four
        queries per row and four queries per employer.

        When the employer is not disclosed the sub-score is refused outright:
        the agency's trajectory and its ability to pay are facts about the
        wrong legal entity (proposal section 4.4).
        """
        if tag is not None and not tag.employer_disclosed:
            return undisclosed_company_score(tag)
        if not company_id:
            return company_attractiveness(None)
        cached = self._company_scores.get(company_id)
        if cached is None:
            cached = company_attractiveness(
                company_id, company=self.company(company_id) or {}, advisory=self.advisory
            )
            self._company_scores[company_id] = cached
        return cached

    def reachability_inputs(self, company_id: str | None) -> dict:
        """FR-281 reachability inputs, read once per company per run.

        Contacts and introduction paths belong to the employer, not to the
        opening, so a board with fifteen vacancies is two queries rather than
        thirty (N11).
        """
        key = company_id or ""
        cached = self._reachability.get(key)
        if cached is None:
            cached = repo.reachability_inputs(self.job_seeker_id, company_id)
            self._reachability[key] = cached
        return cached


def _block(row: dict | None, key: str) -> Any:
    if not row:
        return None
    return from_json(row.get(key), None)


_TEXT_TOKEN_RE = re.compile(r"[\w+#.]+")
_PAREN_RE = re.compile(r"\(([^)]*)\)")

#: A skill label longer than this is a sentence ("Object-oriented analysis,
#: design and component architecture"), not a term an advert would repeat.
MAX_TERM_TOKENS = 4

#: Title words that name a kind of job without saying which: on their own they
#: make "Mechanical Design Engineer" look like "Software Design Engineer".
_GENERIC_TITLE_WORDS = frozenset(
    {
        "engineer", "developer", "manager", "specialist", "consultant", "analyst", "lead",
        "officer", "assistant", "medewerker", "employee", "design", "designer", "expert",
        "technician", "coordinator", "head", "staff", "principal", "team", "member",
        "development", "corporate", "business", "operation", "general",
    }
)


def _text_tokens(text: Any) -> set[str]:
    """Posting tokens for skill matching: keeps ``c#``/``node.js``, drops a full stop."""
    return {
        t.strip(".") for t in _TEXT_TOKEN_RE.findall(str(text or "").lower()) if t.strip(".")
    }


def _term_spellings(label: str) -> list[tuple[str, ...]]:
    spellings = [tuple(t.strip(".") for t in _TEXT_TOKEN_RE.findall(label.lower()))]
    for alias in SKILL_ALIASES.get(label.lower(), ()):
        spellings.append(tuple(_TEXT_TOKEN_RE.findall(alias.lower())))
    return [s for s in spellings if s and len(s) <= MAX_TERM_TOKENS and "".join(s).strip()]


def _skill_terms(labels: Collection[str]) -> dict[str, list[frozenset[str]]]:
    """The seeker's skills as terms an advert could contain.

    Short labels are used as they are.  A long composite statement such as
    "Full-stack web application delivery (Python/FastAPI, React, PostgreSQL)"
    contributes the technologies in its brackets, which is where the
    matchable words are.
    """
    pieces: list[str] = []
    for label in labels:
        text = str(label or "").strip()
        if not text:
            continue
        pieces.append(text)
        for inner in _PAREN_RE.findall(text):
            pieces.extend(p.strip() for p in re.split(r"[,/;]| and ", inner) if p.strip())
    terms: dict[str, list[frozenset[str]]] = {}
    for piece in pieces:
        key = piece.lower()
        if key in terms:
            continue
        spellings = [
            frozenset(s) for s in _term_spellings(piece)
            if not (len(s) == 1 and len(s[0]) < 2)
        ]
        if spellings:
            terms[key] = spellings
    return terms


def _title_tokens(text: Any) -> frozenset[str]:
    """A title's content words, translated to English and lightly singularised."""
    out: set[str] = set()
    for raw in _TEXT_TOKEN_RE.findall(str(text or "").lower()):
        for word in re.split(r"[-/]", raw.strip(".")):
            word = _TITLE_TRANSLATIONS.get(word, word)
            if len(word) < 2 or word in _STOPWORDS or word in _TITLE_NOISE:
                continue
            if len(word) > 4 and word.endswith("s") and not word.endswith("ss"):
                word = word[:-1]
            out.add(word)
    return frozenset(out)


def _role_titles(
    target_roles: list[Any], role_families: list[Any], directives: dir_mod.DirectiveSet | None
) -> list[frozenset[str]]:
    titles: list[str] = []
    for role in target_roles:
        titles.append(role.get("title", "") if isinstance(role, dict) else str(role))
    for family in role_families:
        if isinstance(family, dict):
            titles.append(str(family.get("family") or ""))
            titles.extend(str(t) for t in family.get("example_titles") or [])
        else:
            titles.append(str(family))
    if directives is not None:
        titles.extend(directives.job_content.all_titles())
    return [tokens for tokens in map(_title_tokens, titles) if tokens]


def title_relevance(opportunity: dict, ctx: ScoringContext) -> tuple[float | None, str]:
    """How much of the posting's title is a role the seeker is aiming at.

    Measured as the share of the *posting's* title words found in one target
    title - "Full-Stack Engineer" is fully explained by "Senior Full-Stack
    Software Engineer", an "administratief medewerker" not at all.  A match on
    generic words only ("engineer", "design") counts for little.
    """
    if not ctx.role_titles:
        return None, "no target roles to compare the title with"
    title = _title_tokens(opportunity.get("title"))
    if not title:
        return None, "the posting has no usable title"
    best, best_hits = 0.0, frozenset()
    for wanted in ctx.role_titles:
        hits = title & wanted
        if not hits:
            continue
        coverage = len(hits) / len(title)
        if not hits - _GENERIC_TITLE_WORDS:
            coverage *= 0.4
        if coverage > best:
            best, best_hits = coverage, hits
    if not best_hits:
        return 0.0, "the title matches none of the target roles"
    return best, f"title matches target-role words ({', '.join(sorted(best_hits)[:4])})"


def posting_skill_evidence(
    opportunity: dict, ctx: ScoringContext
) -> tuple[float | None, list[str]]:
    """How many of the seeker's distinctive skills the advert itself mentions.

    The ``required_skills`` list is often empty or one item long; the advert
    text almost never is.  Each matching skill counts by its specificity
    (:attr:`ScoringContext.term_weights`) and the sum saturates, so three
    distinctive skills already score well and fifty generic ones cannot.
    """
    if not ctx.skill_terms:
        return None, []
    text = " ".join(
        [
            str(opportunity.get("title") or ""),
            str(opportunity.get("description") or "")[:8000],
            " ".join(str(s) for s in opportunity.get("required_skills") or []),
            " ".join(str(s) for s in opportunity.get("desirable_skills") or []),
        ]
    )
    tokens = _text_tokens(text)
    if len(tokens) < 5:
        return None, []
    weights = ctx.term_weights
    hits = [
        label for label, spellings in ctx.skill_terms.items()
        if any(s <= tokens for s in spellings)
    ]
    ordered = sorted(weights.get(label, 1.0) for label in ctx.skill_terms)
    median = ordered[len(ordered) // 2] if ordered else 1.0
    scale = 3.0 * max(median, 1e-6)
    raw = sum(weights.get(label, 1.0) for label in hits)
    value = 1.0 - math.exp(-raw / scale)
    hits.sort(key=lambda label: -weights.get(label, 1.0))
    return value, hits


def build_context(campaign: dict, *, language: str | None = None) -> ScoringContext:
    inputs = campaign_repo.load_planning_inputs(campaign)
    directive_row = inputs.get("directives")
    composite = inputs.get("composite_profile") or {}
    dream = inputs.get("dream_job_model") or {}
    seeker_id = campaign["job_seeker_id"]

    skills = {
        (s.get("normalised_label") or "").strip().lower()
        for s in repo.profile_skills(seeker_id, campaign.get("profile_version_id"))
        if s.get("normalised_label")
    }
    # Composite competencies are skills too, and a campaign may run before the
    # skill table has been rebuilt.
    for key in ("core_competencies", "adjacent_competencies"):
        for statement in _block(composite, key) or []:
            text = statement.get("text") if isinstance(statement, dict) else statement
            if text:
                skills.add(str(text).strip().lower())

    directives = dir_mod.coerce_directive_set(directive_row) if directive_row else None
    dream_roles = _block(dream, "target_roles") or []
    dream_families = _block(dream, "role_families") or []

    return ScoringContext(
        job_seeker_id=seeker_id,
        campaign_id=campaign["id"],
        weights=load_weights(seeker_id),
        directives=directives,
        skill_terms=_skill_terms(skills),
        role_titles=_role_titles(dream_roles, dream_families, directives),
        composite={
            "row": composite,
            "seniority": _block(composite, "seniority") or composite.get("seniority"),
            "domains": _block(composite, "domains") or [],
            "core_competencies": _block(composite, "core_competencies") or [],
            "adjacent_competencies": _block(composite, "adjacent_competencies") or [],
            "achievements": _block(composite, "achievements") or [],
            "narrative": composite.get("narrative"),
        },
        dream={
            "row": dream,
            "statement": dream.get("statement"),
            "target_roles": _block(dream, "target_roles") or [],
            "role_families": _block(dream, "role_families") or [],
            "responsibilities": _block(dream, "responsibilities") or [],
            "company_characteristics": _block(dream, "company_characteristics") or [],
            "culture_values": _block(dream, "culture_values") or [],
            "deal_breakers": _block(dream, "deal_breakers") or [],
            "implicit_preferences": _block(dream, "implicit_preferences") or [],
        },
        profile_skills=skills,
        do_not_disclose=set(inputs.get("do_not_disclose") or set()),
        language=language or "en",
    )


# ---------------------------------------------------------------------------
# FR-281: profile fit (skills, seniority, domain)
# ---------------------------------------------------------------------------


def _seniority_rank(value: Any) -> int | None:
    if not value:
        return None
    text = value if isinstance(value, str) else str(
        (value or {}).get("level") or (value or {}).get("text") or ""
    )
    text = text.strip().lower().replace(" ", "_").replace("-", "_")
    for level, rank in dir_mod.SENIORITY_RANK.items():
        if level.value == text:
            return rank
    for level, rank in dir_mod.SENIORITY_RANK.items():
        if level.value in text:
            return rank
    return None


def _skill_tokens(text: str) -> frozenset[str]:
    """A skill's tokens, so matching is by token and never by substring.

    Keeping ``+``/``#``/``.`` means "c++", "c#" and "node.js" stay one token.
    """
    return frozenset(re.findall(r"[a-z0-9+#.]+", str(text or "").lower()))


def _skill_hits(required: list[str] | None, held: set[str]) -> tuple[int, int] | None:
    """``(hits, listed)`` for a posting's skill list against the profile."""
    labels = [str(s).strip().lower() for s in (required or []) if str(s).strip()]
    if not labels:
        return None
    held_keys = {tokens for tokens in map(_skill_tokens, held) if tokens}
    hits = 0
    for label in labels:
        key = _skill_tokens(label)
        if not key:
            continue
        # Substring matching made "Java" satisfied by "JavaScript" and "SQL" by
        # "NoSQL", inflating profile fit for neighbouring skills.  A token set
        # is a subset of a held skill's tokens, or it is not a match.
        if any(key <= tokens for tokens in held_keys):
            hits += 1
    return hits, len(labels)


def _skill_overlap(required: list[str] | None, held: set[str]) -> float | None:
    """The overlap, shrunk towards :data:`SKILL_PRIOR` when the list is short."""
    counted = _skill_hits(required, held)
    if counted is None:
        return None
    hits, listed = counted
    return (hits + SKILL_PRIOR * SKILL_PRIOR_WEIGHT) / (listed + SKILL_PRIOR_WEIGHT)


def _seeker_seniority(ctx: ScoringContext) -> tuple[int, int] | None:
    """The band the seeker is *aiming at*, not the one they last held.

    The directives say what they want; the composite profile says where they
    have been.  Someone stepping back from a director title into hands-on
    engineering - the case this was written for - was scored four bands away
    from every senior engineering role because the composite came first.
    """
    if ctx.directives is not None:
        content = ctx.directives.job_content
        if content.seniority_min or content.seniority_max:
            return content.seniority_range()
    rank = _seniority_rank(ctx.composite.get("seniority"))
    return None if rank is None else (rank, rank)


def profile_fit(opportunity: dict, ctx: ScoringContext) -> SubScore:
    """FR-281: skills, seniority and domain overlap with the composite profile."""
    reasons: list[str] = []
    held = ctx.profile_skills

    required = opportunity.get("required_skills") or []
    desirable = opportunity.get("desirable_skills") or []
    required_overlap = _skill_overlap(required, held)
    desirable_overlap = _skill_overlap(desirable, held)
    required_hits = _skill_hits(required, held)
    if required_hits is not None:
        reasons.append(
            f"{required_hits[0]} of {required_hits[1]} required skills "
            "are evidenced in the profile"
        )
    elif not held:
        reasons.append("no normalised profile skills available to compare against")
    else:
        reasons.append("the posting lists no required skills")

    evidence, evidence_hits = posting_skill_evidence(opportunity, ctx)
    if evidence is not None:
        reasons.append(
            "the advert mentions " + ", ".join(evidence_hits[:5]) if evidence_hits
            else "the advert mentions none of the profile's skills"
        )

    target = _seeker_seniority(ctx)
    seeker_rank = None if target is None else (target[0] + target[1]) // 2
    opportunity_rank = _seniority_rank(opportunity.get("seniority"))
    seniority_score: float | None = None
    if target is not None and opportunity_rank is not None:
        low, high = target
        distance = 0 if low <= opportunity_rank <= high else min(
            abs(opportunity_rank - low), abs(opportunity_rank - high)
        )
        seniority_score = _clamp(1.0 - distance / 4.0)
        reasons.append(
            "seniority is within the target range" if distance == 0
            else f"seniority is {distance} band(s) from the target range"
        )

    company = ctx.company(opportunity.get("company_id")) or {}
    domain_tokens = _tokens(
        *[d.get("text") if isinstance(d, dict) else d for d in ctx.composite.get("domains") or []]
    )
    domain_score: float | None = None
    if domain_tokens:
        target = _tokens(
            opportunity.get("title"),
            (opportunity.get("description") or "")[:2000],
            company.get("business_summary"),
            company.get("sector_codes"),
        )
        if target:
            hits = domain_tokens & target
            domain_score = _clamp(len(hits) / max(min(len(domain_tokens), 8), 1))
            if hits:
                reasons.append(
                    "domain overlap on " + ", ".join(sorted(hits)[:4])
                )
            else:
                reasons.append("no overlap with the profile's recorded domains")

    parts = {
        "required_skill_overlap": required_overlap,
        "desirable_skill_overlap": desirable_overlap,
        "posting_skill_evidence": evidence,
        "seniority_score": seniority_score,
        "domain_score": domain_score,
    }
    value = _weighted_neutral([(PROFILE_FIT_PARTS[k], v) for k, v in parts.items()])
    return SubScore(
        value=value,
        reasons=reasons,
        detail={
            "required_skill_overlap": required_overlap,
            "desirable_skill_overlap": desirable_overlap,
            "posting_skill_evidence": evidence,
            "posting_skills_mentioned": evidence_hits[:12],
            "seniority_score": seniority_score,
            "seniority_rank_seeker": seeker_rank,
            "seniority_rank_opportunity": opportunity_rank,
            "domain_score": domain_score,
        },
    )


# ---------------------------------------------------------------------------
# FR-281: directive fit (location, work arrangement, contract, company type)
# ---------------------------------------------------------------------------


def _location_score(
    opportunity: dict, directives: dir_mod.DirectiveSet
) -> tuple[float | None, str]:
    location = directives.location
    if not location.areas and not location.countries and location.home_location is None:
        return None, "no location directives"

    country = (opportunity.get("country") or "").upper()
    allowed = {c.upper() for c in location.countries}
    if location.willing_to_relocate:
        allowed |= {c.upper() for c in location.relocation_countries}

    lat, lon = opportunity.get("latitude"), opportunity.get("longitude")
    if lat is not None and lon is not None:
        best: tuple[float, float] | None = None
        for area in location.areas:
            if not area.is_geocoded:
                continue
            distance = haversine_km(area.latitude, area.longitude, lat, lon)
            radius = max(area.radius_km, 1.0)
            if best is None or distance < best[0]:
                best = (distance, radius)
        if best is not None:
            distance, radius = best
            if distance <= radius:
                return 1.0, f"{distance:.0f} km from a target area (radius {radius:.0f} km)"
            # Beyond the radius the score decays over one further radius.
            return (
                _clamp(1.0 - (distance - radius) / radius),
                f"{distance:.0f} km away, {distance - radius:.0f} km beyond the radius",
            )

    if (opportunity.get("work_arrangement") or "") == "remote":
        return 0.9, "remote, so the office distance barely matters"
    if allowed and country and country in allowed:
        return 0.75, f"in a target country ({country}), exact place unknown"
    if allowed and country:
        return 0.0, f"in {country}, which is not a target country"
    return 0.5, "location not precise enough to place"


def _work_arrangement_score(
    opportunity: dict, directives: dir_mod.DirectiveSet
) -> tuple[float | None, str]:
    wanted = {a.value for a in directives.work_arrangement.arrangements}
    if not wanted:
        return None, "no work-arrangement directive"
    actual = opportunity.get("work_arrangement")
    if not actual:
        # Not stated is not a mismatch (CR-405); it is a question to ask.
        return 0.5, "work arrangement not stated"
    if actual not in wanted:
        return 0.0, f"{actual} is not among the accepted arrangements"
    minimum = directives.work_arrangement.min_remote_days
    days = opportunity.get("remote_days")
    if minimum is not None and days is not None and days < minimum:
        return 0.6, f"{days} remote day(s) against a minimum of {minimum}"
    return 1.0, f"{actual} matches the directive"


def _contract_score(
    opportunity: dict, directives: dir_mod.DirectiveSet
) -> tuple[float | None, str]:
    wanted = {c.value for c in directives.work_arrangement.contract_types}
    actual = opportunity.get("contract_type")
    fte = opportunity.get("fte_percentage")
    parts: list[tuple[float, float | None]] = []
    notes: list[str] = []
    if wanted:
        if not actual:
            parts.append((1.0, 0.5))
            notes.append("contract type not stated")
        elif actual in wanted:
            parts.append((1.0, 1.0))
            notes.append(f"{actual} contract matches")
        else:
            parts.append((1.0, 0.0))
            notes.append(f"{actual} contract is not accepted")
    low = directives.work_arrangement.fte_percentage_min
    high = directives.work_arrangement.fte_percentage_max
    if fte is not None and (low is not None or high is not None):
        inside = (low is None or fte >= low) and (high is None or fte <= high)
        parts.append((0.5, 1.0 if inside else 0.2))
        notes.append(f"{fte}% FTE {'is' if inside else 'is not'} within the directive")
    if not parts:
        return None, "no contract directive"
    return _weighted(parts), "; ".join(notes)


def _intermediary_check(
    tag: emp_mod.EmployerTag | None, preference: str
) -> tuple[float, str] | None:
    """FR-143: the seeker's preference about intermediaries, scored not hidden.

    This is where the preference belongs (proposal section 4.4).  Excluding
    agency rows from the list instead would let "unknown beat known-bad": a
    Belgian list is 33-37% agency rows, and dropping them silently puts the
    unresearched employers at the top by default.  Scoring it keeps the row,
    shows the reason (FR-282) and gives FR-285 something to learn from.
    """
    if tag is None or preference == emp_mod.INTERMEDIARY_NO_PREFERENCE:
        return None
    if tag.is_intermediary:
        if preference == emp_mod.INTERMEDIARY_DIRECT_ONLY:
            return 0.0, (
                "posted by a staffing agency; your directives ask for direct employers "
                "only, so this row is excluded from the list"
            )
        return 0.0, "posted by a staffing agency; you prefer direct employers"
    if tag.role == emp_mod.ROLE_UNVERIFIED:
        # Not acted on either way (proposal section 2.3): the 'possible' band on
        # its own is a coin flip, and an unresearched employer is not evidence.
        return 0.5, "employer type not verified"
    return 1.0, "posted by the employer itself"


def _company_type_score(
    company: dict | None,
    directives: dir_mod.DirectiveSet,
    tag: emp_mod.EmployerTag | None = None,
) -> tuple[float | None, str]:
    preference = emp_mod.intermediary_preference(directives)
    intermediary = _intermediary_check(tag, preference)
    if company is None:
        if intermediary is None:
            return None, "company not profiled"
        return intermediary[0], intermediary[1]
    wanted = directives.company_type
    parts: list[tuple[float, float | None]] = []
    notes: list[str] = []
    if intermediary is not None:
        parts.append((1.0, intermediary[0]))
        notes.append(intermediary[1])

    def check(label: str, actual: Any, allowed: list[Any], weight: float) -> None:
        if not allowed:
            return
        values = {str(getattr(a, "value", a)) for a in allowed}
        if not actual:
            parts.append((weight, 0.5))
            notes.append(f"{label} unknown")
            return
        hit = str(actual) in values
        parts.append((weight, 1.0 if hit else 0.0))
        notes.append(f"{label} {actual} {'matches' if hit else 'is outside'} the directive")

    if tag is not None and not tag.employer_disclosed:
        # The size band, stage, ownership and trajectory on this row belong to
        # the agency.  Checking a directive about the employer against them is
        # the same error as scoring the agency's balance sheet (section 4.4):
        # they are left out, and said to be left out.
        if any((wanted.size_bands, wanted.stages, wanted.ownerships, wanted.trajectories)):
            notes.append(
                "size, stage, ownership and trajectory cannot be checked: the employer "
                "is not named, and these describe the agency"
            )
    else:
        check("size band", company.get("size_band"), wanted.size_bands, 1.0)
        check("stage", company.get("stage"), wanted.stages, 1.0)
        check("ownership", company.get("ownership"), wanted.ownerships, 0.6)
        check("trajectory", company.get("trajectory"), wanted.trajectories, 0.8)

    if not parts:
        return None, "; ".join(notes) or "no company-type directive"
    return _weighted(parts), "; ".join(notes)


def _job_content_score(
    opportunity: dict, directives: dir_mod.DirectiveSet
) -> tuple[float | None, str]:
    """The FR-142 job-content directives, checked against the normalised record."""
    content = directives.job_content
    parts: list[tuple[float, float | None]] = []
    notes: list[str] = []

    titles = [t.lower() for t in content.all_titles() if t.strip()]
    if titles:
        title = (opportunity.get("title") or "").lower()
        title_tokens = _tokens(title)
        best = 0.0
        for wanted in titles:
            wanted_tokens = _tokens(wanted)
            if not wanted_tokens:
                continue
            overlap = len(wanted_tokens & title_tokens) / len(wanted_tokens)
            best = max(best, 1.0 if wanted in title else overlap)
        parts.append((1.0, best))
        notes.append(
            "title matches a target title" if best >= 0.99
            else f"title overlaps {best:.0%} with the closest target title"
        )

    families = [f.lower() for f in content.function_families if f.strip()]
    if families:
        family = (opportunity.get("function_family") or "").lower()
        hit = any(f in family or family in f for f in families if family)
        parts.append((0.7, 1.0 if hit else (0.4 if not family else 0.0)))
        notes.append("function family matches" if hit else "function family differs")

    must = [s.lower() for s in content.must_have_skills if s.strip()]
    if must:
        text = " ".join(
            str(opportunity.get(k) or "")
            for k in ("title", "description")
        ).lower() + " " + " ".join(
            str(s).lower() for s in (opportunity.get("required_skills") or [])
        )
        hits = [s for s in must if s in text]
        parts.append((0.8, len(hits) / len(must)))
        notes.append(f"{len(hits)} of {len(must)} must-have subjects appear in the role")

    if not parts:
        return None, "no job-content directive"
    return _weighted(parts), "; ".join(notes)


def directive_fit(
    opportunity: dict, ctx: ScoringContext, *, tag: emp_mod.EmployerTag | None = None
) -> SubScore:
    """FR-281: location, work arrangement, contract and company type.

    The job-content directives (FR-142) are folded in as a fifth part: they are
    directives too, and leaving them out would score a perfectly-placed,
    perfectly-arranged wrong job as a perfect directive fit.

    FR-143's intermediary preference is scored inside the company-type part,
    which is where preferences live and where FR-282 shows the reason.
    """
    if ctx.directives is None:
        return SubScore(None, ["no directive set on this campaign"])
    directives = ctx.directives
    company = ctx.company(opportunity.get("company_id"))
    if tag is None:
        tag = ctx.employer_tag(opportunity)

    location_score, location_note = _location_score(opportunity, directives)
    arrangement_score, arrangement_note = _work_arrangement_score(opportunity, directives)
    contract_score, contract_note = _contract_score(opportunity, directives)
    company_score, company_note = _company_type_score(company, directives, tag)
    content_score, content_note = _job_content_score(opportunity, directives)

    value = _weighted(
        [
            (0.28, location_score),
            (0.18, arrangement_score),
            (0.12, contract_score),
            (0.22, company_score),
            (0.20, content_score),
        ]
    )
    return SubScore(
        value=value,
        reasons=[location_note, arrangement_note, contract_note, company_note, content_note],
        detail={
            "location": location_score,
            "work_arrangement": arrangement_score,
            "contract": contract_score,
            "company_type": company_score,
            "job_content": content_score,
            "intermediaries": emp_mod.intermediary_preference(directives),
            # FR-282: the explain payload counts what a directive removed, so
            # "why is this list short" has an answer other than silence.
            "excluded_by_directive": bool(
                tag is not None
                and tag.is_intermediary
                and emp_mod.intermediary_preference(directives)
                == emp_mod.INTERMEDIARY_DIRECT_ONLY
            ),
        },
    )


# ---------------------------------------------------------------------------
# FR-281: company attractiveness
# ---------------------------------------------------------------------------


def _signal_strength(company_id: str) -> tuple[float, int]:
    """Recent hiring signals, decayed - the FR-225 input to attractiveness."""
    now = datetime.now(UTC)
    total = 0.0
    counted = 0
    for signal in repo.company_signals(company_id, limit=40):
        stamp = signal.get("occurred_at") or signal.get("collected_at")
        try:
            when = datetime.fromisoformat(str(stamp))
        except (TypeError, ValueError):
            continue
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        days = max((now - when).days, 0)
        if days > 540:
            continue
        total += float(signal.get("strength") or 0.5) * math.exp(-days / 180.0)
        counted += 1
    return total, counted


def undisclosed_company_score(tag: emp_mod.EmployerTag) -> SubScore:
    """FR-281's company component when the employer is not named.

    ``None``, not a number.  The two alternatives were both measured and both
    rejected (proposal section 4.4 and Appendix A):

    * the *agency's* figures are a confident statement about the wrong
      organisation - the failure that produced the NOEL FRANKLIN package;
    * the 0.45 neutral prior lets an unknown employer outrank, by fiat, every
      researched company that scored below 45, and hides the choice inside a
      number that looks computed.

    ``None`` is excluded by :func:`_weighted`, which renormalises the six
    remaining components over the weight they actually carry.  The list then
    has to say why, which is the point: ``tag.list_note`` is that sentence.
    """
    label = "an agency" if tag.role == emp_mod.ROLE_AGENCY else "a job board"
    reasons = [
        f"employer not named - cannot assess: this vacancy is posted by {label}",
        "not scored against the intermediary: its accounts say nothing about the "
        "employer's ability to pay",
    ]
    if tag.descriptors:
        reasons.append(f"the posting says: {tag.descriptors[0][:200]}")
    return SubScore(
        value=None,
        reasons=reasons,
        detail={
            "employer_role": tag.role,
            "employer_disclosed": False,
            "intermediary_name": tag.company_name,
            "dimensions_not_assessed": list(emp_mod.COMPANY_DIMENSIONS),
            "evidence": tag.evidence()[:4],
        },
        method="not_assessed",
    )


def company_attractiveness(
    company_id: str | None,
    *,
    company: dict | None = None,
    advisory: dict[str, Any] | None = None,
) -> SubScore:
    """FR-281: financial trajectory, ability to pay, investment capacity, signals.

    Also used by :mod:`dreamjob.pipeline.speculative` as the deterministic prior
    that decides which companies keep their generation call when the token
    budget is nearly exhausted (NFR-104).
    """
    if not company_id:
        return SubScore(None, ["no company linked"])
    company = company if company is not None else (repo.get_company(company_id) or {})
    analysis = repo.company_analysis(company_id) or {}
    reasons: list[str] = []

    trajectory = analysis.get("trajectory") or company.get("trajectory")
    trajectory_score = TRAJECTORY_SCORES.get(str(trajectory or "").lower())
    if trajectory_score is not None:
        reasons.append(f"trajectory is {trajectory}")

    ability = analysis.get("ability_to_pay")
    ability_score = None if ability is None else _clamp(float(ability) / 100)
    if ability_score is not None:
        reasons.append(f"ability to pay {int(ability)}/100")

    capacity = analysis.get("investment_capacity")
    capacity_score = None if capacity is None else _clamp(float(capacity) / 100)
    if capacity_score is not None:
        reasons.append(f"investment capacity {int(capacity)}/100")

    strength, counted = _signal_strength(company_id)
    signal_score = _clamp(strength / 2.5) if counted else None
    if counted:
        reasons.append(f"{counted} recent hiring signal(s)")

    rating, _themes = comp_mod.employer_signal(
        company_id, advisory=advisory, company_name=company.get("name")
    )
    rating_score = None if rating is None else _clamp(rating / 5.0)
    if rating_score is not None:
        reasons.append(f"employer review rating {rating}/5 (advisory only, FR-265)")

    value = _weighted(
        [
            (0.30, trajectory_score),
            (0.25, ability_score),
            (0.20, capacity_score),
            (0.25, signal_score),
            (0.08, rating_score),
        ]
    )
    if value is None:
        # An unprofiled company is neither attractive nor unattractive.  A
        # neutral prior keeps it in the list without letting it outrank a
        # company that was actually researched.
        value = 0.45
        reasons.append("no financial analysis or signals yet; scored as neutral")
    return SubScore(
        value=value,
        reasons=reasons,
        detail={
            "trajectory": trajectory,
            "ability_to_pay": ability,
            "investment_capacity": capacity,
            "signal_strength": round(strength, 3),
            "signal_count": counted,
            "employer_rating": rating,
            "is_estimated": bool(analysis.get("is_estimated")),
        },
    )


# ---------------------------------------------------------------------------
# FR-281: compensation, plausibility, reachability
# ---------------------------------------------------------------------------


def _estimate_from_columns(opportunity: dict) -> comp_mod.CompensationEstimate:
    """Read back the stored FR-264 estimate instead of recomputing it."""
    sources = opportunity.get("comp_sources") or {}
    return comp_mod.CompensationEstimate(
        currency=opportunity.get("comp_currency")
        or comp_mod.default_currency(opportunity.get("country")),
        comp_min=opportunity.get("comp_min"),
        comp_max=opportunity.get("comp_max"),
        confidence=float(opportunity.get("comp_confidence") or 0.0),
        is_stated=bool(opportunity.get("comp_is_stated")),
        method=str(sources.get("method") or "stored"),
    )


def compensation_fit(opportunity: dict, ctx: ScoringContext) -> SubScore:
    """FR-281 compensation fit, against the FR-146 minimum package."""
    estimate = _estimate_from_columns(opportunity)
    result = comp_mod.fit_against_directives(estimate, ctx.directives, opportunity=opportunity)
    value = result.get("score")
    if value is not None:
        # A guess that the range clears the minimum is worth less than a stated
        # range that clears it, so low-confidence estimates are pulled towards
        # neutral rather than trusted outright.
        confidence = estimate.confidence if not estimate.is_stated else 1.0
        value = value * confidence + 0.5 * (1 - confidence)
    return SubScore(
        value=value,
        reasons=[str(result.get("reason"))],
        detail={
            "comp_min": estimate.comp_min,
            "comp_max": estimate.comp_max,
            "currency": estimate.currency,
            "estimate_confidence": estimate.confidence,
            "is_stated": estimate.is_stated,
            "raw_fit": result.get("score"),
        },
    )


#: An advert this many days old is treated as fully current ...
FRESH_DAYS = 45
#: ... and one this old as most likely filled.
STALE_DAYS = 365
STALE_FLOOR = 0.2


def _advert_freshness(posted_at: Any) -> SubScore:
    try:
        when = datetime.fromisoformat(str(posted_at))
    except (TypeError, ValueError):
        return SubScore(0.8, ["advertised vacancy; posting date unknown"])
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    days = max((datetime.now(UTC) - when).days, 0)
    if days <= FRESH_DAYS:
        return SubScore(1.0, [f"advertised {days} day(s) ago"], {"age_days": days})
    span = STALE_DAYS - FRESH_DAYS
    value = max(STALE_FLOOR, 1.0 - (1.0 - STALE_FLOOR) * (days - FRESH_DAYS) / span)
    return SubScore(
        value,
        [f"advertised {days} days ago; older adverts are often already filled"],
        {"age_days": days},
    )


def plausibility_fit(opportunity: dict) -> SubScore:
    """FR-281: plausibility - for a speculative opening, that it exists; for an
    advertised vacancy, that it is *still* open.

    An advert two years old was scored as certain to exist, so a 2024 posting
    out-ranked this month's.  The age is read against today, so the number
    moves slowly with time even on unchanged data; that drift is the point.
    """
    if opportunity.get("kind") != KIND_SPECULATIVE:
        return _advert_freshness(opportunity.get("posted_at"))
    value = opportunity.get("plausibility")
    if value is None:
        return SubScore(0.3, ["speculative opening with no plausibility score recorded"])
    return SubScore(
        float(value),
        [f"speculative opening, plausibility {float(value):.0%} (FR-262)"],
        {"plausibility": float(value)},
    )


def reachability(opportunity: dict, ctx: ScoringContext) -> SubScore:
    """FR-281: is there a validated contact, or an introduction path?

    **Deliberately unchanged for agency postings, and do not "fix" it.**  When
    a staffing agency posts on behalf of an unnamed employer, the agency's
    recruiter *is* the correct person to write to: they are the application
    channel in 100% of the agency rows in the corpus, and the agency's stated
    channel is the only one that exists.  Nothing about the employer being
    undisclosed makes that contact worse.  What changes is the framing of the
    message, not its recipient - see ``documents/motivation.py`` and proposal
    section 4.6.
    """
    inputs = ctx.reachability_inputs(opportunity.get("company_id"))
    contacts = inputs["contacts"]
    reasons: list[str] = []

    best = 0.1
    if not contacts:
        reasons.append("no contact found at this company yet")
    else:
        for contact in contacts:
            validation = (contact.get("email_validation") or "unknown").lower()
            generic = bool(contact.get("is_generic_mailbox"))
            if not contact.get("email"):
                candidate = 0.3
            elif validation == "valid":
                candidate = 0.6 if generic else 1.0
            elif validation == "risky":
                candidate = 0.4 if generic else 0.55
            elif validation == "invalid":
                candidate = 0.15
            else:
                candidate = 0.35 if generic else 0.45
            best = max(best, candidate)
        reasons.append(f"{len(contacts)} contact(s), best validation state scores {best:.2f}")

    paths = inputs["introduction_paths"]
    if paths:
        best = _clamp(best + 0.3 * float(inputs["best_path_strength"]))
        reasons.append(f"{paths} introduction path(s) proposed (FR-302)")

    return SubScore(
        value=best,
        reasons=reasons,
        detail={
            "contacts": len(contacts),
            "introduction_paths": paths,
            "best_path_strength": inputs["best_path_strength"],
        },
    )


# ---------------------------------------------------------------------------
# FR-383: the dream-job fit meter
# ---------------------------------------------------------------------------

IMPORTANCE_WEIGHTS = {"must": 3.0, "strong": 2.0, "nice": 1.0}
STATUS_VALUES = {"met": 1.0, "partial": 0.5, "violated": 0.0}

#: FR-383's fourth bucket.  Distinct from ``unknown`` on purpose: *unknown* is
#: "nobody has written it down and might"; *cannot_assess* is "this cannot be
#: answered until the recruiter names the employer".  It is deliberately absent
#: from :data:`STATUS_VALUES`, so it never becomes a 0 or a 0.5 in the meter -
#: a role-only 90% must never read as a full 90% (proposal section 4.2).
STATUS_CANNOT_ASSESS = "cannot_assess"

#: The deal-breaker the dream-job model already emits - ``{"constraint":
#: "agencies", "hard": true, "detectable_from": ["company type"]}`` - and the
#: words a seeker writes for it.  Today it token-matches against the advert
#: text and is therefore always *unknown*: the one preference the product
#: already elicits can never fire.  On an intermediary row the channel is a
#: known fact, so it can.
_AGENCY_CONSTRAINT = re.compile(
    r"\b(agenc(y|ies)|interim|int[ée]rim|uitzend\w*|staffing|"
    r"zeitarbeit|payroll(ing)?|detacher\w*|recruitment (agency|agencies))\b",
    re.IGNORECASE,
)

_ATTRIBUTE_FIELDS = {
    "size": "size_band",
    "stage": "stage",
    "ownership": "ownership",
    "sector": "sector_codes",
    "geography": "country",
    "mission": "business_summary",
    "maturity": "stage",
}


def _criterion(
    cid: str, text: str, status: str, explanation: str, importance: str = "strong", **extra: Any
) -> dict[str, Any]:
    return {
        "id": cid,
        "criterion": text,
        "status": status,
        "explanation": explanation,
        "importance": importance if importance in IMPORTANCE_WEIGHTS else "strong",
        **extra,
    }


def _intermediary_words(tag: emp_mod.EmployerTag) -> str:
    return "a job board" if tag.role == emp_mod.ROLE_BOARD else "a staffing agency"


def _advert_says(advert: str, wanted: str) -> str | None:
    """A verbatim fragment of the advert that mentions ``wanted``, or nothing.

    The return value is a substring of the advert, quoted rather than
    paraphrased, because it is shown to the seeker as what the *posting* said
    about an employer we cannot name (proposal section 4.3).
    """
    wanted_tokens = _tokens(wanted)
    if not advert or not wanted_tokens:
        return None
    for sentence in re.split(r"[.!?\n\r]+", advert):
        fragment = sentence.strip()
        if len(fragment) < 8:
            continue
        if wanted_tokens & _tokens(fragment):
            return fragment[:200]
    return None


def dream_criteria(
    opportunity: dict, ctx: ScoringContext, *, tag: emp_mod.EmployerTag | None = None
) -> list[dict[str, Any]]:
    """FR-383: the criteria list, assessed as far as arithmetic can take it.

    Every criterion is either checked against a field or marked ``unknown``.
    Missing information is never a violation (CR-405) - it is a question the
    seeker can answer for themselves.

    When the employer is not disclosed, the company-characteristic and culture
    criteria are assessed **against the advert text only** - never against the
    linked company, which is the agency - and anything the advert does not
    state becomes :data:`STATUS_CANNOT_ASSESS`.  Unknown is never quietly
    treated as unmet, and it is never quietly treated as met either.
    """
    dream = ctx.dream
    if tag is None:
        tag = ctx.employer_tag(opportunity)
    disclosed = tag.employer_disclosed
    company = (ctx.company(opportunity.get("company_id")) or {}) if disclosed else {}
    advert = (opportunity.get("description") or "")[:4000]
    title_tokens = _tokens(opportunity.get("title"), opportunity.get("function_family"))
    body_tokens = _tokens(advert)
    criteria: list[dict[str, Any]] = []
    culture_tokens: set[str] | None = None
    cannot_assess_because = emp_mod.cannot_assess_reason(ctx.language)

    for index, role in enumerate(dream.get("target_roles") or [], start=1):
        if not isinstance(role, dict):
            role = {"title": str(role)}
        wanted = str(role.get("title") or "").strip()
        if not wanted:
            continue
        wanted_tokens = _tokens(wanted)
        overlap = (
            len(wanted_tokens & title_tokens) / len(wanted_tokens) if wanted_tokens else 0.0
        )
        if overlap >= 0.66:
            status, explanation = "met", f"the title matches the target role '{wanted}'"
        elif overlap >= 0.33 or (wanted_tokens & body_tokens):
            status, explanation = "partial", f"partly overlaps the target role '{wanted}'"
        else:
            status, explanation = "unknown", f"no textual overlap with '{wanted}'"
        importance = "must" if int(role.get("priority") or 3) <= 1 else "strong"
        criteria.append(
            _criterion(f"target_role:{index}", f"Target role: {wanted}", status, explanation,
                       importance, source="dream_job.target_roles")
        )

    for index, family in enumerate(dream.get("role_families") or [], start=1):
        if not isinstance(family, dict):
            family = {"family": str(family)}
        wanted = str(family.get("family") or "").strip()
        if not wanted:
            continue
        actual = (opportunity.get("function_family") or "").lower()
        wanted_tokens = _tokens(wanted)
        if actual and (wanted.lower() in actual or actual in wanted.lower()):
            status, explanation = "met", f"function family is {actual}"
        elif wanted_tokens & (title_tokens | body_tokens):
            status, explanation = "partial", f"the role touches '{wanted}'"
        else:
            status, explanation = "unknown", f"cannot tell whether this is '{wanted}'"
        criteria.append(
            _criterion(f"role_family:{index}", f"Role family: {wanted}", status, explanation,
                       "strong", source="dream_job.role_families")
        )

    for index, item in enumerate(dream.get("responsibilities") or [], start=1):
        if not isinstance(item, dict):
            item = {"activity": str(item)}
        activity = str(item.get("activity") or "").strip()
        if not activity:
            continue
        wanted_tokens = _tokens(activity)
        if not body_tokens:
            status, explanation = "unknown", "the role has no description to check against"
        else:
            hits = wanted_tokens & body_tokens
            coverage = len(hits) / max(len(wanted_tokens), 1)
            named = ", ".join(sorted(hits)[:3])
            if coverage >= 0.5:
                status, explanation = "met", f"the description mentions {named}"
            elif hits:
                status, explanation = "partial", f"the description touches {named}"
            else:
                status, explanation = "unknown", "the description does not mention this activity"
        criteria.append(
            _criterion(f"responsibility:{index}", activity, status, explanation,
                       str(item.get("importance") or "strong"),
                       source="dream_job.responsibilities")
        )

    for index, item in enumerate(dream.get("company_characteristics") or [], start=1):
        if not isinstance(item, dict):
            continue
        attribute = str(item.get("attribute") or "").strip().lower()
        wanted = str(item.get("value") or "").strip()
        if not wanted:
            continue
        label = f"Company {attribute or 'characteristic'}: {wanted}"
        # Work arrangement is a fact about the *role*, printed in the advert,
        # and is knowable whoever the employer turns out to be.
        from_advert = False
        if attribute == "work_arrangement":
            actual = opportunity.get("work_arrangement")
        elif not disclosed:
            from_advert = True
            # The advert is the only thing that speaks about this employer, and
            # only in its own words.  A quote counts; the agency's record does
            # not exist for this purpose.  ``partial`` is the ceiling even on a
            # good match: it is an agency's description of a company it will
            # not name, which is evidence about the posting rather than about
            # the employer.
            actual = _advert_says(advert, wanted)
            if actual is None:
                criteria.append(
                    _criterion(
                        f"company_characteristic:{index}", label, STATUS_CANNOT_ASSESS,
                        f"{cannot_assess_because}, and the posting does not say",
                        str(item.get("importance") or "strong"),
                        source="dream_job.company_characteristics",
                        blocked_by="employer_not_disclosed",
                    )
                )
                continue
        else:
            actual = company.get(_ATTRIBUTE_FIELDS.get(attribute, ""), None)
        if not actual:
            status, explanation = "unknown", f"{attribute or 'this attribute'} is not recorded"
        elif from_advert:
            status, explanation = "partial", f"the posting says: {actual}"
        else:
            actual_text = str(actual).lower()
            if wanted.lower() in actual_text or actual_text in wanted.lower():
                status, explanation = "met", f"recorded as {actual}"
            elif _tokens(wanted) & _tokens(actual_text):
                status, explanation = "partial", f"recorded as {actual}"
            elif len(_tokens(wanted)) <= 2:
                # A short wanted value ("scale-up", "private") is a category, and
                # a different recorded category really is a miss.
                status, explanation = "violated", f"recorded as {actual}, not {wanted}"
            else:
                # A sentence ("Brussels or a remote arrangement") compared with a
                # field ("BE", a legal-form line) shares no words without being
                # contradicted by it; calling that a violation is a guess.
                status, explanation = (
                    "unknown", f"recorded as {actual}; cannot tell whether that meets it"
                )
        criteria.append(
            _criterion(f"company_characteristic:{index}", label, status, explanation,
                       str(item.get("importance") or "strong"),
                       source="dream_job.company_characteristics")
        )

    for index, item in enumerate(dream.get("culture_values") or [], start=1):
        if not isinstance(item, dict):
            item = {"cue": str(item)}
        cue = str(item.get("cue") or item.get("value") or "").strip()
        if not cue:
            continue
        avoid = str(item.get("polarity") or "seek").strip().lower() == "avoid"
        label = f"Culture: {'avoid ' if avoid else ''}{cue}"
        # The company's own words about how it works, as far as FR-384 has
        # collected them, plus the advertisement's language.  A cue nobody has
        # written down anywhere is unknown, never violated (CR-405).
        if culture_tokens is None:
            culture_tokens = _tokens(
                *_string_leaves(from_json(company.get("values_culture"), None)),
                company.get("business_summary"),
                (opportunity.get("description") or "")[:4000],
            )
        hits = _tokens(cue) & culture_tokens
        named = ", ".join(sorted(hits)[:3])
        whose = "the company's own language" if disclosed else "the posting"
        extra: dict[str, Any] = {}
        if not culture_tokens:
            status, explanation = "unknown", "nothing recorded about how this company works"
        elif not hits and not disclosed:
            # An unnamed employer's culture is not "not recorded yet"; it is
            # unknowable until the recruiter says who the employer is.
            status = STATUS_CANNOT_ASSESS
            explanation = f"{cannot_assess_because}, and the posting does not mention '{cue}'"
            extra["blocked_by"] = "employer_not_disclosed"
        elif not hits:
            status, explanation = "unknown", f"nothing recorded either way about '{cue}'"
        elif avoid and len(hits) >= max(2, len(_tokens(cue)) // 2):
            status, explanation = "violated", f"{whose} mentions {named}"
        elif avoid:
            # One shared word ("technology") with a cue to avoid is not the
            # thing being avoided; the bar is the same one "met" has to clear.
            status, explanation = "unknown", f"{whose} only touches {named}"
        elif len(hits) >= max(1, len(_tokens(cue)) // 2):
            status, explanation = "met", f"{whose} mentions {named}"
        else:
            status, explanation = "partial", f"{whose} touches {named}"
        criteria.append(
            _criterion(f"culture_value:{index}", label, status, explanation, "strong",
                       source="dream_job.culture_values",
                       polarity="avoid" if avoid else "seek", **extra)
        )

    for index, item in enumerate(dream.get("deal_breakers") or [], start=1):
        if not isinstance(item, dict):
            item = {"constraint": str(item)}
        constraint = str(item.get("constraint") or "").strip()
        if not constraint:
            continue
        detectable = " ".join(str(d) for d in (item.get("detectable_from") or []))
        extra = {}
        if not disclosed and _AGENCY_CONSTRAINT.search(constraint):
            # The one deal-breaker the model already emits and the product has
            # never been able to fire (proposal section 3, row 4).  The
            # employer is unknown; the *channel* is not.
            status = "violated"
            explanation = (
                f"this vacancy is posted by {_intermediary_words(tag)}; you asked not "
                "to be shown agency postings"
            )
        elif not disclosed and _AGENCY_CONSTRAINT.search(detectable + " " + constraint):
            status = "violated"
            explanation = f"this vacancy is posted by {_intermediary_words(tag)}"
        elif not disclosed and "company" in detectable.lower():
            # Never violated and never met: an employer nobody has named cannot
            # breach a constraint about employers.
            status = STATUS_CANNOT_ASSESS
            explanation = f"{cannot_assess_because}, so this cannot be checked"
            extra = {"blocked_by": "employer_not_disclosed"}
        else:
            # Only the title and the stated terms are checked, never the advert
            # body.  A deal-breaker is usually written as a negation - "pure
            # management roles with no hands-on design or development" - and
            # token-matching it against a body fired on every advert that
            # *offered* hands-on design and development, capping exactly the
            # wanted roles at 10%.  Reading the body is the model's job.
            haystack = _tokens(
                opportunity.get("title"),
                opportunity.get("work_arrangement"),
                opportunity.get("contract_type"),
            )
            hits = _tokens(constraint) & haystack
            if hits and len(hits) >= max(2, len(_tokens(constraint)) // 2):
                status = "violated"
                explanation = (
                    f"the role matches the excluded condition ({', '.join(sorted(hits)[:3])})"
                )
            else:
                status = "unknown"
                explanation = "nothing in the record triggers this deal-breaker"
        criteria.append(
            _criterion(f"deal_breaker:{index}", f"Deal-breaker: {constraint}", status,
                       explanation, "must" if item.get("hard", True) else "strong",
                       source="dream_job.deal_breakers", hard=bool(item.get("hard", True)),
                       **extra)
        )

    return criteria


def score_criteria(criteria: list[dict[str, Any]]) -> float | None:
    """Turn the FR-383 meter into the deterministic dream-fit number.

    ``unknown`` counts as :data:`NEUTRAL` - not a violation (CR-405), but not
    left out either: leaving it out let one "met" among thirty unknowns score
    as a near-perfect fit.  ``cannot_assess`` stays out, as the meter promises.
    """
    parts = [
        (
            IMPORTANCE_WEIGHTS.get(c.get("importance", "strong"), 2.0),
            NEUTRAL if c.get("status") == "unknown" else STATUS_VALUES[c["status"]],
        )
        for c in criteria
        if c.get("status") in STATUS_VALUES or c.get("status") == "unknown"
    ]
    if not any(c.get("status") in STATUS_VALUES for c in criteria):
        return None
    value = _weighted(parts)
    if value is None:
        return None
    hard_violation = any(
        c.get("status") == "violated" and c.get("hard") and c["id"].startswith("deal_breaker")
        for c in criteria
    )
    return min(value, 0.1) if hard_violation else value


def meter(
    criteria: list[dict[str, Any]],
    value: float | None,
    method: str,
    *,
    tag: emp_mod.EmployerTag | None = None,
    language: str = "en",
) -> dict[str, Any]:
    """FR-383: the meter itself, grouped the way the requirement words it.

    The fourth bucket is ``cannot_assess``.  Without it a meter built from the
    role alone shows 90% and reads as a full 90%; with it the same meter says
    "90%, and four criteria could not be assessed because the employer is not
    named", which is the honest sentence (proposal section 4.2).
    """
    grouped: dict[str, list[dict]] = {
        "met": [], "partial": [], "violated": [], "unknown": [], STATUS_CANNOT_ASSESS: [],
    }
    for criterion in criteria:
        grouped.setdefault(criterion.get("status", "unknown"), []).append(criterion)
    out = {
        "score": None if value is None else round(value * 100, 1),
        "method": method,
        "met": grouped["met"],
        "partially_met": grouped["partial"],
        "violated": grouped["violated"],
        "unknown": grouped["unknown"],
        "cannot_assess": grouped[STATUS_CANNOT_ASSESS],
        "counts": {k: len(v) for k, v in grouped.items()},
        "note": (
            "The dream-job fit meter is separate from the overall score: it says what "
            "the market offers against the stated ideal, not whether to apply (FR-383, "
            "NFR-305)."
        ),
    }
    if grouped[STATUS_CANNOT_ASSESS]:
        out["cannot_assess_note"] = (
            f"{len(grouped[STATUS_CANNOT_ASSESS])} criteria could not be assessed"
            + (
                f": {emp_mod.cannot_assess_reason(language)}."
                if tag is not None and not tag.employer_disclosed
                else "."
            )
        )
    if tag is not None:
        out["employer"] = emp_mod.presentation(tag)
    return out


# ---------------------------------------------------------------------------
# The LLM half: semantic dream fit and the rationale (FR-282)
# ---------------------------------------------------------------------------


def _llm_payload(
    opportunity: dict, ctx: ScoringContext, *, tag: emp_mod.EmployerTag | None = None
) -> dict:
    company = ctx.company(opportunity.get("company_id")) or {}
    if tag is not None and not tag.employer_disclosed:
        # What the model is given is what it will reason about.  Handing it the
        # agency's profile under the key ``company`` is how a rationale about
        # Randstad's stage and culture gets written for somebody else's job.
        company = {
            "name": None,
            "business_summary": (
                f"The employer is not named. This vacancy was posted by "
                f"{tag.company_name or 'an agency'}, an intermediary, on behalf of an "
                "employer it does not identify. Say nothing about the employer beyond "
                "what the posting itself states."
            ),
            "posting_says_about_employer": tag.descriptors,
            "size_band": None,
            "stage": None,
            "trajectory": None,
            "values_culture": None,
        }
    return {
        "opportunity": {
            "kind": opportunity.get("kind"),
            "title": opportunity.get("title"),
            "function_family": opportunity.get("function_family"),
            "seniority": opportunity.get("seniority"),
            "description": (opportunity.get("description") or "")[:6000],
            "location": opportunity.get("location"),
            "country": opportunity.get("country"),
            "work_arrangement": opportunity.get("work_arrangement"),
            "contract_type": opportunity.get("contract_type"),
            "required_skills": opportunity.get("required_skills"),
            "desirable_skills": opportunity.get("desirable_skills"),
            "speculative_rationale": from_json(
                opportunity.get("speculative_rationale"), opportunity.get("speculative_rationale")
            ),
            "company": {
                "name": company.get("name"),
                "business_summary": company.get("business_summary"),
                "size_band": company.get("size_band"),
                "stage": company.get("stage"),
                "trajectory": company.get("trajectory"),
                "values_culture": from_json(company.get("values_culture"), None),
                "posting_says_about_employer": company.get("posting_says_about_employer"),
            },
            "employer_disclosed": tag is None or tag.employer_disclosed,
        },
        "seeker": redact(
            {
                "narrative": ctx.composite.get("narrative"),
                "core_competencies": ctx.composite.get("core_competencies"),
                "domains": ctx.composite.get("domains"),
                "seniority": ctx.composite.get("seniority"),
                "achievements": ctx.composite.get("achievements"),
            },
            ctx.do_not_disclose,
        ),
        "dream_job": redact(
            {k: v for k, v in ctx.dream.items() if k != "row"}, ctx.do_not_disclose
        ),
    }


def semantic_dream_fit(
    opportunity: dict,
    ctx: ScoringContext,
    subscores: dict[str, SubScore],
    criteria: list[dict[str, Any]],
    llm: LLMClient,
    *,
    tag: emp_mod.EmployerTag | None = None,
) -> dict[str, Any] | None:
    """One call for the two things arithmetic cannot do (FR-282, FR-383).

    Returns ``None`` when the call fails or the budget is gone; the caller then
    keeps the deterministic dream-fit value, which is why a budget-exhausted
    campaign still produces a complete, ordered, explainable list (NFR-104).
    """
    template = load_prompt(PROMPT_NAME)
    system, user = template.render(language=ctx.language)
    payload = _llm_payload(opportunity, ctx, tag=tag)
    if tag is not None and not tag.employer_disclosed:
        user += (
            "\n\nThe employer of this vacancy is NOT named. It was posted by an "
            "intermediary. Say nothing about the employing organisation beyond what "
            "the posting itself states, do not name a company as the employer, and "
            "leave any company-related criterion as it is."
        )
    try:
        data = llm.complete_json(
            template.task or "score.opportunity",
            system=system,
            user=user,
            untrusted={
                "opportunity": json.dumps(payload["opportunity"], ensure_ascii=False)[:12000],
                "seeker": json.dumps(payload["seeker"], ensure_ascii=False)[:6000],
                "dream_job": json.dumps(payload["dream_job"], ensure_ascii=False)[:6000],
                "subscores": json.dumps(
                    {k: v.as_dict() for k, v in subscores.items()}, ensure_ascii=False
                )[:4000],
                "criteria": json.dumps(criteria, ensure_ascii=False)[:6000],
            },
            entity_type="opportunity",
            entity_id=opportunity.get("id"),
            prompt_template=template.name,
            prompt_version=template.version,
            # NFR-104: one call per opportunity across a whole campaign, so the
            # cheap route is the only affordable one - a reasoning model would
            # spend the entire campaign budget on chain of thought alone.
            prefer_strong=False,
            max_tokens=1800,
        )
    except (BudgetExhausted, LLMError) as exc:
        log.info("Falling back to the deterministic dream fit for %s: %s",
                 opportunity.get("id"), exc)
        return None
    if not isinstance(data, dict):
        return None
    return data


def _merge_criteria(
    deterministic: list[dict[str, Any]], refined: Any
) -> list[dict[str, Any]]:
    """Keep the mechanical assessment, let the model refine wording and status."""
    if not isinstance(refined, list):
        return deterministic
    by_id = {c["id"]: dict(c) for c in deterministic}
    order = [c["id"] for c in deterministic]
    for item in refined:
        if not isinstance(item, dict):
            continue
        cid = str(item.get("id") or "").strip()
        status = str(item.get("status") or "").strip().lower()
        if status not in ("met", "partial", "violated", "unknown"):
            continue
        text = str(item.get("criterion") or "").strip()
        explanation = str(item.get("explanation") or "").strip()[:400]
        if cid in by_id:
            if by_id[cid].get("status") == STATUS_CANNOT_ASSESS:
                # The model was not given the employer, so it cannot have found
                # out who it is.  Letting it move a cannot_assess to met is how
                # a role-only assessment turns back into a claim about a
                # company nobody has identified (CR-405).
                by_id[cid]["llm_suggested_status"] = status
                continue
            by_id[cid].update(
                {"status": status, "explanation": explanation or by_id[cid]["explanation"],
                 "refined_by": "llm"}
            )
            continue
        if not text:
            continue
        new_id = cid or f"llm:{len(order) + 1}"
        by_id[new_id] = _criterion(
            new_id, text, status, explanation, str(item.get("importance") or "strong"),
            source="llm",
        )
        order.append(new_id)
    return [by_id[cid] for cid in order]


# ---------------------------------------------------------------------------
# Scoring one opportunity
# ---------------------------------------------------------------------------


ADVISORY_NOTE = (
    "Scores are advisory. They order a list; they do not decide anything. "
    "Every decision to keep, reject or apply is the job seeker's (NFR-305, CR-405)."
)


def score_opportunity(
    opportunity: dict, ctx: ScoringContext, *, llm: LLMClient | None = None
) -> dict[str, Any]:
    """FR-281/282/383: sub-scores, overall score, rationale and the fit meter.

    Returns the ``opportunity`` column values.  ``manual_rank`` is not among
    them: recomputation must never move a row the seeker placed by hand
    (FR-284).
    """
    # Who is the employer?  Read once and threaded through every component that
    # would otherwise describe the intermediary as if it were the employer.
    tag = ctx.employer_tag(opportunity)

    subscores: dict[str, SubScore] = {
        "profile_fit": profile_fit(opportunity, ctx),
        "directive_fit": directive_fit(opportunity, ctx, tag=tag),
        "company": ctx.company_score(opportunity.get("company_id"), tag),
        "compensation": compensation_fit(opportunity, ctx),
        "plausibility": plausibility_fit(opportunity),
        "reachability": reachability(opportunity, ctx),
    }

    criteria = dream_criteria(opportunity, ctx, tag=tag)
    criteria_value = score_criteria(criteria)
    title_value, title_note = title_relevance(opportunity, ctx)
    # ``None`` unless DREAMJOB_SEMANTIC_SCORING is on, and then ``_weighted``
    # drops it, so the default arithmetic is exactly the two-part one.
    embedding_value = embedding_relevance(opportunity, ctx)
    # The title is the one thing every posting states and the clearest signal
    # of what the job is; the criteria meter says how the rest lines up.
    deterministic_dream = _weighted(
        [(0.5, title_value), (0.5, criteria_value), (SEMANTIC_DREAM_WEIGHT, embedding_value)]
    )
    dream_detail: dict[str, Any] = {
        "criteria": len(criteria), "title_relevance": title_value,
        "criteria_score": criteria_value,
    }
    dream_notes = [title_note, "dream-job criteria assessed mechanically"]
    if embedding_value is not None:
        dream_detail["embedding_similarity"] = embedding_value
        dream_notes.append("semantic-index similarity to the dream job included")
    subscores["dream_fit"] = SubScore(deterministic_dream, dream_notes, dream_detail)

    rationale: str | None = None
    meter_method = "deterministic"
    llm_extra: dict[str, Any] = {}
    if llm is not None:
        data = semantic_dream_fit(opportunity, ctx, subscores, criteria, llm, tag=tag)
    else:
        # A rescore without a model (a weights change, a deterministic backfill)
        # must not throw away the semantic judgement a previous run paid for.
        data = _previous_semantic(opportunity)
    if data is not None:
        try:
            semantic = _clamp(float(data.get("dream_fit")))
        except (TypeError, ValueError):
            semantic = None
        if semantic is not None:
            # The mechanical meter grounds the number; the model adjusts it.
            blended = semantic if deterministic_dream is None else (
                0.6 * semantic + 0.4 * deterministic_dream
            )
            subscores["dream_fit"] = SubScore(
                blended,
                [
                    str(data.get("dream_fit_reason") or "semantic match with the dream job"),
                    "blended with the mechanical criteria assessment",
                ],
                {"semantic": semantic, "deterministic": deterministic_dream,
                 "title_relevance": title_value, "criteria_score": criteria_value,
                 **({"carried_forward": True} if data.get("carried_forward") else {})},
                method="llm+deterministic",
            )
            meter_method = "llm+deterministic"
        criteria = _merge_criteria(criteria, data.get("criteria"))
        rationale = str(data.get("rationale") or "").strip() or None
        llm_extra = {
            "strongest_match": str(data.get("strongest_match") or "").strip() or None,
            "biggest_gap": str(data.get("biggest_gap") or "").strip() or None,
        }

    weights = ctx.weights
    gate = fit_gate(subscores, weights)
    # A component that could not be assessed counts as neutral rather than
    # dropping out: renormalising over what is left let the always-100%
    # plausibility of an advertised vacancy carry agency rows whose company
    # and pay were unknown to the top of the list.  The attractiveness of the
    # employer then counts only as far as the job itself fits (see fit_gate).
    overall = _weighted_neutral(
        [
            (
                weights.get(name, 0.0),
                sub.value if name not in GATED_COMPONENTS or sub.value is None
                else sub.value * gate,
            )
            for name, sub in subscores.items()
        ]
    )
    if rationale is None:
        rationale = _fallback_rationale(opportunity, subscores, tag=tag)

    # FR-282: which components carried the score, and which were left out.  A
    # renormalised total over six components looks exactly like a total over
    # seven unless somebody says so.
    assessed = {name for name, sub in subscores.items() if sub.value is not None}
    columns: dict[str, Any] = {
        "score": None if overall is None else round(overall * 100, 1),
        "rationale": rationale,
        "dream_fit_detail": meter(
            criteria, score_criteria(criteria), meter_method, tag=tag, language=ctx.language
        ),
        "score_detail": {
            "weights": weights,
            "components": {name: sub.as_dict() for name, sub in subscores.items()},
            "employer": {
                **tag.as_dict(ctx.language),
                "components_assessed": sorted(assessed),
                "components_not_assessed": sorted(set(COMPONENTS) - assessed),
                "weight_assessed": round(
                    sum(weights.get(name, 0.0) for name in assessed), 4
                ),
                "partially_assessed": not tag.employer_disclosed,
            },
            "advisory": ADVISORY_NOTE,
            "fit_gate": round(gate, 4),
            **llm_extra,
        },
        "scored_at": utcnow(),
    }
    for name, sub in subscores.items():
        columns[COMPONENT_COLUMNS[name]] = (
            None if sub.value is None else round(sub.value * 100, 1)
        )
    return columns


#: Weight of the semantic-index term beside title (0.5) and criteria (0.5) in
#: the deterministic dream fit, i.e. a fifth of it when present.  Only used
#: when ``DREAMJOB_SEMANTIC_SCORING`` is on.
SEMANTIC_DREAM_WEIGHT = 0.25


def embedding_relevance(opportunity: dict, ctx: ScoringContext) -> float | None:
    """Cosine of the vacancy's stored vector to the dream job, clamped to 0..1.

    Off unless ``DREAMJOB_SEMANTIC_SCORING`` is set, so no score changes by
    default.  When on, the vacancy vector is read from the index (never
    computed here: one embedding call per row would cost what the index exists
    to avoid), and a vacancy that is not indexed contributes nothing rather
    than zero.  The raw cosine is used, not calibrated per model; a negative
    cosine counts as no similarity.
    """
    vector = ctx.dream_vector
    vacancy_id = (opportunity or {}).get("vacancy_id")
    if vector is None or not vacancy_id:
        return None
    model = (get_settings().embeddings_model or "").strip()
    stored = semantic_mod.stored_vector("vacancy", str(vacancy_id), model)
    if stored is None:
        return None
    return _clamp(semantic_mod.cosine(vector, stored))


def _embed_dream(ctx: ScoringContext) -> list[float] | None:
    """Embed the dream job for :func:`embedding_relevance`, or ``None``.

    The dream job is profile data leaving the machine, so the same rules as the
    model call apply: the seeker's ``llm_transfer`` consent (CR-410) and the
    do-not-disclose redaction (FR-106).  Any failure leaves the term out.
    """
    settings = get_settings()
    if not settings.semantic_scoring or not (settings.embeddings_model or "").strip():
        return None
    if not campaign_repo.has_consent(ctx.job_seeker_id, "llm_transfer"):
        return None
    dream = redact(
        {
            "statement": ctx.dream.get("statement"),
            "target_roles": ctx.dream.get("target_roles"),
            "responsibilities": ctx.dream.get("responsibilities"),
        },
        ctx.do_not_disclose,
    )
    text = _dream_text(dream)
    if not text:
        return None
    try:
        client = LLMClient(campaign_id=ctx.campaign_id, job_seeker_id=ctx.job_seeker_id)
        return client.embed([text])[0] or None
    except Exception:  # noqa: BLE001 - the term is optional, scoring is not
        log.warning("Dream-job embedding unavailable; semantic term left out", exc_info=True)
        return None


def _dream_text(node: Any) -> str:
    """Flatten the redacted dream-job fields into one embeddable text."""
    if node is None:
        return ""
    if isinstance(node, str):
        return node.strip()
    if isinstance(node, dict):
        preferred = node.get("title") or node.get("text")
        if isinstance(preferred, str):
            return preferred.strip()
        return " ".join(t for t in (_dream_text(v) for v in node.values()) if t)
    if isinstance(node, list | tuple):
        return " ".join(t for t in (_dream_text(v) for v in node) if t)
    return ""


#: Components that describe the employer or the package rather than the job.
GATED_COMPONENTS = frozenset({"company", "compensation", "reachability"})

#: The job fit (profile and dream) at which those components count in full.
FIT_GATE_FULL = 0.6


def fit_gate(subscores: dict[str, SubScore], weights: dict[str, float]) -> float:
    """How much the employer's attractiveness may count for this row, 0..1.

    A well-funded, well-paying, reachable employer is worth something only if
    the job is one the seeker wants.  Without this, a corporate-development
    post at a hiring scale-up out-ranked engineering roles on company and pay
    alone.  Below :data:`FIT_GATE_FULL` the gated components shrink in
    proportion to the fit.
    """
    fit = _weighted_neutral(
        [
            (weights.get("profile_fit", 0.0), subscores["profile_fit"].value),
            (weights.get("dream_fit", 0.0), subscores["dream_fit"].value),
        ]
    )
    if fit is None:
        return NEUTRAL
    return _clamp(fit / FIT_GATE_FULL)


def _previous_semantic(opportunity: dict) -> dict[str, Any] | None:
    """The model's earlier judgement on this row, in the shape a fresh call returns.

    Only the semantic number, its reason and the narrative travel forward; the
    criteria statuses are recomputed, because the mechanical rules they refine
    may have changed since.
    """
    detail = from_json(opportunity.get("score_detail"), None)
    if not isinstance(detail, dict):
        return None
    dream = (detail.get("components") or {}).get("dream_fit") or {}
    if not str(dream.get("method") or "").startswith("llm"):
        return None
    semantic = (dream.get("detail") or {}).get("semantic")
    if semantic is None:
        return None
    reasons = dream.get("reasons") or []
    return {
        "dream_fit": semantic,
        "dream_fit_reason": reasons[0] if reasons else None,
        "rationale": opportunity.get("rationale"),
        "strongest_match": detail.get("strongest_match"),
        "biggest_gap": detail.get("biggest_gap"),
        "carried_forward": True,
    }


def _fallback_rationale(
    opportunity: dict, subscores: dict[str, SubScore], *, tag: emp_mod.EmployerTag | None = None
) -> str:
    """A plain, honest paragraph when no LLM is available (NFR-104 degradation)."""
    kind_note = (
        "This role is not advertised; it is a speculative opening (FR-263). "
        if opportunity.get("kind") == KIND_SPECULATIVE
        else ""
    )
    if tag is not None and not tag.employer_disclosed:
        # Without this sentence the paragraph reads as a judgement about the
        # agency, which is the whole failure this slice exists to stop.
        kind_note += (
            f"The employer is not disclosed: this vacancy was posted by "
            f"{tag.company_name or 'an intermediary'} on behalf of an employer it does "
            "not name, so the company dimensions were not assessed. "
        )
    ranked = sorted(
        ((name, sub) for name, sub in subscores.items() if sub.value is not None),
        key=lambda pair: -pair[1].value,
    )
    best = ranked[:2]
    worst = ranked[-1:] if len(ranked) > 2 else []
    strengths = "; ".join(f"{name.replace('_', ' ')} {sub.value:.0%}" for name, sub in best)
    weakness = "; ".join(f"{name.replace('_', ' ')} {sub.value:.0%}" for name, sub in worst)
    return (
        f"{kind_note}Computed without a narrative model. Strongest components: {strengths}."
        + (f" Weakest: {weakness}." if weakness else "")
        + " See the sub-scores for the comparisons behind each number."
    )


# ---------------------------------------------------------------------------
# Scoring a campaign
# ---------------------------------------------------------------------------


@dataclass
class ScoringReport:
    """What one run of :func:`score_campaign` actually did.

    ``scored`` is the number of opportunities that were given a fresh
    deterministic score; ``with_llm`` the number whose dream fit and rationale
    came back from the model.  The two are no longer the same number on a large
    corpus, so the difference is spelled out rather than left to be inferred
    (N11, NFR-104).
    """

    campaign_id: str
    scored: int = 0
    with_llm: int = 0
    manual_ranks_preserved: int = 0
    errors: list[str] = field(default_factory=list)
    #: Opportunities in the campaign, whether or not this run reached them.
    total: int = 0
    #: Rows given a deterministic score and written back.
    pre_ranked: int = 0
    #: Rows for which an LLM call was attempted (``with_llm`` is how many of
    #: those calls came back usable).
    llm_scored: int = 0
    #: Rows the pre-rank could not score at all (their message is in
    #: ``errors``); they are neither ranked nor silently forgotten.
    failed: int = 0
    #: The cut that was in force, and the cap on the pre-rank if one was asked
    #: for.  ``llm_limit`` is 0 when no model was available at all.
    llm_limit: int = 0
    prerank_limit: int | None = None

    @property
    def deterministic_only(self) -> int:
        """Rows carrying a deterministic score and no model opinion."""
        return max(self.pre_ranked - self.llm_scored, 0)

    @property
    def not_scored(self) -> int:
        """Rows this run never looked at, because ``limit`` stopped it."""
        return max(self.total - self.pre_ranked - self.failed, 0)

    def coverage(self) -> dict[str, Any]:
        """FR-282/NFR-104: the cut, in numbers the campaign screen can show.

        Silence here would read as "we looked at everything"; every row of the
        corpus is accounted for in exactly one of ``llm_scored``,
        ``deterministic_only``, ``failed`` and ``not_scored``.
        """
        return {
            "total": self.total,
            "pre_ranked": self.pre_ranked,
            "llm_scored": self.llm_scored,
            "llm_succeeded": self.with_llm,
            "llm_failed": max(self.llm_scored - self.with_llm, 0),
            "deterministic_only": self.deterministic_only,
            "failed": self.failed,
            "not_scored": self.not_scored,
            "llm_limit": self.llm_limit,
            "prerank_limit": self.prerank_limit,
            "truncated": self.not_scored > 0,
            "note": self.note(),
        }

    def note(self) -> str:
        """The same numbers as a sentence, for the places that show prose."""
        noun = "opportunity" if self.total == 1 else "opportunities"
        parts = [f"{self.pre_ranked} of {self.total} {noun} ranked deterministically"]
        if self.llm_scored:
            parts.append(
                f"the top {self.llm_scored} went to the model for the semantic dream-job "
                "match and the written rationale"
            )
        elif self.llm_limit <= 0:
            parts.append(
                "no model was used, so every score is arithmetic over the collected data"
            )
        else:
            parts.append(f"no opportunity reached the model (the cut is {self.llm_limit})")
        if self.deterministic_only:
            parts.append(
                f"the other {self.deterministic_only} carry deterministic scores only - "
                "they were scored and ranked, not skipped"
            )
        failed_calls = max(self.llm_scored - self.with_llm, 0)
        if failed_calls:
            parts.append(
                f"{failed_calls} model call(s) failed or ran out of token budget and fell "
                "back to the deterministic dream fit"
            )
        if self.failed:
            parts.append(f"{self.failed} row(s) failed or were edited during the run, and got no new score")
        if self.not_scored:
            left = "opportunity was" if self.not_scored == 1 else "opportunities were"
            parts.append(
                f"{self.not_scored} {left} not looked at, because this run was capped at "
                f"{self.prerank_limit}"
            )
        return "; ".join(parts) + "."

    def as_dict(self) -> dict[str, Any]:
        return {
            "campaign_id": self.campaign_id,
            "scored": self.scored,
            "with_llm": self.with_llm,
            "manual_ranks_preserved": self.manual_ranks_preserved,
            "errors": self.errors,
            "coverage": self.coverage(),
            "advisory": ADVISORY_NOTE,
        }


class _Shortlist:
    """The best ``size`` opportunities seen so far, in O(size) memory.

    The pre-rank walks a corpus that can run to six figures, so the shortlist
    cannot be "sort everything at the end".  Ties are broken by the order the
    rows were read - ``created_at`` - so the same corpus always produces the
    same shortlist, which is what makes a re-run reproducible (FR-281).
    """

    def __init__(self, size: int) -> None:
        self.size = max(0, int(size))
        self._heap: list[tuple[float, int, dict]] = []
        self._seen = 0

    def offer(self, opportunity: dict, columns: dict[str, Any]) -> None:
        if self.size == 0:
            return
        self._seen += 1
        score = columns.get("score")
        # A row no component could score ranks below every scored row, but it
        # still competes: it is a real opportunity, not a hole in the corpus.
        entry = (-1.0 if score is None else float(score), -self._seen, opportunity)
        if len(self._heap) < self.size:
            heapq.heappush(self._heap, entry)
        elif entry > self._heap[0]:
            heapq.heapreplace(self._heap, entry)

    def ranked(self) -> list[dict]:
        """Best first, so the model is spent on the strongest rows first."""
        return [entry[2] for entry in sorted(self._heap, reverse=True)]


def _iter_opportunities(
    job_seeker_id: str, campaign_id: str, limit: int | None
) -> Iterator[dict]:
    """Every opportunity in the campaign, in pages, without losing any.

    Ordering is by ``created_at`` rather than by the default ``score``: the
    pre-rank writes ``score`` on every row it reads, and a page ordered by a
    column the loop is rewriting would let rows move between pages - some read
    twice, some never read at all.  ``created_at`` is never written by scoring.
    Identifiers already yielded are remembered anyway, so that a tie the
    database orders differently from one page to the next can duplicate work
    but can never duplicate a row in the report.
    """
    offset = 0
    seen: set[str] = set()
    yielded = 0
    while limit is None or yielded < limit:
        page = PRERANK_PAGE_SIZE if limit is None else min(PRERANK_PAGE_SIZE, limit - yielded)
        rows = repo.list_opportunities(
            job_seeker_id,
            campaign_id=campaign_id,
            sort="created",
            respect_manual_order=False,
            limit=page,
            offset=offset,
        )
        if not rows:
            return
        offset += len(rows)
        for row in rows:
            identifier = str(row.get("id"))
            if identifier in seen:
                continue
            seen.add(identifier)
            yielded += 1
            yield row
        if len(rows) < page:
            return


def _scored_by_llm(columns: dict[str, Any]) -> bool:
    method = (
        (columns.get("score_detail") or {})
        .get("components", {})
        .get("dream_fit", {})
        .get("method", "")
    )
    return str(method).startswith("llm")


def score_campaign(
    campaign: dict,
    *,
    use_llm: bool = True,
    llm: LLMClient | None = None,
    limit: int | None = None,
    llm_limit: int | None = None,
    language: str | None = None,
) -> ScoringReport:
    """Recalculate every opportunity in a campaign (FR-281, FR-284, NFR-104).

    Two stages (N11 of docs/Data_Gathering_Plan.md).  Every opportunity is
    scored deterministically and written back - that pass costs no tokens, so
    there is no reason to cap it and by default ``limit`` is ``None``.  Only the
    top ``llm_limit`` rows of that ranking then get the one call that buys the
    semantic dream fit and the rationale (FR-282); below the limit the two
    stages collapse into a single pass and the behaviour is what it always was.

    The seeker's manual order is read before and counted after: recomputation
    writes only the ``score_*`` columns, so a manual position is arithmetically
    incapable of moving.  The count is reported so the campaign screen can say
    so out loud.
    """
    seeker_id = campaign["job_seeker_id"]
    campaign_id = campaign["id"]
    report = ScoringReport(campaign_id=campaign_id)
    ctx = build_context(campaign, language=language)

    if use_llm and llm is None:
        llm = LLMClient(campaign_id=campaign_id, job_seeker_id=seeker_id)
        if not llm.settings.deepseek_api_key and not llm.settings.local_llm_base_url:
            log.info("No LLM configured; scoring deterministically only")
            llm = None
    if not use_llm:
        llm = None

    if llm_limit is None:
        llm_limit = getattr(get_settings(), "llm_scored_limit", DEFAULT_LLM_SCORED_LIMIT)
    llm_limit = max(0, int(llm_limit))

    report.total = repo.count_opportunities(seeker_id, campaign_id=campaign_id)
    report.prerank_limit = None if limit is None else max(0, int(limit))
    report.llm_limit = llm_limit if llm is not None else 0

    # A corpus that already fits inside the cut is scored in one pass, exactly
    # as it was before the cut existed; a larger one is pre-ranked first and the
    # model is spent afterwards, on the rows that earned it.
    inline_llm = llm if report.llm_limit and report.total <= report.llm_limit else None
    shortlist = _Shortlist(0 if inline_llm is not None else report.llm_limit)

    for opportunity in _iter_opportunities(seeker_id, campaign_id, report.prerank_limit):
        if opportunity.get("manual_rank") is not None:
            report.manual_ranks_preserved += 1
        columns = _score_one(opportunity, ctx, inline_llm, seeker_id, report)
        if columns is None:
            report.failed += 1
            continue
        report.pre_ranked += 1
        if inline_llm is not None:
            report.llm_scored += 1
            report.with_llm += 1 if _scored_by_llm(columns) else 0
        else:
            shortlist.offer(opportunity, columns)
    report.scored = report.pre_ranked

    for opportunity in shortlist.ranked():
        columns = _score_one(opportunity, ctx, llm, seeker_id, report)
        if columns is None:
            continue
        report.llm_scored += 1
        report.with_llm += 1 if _scored_by_llm(columns) else 0

    log.info("Scored campaign %s: %s", campaign_id, report.note())
    return report


def score_unscored(
    job_seeker_id: str,
    campaign_id: str,
    *,
    llm: LLMClient | None = None,
    limit: int | None = None,
    page: int = 500,
    only_ids: Collection[str] | None = None,
) -> int:
    """Score every opportunity in a campaign that has no score yet (FR-281).

    Two callers need exactly this, and neither wants a full recomputation:

    * the paths that *add* an opportunity outside a collection run - the
      watchlist, most of all - so a new row is never left sitting unscored;
    * the backfill for rows written before scoring was wired into collection.

    It is the same arithmetic :func:`score_campaign` runs, on a bounded set, so
    it is cheap and deterministic; passing ``llm`` only adds the semantic
    dream-fit and rationale on top.  ``manual_rank`` is untouched, so a backfill
    can never disturb an order the seeker set by hand (FR-284).

    ``only_ids`` narrows it to a known set - the rows just added - so a caller
    that has created two opportunities does not sweep a campaign's whole
    backlog.
    """
    campaign = campaign_repo.get_campaign_any(campaign_id)
    if campaign is None:
        log.info("score_unscored: no campaign %s", campaign_id)
        return 0

    wanted = set(only_ids) if only_ids is not None else None
    ctx = build_context(campaign)
    report = ScoringReport(campaign_id=campaign_id)
    scored = 0
    while True:
        # Narrow the query itself when a caller named ids: filtering the first
        # page afterwards meant an older backlog could fill it, the filter would
        # leave nothing, and the just-created rows were never scored.
        rows = repo.list_unscored(
            job_seeker_id,
            campaign_id,
            limit=page,
            ids=list(wanted) if wanted is not None else None,
        )
        if not rows:
            break
        progressed = 0
        for opportunity in rows:
            if limit is not None and scored >= limit:
                return scored
            if _score_one(opportunity, ctx, llm, job_seeker_id, report) is not None:
                scored += 1
                progressed += 1
        # ``score`` is what the query filters on, so scored rows drop out and
        # the next read starts from the first page again.  If a page scores
        # nothing - every row failed, or the only wanted ids are done - stop
        # rather than read the same rows for ever.
        if progressed == 0 or len(rows) < page:
            break
    log.info("Scored %d previously-unscored opportunity(ies) in campaign %s", scored, campaign_id)
    return scored


def _score_one(
    opportunity: dict,
    ctx: ScoringContext,
    llm: LLMClient | None,
    job_seeker_id: str,
    report: ScoringReport,
) -> dict[str, Any] | None:
    """Score and store one row; one bad row must never stop the run.

    ``None`` when nothing was stored, a posting edited meanwhile included.
    """
    try:
        columns = score_opportunity(opportunity, ctx, llm=llm)
    except Exception as exc:  # noqa: BLE001 - one bad row must not stop the run
        log.exception("Scoring failed for opportunity %s", opportunity.get("id"))
        report.errors.append(f"{opportunity.get('id')}: {exc}")
        return None
    written = repo.save_scores(
        opportunity["id"], columns, job_seeker_id=job_seeker_id, scored=opportunity
    )
    return columns if written else None


# ---------------------------------------------------------------------------
# FR-285: learning from pins and rejections
# ---------------------------------------------------------------------------

_REJECTION_BUCKETS: list[tuple[str, re.Pattern[str], str]] = [
    ("location", re.compile(r"\b(commut|distance|too far|travel|verplaats|afstand|trajet)\b", re.I),
     "location.areas / location.max_commute_minutes"),
    ("work_arrangement", re.compile(
        r"\b(remote|onsite|on-site|office|hybrid|thuiswerk|telewerk|t[ée]l[ée]travail)\b", re.I),
     "work_arrangement.arrangements"),
    ("compensation", re.compile(
        r"\b(salary|pay|compensation|loon|salaris|r[ée]mun[ée]ration|too low|budget)\b", re.I),
     "compensation.minimum_package"),
    # FR-143/FR-285: "I do not want agency work" used to land in size_bands and
    # stages, which cannot express it, so the one preference the product already
    # elicits could never be acted on (proposal section 3, row 4).
    ("intermediaries", re.compile(
        r"\b(agenc(y|ies)|interim|int[ée]rim|uitzend\w*|staffing|zeitarbeit|"
        r"recruiter|detacher\w*|bureau)\b", re.I),
     "company_type.intermediaries"),
    ("company_type", re.compile(
        r"\b(too (big|small)|corporate|startup|scale-?up|consultancy|multinational)\b",
        re.I),
     "company_type.size_bands / company_type.stages"),
    ("seniority", re.compile(
        r"\b(too (junior|senior)|under-?qualified|over-?qualified|level|niveau)\b", re.I),
     "job_content.seniority_min / seniority_max"),
    ("industry", re.compile(
        r"\b(industry|sector|domain|defen[cs]e|gambling|tobacco|sector)\b", re.I),
     "job_content.industries_exclude"),
    ("contract", re.compile(
        r"\b(freelance|interim|contract|permanent|temporary|zelfstandig|cdd|cdi)\b", re.I),
     "work_arrangement.contract_types"),
]


def _sides(rows: list[dict]) -> tuple[list[dict], list[dict]]:
    positive = [
        r for r in rows
        if r.get("pinned") or r.get("user_status") in ("interested", "applied")
    ]
    negative = [r for r in rows if r.get("user_status") == "not_interested"]
    return positive, negative


def learn_weights(job_seeker_id: str, *, apply: bool = True) -> dict[str, Any]:
    """FR-285: re-tune this seeker's weights from their pins and rejections.

    A component whose sub-score separates the kept opportunities from the
    rejected ones is a component this seeker actually cares about, so its weight
    goes up - within a band around the default, because feedback on a few dozen
    rows is evidence, not proof.  The explanation is stored alongside the
    weights (FR-425), and nothing is applied without the seeker asking for it.
    """
    rows = repo.feedback_rows(job_seeker_id)
    positive, negative = _sides(rows)
    current = load_weights(job_seeker_id)
    result: dict[str, Any] = {
        "job_seeker_id": job_seeker_id,
        "positive": len(positive),
        "negative": len(negative),
        "current_weights": current,
        "applied": False,
        "advisory": ADVISORY_NOTE,
    }
    if len(positive) < MIN_FEEDBACK_PER_SIDE or len(negative) < MIN_FEEDBACK_PER_SIDE:
        result["weights"] = current
        result["reason"] = (
            f"needs at least {MIN_FEEDBACK_PER_SIDE} pinned/interested and "
            f"{MIN_FEEDBACK_PER_SIDE} rejected opportunities before the weights move"
        )
        return result

    separations: dict[str, dict[str, float]] = {}
    proposed: dict[str, float] = {}
    for component, column in COMPONENT_COLUMNS.items():
        kept = [r[column] for r in positive if r.get(column) is not None]
        dropped = [r[column] for r in negative if r.get(column) is not None]
        base = DEFAULT_WEIGHTS[component]
        if len(kept) < 2 or len(dropped) < 2:
            proposed[component] = current.get(component, base)
            continue
        mean_kept = sum(kept) / len(kept)
        mean_dropped = sum(dropped) / len(dropped)
        delta = (mean_kept - mean_dropped) / 100.0
        separations[component] = {
            "mean_kept": round(mean_kept, 1),
            "mean_rejected": round(mean_dropped, 1),
            "separation": round(delta, 3),
        }
        multiplier = 1.0 + 0.8 * delta
        weight = current.get(component, base) * multiplier
        proposed[component] = min(
            base * WEIGHT_CEILING_FACTOR, max(base * WEIGHT_FLOOR_FACTOR, weight)
        )

    normalised = normalise_within_band(proposed)
    learned_from = {
        "method": "mean sub-score separation between kept and rejected opportunities",
        "positive": len(positive),
        "negative": len(negative),
        "separations": separations,
        "previous_weights": current,
        "computed_at": utcnow(),
    }
    result["weights"] = normalised
    result["learned_from"] = learned_from
    if apply:
        save_weights(job_seeker_id, normalised, learned_from)
        result["applied"] = True
    return result


def suggest_directive_refinements(job_seeker_id: str) -> list[dict[str, Any]]:
    """FR-285: what the rejections say about the directives, as suggestions only.

    Nothing here is applied.  Each suggestion names the directive field, the
    evidence behind it and how strong that evidence is, and the seeker decides
    (NFR-305).
    """
    rows = repo.feedback_rows(job_seeker_id)
    positive, negative = _sides(rows)
    suggestions: list[dict[str, Any]] = []
    if not negative:
        return suggestions

    bucket_counts: dict[str, int] = {}
    bucket_examples: dict[str, list[str]] = {}
    for row in negative:
        reason = row.get("not_interested_reason") or ""
        for name, pattern, _field in _REJECTION_BUCKETS:
            if pattern.search(reason):
                bucket_counts[name] = bucket_counts.get(name, 0) + 1
                bucket_examples.setdefault(name, []).append(reason[:160])
    for name, count in sorted(bucket_counts.items(), key=lambda kv: -kv[1]):
        field_path = next(f for n, _, f in _REJECTION_BUCKETS if n == name)
        share = count / len(negative)
        suggestions.append(
            {
                "field": field_path,
                "topic": name,
                "suggestion": (
                    f"{count} of {len(negative)} rejections mention {name.replace('_', ' ')}. "
                    f"Tightening {field_path} would keep those out of the next campaign."
                ),
                "evidence": bucket_examples[name][:3],
                "confidence": round(min(0.9, 0.3 + share), 2),
            }
        )

    # Attribute distributions say things free text does not.
    for attribute, label in (
        ("work_arrangement", "work_arrangement.arrangements"),
        ("contract_type", "work_arrangement.contract_types"),
        ("country", "location.countries"),
        ("seniority", "job_content.seniority_min / seniority_max"),
    ):
        rejected_values: dict[str, int] = {}
        kept_values: dict[str, int] = {}
        for row in negative:
            value = row.get(attribute)
            if value:
                rejected_values[str(value)] = rejected_values.get(str(value), 0) + 1
        for row in positive:
            value = row.get(attribute)
            if value:
                kept_values[str(value)] = kept_values.get(str(value), 0) + 1
        for value, count in rejected_values.items():
            if count < MIN_FEEDBACK_PER_SIDE or kept_values.get(value):
                continue
            suggestions.append(
                {
                    "field": label,
                    "topic": attribute,
                    "suggestion": (
                        f"Every opportunity with {attribute} '{value}' was rejected "
                        f"({count}), and none was kept. Consider excluding it."
                    ),
                    "evidence": [f"{count} rejected, 0 kept"],
                    "confidence": round(min(0.85, 0.35 + 0.1 * count), 2),
                }
            )
    return suggestions
