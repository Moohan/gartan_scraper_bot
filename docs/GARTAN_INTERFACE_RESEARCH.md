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
