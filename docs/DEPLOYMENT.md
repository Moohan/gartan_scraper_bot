# Deployment Guide

This guide is intended for users deploying the Gartan Scraper Bot as a Docker container to an always-on machine, such as a Raspberry Pi. The deployed container runs a background scheduler that periodically fetches new data to be served via the REST API.

## Requirements

- **Docker** and **Docker Compose** installed.
- Valid Gartan credentials.

## 1. Quick Setup (Raspberry Pi & General Linux)

The project includes an automated deployment script for Raspberry Pi that manages permissions, folders, and Docker Compose configurations.

```bash
# Clone the repository
git clone https://github.com/your-repo/gartan_scraper_bot.git
cd gartan_scraper_bot

# Copy the example environment variable file
cp .env.example .env

# Edit the environment file to set your credentials and configuration
nano .env
```

### Important Environment Settings (`.env`)

```ini
GARTAN_USERNAME=your_username
GARTAN_PASSWORD=your_password
PORT=5000

# Fix Permissions on Raspberry Pi (Optional but recommended)
# Set your user ID and group ID to avoid root-owned volume files
USER_ID=1000
GROUP_ID=1000

# Specify custom directories to store persisted data if needed
DATA_PATH=/media/elements/gartan/data
CACHE_PATH=/media/elements/gartan/cache
LOGS_PATH=/media/elements/gartan/logs
```

> Note: The container also mounts `./crew_details.local` into the app at `/app/crew_details.local`. Create this file locally before deployment; it is intentionally gitignored.

## 2. Deploy the Container

The project relies on a unified `docker-compose.yml` that handles both development and production (by overriding variables).

Start the service in detached mode:

```bash
docker compose up -d
```

### What happens next?

1. The container starts up and runs `container_main.py`.
2. A background **scheduler** begins executing scraper operations asynchronously every few minutes.
3. The **Flask API** spins up and listens on port 5000 (`http://localhost:5000`).

> Note: The initial startup may take several minutes while the scheduler performs the first data fetch and populates the database.

### Start with ingestion paused

Before starting a changed deployment, stop the old container to stop its
worker, take a verified backup, and set `GARTAN_INGESTION_PAUSED=true` in `.env`.
Use an image containing the pause implementation; older images ignore this setting.

```bash
docker compose stop
docker compose up -d --force-recreate
```

Check the startup logs for `Ingestion paused; skipping startup scrape` and
verify that the authenticated `/fetch_status` endpoint reports `paused: true`.
The read API remains accessible; an authenticated POST to `/retrieve_more`
returns HTTP 503 and does not start a job. The CLI also refuses ingestion
(exit status 3). No initial, periodic or daily scrape is launched while paused.
A paused API may still initialise its local schema and user account on startup;
this is not a database read-only mode. Keep the backup until verification is complete.

Resume only after checking the read paths and obtaining any required service-owner
approval: set `GARTAN_INGESTION_PAUSED=false` and recreate the container. Changing
`.env` without recreation does not change an existing container's environment.
For local CLI use, export the same environment variable before launching Python.

## 3. Verify Deployment & Health

Check the API endpoint to ensure the core services are healthy.

```bash
curl http://localhost:5000/health
```

*(Should return `{"status": "healthy", "database": "connected"}`)*

Check readiness separately (HTTP 503 is expected if no verified fresh snapshot is available):

```bash
curl http://localhost:5000/ready
```

## 4. Container Management

### Viewing Logs

The easiest way to debug issues or see the scheduler in action is to review the logs:

```bash
docker compose logs -f
```

### Updating to a Published Image

GitHub Actions no longer publishes Docker images. A push to `main` or a version tag does not update an existing image. Previously published images remain available; verify that the image tag you intend to use exists and has been approved before pulling it. To run a release that has no matching image, it must first be built and published separately under a specific tag.

To pull a specifically configured, published image and restart the container, use:

