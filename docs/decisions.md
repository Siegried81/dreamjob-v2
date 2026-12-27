# Decisions

Choices that the code alone doesn't explain: what was decided, why, and what
would reverse it. Git carries authorship, this file carries the reasoning.
Oldest first.

## 2026-10-06: `board.jobat` needs an IR-101 acknowledgement

`requires_ack` is now true and the catalogue row matches, so the adapter stays
off until an administrator acknowledges it. It had collected for real: 23 cached
pages, all HTTP 200, and a later 403 run, while the data-gathering rules say not
to touch Jobat. Acknowledgement rather than deletion, because the legal reading
isn't settled and `requires_ack` is the gate built for this case. The job-alert
mail route (`alert.jobat`) reads the seeker's own mailbox and is unaffected.

## 2026-10-10: the quickstart installs before it generates keys

`requirements.txt` doesn't install the package under `backend/`, so every
`python -m dreamjob...` command needs `PYTHONPATH=backend` and the pip install
has to come before `--generate-key`. The README, the architecture doc,
`scripts/dev.sh` and the `bootstrap.py` warning say so. Making the package
installable (`-e .`) would remove the prefix.

## 2026-10-11: `tzdata` is a declared dependency

Windows has no system time-zone database, so a venv built from the requirements
alone failed 50 tests on `ZoneInfo("Europe/Brussels")`. Declared explicitly.

## 2026-10-11: scores changed meaning, and area search was added

Ported from the upstream project. A skill estimate shrinks towards a prior when
evidence is thin, a part of a posting that can't be assessed counts as neutral,
a job family needs two matches outside the title, and filler culture phrases are
ignored. Scores computed before this aren't comparable with scores after it:
re-score before comparing two lists. Opportunities can be filtered by distance
(`near_lat`, `near_lon`, `radius_km`, `include_remote`), and a `geolocation`
scheduler task places each one on the map through Nominatim at one request per
second (migration 158). That is a background process calling a third party.

## 2026-10-12: a boolean app setting switched off reads as off

`set_setting` wrote `False` as the text `False`, which `bool()` read as true, so
an administrator who switched the contact search provider off left it on.
Booleans are stored as JSON now, and the two legacy texts are read back as
booleans, so no migration is needed. A switch that was off now stays off.

## 2026-10-12: profile enrichment uses the configured search provider

`pipeline/enrichment.web_search` asks the provider set for FR-303 (Brave, Bing,
Google CSE) when it is on, and DuckDuckGo otherwise or on failure. The queries
carry the seeker's name; they already left the machine under the FR-126
consent, and now go to the provider the administrator chose. The request shape
lives once in `email_patterns.provider_query`.

## 2026-10-12: research passes skip agencies and job boards

`company_profile.rerun`, `financial.rerun`, `financial.financial_worker` and
`speculative.candidate_companies` drop companies whose effective employer role
is `agency` or `board`, with the seeker's own correction applied. Reports now
count companies actually worked on, plus `skipped_intermediaries`. Scores don't
change, since scoring already refused an intermediary's company dimensions.
The helper fails open: an unreadable verdict table skips nothing.

## 2026-10-12: the semantic index may enter the dream fit, off by default

With `DREAMJOB_SEMANTIC_SCORING=true` and an embeddings model, the mechanical
dream fit is `(0.5 title + 0.5 criteria + 0.25 similarity) / 1.25`; a vacancy
without a stored vector keeps the two-part formula. Off by default because a raw
cosine isn't on the same scale across models, and turning it on needs a re-score.
A fifth of the weight, because it should break ties, not outvote the title.

## 2026-10-12: French companies are read from recherche-entreprises.api.gouv.fr

`registry.recherche_entreprises` is the `FR` registry. A French company gets its
SIREN, NAF code and a headcount band, and where accounts are published, revenue
and net result as registry figures instead of estimates. No balance sheet or
personnel costs exist in that API, so those stay unknown, and `size_fte` is the
lower bound of INSEE's band. Germany has no adapter: the Handelsregister has no
official API and caps retrieval at 60 an hour.

## 2026-10-12: one vacancy row per dedup key

Migration 160 makes `vacancy.dedup_key` unique after folding duplicates (242
keys were stored twice on the installed database). The writer turns the
resulting IntegrityError into a merge into the winning row, and a fuzzy merge
never copies a key another row holds. The newest row survives. Vacancy counts
fall by the rows folded; the deleted rows exist only in a pre-migration backup.

## 2026-11-04: the semantic index can live in Qdrant, off by default

`DREAMJOB_SEMANTIC_BACKEND=qdrant` stores vectors in a Qdrant server instead of
the `embedding` table; `qdrant-client` is optional. The similarity is the same
cosine either way. The content-hash skip is keyed by model, so switching model
re-embeds everything, and one collection holds one dimension: drop it first when
the size changes.

## 2026-11-08: digest counts are totals

The digest read each section's count as `len()` of a list fetched with
`LIMIT 24`, so 41 new opportunities showed as 24. Counts now come from one
`COUNT(*)` per section (`pipeline_cards.digest_counts`). Stored digests keep
their old counts.

## 2026-11-08: the knowledge-base half of the synthesis pool is not capped

`vacancies_for_companies` kept the newest 5,000 rows, and a pool of 5,200 came
back as 5,000. It now returns all of them, binding company ids 500 at a time
(SQLite stops at 32,766 variables). The campaign's own `max_opportunities` cap
still applies and is still reported.

## 2026-11-08: learned scoring weights stay inside their band

`learn_weights` clamped to 0.3x..2.5x of the default and then normalised, which
pushed `profile_fit` to 2.86x. It now uses `normalise_within_band`, which pins a
weight at its edge and rescales only the others, so it stops at 2.5x (0.55).

## 2026-11-18: stale vacancies that no opportunity uses are deleted

