"""Generate Worker UTC slots from the exact same policy as the Python watchdog."""
import argparse
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scanner_watchdog import QUEUE_AGE, SCANNER_FILE, WITHHOLD_AFTER, recovery_lead, today_slots


def calendar(now, days):
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=days)
    by_day = {}
    for offset in range(-1, days + 1):
        day = start + timedelta(days=offset)
        # The three samples cover both exchange-local dates touching a UTC day.
        for hour in (0, 12, 23):
            for workflow, field, market, title, target in today_slots(day.replace(hour=hour)):
                # Full scans have no before-slot gate. Python owns their post-slot recovery.
                if workflow == SCANNER_FILE:
                    continue
                target = target.astimezone(timezone.utc)
                start_at, cutoff = target - recovery_lead(workflow, market), target - WITHHOLD_AFTER
                row = [workflow, field, market, title, int(target.timestamp() * 1000),
                       int(start_at.timestamp() * 1000), int(cutoff.timestamp() * 1000)]
                for date in {start_at.date(), cutoff.date()}:
                    key = (workflow, market, row[4])
                    by_day.setdefault(date.isoformat(), {})[key] = row
    return {"start": int(start.timestamp() * 1000), "end": int(end.timestamp() * 1000),
            "queueAge": int(QUEUE_AGE.total_seconds() * 1000),
            "days": {key: sorted(rows.values(), key=lambda row: (row[4], row[0], row[2]))
                     for key, rows in sorted(by_day.items())}}


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--days", type=int, default=120)
    p.add_argument("--start", type=lambda s: datetime.fromisoformat(s).replace(tzinfo=timezone.utc))
    args = p.parse_args()
    if not 1 <= args.days <= 180:
        p.error("use a calendar horizon of 1-180 days")
    dest = Path(__file__).with_name("calendar.generated.json")
    dest.write_text(json.dumps(calendar(args.start or datetime.now(timezone.utc), args.days),
                               separators=(",", ":")) + "\n")
