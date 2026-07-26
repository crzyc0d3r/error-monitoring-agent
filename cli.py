"""Command-line entry point.

    python cli.py --demo                 # full pipeline offline, dry-run alerts
    python cli.py                        # one live run (uses DATA_SOURCE)
    python cli.py --loop --interval 300  # run forever, every 5 minutes
    python cli.py --source sentry --dry-run

Cron alternative to --loop:
    */5 * * * * cd /opt/error-monitoring-agent && python3 cli.py >> agent.log 2>&1
"""
from __future__ import annotations

import argparse
import sys
import time

try:  # optional: .env support (pip install python-dotenv)
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

from agent import MonitoringAgent


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="error-monitoring-agent",
        description="Pull production errors, cluster them by root cause, enrich "
                    "with code/ticket/Slack context via Airweave, and alert.",
    )
    parser.add_argument("--demo", action="store_true",
                        help="run the full pipeline offline on sample_errors.json "
                             "with mocked enrichment and dry-run alerts")
    parser.add_argument("--source", choices=["demo", "sentry", "azure"], default=None,
                        help="error source (default: DATA_SOURCE env var, else demo)")
    parser.add_argument("--dry-run", action="store_true",
                        help="print alerts instead of posting to Slack")
    parser.add_argument("--loop", action="store_true",
                        help="keep running every --interval seconds (alternative to cron)")
    parser.add_argument("--interval", type=int, default=300, metavar="SECONDS",
                        help="seconds between runs with --loop (default: 300)")
    parser.add_argument("--window-minutes", type=int, default=30, metavar="MIN",
                        help="how far back to fetch errors (default: 30)")
    parser.add_argument("--limit", type=int, default=200,
                        help="max raw errors to fetch per run (default: 200)")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    agent = MonitoringAgent(
        demo=args.demo,
        dry_run=args.dry_run,
        source_name=args.source,
        window_minutes=args.window_minutes,
        limit=args.limit,
    )

    if not args.loop:
        agent.run_once()
        return 0

    print(f"looping every {args.interval}s - press Ctrl+C to stop")
    while True:
        try:
            agent.run_once()
        except KeyboardInterrupt:
            print("\nstopped")
            return 0
        except Exception as exc:  # a bad run must not kill the scheduler
            print(f"run failed: {exc}", file=sys.stderr)
        try:
            time.sleep(args.interval)
        except KeyboardInterrupt:
            print("\nstopped")
            return 0


if __name__ == "__main__":
    sys.exit(main())