A daily `vacancy_purge` task deletes vacancies that no opportunity points at and
that nobody has seen for the staleness window, never under 7 days, with their
provenance and embeddings. `scripts/purge_unlinked_vacancies.py` does the same by
hand (counts by default, backs up before `--apply`);
`DREAMJOB_VACANCY_PURGE_SECONDS=0` turns the task off. A vacancy behind an
opportunity is kept at any age. On the development database, 14,626 of 17,323
vacancies were unlinked.

## 2026-11-18: the CR-410 consent names the model API in use

The consent text names the host of `DEEPSEEK_BASE_URL`, plus the fallback host
when a fallback key is set, instead of always saying "the DeepSeek API". The text
shown is the text stored with the decision. Changing the endpoint later doesn't
reset an existing consent.

## 2026-11-20: deepseek-flash for both roles, thinking off for cheap calls

DeepSeek retired `deepseek-chat` and `deepseek-reasoner`, so `deepseek-flash`
takes both roles, main and fallback. The role travels in the request:
`llm.client.thinking_switch` turns thinking off on cheap calls and on for strong
ones, only for `api.deepseek.com`. On `classify.employer_kind` (7 labelled sites,
2 repeats) thinking gave the same 14/14 verdicts for 2.4x the output tokens and
cut 4 of 14 calls at the 900-token cap. The response-cache key includes the role,
so a strong retry isn't served the cached cheap answer, and the fallback picks
its model from the role. Known limit: pinning a task to "Cheap" in the admin
screen changes nothing while DeepSeek is the main endpoint.

## 2026-11-20: the FR-425 outcome nudge moves the weights the scorer reads

The nudge was filed under column names (`score_plausibility`) while the scorer
reads `plausibility`, started from 1.0 instead of the stored weight, and ignored
the band, so applying the learning changed no ranking. It now uses the component
names, starts from the weights in use and is saved through
`normalise_within_band`. Plausibility or reachability moves at most 15% per
application and can't leave 0.3x to 2.5x of its default.

## 2026-11-20: unit tests can't reach the internet

A campaign run ends in passes that look up every employer. Tests that didn't stub
them waited on the real internet at the per-domain pace: 59 s for one test, 63 to
71 minutes for the suite. `tests/unit/conftest.py` refuses name resolution and
socket calls to every host but loopback, so a missed stub is a fast failed lookup.
The suite runs in about 9 minutes.

## 2026-11-20: helpers that were written and never called are wired

A finished collection fills the country of country-less companies from where most
of their postings are, so the planner drops more out-of-scope companies. The
Apply Browser selection status follows the package (generating, ready, failed,
approved, sent). A finished campaign restamps its browser-collected contacts from
its real end plus the grace period (NFR-303). A new campaign takes the default
persona, and another seeker's persona is refused. Expired OAuth states are purged
when a new one is created. Digests are one per seeker per calendar day, not per
second.

## 2026-11-20: Google Calendar can be connected

`/api/pipeline/calendar/authorize` stores a single-use state and
`/api/pipeline/calendar/callback` exchanges the code. The redirect is
`GOOGLE_CALENDAR_REDIRECT_URI`, never a value sent by the client. There is no
screen for it yet. Yahoo isn't built: it would need CalDAV with an app password.

## 2026-11-20: no built-in sender, owner address or crawler contact

The repo is public, so no personal address is built in. The sender is
`DREAMJOB_MAIL_FROM`, the administrator `DREAMJOB_OWNER_EMAIL` and
`DREAMJOB_OWNER_NAME`, and the crawler appends `(contact: ...)` to its
`User-Agent` only when `DREAMJOB_CRAWLER_CONTACT` is set. With no sender the
Resend backend reports itself unavailable. Resend can't send as an `@gmail.com`
address, so sending as Gmail goes through the Gmail connection.

## 2026-11-20: third-party XML goes through defusedxml

Personio, Teamtailor and RSS are parsed by `pipeline/safe_xml.py`, which refuses
entity declarations (billion laughs, external entities) and reports them as the
`ParseError` the adapters already handle.

## 2026-11-22: the employer-kind helpers are wired

`work_queue` orders each pass suspicion first, then vacancy count: the queue is
still chosen by vacancy count, then `resolve_many` walks it as the detector
ranks it, so a pass that stops early has covered the suspected agencies first.
`registry_signals` feeds R1 and D6 into `Signals.with_signals` after the registry
rung, and the recomputed band replaces the stored rung-0b snapshot. An ambiguous
register name is stored as `cannot_tell(registry_ambiguous)` with the candidate
rows (`ambiguity_verdict`). `read_signals` puts the stored snapshot in the
`/employers/{id}/kind` payload as `free_signals`. Verdicts don't change, since
only a rung's own evidence decides.

Measured on the 43 labelled employers with the register's answer simulated from
each label source (no live register run was possible):

| Band | Before | After |
|---|---|---|
| probable and above | P 1.00, R 0.55 | P 1.00, R 0.65 |
| possible and above | P 1.00, R 0.85 | P 1.00, R 0.90 |
| direct employers newly tagged as agency | none | none |

Seven employers change band, none towards agency among the direct ones. Detail in
`docs/Employer_Kind_Results.md` section 9.

## 2026-11-23: a privacy-routed LLM task never reaches the cloud

A task listed in `DREAMJOB_LOCAL_LLM_TASKS` (profile, CV, motivation, NFR-306)
went to the local model, but when that call failed the client tried the paid
fallback endpoint with the same prompt, and with no local URL set the task went
to the cloud without a word. Both defeated the listing. Now a privacy-routed
call never gets the fallback endpoint, and a listed task with no local URL raises
an `LLMError` that says so. Tasks that aren't listed behave as before. This
matches the DPIA, which presents the local model as the way to remove the
transfer entirely for these steps.


## 2026-11-23: a reasoning model that runs out of budget gets a second try