```bash
docker compose pull && docker compose up -d
```

### Stopping the Service

```bash
docker compose down
```

### Back up and rebuild availability

Keep ingestion paused while preparing a backup. Stop the old container before
changing its database; use SQLite's backup operation (or copy the database and
its journal/WAL only while the application is stopped). Verify the backup with
`PRAGMA integrity_check;` on a separate copy and retain it outside the live
volume. To restore, stop services, restore the verified backup and start with
ingestion paused. Do not run a fresh scrape to recover a failed migration.

The availability rebuild validates the full requested batch before replacing
availability within one transaction. It preserves the application users table.
A failed fetch or transaction leaves existing availability intact. Existing
legacy rows are retained on schema migration but do not acquire verified
coverage simply because the schema was migrated. Do not enable ingestion until
scope verification and the remaining rollout gates are satisfied.

### Migration Note

If you are migrating from an older configuration (with `deploy/pi-docker-compose.yml` or `docker-compose.prod.yml`), those files have been removed. The unified `docker-compose.yml` now relies on `.env` overrides to handle custom paths and production-ready images. Set `DOCKER_IMAGE` to a specific published tag you have verified and approved, then run `docker compose up -d`.

### Time model and clock changes

New availability and coverage boundaries are UTC instants; legacy UK-local
rows remain readable without destructive migration. Weeks use UK Monday to
Monday, with elapsed duration calculated in UTC. The source's repeated or
missing clock-change slot labels have not been verified, so those snapshots
are rejected rather than guessed. The last good data is preserved. Do not
enable other resolutions until their source layouts have been verified.

### Rule and appliance diagnostics

Normalised required/available rule counts and appliance slot statuses are
stored with the snapshot scope and original observation timestamp. Unknown
values are retained as null, not zero or false. The text status parser is
provisional pending verification of the approved response. It does not expose
source identifiers, raw tooltips or personal absence reasons in the API.
Local rule estimates are not a substitute for the displayed source status.

### Shared ingestion worker and outcomes

The scheduler, manual refresh and direct ingestion CLI use one cross-process
SQLite lease beside the configured data database. Use a local filesystem with
working SQLite locks, not a network filesystem or a separate data volume for
each worker. Do not delete the lease file while a process is running. The OS
releases its lock when the process exits. A competing job exits with code 4
without initiating upstream work or replacing the active job's outcome.

The scheduler and API use the same subprocess launcher with a 300-second
timeout. The CLI accepts at most 31 forward days (plus week alignment), uses
bounded request timeouts and checks its collection deadline before committing.
A failed or interrupted job leaves the previous verified batch intact unless
it had already committed successfully. The atomic ingestion-job JSON file in
the data directory records sanitised timestamps and outcome codes; `/fetch_status`
reports it alongside the current lease state. A recorded running job whose
lock has been released is reported as interrupted. A successful ingest can
still be stale: use `/ready` and the structured status responses, not job exit
code or file modification time, for freshness.

For rollback, stop all ingestion workers (or stop the container), verify the
backup before replacing the database, and start the prior approved image with
its matching database while paused. Never delete an authentication lock merely
to force another retry. Do not publish or share caches, databases or logs.

### Offline fixture and script audit

The unused station-display fixture had no verified synthetic provenance and
was removed from the current tree, along with tracked Python bytecode and old
live verification and personal-ID lookup scripts. This does not remove their
prior Git history. If any historical material is found to contain personal
information, review it with the service owner before further distribution.
Use the synthetic parser, transaction and route tests instead of the removed
live verification script. The remaining Excel utilities are local-only tools;
never commit actual exports. Ordinary CI runs tests inside an isolated network
namespace with empty upstream credentials.

The consolidated implementation additionally refuses network sign-in and grid
collection while the source scope adapter remains unverified, even if ingestion
is unpaused. Do not bypass this code gate. Existing stored data and offline
synthetic tests remain available.
