"""
scheduler.py — Entry point, argument parsing, and daily schedule runner.

Usage:
  python scheduler.py                          # Wait for scheduled time and run
  python scheduler.py --now                    # Run immediately, then keep schedule
  python scheduler.py --now --dry-run          # Run now, no email/files/apply
  python scheduler.py --now --score-only       # Discover + score only
  python scheduler.py --reset --now            # Clear seen_jobs.json, then run now
  python scheduler.py --config path/to/cfg.json
"""

import argparse
import logging
import os
import sys
from datetime import datetime

import schedule
import time


def setup_logging(log_file: str) -> None:
    """Configure logging to both file and stdout."""
    handlers = [
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(log_file, encoding="utf-8"),
    ]
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=handlers,
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Job Hunter — AI-powered job discovery and auto-apply for Courtney Haeflinger",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python scheduler.py --now --dry-run          # Test run (no writes, no email, no apply)
  python scheduler.py --now --score-only       # Score only, no tailoring or applying
  python scheduler.py --reset --now            # Re-process all jobs from scratch
  python scheduler.py                          # Run daily at scheduled time
  python scheduler.py --config myconfig.json  # Use custom config file
        """,
    )
    parser.add_argument(
        "--config",
        default="config.json",
        metavar="PATH",
        help="Path to config JSON file (default: config.json)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run pipeline without sending email, writing files, or auto-applying",
    )
    parser.add_argument(
        "--reset",
        action="store_true",
        help="Delete seen_jobs.json before running (reprocesses all jobs)",
    )
    parser.add_argument(
        "--score-only",
        action="store_true",
        help="Discover and score jobs only — no tailoring, no apply, no email",
    )
    parser.add_argument(
        "--now",
        action="store_true",
        help="Run immediately instead of waiting for the scheduled time",
    )
    return parser.parse_args()


def run_once(config_path: str, dry_run: bool, score_only: bool) -> None:
    """Load config and run the full pipeline once."""
    from job_hunter import load_config, run_pipeline

    logger = logging.getLogger(__name__)
    logger.info(
        "=== Job Hunter starting === dry_run=%s score_only=%s config=%s",
        dry_run, score_only, config_path,
    )

    try:
        cfg = load_config(config_path)
        run_pipeline(cfg, dry_run=dry_run, score_only=score_only)
    except SystemExit as e:
        logger.critical("Fatal error — exiting (code %s)", e.code)
        raise
    except Exception as e:
        logger.exception("Unhandled error in pipeline: %s", e)
        sys.exit(1)


def main() -> None:
    args = parse_args()

    # Bootstrap logging early with a temporary log file name
    # (we'll reinitialize after loading config if needed)
    default_log = "job_hunter.log"
    setup_logging(default_log)
    logger = logging.getLogger(__name__)

    # Reset seen_jobs if requested
    if args.reset:
        # Load config just to find seen_jobs_file path
        try:
            import json
            cfg_for_reset = {}
            if os.path.exists(args.config):
                with open(args.config) as f:
                    cfg_for_reset = json.load(f)
            seen_path = cfg_for_reset.get("seen_jobs_file", "seen_jobs.json")
            if os.path.exists(seen_path):
                os.remove(seen_path)
                logger.info("--reset: Deleted %s — all jobs will be reprocessed", seen_path)
            else:
                logger.info("--reset: %s does not exist (nothing to delete)", seen_path)
        except Exception as e:
            logger.warning("--reset: could not remove seen_jobs file: %s", e)

    # Load config to get run_at time and log file
    try:
        import json
        if os.path.exists(args.config):
            with open(args.config) as f:
                cfg_peek = json.load(f)
            log_file = cfg_peek.get("log_file", "job_hunter.log")
            run_at = cfg_peek.get("schedule", {}).get("run_at", "08:00")
        else:
            log_file = "job_hunter.log"
            run_at = "08:00"
            logger.warning("Config file not found: %s — will fail at pipeline start", args.config)
    except Exception:
        log_file = "job_hunter.log"
        run_at = "08:00"

    # Re-init logging with actual log file if different
    if log_file != default_log:
        for handler in logging.root.handlers[:]:
            logging.root.removeHandler(handler)
        setup_logging(log_file)
        logger = logging.getLogger(__name__)

    def job():
        run_once(args.config, dry_run=args.dry_run, score_only=args.score_only)

    if args.now:
        # Run immediately
        job()

    # Schedule daily run regardless of --now
    schedule.every().day.at(run_at).do(job)
    logger.info(
        "Scheduled to run daily at %s. Press Ctrl+C to stop. "
        "(Pass --now to also run immediately, currently: %s)",
        run_at,
        "already ran above" if args.now else "waiting for scheduled time",
    )

    try:
        while True:
            schedule.run_pending()
            time.sleep(30)
    except KeyboardInterrupt:
        logger.info("Job Hunter stopped by user (KeyboardInterrupt)")
        sys.exit(0)


if __name__ == "__main__":
    main()