On Groq's gpt-oss models the reasoning counts against `max_tokens`. A cheap call
such as `classify.employer_kind` (900 tokens) could use all of it and come back as
`400 json_validate_failed` with an empty `failed_generation`; the client treated
a 400 as final and, with no fallback key, the employer got no verdict. Cheap calls
to Groq gpt-oss now send `reasoning_effort: "low"` (strong calls keep the
default), and a `json_validate_failed` 400 is retried once on the same endpoint
with twice the `max_tokens` (up to 8,192). If that fails too, the call raises as
before and the website rung retries once on the strong model. The "LLM endpoint
failed" warning and the `LLMError` now carry the provider's status, error code and
the first 300 characters of the response body, never the request headers or the key.

## 2026-11-25: photos are decoded only as known raster formats

`identity_match.perceptual_hash` opens bytes with `formats=PHOTO_FORMATS`: JPEG,
PNG, WEBP, GIF and AVIF (what a web page serves), plus BMP, TIFF and JPEG 2000
(what a CV embeds: BMP in a .docx, the other two from a PDF via pypdf). Pillow
reads EPS by calling Ghostscript when one is installed, and Upload2Shell
(CVE-2026-125396) makes a crafted file a code-execution path; candidate photos
come from arbitrary web pages. No machine or image here has Ghostscript today.
A photo in any other format gives no photo signal, as an undecodable one already
did. Revisit if a real portrait turns up in a format outside the list.

## 2026-11-25: Groq's 413 and 429 no longer end in `llm_failed`

The employer run of 23/11 left 64 companies at `cannot_tell` / `llm_failed`:
142 calls refused with `429` and 2 with `413`. Three changes in `llm/client.py`
and the website rung:

- A `413` is Groq's tokens-per-minute ceiling (8,000 on the free tier, prompt
  plus `max_tokens`), so the same request fails on every key and every retry.
  The client now raises `RequestTooLarge` at once instead of retrying it, and
  `classify_pages` sends the request again with every page's text halved, at
  most twice (`MAX_SHRINKS`). This changes what the model reads for those
  companies: the head of each page rather than the whole capped text, and the
  quotes are checked against that shorter text. Across 452 successful calls
  the prompt was 3,809 tokens at the median and 7,307 at most; the refused one
  asked for 8,669 (prompt plus the 900 of `max_tokens`), on dense text at
  2.7 characters a token against the usual 3.9.
- A `429` on every key now waits for the window Groq names (`retry-after`, or
  "try again in 33.78s" in the message), capped at 60 s, instead of the fixed
  2 s then 4 s backoff that retried inside the window.
- `llm_call.error` stores the provider's status, code and body slice next to
  the exception. It held httpx's one line before ("429 Too Many Requests"), so
  the 156 stored employer-kind errors could not tell a 429 from a 413.

## 2026-11-30: one runtime per database file, and a current SQLite

`data/dreamjob.db` was found corrupt on 24/11 and again on 30/11. Both times
the Docker container was running a collection on the bind-mounted `data/`
while the Windows scheduled task ("DreamJob alerts") opened the same file: the
first "malformed" error of 24/11 has a `/app/backend/...` traceback, and on
30/11 the container started at 13:05 and the scheduled pass at 13:39 found the
file corrupt. SQLite's locks and its memory-mapped `-shm` index only hold
between processes of one OS, so each side wrote on a stale view of the other.
`docker-compose.yml` said "never both" in a comment; nothing enforced it.

- `db/runtime_guard.py`: every process that opens the database writes a
  heartbeat to `<db>.runtimes/` every 30 s. A process from another runtime (OS
  plus host name) refuses to open the file while a heartbeat is under 120 s
  old. Processes of the same runtime still share it. `--once` logs a WARNING
  and exits 0 without opening the file, so the Windows task skips its pass
  while the container runs (0 and not a code of its own, so a real failure,
  code 2, still stands out in the task history). Freshness is read from file
  mtimes stamped by the same filesystem, not from the two clocks, and a claim
  is checked again after it is written so two sides starting together back out.
- `db/driver.py`: every module now imports `sqlite3` from `sqlean.py` instead
  of the stdlib. Python 3.14.7 on Windows links SQLite 3.50.4, inside the
  3.7.0 to 3.51.2 range of the WAL-reset bug (pages lost when a checkpoint and
  a write race on two connections), and the Docker image's Debian SQLite is
  older still. This was not the cause of either corruption, but this app runs
  the shape that triggers it. `get_connection` refuses an SQLite below 3.51.3.
  Exception classes come from the driver, so `except sqlite3.IntegrityError`
  has to name the same module everywhere: nothing imports the stdlib one now.

Recovery of 30/11: `sqlite3 .recover` into a new file, then
`knowledge.reindex_all()`. The container had kept writing on the corrupt file
for three more hours, so this one lost data: 51 `http_cache` rows, 6
`source_plan_item` rows and the vacancies behind 10 opportunities (no pipeline
card or package on any of them). 45,837 unplaced cells went to
`lost_and_found_0`. The corrupt file is kept as `data/dreamjob.db.corrupt-20261130`.

## 2026-11-30: the composite runs on the local model first, the cloud second

The composite profile asked Groq for `max_tokens=48_000`. Groq's free tier
counts prompt plus `max_tokens` against 8,000 tokens a minute, so every
synthesis since the switch to Groq was refused with a 413 and fell back to the
structural assembly, and the screen still said "re-synthesise to try again".

`pipeline/composite.py:_complete` now asks the local model first (Ollama,
`gemma4-cc`, 65,536 tokens of context), with the full 48,000 budget, whether
or not `profile` is listed in `DREAMJOB_LOCAL_LLM_TASKS`. When the local model
is missing or down, the main endpoint gets the call with `max_tokens` cut to
fit under its ceiling (`LLMClient.request_token_ceiling`: 8,000 on Groq, none
elsewhere), minus the prompt estimate and a 500-token margin. If that leaves
under 3,000 tokens, the call is not sent and the reason says so. For the two
profiles in the database today the prompt is about 7,300 and 8,100 tokens, so
on Groq's free tier that cloud attempt is skipped: in practice the composite
needs Ollama running. Consent for `llm_transfer` is still required before
either attempt.

