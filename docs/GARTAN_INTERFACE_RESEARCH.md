# Gartan Availability: read-only interface research

**Review date:** 10 December 2026. **Scope:** desktop interface, one authorised
account and one station view. This is a reference for software development, not
a source of operational status or a vendor API contract. No availability,
booking, pattern or report records were changed. No report was generated or
downloaded, and the scraper was not run.

This public note deliberately omits account and staff identifiers, station and
appliance identifiers, actual availability, real numbers or thresholds for
crewing, personal bookings, session details, and screenshots or raw responses.
Use wholly synthetic test examples rather than de-identifying production grids.

## What was observed in the browser

| Surface | Visible behaviour | Relevance to the bot |
| --- | --- | --- |
| **Sign-in** | The page offers a direct sign-in form and Microsoft sign-in. The on-page guidance recommends Microsoft sign-in for station-based personnel and warns about lockouts from repeated failures. A user-established browser session opened the authenticated Schedule. | A working human session does not demonstrate that the bot's existing login still works, nor that a bot account is approved. |
| **Schedule** | The date and station define the view. The desktop table has crew rows, time slots, an Appliances section and a Rules section. The crew header separates Employee, Role, Contract Hours and Skills. A row-level Week View affordance is visible. | Keep the sections separate. Do not infer the appliance result from crew cells alone. A view without a verified matching date and station is not valid input. |
| **Display resolution** | The default view inspected showed 24 hourly slots. The selector lists 60, 30 and 15 minutes. The attempted 15-minute switch did not produce a separately verified grid layout; the view was left on 60 minutes. | 24 hourly slots are an observation, not a general invariant. Do not enable finer resolution until a rendered alternative and matching synthetic tests have both been checked. |
| **Crew and appliance cues** | Crew slots may be blank or carry short codes. Appliance cells expose a textual status and time range. The Rules section has separate required and available rows; the aggregate crew cells offer explanatory tooltips. | A blank cell, missing cell, unknown code and explicit unavailable state are different inputs. Prefer explicit semantic cues where available; treat colour as a fallback or cross-check. |
| **Log** | Bookings Log has station, text, date and criteria filters, Search and Clear; adjacent tabs expose other log categories. The page warns that long bookings may not show all appliance statuses in this view. | Not a substitute for the schedule grid; no searches, exports or secondary log entries were inspected. |
| **Admin** | The landing page shows an availability-pattern list. | Out of scope for the bot. Listing observed only; no record opened, edited or applied. |
| **Reports** | The menu distinguishes employee availability and booking reports, including contracted-hours variants, with other summary entries. | These are report entry points, not a verified schema. No report was run or downloaded. |
| **Help** | The glossary distinguishes schedules, unavailability, recurring patterns and crewing rules, including both skill and head-count concepts. | Prefer the glossary or vendor guidance over guessing the meaning of a compact code or equating a skill count with an appliance's final status. |

Mobile, alternate roles and stations, historical dates, daylight-saving
transitions, account expiry and report output formats were not verified.
Seeing an affordance does not establish that every role has access to it.

## Cross-check against the current repository

- [`gartan_fetch.py`](../gartan_fetch.py) has distinct login, schedule fetch,
  cache and station-feed paths. Its schedule request currently selects one
  station and hourly resolution. This was checked against the source, not
  exercised in the browser. Do not assume an existing cache hit proves the
  current session or scope is valid.
- [`parse_grid.py`](../parse_grid.py) already separates crew, appliance and
  skills/rules parsing. Crew availability currently combines short codes,
  classes and inline colour. The observed appliance status descriptions are a
  useful candidate for a semantic cross-check, but the same attributes have
  not been verified in the bot's response payload on this review.
- Part of appliance extraction prefers a single configured appliance before
  using a more generic section fallback. A synthetic grid with multiple
  appliances is a better migration gate than assuming the desktop view and
  every service response have identical markup.
- Keep three meanings distinct: **status displayed by Gartan**, **status
  derived by local rules**, and **unknown/unverified**. Required and available
  counts are useful diagnostics, not a reason to overwrite an explicit
  displayed status. This repository must not be relied on for dispatch or
  other operational decisions.

## Detailed code audit

