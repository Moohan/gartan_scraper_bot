# Gartan Scraper Bot

Scrapes the Gartan Availability system and provides a REST API for crew and appliance availability. This tool allows for both real-time queries and historical scheduling analysis by calculating availability durations.

## Documentation

The project documentation has been organized into three sections to best address the needs of LLMs, local developers, and system administrators.

1. **[LLM Context & Developer Guide](docs/LLM_CONTEXT.md)**
    * **Audience:** Large Language Models (LLMs) assisting with development, and human contributors.
    * **Content:** Project aims, core architecture overview, database structures, business rules (TTR and appliance minimum staffing), and instructions on how to run tests.

2. **[Local Usage Guide](docs/LOCAL_USAGE.md)**
    * **Audience:** Users configuring and running the scraper on their local machine.
    * **Content:** Installation requirements, virtual environment setup, configuring `.env` credentials, running the CLI (including `--no-cache` and `--fresh-start` flags), and starting the local Flask server for API testing.

3. **[Deployment Guide](docs/DEPLOYMENT.md)**
    * **Audience:** Users deploying the bot on an always-on server (e.g., Raspberry Pi 5).
    * **Content:** Production Docker configurations (`docker-compose.yml`), managing environment variables (`DATA_PATH`, `USER_ID`, etc.), deploying via Docker Compose, updating Docker images automatically, and viewing production logs.

## Core API Endpoints

The built-in Flask server uses unprefixed routes at `http://localhost:5000`.
Except for `/health` and `/ready`, data routes require an authenticated web
session. A reverse proxy may supply a prefix, but the application does not
register `/v1`. This repository is not a dispatch or operational status system.

- `GET /health`: process/database liveness; not proof of fresh data.
- `GET /ready`: HTTP 200 only when current snapshot coverage is verified and
  fresh for all stored entities; otherwise HTTP 503. Returns a `ready` boolean.
- `GET /crew`: legacy crew list.
- `GET /crew/<id>/status` and `GET /appliances/<name>/status`: structured
  stored source status with `freshness` (fresh/stale/unknown), nullable
  `available`, `last_known_available`, original `observed_at` and nullable
  verified `duration_seconds`, `duration`, `end_time` and
  `end_time_display`. Durations stop at the verified current-day coverage
  boundary. Stale or unknown observations never claim current availability.
- Legacy `/crew/<id>/available`, `/crew/<id>/duration`,
  `/appliances/<name>/available`, and `/appliances/<name>/duration` retain their
  boolean/string/null shapes and may describe unverified historical blocks;
  use structured status instead. The existing special appliance's legacy
  estimate combines the stored positive interval with local rules and stops
  at the first failing rule boundary. It is not the displayed source status.
- Crew hours routes retain their existing shapes; contract interpretation
  remains unverified and must not be treated as credited hours.
- `/station/now` is deprecated (HTTP 410); no upstream login or fetch occurs
  in a read request. Use the stored appliance status route instead.
- `POST /retrieve_more` starts a background job; `GET /fetch_status` reports
  job state.

## Management

- `docs/`: Guides explaining architectural intent to usage logic.
* `scripts/`: Manual excel debug explorers (for deep inspection).
* `logs/`: Diagnostic and performance logs.
* `tests/`: Automated test suite.
