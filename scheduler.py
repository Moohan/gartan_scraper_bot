#!/usr/bin/env python3
"""
Background scheduler for periodic data collection


Runs the Gartan scraper every 5 minutes using intelligent cache rules
"""

import logging
import os
import sqlite3
import sys
import time

import schedule

from config import Config, ingestion_paused
from job_runner import BUSY, OUTCOMES, launch_job
from read_status import readiness
from time_model import register_time_functions
from utils import get_auth_lock_info, get_now, is_auth_locked

# Configure logging
logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)

# Initialize configuration
config = Config()
DB_PATH = config.db_path


def check_auth_lock():
    """Check if authentication lock exists and exit if it does"""
    if is_auth_locked():
        last_tried = get_auth_lock_info()
        logger.critical("=" * 50)
        logger.critical("🔒 AUTHENTICATION LOCK DETECTED")
        logger.critical(
            f"Lock file found at `{config.auth_lock_path}` due to incorrect password."
        )
        logger.critical(f"Last tried on {last_tried}")
        logger.critical(
            "Update the password in .env then delete the lock file to resume."
        )
        logger.critical("=" * 50)
        sys.exit(2)


def check_database_health() -> bool:
    """Check verified current data, not merely stored positive intervals."""
    if not os.path.exists(DB_PATH):
        return False
    try:
        conn = sqlite3.connect(DB_PATH, detect_types=sqlite3.PARSE_DECLTYPES)
        try:
            register_time_functions(conn)
            conn.execute("BEGIN")
            state = readiness(conn, get_now())
            return state["ready"]
        finally:
            conn.close()
    except (sqlite3.Error, TypeError, ValueError):
        logger.warning("Database readiness unavailable")
        return False


def run_scraper(max_days: int = 3) -> bool:
    """Launch the shared bounded ingestion worker."""
    if ingestion_paused():
        logger.info("Ingestion paused; skipping scraper run")
        return False
    check_auth_lock()
    code = launch_job(max_days)
    if code == 2:
        logger.critical("Authentication lock; shutting down scheduler")
        sys.exit(2)
    if code == BUSY:
        logger.info("Another ingestion job is active")
        return False
    logger.info("Ingestion outcome: %s", OUTCOMES.get(code, "failed"))
    return code == 0


def scheduled_scrape():
    """Scheduled scraper run with intelligent parameters"""
    logger.info("=" * 50)
    if ingestion_paused():
        logger.info("Ingestion paused; skipping scheduled scrape")
        return
    logger.info("Starting scheduled scrape")

    # Check current database health
    db_healthy = check_database_health()

    # Determine scraper parameters based on database state
    if not db_healthy:
        # If no recent data, do a more comprehensive scrape
        max_days = 7
        logger.info("No recent data - performing comprehensive scrape")
    else:
        # If database is healthy, do a minimal update
        max_days = 3
        logger.info("Database healthy - performing update scrape")

    # Run the scraper
    success = run_scraper(max_days)

    if success:
        # Verify the update worked
        new_health = check_database_health()
        if new_health:
            logger.info("Scheduled scrape completed successfully")
        else:
            logger.warning("Scrape completed but database health check failed")
    else:
        logger.error("Scheduled scrape failed")

    logger.info("Scheduled scrape finished")
    logger.info("=" * 50)


def initial_data_check():
    """Check if we need to do an initial scrape on startup"""
    if ingestion_paused():
        logger.info("Ingestion paused; skipping startup scrape")
        return
    logger.info("Performing initial data check...")

    if not check_database_health():
        logger.info("No valid data found - performing initial scrape")
        success = run_scraper(7)  # Get a week of data initially

        if success:
            logger.info("Initial scrape completed")
        else:
            logger.error("Initial scrape failed - will retry on next scheduled run")
    else:
        logger.info("Database contains valid data - skipping initial scrape")


def main():
    """Main scheduler loop"""
    logger.info("🕒 Starting Gartan Scheduler")
    logger.info("Scheduling scraper to run every 5 minutes")

    # Perform initial data check
    if not ingestion_paused():
        check_auth_lock()
    initial_data_check()

    # Schedule the scraper to run every 5 minutes
    schedule.every(5).minutes.do(scheduled_scrape)

    # Also schedule a comprehensive daily scrape at 6 AM
    schedule.every().day.at("06:00").do(lambda: run_scraper(14))

    logger.info("Scheduler started - press Ctrl+C to stop")

    try:
        while True:
            schedule.run_pending()
            time.sleep(30)  # Check every 30 seconds

    except KeyboardInterrupt:
        logger.info("Scheduler stopped by user")
    except Exception:
        logger.exception("Scheduler error")
        raise


if __name__ == "__main__":
    main()