**Code baseline:** [`7fdbd3a`](https://github.com/Moohan/gartan_scraper_bot/commit/7fdbd3aab6f170981595ab83b0093aabfeef3b2e).
The review traced the production path through the fetch/cache layer, parser,
runner, SQLite storage, Flask endpoints and dashboard, plus the CLI,
configuration, scheduler, container, tests and auxiliary scripts. Browser
observations describe the rendered desktop page, not a captured scraper response.

### Confirmed bugs and incorrect handoffs

| Priority | Evidence and impact | Recommended fix and regression check |
| --- | --- | --- |
| **P0 · Partial refresh deletes valid history** | [`db_store.py` L232–410](../db_store.py#L232) deletes overlapping blocks over the *batch-wide* first-to-last date, including complete blocks that cross the refreshed boundary. Gaps are not excluded. A temporary SQLite test seeded the middle day, refreshed only the first and third, and lost the middle day. The same replacement strategy is used for appliances. | Replace exactly the validated coverage for each entity and source. Split existing blocks at the two boundaries and keep the unrefreshed tails. Apply crew, appliance and fetch metadata atomically. Test missing middle days, crossing-midnight tails, omitted entities and rollback on failure. |
| **P0 · Missing data looks like “not available”** | The store keeps positive blocks only; [`get_availability`](../api_server.py#L212) returns false for both a genuine negative and a hole in coverage. [`run_bot.py` L137–193](../run_bot.py#L137) can proceed with empty or partially parsed data and still exit successfully; [`scheduler.py` L51–85](../scheduler.py#L51) accepts old/future blocks as health evidence. A connected database and a recent file modification are not proof of a valid fresh scrape. | Store coverage, fetch/observation time and source per snapshot. Use explicit fresh/stale/unknown internally, expose them in a structured API, and define compatibility for existing boolean clients. Split liveness from data readiness and return a partial/failed ingest outcome. |
| **P0 · A reset happens before collection is validated** | [`run_bot.py` L127–159](../run_bot.py#L127) calls database reset before collecting data; [`init_db`](../db_store.py#L68) also drops the application users table. A failed rescrape can leave no history and no existing account records. | Stage and validate a complete replacement before a transactional swap; preserve users separately, back up first, and reject incompatible reset/cache flags before opening the database. Test a failed fetch with a pre-existing dataset and users. |
| **P1 · Rules are parsed incorrectly and then dropped** | [`parse_skills_table`](../parse_grid.py#L425) assumes only one metadata column, so the required/available marker can become zero in the first slot and shift every subsequent value. It filters by a hard-coded label list; separate rows with the same label can overwrite, and a continuation row with a blank label is skipped. A synthetic table shaped like the visible view confirmed that the output contained a leading zero and the shifted **required** value, not the available series. [`run_bot.py` L161–167](../run_bot.py#L161) only consumes crew and appliance outputs, so none of the parsed rules reach storage or the API. | Parse section structure and row labels explicitly, including carried-forward skill labels. Keep separate required/available series and preserve nulls for unknown values. Validate against a synthetic Rules section with multiple skills, paired rows, empty cells and repeated headers before exposing it. |
| **P1 · Appliance duration does not use the same rule horizon as status** | The [dashboard](../api_server.py#L507) and [API](../api_server.py#L663) combine displayed-grid-derived status with a local rule check **at the present instant**, then report the end of the underlying appliance block, even when local eligibility can end sooner. The duration test helper reads only the underlying block, so it may not exercise what the HTTP endpoint does. Two sources are collapsed without attribution. | Keep source status and local estimate separate. If reporting both as a combined interval, intersect their coverage across every boundary. Exercise actual routes and the dashboard with synthetic crew changes during a longer appliance block. |
| **P1 · Station status route is disconnected** | [`/station/now`](../api_server.py#L714) passes no session to [`fetch_station_feed_html`](../gartan_fetch.py#L261), which returns no data before making a request. Confirmed HTTP 500 offline. The station-feed parser exists but this route cannot reach it as wired. | Prefer serving a validated, already collected snapshot; otherwise explicitly deprecate the route. Do not introduce an upstream login per web request. Add an offline Flask route test for both available and unavailable snapshots. |
| **P1 · Status and time units drift** | [`parse_grid.py` L43–120](../parse_grid.py#L43) assumes a final 15 minutes even for an hourly slot; one synthetic hour reports 0.25h. It can mark a future-only or expired last slot as current, and it joins successive truthy labels without checking for time gaps. [`db_store.py` L109–187](../db_store.py#L109) infers resolution from the smallest gap, then extends an availability block through an unobserved gap when the next known slot is negative. A synthetic two-hour run extended to noon instead of ending at 10:00. Parser summary values are not persisted, so the API uses separately derived intervals. | Define one half-open interval model with explicit start, end, resolution and coverage. Merge only adjoining verified intervals. Calculate duration on UTC instants; keep local time for display and UK week boundaries. Test an hourly slot, an out-of-coverage query, both kinds of gaps and both clock changes. |
| **P1 · Crew identity and metadata are unstable** | [Aggregation](../parse_grid.py#L620) and [storage](../db_store.py#L190) key on display name; two people with the same label collapse, and the first day in a batch supplies role, skills and contract text for all subsequent dates. A synthetic change retained the older role. The website shows distinct row identity cues, but their stability across views is not verified. | If authorised and needed, use a stable source key internally, scoped to the station/tenant as appropriate. Do not expose the source identifier. Define effective dates for mutable metadata, and test two identical display names and a role change mid-week. |
| **P1 · Some appliance rows and status detail never make it through** | [`_find_appliance_rows`](../parse_grid.py#L508) prefers a single hard-coded appliance and only uses its generic fallback if that match is absent. The fallback has a fixed look-ahead and no reliable next-section boundary. [`has_available_style`](../parse_grid.py#L590) reduces status to a small colour allow-list, ignoring the explicit status/time text seen in the browser. Crew codes are similarly collapsed to booleans. | Parse section boundaries and identify each row before reading slots. Prefer confirmed semantic status cues; preserve unknown status and provenance internally. Test multiple appliances, the neighbouring Rules section, unfamiliar colours and an explicit status that disagrees with colour. Do not add personal absence reasons to the API. |
| **P1 · “No cache” can read stale cache and report success** | [`fetch_and_cache_grid_html`](../gartan_fetch.py#L20) checks for a missing session before checking mode; an offline synthetic test returned cached data for `no-cache`. The runner can fall back without tagging staleness, and the raw cache is keyed by date alone. The standalone fetch tool also tries to authenticate before honouring cache-only; the main runner's lock can reject cache-only work. | Resolve mode before login/cache selection; do not require or attempt login for offline reads. Include source, station, date and resolution in cache identity where applicable. Return provenance, validate before replacing cache, and write atomically. Use existing lockout protections, one shared ingestion job and an explicit failed/skipped outcome. |
| **P2 · Contract figures and weekly summaries are ambiguous** | [`get_weekly_stats`](../api_server.py#L266) takes the leading number from the UI's compound Contract Hours field and subtracts elapsed stored availability. The browser showed a two-part field; the meaning of each part and the contract period were not verified, and elapsed scheduled availability is not necessarily hours credited. The weekly definition should use a half-open Monday-to-Monday interval and actual elapsed time across clock changes. | Validate labels/units against the documentation or a supported report before naming or subtracting values. Use synthetic boundary and compound-format cases. Keep raw source text internally if needed and label derived hours explicitly. |
| **P2 · Client and documentation contracts differ** | The [README](../README.md#core-api-endpoints) documents a versioned API and specific collection/response shapes, but the Flask application registers unprefixed routes and no appliance collection route; offline route enumeration found no versioned mount. Individual routes return booleans, strings, nulls or objects. Health and last-scrape labels overpromise data freshness. | Agree on explicit response schemas and check reverse-proxy prefixes separately. First correct the docs for the built-in server, then add versioned routes or a compatibility layer deliberately. Test exact paths and payloads. |

### Useful source fields not currently carried end to end

| Field or feed | What survives today | Recommendation |
| --- | --- | --- |
| Explicit appliance status and slot time range | Boolean from style, then positive interval; no source status reason or provenance. | **High value:** retain a minimal normalised status and source timestamp, if confirmed in the approved response. Do not expose live operational detail publicly. |
| Rule profile and paired required/available counts | Partial parser output only; dropped before database write. | **High value:** use internally to compare displayed and derived results, not to replace the displayed status. Keep only the fields needed to explain discrepancies. |
| Stable internal crew identity, effective role and skill metadata | Display name, role and skill text, with first-in-batch metadata. | **High value for correctness:** confirm a stable key and use it internally; keep source identifiers out of client responses and fixtures. |
| Source date, station, resolution, per-field coverage, last successful fetch | Date is passed into the parser; other scope is mostly implicit. Dashboard uses database file modification time. | **High value:** attach these to validated snapshots so a stale or partial result cannot impersonate a current one. |
| Contract field components and accounting period | Combined text is saved; the first number is treated as the target. | **Verify meaning first.** A supported report may be a useful validation reference, not an automatic new ingestion target. |
| Booking types, Week View, log exports and separate reports | Not collected by the main runner. | **Do not add by default.** They may contain personal details or duplicate existing information. Prefer testing approved, synthetic examples and ingest only if a specific use and authorisation are established. |

### Further engineering cleanup and validation

- Consolidate duplicate parser helpers, parse once into a structured result and
  route summaries through the same interval functions used by SQLite/API.
  Restrict day-by-day refreshes to validated scope rather than scanning and
  defragmenting both full history tables for every write.
- Separate the Flask dashboard from ingestion orchestration. The scheduler
  and manual refresh can independently start a scraper, with an in-process
  lock that only covers the latter. Use a single shared worker/lease, bounded
  fetches and one durable job result. Make the cache/retention configuration
  and local-vs-container timezone explicit. Keep production response bodies,
  named records and raw caches out of diagnostic logs and CI artifacts.
- Inventory scripts rather than treating them as production paths: the
  verification script, Excel utilities, benchmark, deploy script and `get_id`
  are not interchangeable with the application. Retire stale helpers or move
  proven behaviour into credential-free tests; check that tracked compiled
  Python artifacts and the station-display fixture have appropriate
  provenance before distributing or reusing them.
- Checked the existing suite in a temporary local checkout: **54 passed**.
  Production credentials were unset; the pytest process blocked outgoing
  socket connections. The audit also exercised synthetic parser, interval,
  Flask and SQLite cases independently. No production account, real data,
  deployment, or live scraper run was used.
- **Implementation order:** (1) coverage-safe and non-destructive storage,
  (2) rules and appliance semantics, (3) coherent API and duration/freshness
  reporting. Identity, contract semantics and non-hourly support can follow
  once the relevant source behaviour is verified. None of the code changes
  described here are part of this documentation PR.

## Proposed development sequence

1. **Add synthetic contract tests first.** Build grids from scratch with
   fictional names, stations and statuses. Cover an authenticated grid,
   signed-out response, omitted table, missing or unrecognised slot,
   conflicting semantic and colour cues, duplicate or misaligned rows,
   multiple appliances, and repeated rules headers. Include a mixed fixture
   where the existing configured-appliance preference would hide another row.
2. **Validate scope and freshness before calculating.** Distinguish missing
   or invalid responses from a valid display of unavailability. Verify date,
   station and display resolution before accepting a result. Partition cache
   entries by scope and resolution where needed; preserve last-known-good data
   with an explicit stale marker rather than replacing it with zeros.
3. **Harden time handling.** Test midnight boundaries, missing and repeated
   times, UK daylight-saving changes, and synthetic non-hourly layouts.
   Match explicit slot labels and lengths rather than assuming the position of
   a cell identifies its time. Keep locally derived results separate.
4. **Keep authorised live validation manual and exceptional.** Confirm the
   service owner's approval and supported interface or account method before
   any future live check. Keep CI offline and fixture-only. Never use the
   maintainer's main account for automation, retain browser session material
   in the repository, or retry rejected sign-ins. Stop on authentication
   rejection and surface the reason without recording credentials.
5. **Revisit wider ingestion only after the basic contract is stable.**
   Reports, logs, admin and mobile were explored for navigation context, not
   proposed as scraper targets. A supported, approved export or API should be
   preferred over scraping when one is available.

## Acceptance criteria for a follow-up PR

- Ordinary CI runs without credentials, production data or a live request.
- Missing, malformed or stale input cannot appear as fresh availability.
- Fixtures prove stable results for the supported hourly view and do not
  invent meanings for unknown codes.
- Published logs and fixtures contain no production identifiers or data.
- A runbook identifies what changed, what is unverified and how to stop live
  access immediately if it is ever separately authorised.