The version records which side wrote it (`_generation.route`, `local` or
`cloud`): the two models differ in style and depth, and two versions of the
same profile should not be compared without knowing that.

Getting gemma4-cc to answer took three more changes to local calls, all in
`llm/client.py`, measured on the real 8,100-token profile:

- Thinking off (`reasoning_effort: "none"`). With thinking on, it reasoned
  through all 48,000 tokens in 735 s and wrote no answer.
- No JSON mode for the local endpoint. With thinking off and JSON mode on, it
  returned a one-key `{"thought": ...}` object of 83 to 154 tokens, three
  times out of three. Without JSON mode it writes the profile in a ```json
  fence, which `complete_json` already reads.
- A 600 s timeout instead of 180 s, and no retry after a local timeout: the
  first failed run waited 3 x 180 s (552 s) for nothing.

Result: a full synthesis in 129 s (`mode: llm`, `route: local`), 22 statements
over six blocks, none flagged as untraced.

## 2026-11-30: a daily backup that is checked before it counts

The backup of 25/11 copied a file that was already corrupt. The `db_backup`
scheduler task (`db/backup.py`) now takes a snapshot through SQLite's backup
API once a day, runs `quick_check` on the snapshot and throws it away if that
fails, so a damaged copy never replaces a good one. Kept copies are gzipped:
on 30/11 the 754 MB database gave a 212 MB file in 34 s (zstd would have given
191 MB, but it is not in the image's Python 3.11 stdlib). Two copies are kept
(`DREAMJOB_DB_BACKUP_KEEP`), about 420 MB in all. `--extract` turns a copy back
into a `.db`, which is what an external tool should open: the runtime guard
cannot see DB Browser or the `sqlite3` CLI on the live file.

## 2026-12-06: rows `.recover` left broken are found and repaired

The third "corrupt database" was not a corrupt file: `quick_check` and
`integrity_check` both said `ok` on a copy of the live file. 22 of 37,726
vacancies held bytes that are not UTF-8, in up to 14 columns each (an id in
`collected_at`, part of an HTTP header in `source_url`). They were made by the
30/11 `.recover`, which glues cells from damaged pages into rows: the first
`Could not decode to UTF-8` is at 19:39 that day. A knowledge-base query that
met one of them failed whole and the vacancy being written was dropped, 2,146
times in six days, while the scheduler's health check saw nothing.

8 more vacancies were glued the same way but held valid UTF-8, so they read
fine with wrong values. Their `collected_at` gives them away: the code always
writes an ISO timestamp there, and these 30 rows (22 plus 8) don't even start
with a date. The test only asks for a leading `YYYY-MM-DD`, so a date written
another way is never taken for debris.

- `db/text_check.py` scans every ordinary table with `text_factory=bytes` for
  text that is not UTF-8, and `vacancy` for a `collected_at` that is not a
  timestamp (about 1 s). The scheduler runs it after `quick_check`; the pass
  still runs, because these rows break only the queries that read them, but
  the count is logged at ERROR and returned in the pass summary.
- `--repair` works on `vacancy` only. It deletes the broken rows nothing
  points to, with their `provenance` rows (`entity_id` is no foreign key, so
  they would be orphans), and keeps the ones an opportunity uses (`ON DELETE
  SET NULL` would empty its offer), clearing only their unreadable cells: NULL
  where the column allows it, else the text with U+FFFD for the bad bytes.
  A glued `collected_at` becomes the creation date of the offer's first
  opportunity that has a readable date, the latest it can have been collected. A cleared `dedup_key`
  is computed again only when none of the fields it is built from was
  cleared, the row is not glued, and no other vacancy holds it: a key built
  without the URL, or from another record's title, would never match the
  next collection's, so such a row keeps no key, is reported, and is left to
  the fuzzy match. A glued row kept this way no longer shows in the scan, so
  its rowid goes to the log to be checked by hand: its readable cells may
  belong to another offer. Rows whose own id is unreadable, referenced glued rows
  whose text reads, and glued rows no opportunity can date are reported, not
  changed. Each row is checked again inside the write. Deleted rows take
  their `provenance` and `embedding` rows with them (no foreign key there),
  and their ids go to the log. After a repair that changed a row, the
  `vacancy_fts` index is compared with `vacancy` (`integrity-check` with a
  rank of 1; without it FTS5 checks the index against itself only) and
  rebuilt if they differ: its triggers remove the tokens of a row's current
  text, and a glued row may have been indexed from other text. On the
  repaired database the check passed and no rebuild was needed. Other
  tables hold the person's data or
  cascade into it, so they are reported for a person to decide. The
  `lost_and_found*` tables `.recover` fills are not scanned: the app never
  reads them, and they are debris by definition.
- After any `.recover`, run `python -m dreamjob.db.text_check` before
  trusting the result.

## 2026-12-06: table and column names are checked before they become SQL

Values were already bound, but the generic write helpers in `db/connection.py`
(five), 21 sites in 13 repository modules, `pipeline/kbo_bulk.py` and
`owned_or_404` paste a dict's keys or a table argument into the statement. No
caller passes a name from a request today: sort orders go through whitelists
and Pydantic dumps only declared fields. The risk was the shape, not a live
path: on a scratch database, `update_row("account", "a", {"is_admin=1 --":
"x"})` commented the `WHERE` out and set `is_admin` on every row.
`check_identifiers()` now refuses any table or column name that is not
letters, digits and underscores (not starting with a digit) with a
`ValueError`, before the statement is built; the same call leaves both rows at
`is_admin = 0`. A new column with any other character in its name would have
to be quoted rather than let through.

## 2026-12-06: ids and timestamps are not text for the consistency check

`documents/consistency.py` read whole rows as the material a document may
quote, ids and timestamps included. A uuid4 id holding `480`, or a `created_at`
at `14:03:21`, made 480, 14, 3 and 21 count as figures the opening states, so a
number the model invented passed the CR-405 check whenever a random id or the
clock happened to contain it. `test_invented_figures_in_the_email_block_dispatch`
failed now and then for that reason. Hex ids of exactly 32, 40 or 64 characters
(`uuid4().hex`, sha1, sha256) and dashed uuids are now left out
of the profile corpus, the opening's figures and the provenance index, and an
ISO timestamp keeps only its date, which a letter may quote ("your posting of 1
December"). Plain dates and numbers stay in, and so does a reference such as
the IBAN `BE68539007547034`, all hex characters but not an id length. The check is stricter: a figure
that only an id or a clock time vouched for is now reported, and a package
carrying one fails the check, so it can't be approved until the figure is
edited out.

## 2026-12-24: a repeated job alert is the same vacancy at any age

An alert has no posting date, so `posted_at` is the e-mail's date and the week
in `dedup_key` changes with each repeat. The fuzzy comparison behind it only
read rows collected in the last 7 days (the freshness policy). On the installed
database, 250 of the 251 repeats it would have matched came back after that, 21
days in the median, and each became a new vacancy and a new opportunity. For
`alert.*` sources the writer now also compares with the rows stored under the
same URL at any age. The matching rule itself is the one of 2026-12-26, below.

A late repeat is still offered to the live campaigns, so one started since the
first alert gets it. It no longer counts in `new_vacancies`.

Migration 161 folds the repeats already stored. On a copy of the 24/12 database
it removes 247 vacancies and 247 opportunities, none of which anyone had acted
on. When a campaign holds several copies, the one acted on keeps the link. The
deleted rows exist only in a backup made before it ran.

## 2026-12-24: autopilot searches with the saved criteria

Autopilot proposed new criteria from the profile on every run, even when the
person had saved their own. On the installed database a saved search "up to
medior, Belgium" was replaced by "senior to manager" with no country, and the
run returned 65 jobs, none junior or medior, most of them abroad. It now uses
the newest set the person saved or edited, and proposes one only when there is
none. A set whose place never resolved to a country is skipped, since the
location gate would reject every job with a known country; no place at all
means anywhere and is kept. A new continuous campaign, the relevance clean-up
and the redirection advice pick their set the same way; a continuous campaign
that already exists keeps the set it was created with. Discretion exclusions
on the newest set follow into the run, whichever set it uses. The location gate
now takes the country of the picked places when none is listed: such a set used
to reject every job with a known country, even inside its radius. A proposed set someone
edits counts as theirs from then on.

## 2026-12-24: levels above senior are read from the title only

When a source states no seniority, it is inferred from the title, then from the
first 1,500 characters of the advert. In the body, "manager", "director",
"CFO" or "expert" is nearly always someone else or a verb, and the Dutch
"intern" means internal. The body now only gives senior, medior, junior or
an unambiguous internship, and the first three can still belong to a colleague ("de Senior Finance Manager"). On
the 2,823 Belgian vacancies of the 24/12 backup, 148 lose the level the body
gave them or get a lower one, and rows with no level go from 1,859 to 2,000.
The seniority filter and the seniority part of the score change for those rows;
stored opportunities change only when their campaign is synthesised again.
A "Staff Data Scientist" title now reads as principal, like "Staff Engineer".

## 2026-12-24: the advert's town decides before the employer's country

An advert with no country took its employer's. It now takes the country of its
own town first, when that town is known, so a Bordeaux job at a firm that mostly
hires in Belgium is French. The town list gained the Brussels municipalities and
the Belgian towns seen in stored adverts, in French and Dutch. A location of
"EU" no longer counts as a country, and "UK" is stored as `GB`. A French
compound name is no longer read as the Belgian town it starts with
(Mons-en-Barœul, Saint-Gilles-Croix-de-Vie). "Saint-Gilles" alone was read as
the Brussels one until the 26/12 entry on places.

## 2026-12-25: the company cap counts the companies visited

`max_companies` counted every employer a job board named and ended the whole
collection run. An autopilot run (cap 40) stopped at page 15 of 324 because one
general board had named 89; 54 of its 57 EURES searches were never sent.

It now counts the companies whose website, news or ATS board the run opens, one
company once. Past the cap, the sources of other companies are left `planned`
and the searches go on, bounded by the page and duration caps. Autopilot runs
therefore take longer and return more jobs. `stopped_by` no longer takes the
value `max_companies`: the report says `company_cap_hit` and
`companies_visited`, and the run is recorded as `partial`.

The places under the cap go first to the companies the job seeker named, then to
those with stored adverts in the campaign's countries, the most adverts first.
The company's own country is a weak hint: few boards state one, and it names the
head office. On a copy of the 24/12 database, the plan of a Belgian campaign
with a cap of 40 went from 1 to 26 employers that had already advertised in
Belgium. The run holds the free places for them in that order, before each
stage, so the websites, which are read before the ATS boards, cannot use them
up. A named company is matched to the stored one by board, domain or name.

## 2026-12-25: an empty Lever, Workday or Workable board is not a breakage

These boards answer a query without results with an empty list. It was recorded
as `failed`, "the source layout has probably changed", and lowered the source's
extraction rate. It is now `no_matches`, as for the other ATS vendors, so fewer
sources count as failed. A reply without the expected list is still a failure.

Workday gives its total on the first page only. Read outside a campaign (new
adverts, watchlist), a board stopped at 40 postings; it is now read to its end
or to the caller's limit, 200 for new adverts.

## 2026-12-25: the role filter needs the word that names the job

The filter dropped words under three letters, so the target "AI engineer" was
compared as "engineer" and any engineer passed. It also looked for "ai" inside
longer words of the advert's body ("daily"). It now keeps "ai", "ml" and "bi",
compares words of up to three letters whole, and no longer accepts a title on a
generic noun alone ("engineer", "manager"). "Artificial intelligence", "GenAI",
"IA", "NLP" and "LLM" count as AI, "machine learning" and "deep learning" as ML,
and "BI engineer" as data & analytics.

A search for SQL finds "MySQL" and "PostgreSQL", not the reverse. A must-have
skill follows the same names as a title, so "NLP" is found in an advert that
says "AI". Any other word of one or two letters in a target title counts too, so
"HR Manager" no longer accepts a sales manager, nor "C# Developer" a PHP one.

On the 2,619 Belgian vacancies stored on 25/12, for a search aimed at AI titles,
1,112 pass instead of 1,585. A stored list changes when its campaign is
synthesised again or cleaned up.

## 2026-12-25: one company is one visit, also after a restart

The company cap could count wrong in five cases, all found in review:

- A restarted run forgot the companies whose sources were finished, and could
  open that many more. The checkpoint now keeps the list, written before a
  company's first request.
- The same slug at two ATS vendors counted as one company. It now counts as two.
- The website and the board of a company not stored yet counted as two. They
  count as one when the job seeker named it, or once the run has stored it.
- A place could be held for a board the run would never read, such as one of a
  disabled vendor. Only boards the harvest will plan hold a place now, and
  boards found by a site opened after the first harvest are read in the same run.
- `company_cap_hit` stayed true after a held place was released. It now means
  that a source was left unread. A run the cap cut short with no record and no
  error is `partial`, not `failed`.

When a source gives no country, a location naming several ("Canada, United
States") no longer gives the advert the first one found: the employer's country
is used. A location naming only towns, such as "Paris, Berlin", follows the same
rule. Sources that read the country themselves still take the first country
named; for every source, "Northern Ireland" is now the United Kingdom instead of
Ireland, and "US" in capitals is the United States, unless the location is also
open to Europe or to anywhere. On the 25/12 database, of the 903 adverts with a
location and no country, 3 name several countries (all from Himalayas) and 90
are now read as the United States.

A source of several pages is `no_matches` only when every page says it is empty.
An empty second page used to hide a first page that could not be read.

## 2026-12-25: a CV is read as paragraphs and printed on two pages

A PDF CV used to be read one printed line at a time. Every line broken by the
page width became a job or a school of its own, and a section whose title was not
in the list was added to the one above. One real two-page CV gave 14 jobs instead
of 7, no language, no project, and its skills under education. Printed lines are
now joined when the next word would not have fitted on the line above, and a
title such as "TECHNICAL STACK & LANGUAGES" opens its section. What a CV lists as
"learning now" is kept apart from the skills.

This changes what a stored score means: scores and the composite made from a
profile read before this date rest on the old reading. The profile has to be read
again, the composite made again, then the opportunities scored again. A campaign
is scored on the profile version it pins, so an existing one has to be moved to
the new version and composite first (`PATCH /api/campaigns/{id}`), or a new
campaign started. Rescoring alone would repeat the old scores.

The generated CV is cut to two pages. The projects closest to the opening come
first, counted by shared words, or in the order the model gives. Bullets after
the fourth of a position go first, then the last projects, then the extra bullets
of older positions, and the CV tab lists what was left out. No sentence is cut in
the middle. When the rest is too long by itself the CV keeps three projects and
the bullets of older positions, and the tab says how many pages it has. In the
"modern" template, skills the side column cannot hold go under the profile. The stored document stays whole. A position
is never removed.
The text of a project is always the job seeker's own. The model picks the skills
that come first; the others follow, and one it calls "Python" is found under
"Python (pandas, scikit-learn)". Before, a skill it named differently or forgot
was dropped, and a CV for an AI engineer went out without Python.

When the profile is in the language of the CV, the headline, the summary and the
bullets are now the job seeker's own too: the model only selects and orders. It
still rewrites them for another language or when a revision is asked for. On a
real offer its rewrite turned "Azure" and "CI/CD" into "CI/CD pipelines on
Azure", and the consistency check cannot see a false claim made of true words.

The CV no longer prints its generation date and data versions in the footer: the
employer reads it. They stay with the package (FR-331) and on the documents
written for the job seeker.

The motivation prompt was about 11,400 tokens and Groq's free tier refuses more
than 8,000, so that document was never written by the model there. The motivation
and briefing prompts now carry the advert once instead of twice, and no longer
the score workings, the ids or the empty fields. When Groq still answers "too
large", because it also counts a varying share of `max_tokens`, the request is
sent once more with a shorter answer allowed. The motivation prompt also carries the projects and the CV's own
skill list: without them it listed Docker, FastAPI and RAG as gaps for a profile
whose projects use all three.

## 2026-12-26: "do not disclose" flags are honoured in every model call

A flag on one project, job or language ("projects.0") hid it in the CV but not in
what the model received: the redaction looked it up as "projects[0]", or without
its position. A flag on a field such as "contact.address" was also missed when
the profile was sent one level down, under "sections", as the composite does.
Both redaction functions now match these flags, and the item is removed.
"experience.company" still means the company of every job, in the CV too, where
it used to match nothing. The CV is built from the redacted profile, so the level
of a language or the title of a publication can be flagged as well, and a flagged
skill no longer comes back through the normalised skills. The motivation, the
briefing and the consistency check read the same filtered profile; the briefing
prompt was not filtered at all.

A flag names a position, not an item. Reading a CV again can change the order of
the jobs or projects, so flags on one item have to be checked after an import.

## 2026-12-26: the composite profile is written in the first person

The prompt asked for an analyst's portrait, so the model wrote about the job
seeker and guessed "he" from a CV that states no gender. That text feeds the
briefing, the motivation and the scoring, and becomes the CV summary when the
profile has none. The prompt now asks for "I" and forbids guessing a gender.
Competencies and domains stay short labels, because they are matched against
adverts.
Composites already stored keep their text until they are built again.

## 2026-12-26: one generation at a time per opportunity

The package row is created before its documents, because the files are stored
under its id. For a few minutes the Apply Browser showed that empty row as a
"Draft" and offered to generate it again, which paid for the same model calls
twice. A row being written now has its own state, `generating`. A second run
skips it, and approving, editing, re-templating, discarding, deleting and
sending are refused until the run ends, since its last write would undo them.
It works both ways: while one of those actions runs on a package, a generation
cannot start on it. A batch reports the packages it left alone for that reason.

The list of what is being written lives in memory: a killed process leaves
nothing locked. It covers one server process, which is how the app runs. With
several, it has to become a lock in the database.

A first generation that fails before any document is stored removes its row and
its files, so the opportunity goes back to "Nothing generated".

## 2026-12-26: the reviewing model reads the e-mail, and no longer the composite

"Checked by a reviewing model" used to mean the CV only. The e-mail went through
the mechanical checks, which look at figures and names, so "two production
projects" for one production project and one proof of concept passed. The model
now reads the e-mail in a call of its own, and its doubts are listed above the
text. They still do not fail the check: only a figure or a name missing from the
profile does.

The profile it compares with no longer includes the composite. A model wrote the
composite, so an error in it vouched for the same error in the CV. It was also
almost half of the text: with it, the request passed Groq's 8,000 tokens and was
refused, and the CV went unread as well.

A doubt is dropped when the sentence it quotes is not in the document: the model
once quoted "LangChain" where the e-mail said "LangGraph", and that failed the
check on the model's own mistake.

Saving an edit checks again without a model, so the doubts on sentences that did
not change are kept until the next full check.

`judge_ran` is now true only when both parts were read. Packages checked before
keep their report until the checks are run again. The model is given the first
12,000 characters of an e-mail, and a longer one does not count as read. The
report lists the parts read in full under `judged`, and the screen names them.

## 2026-12-26: a queued message is checked again when it leaves

A message refused by the send window waits in the queue, sometimes overnight.
When its time came, only the sending limits were checked again, so a package
whose approval had been withdrawn, or whose check had failed since, still went
out. The queue now applies the same content checks as a direct send, and marks
the message "failed" with the reason. It does the same when the contact's address
has changed since, because the limits were checked for the old one. A package
being written stays queued. Follow-ups skip the content checks: their
application has already gone out.

## 2026-12-26: the consistency check is measured, and an unreadable judge is not a pass

`scripts/eval_consistency.py` scores the check on 60 labelled sentences in the
four document languages. Results and limits are in `docs/Consistency_Results.md`.
Building it showed two defects, and both fixes change what the check reports:

- The judge's answer is now validated with pydantic. An answer without the list
  of claims (`{}`, or the claims under another key) used to count as "read
  everything, found nothing". It is now an error, so the report says the judge
  did not run. A single unreadable claim is counted in the error and the readable
  ones are kept. Only this task is validated this way; the other callers of
  `complete_json` keep their own checks.
- Digits glued to a letter before them (`p95`, `S3`, `B2B`) are no longer
  figures, except after a currency code or an x (`EUR45`, `x10`). "p95
  latency" in a profile used to vouch for an invented "95 %", and "B2B" in an
  e-mail could be blocked as an invented 2. A capitalised one is still checked as a name.

## 2026-12-26: a spent daily quota is not waited for

Groq's free tier allows 100 requests a day on `openai/gpt-oss-120b`. Once they
are used, each `429` asks for several minutes or more, and the client waited its
60 s cap, tried again, waited again, and failed: about two minutes lost per call.
The 60 s limit is now the longest wait accepted instead of a cap. When the key
that frees up first asks for more, the call fails at once, or goes to the
fallback endpoint if one is set. That endpoint is paid, and it already got these
calls, two minutes later. Per-minute waits (30 to 40 s) are unchanged.

## 2026-12-26: Actiris is read through its search

The sitemaps `board.actiris` read now answer 404, so it returned nothing. It
uses the search behind the site's own offer page, then the advert pages as
before.

An Actiris row means something else now. The search also carries the offers other
regions pass on, so it covers all of Belgium. Only offers whose French or Dutch
title holds every word of a keyword are kept, over 60 days, newest first. The
site matches any of the words: of 195 answers for "data analyst", 17 had both. A
word is matched from its start, so "data" finds "Datawarehouse", and a word of
three letters or fewer has to be a whole word. That is also the limit: a
compound like "Masterdata" is missed.

One request reads up to 2,000 offers per keyword, and a warning says when there
were more ("project manager" had 964 over the 60 days). A page fails when a
search failed and no offer is left to read, or when the offers come back without
a reference or a title, instead of reporting that nothing matched.

A plan page is 25 adverts instead of 50. At one request every two seconds, 50 of
them passed the 90 seconds a page is given. A live page took 57 seconds.

The language is read from the advert, because Dutch adverts also appear on the
French page. "Offre d'une autre region" is no longer stored as an employer.

## 2026-12-26: the role filter reads compounds, and "data" in five languages

For a search aimed at "Data Scientist", "Datamanager" and "Team Lead
Datawarehouse & BI" were refused, because the filter compares whole words, and
"Data Center Technician" passed on the word "data". Three rules now apply to a
title before it is compared:

- A Dutch or German compound is split when it ends in a known role or platform
  word, so "Accountmanager" is an account manager. "Accountant" is not split.
- "Données", "datos" and "Daten" count as "data". "Base de données",
  "base de datos" and "Datenbank" count as "database", which is not "data".
- A data centre and data entry no longer count as data work, each unless a
  target title or a must-have skill names it.

On the 5,761 distinct titles stored on 26/12 for Belgium, its neighbours, Spain
and unknown countries, a search for four data and AI titles still keeps 855: 5
compounds come in, 4 data centre jobs and 1 data entry job go out. A stored list
changes when its campaign is synthesised again or cleaned up. The title score
does not use these rules.

## 2026-12-26: an advert's place is read more carefully

The app knew 31 countries, so "Germany, Brazil" named only one it could read and
passed as a German job. The list now holds the other countries stored adverts
name, plus more Dutch, French, German and Spanish names. When the source gives
no country, a location naming several has none of its own and the employer's
stands. The country a source did give, often the first one named, is kept: of
the 73 stored adverts in that case, none passes as Belgian by mistake.

A country next to several towns that are all elsewhere is one entry of a list:
"Berlin, Hamburg, Spanien" is Germany first, not Spain. "Saint-Gilles" without
its postcode or "Bruxelles" is no longer read as the Brussels one, since France
has towns of that name: the employer's country decides.

When a source leaves the place empty, the line "Location:", "Standort:",
"Lieu:", "Standplaats:" or "Ubicación:" in the first 1,500 characters of the
advert is read before the employer's country. Without it, three Capco adverts
for Frankfurt passed as Belgian. An advert that says nothing still takes the
employer's country.

On the 9,318 vacancies of the 26/12 backup, 238 whose location gave no country
now give one, 5 "Saint-Gilles" lose theirs and one "Australia or US" changes.
Stored rows keep the country they were collected with, and an opportunity
changes when its campaign is synthesised again.

Arbeitnow sometimes puts escaped HTML inside real HTML, and the tags stayed in
94 stored descriptions. They are now removed when an advert is collected.

## 2026-12-26: one posting address is one vacancy

An employer edits a title or moves a job, and the same posting came back as a
new vacancy and a new opportunity. The 26/12 database holds 104 addresses stored
more than once, 113 vacancies too many. For alerts, ATS boards and job boards,
the same source, employer and address is now the same vacancy at any age, even
under another title or place. It takes the new title and place, and an old
country does not outlive a move. An alert older than the stored one changes
neither. A small edit that the usual comparison already recognises within 7 days
keeps its first wording, as before. Replayed through the writer, those 217 rows leave 112 too many with the
old rule and 2 with the new one: two EURES addresses shared by two agencies.

Several jobs under one address stay separate when one collection finds them
together, or when several are already stored. No such case was found in the
database. `board.generic` keeps the old rule, because its address can be a page
listing many jobs. An edited posting is offered again to the campaigns that
follow its board, since one that refused the old title may accept the new one.
The rows already stored twice are left alone: removing them deletes data. `new_vacancies` and the opportunity counts go down, since an edited
posting is no longer counted as new.

## 2026-12-26: a DNS that does not answer is not a domain without mail

A lookup that timed out was stored as `no_mx`, "this domain cannot receive
mail", the same as a name that does not exist. On the 26/12 copy of the base,
8,128 of the 12,771 `no_mx` probes were timeouts. Asked again, 72 of a sample of
300 domains stored as `no_mx` had a mail server, `astek.com` and
`netcompany.com` among them.
A company with a verdict was never looked at again, so it stayed without a site.

A timeout or a failing name server is now `unreachable`: it is not cached as an
answer, and is asked again after 3 days. The enrichment pass walks those
companies again, including the ones stored before this change: 733 companies with
a vacancy, 544 of them behind an opportunity. On 100 of those 544, 43 got a
domain, and each of the 43 names matches its site.
Companies never judged go first, so name servers that are down for good don't
fill a limited pass. The contact pass follows the same 3 days, and so does a
timeout already stored as `no_mx`.

An e-mail address is no longer `invalid` when the DNS was silent: it is
`unknown`, shared mailbox or not (see 2026-12-27). So `no_mx` and `invalid` counts go
down, and `unreachable` goes up.

## 2026-12-26: the email written without a model quotes whole sentences

It took the first line of the profile summary. A LinkedIn PDF wraps its lines, so
the email could stop in the middle of a sentence ("more than a decade in the
Benelux tech"). It now takes the first paragraph, ended by a blank line or a
bullet, up to 400 characters. A longer one is cut after a whole sentence, or
after a whole word when its first sentence alone is longer. Emails already
generated keep their text until they are regenerated.

## 2026-12-27: what a silent DNS, a failed search and an edited posting mean

An address whose domain got no DNS answer is `unknown`, a shared mailbox such as
`jobs@` included. It was `risky`, which can be sent to. That verdict is never
served from the cache: the DNS is asked again each time.

A company found `unreachable` while the DNS was silent for one of its candidate
domains is offered to the contact passes again after 3 days, not 14. The new
question skips a "no mail" in the MX cache, which can be an old timeout, and keeps a
"has mail". A company whose stored address is still waiting for a DNS answer comes back
the same way, and that address is checked before it is used. In the sweep over all
companies, such an address no longer counts as a contact. If the DNS is still silent,
the address stays the company's known contact, `unknown` and not sendable, and no other
one is searched for until the next try.

An Actiris page needs every keyword search to answer. When one fails, the page
is an error with no advert, instead of a page missing that keyword's adverts.

An edited posting that already has an opportunity is scored again on its new
wording, and the model's opinion of the old one is dropped. A new salary or posting
date also changes the score, but keeps that opinion, which is about the text. The
posting is still not counted as new. A posting read again without a salary keeps the
estimated one, which used to be erased, and one that states a single bound keeps the
other one. A new or edited posting on a followed board or company is priced before it is
scored; a new one used to be scored without its estimate. A stated range given the wrong
way round is put in order when it is read, and a new bound that passes the old opposite
one replaces it, so no range is shown that nobody posted.

On a followed board, an edit counts however the posting was recognised. When it was
by its title and place, only the campaigns that already hold it are refreshed, so a
role the seeker deleted doesn't come back. Job alert e-mails are left out: they carry
one line about the job, which must not replace the real text. A score worked out on a
version that was edited meanwhile is dropped, not stored.

A verdict on an address is written only while the contact still has that address, and a
contact whose address is replaced loses the old verdict. A contact that is private to
somebody else's campaign is never changed or shown: a seeker who adds or finds the same
person gets a contact of their own.

A town followed by an American state is American: "Dublin, Ohio", "Berlin,
Connecticut". States and codes that can also be a town or a country (Georgia,
New York, Washington, CO, DE, IN) don't count.
