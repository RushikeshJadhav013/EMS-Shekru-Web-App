"""
Send each non-admin employee last month's performance report.

This module does not run by itself. On production, add a system cron entry
for the 5th of each month, for example:

    0 9 5 * * cd /path/to/Backend && ENV_FILE=.env.production ENVIRONMENT=production python -m app.jobs.send_monthly_performance_reports

Local / testing: run the same command by hand. SMTP is not used outside production.

    python -m app.jobs.send_monthly_performance_reports --force
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from typing import List, Optional

from app.db.database import SessionLocal
from app.services.performance_report_service import send_previous_month_reports_all_companies

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
logger = logging.getLogger(__name__)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Email previous-month performance reports")
    parser.add_argument(
        "--force",
        action="store_true",
        help="Ignore the 5th-of-month gate and resend already-sent reports",
    )
    parser.add_argument("--company-id", type=int, default=None, help="Limit to one company")
    args = parser.parse_args(argv)

    db = SessionLocal()
    try:
        summaries = send_previous_month_reports_all_companies(
            db,
            force=args.force,
            company_id=args.company_id,
        )
        print(json.dumps(summaries, indent=2, default=str))
        failed = sum(item.get("failed", 0) for item in summaries)
        return 1 if failed else 0
    except Exception:
        logger.exception("Monthly performance report job failed")
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
