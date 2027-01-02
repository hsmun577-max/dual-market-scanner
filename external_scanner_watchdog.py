"""Run the scanner recovery clock outside GitHub Actions; never place orders."""
import argparse
from contextlib import closing, contextmanager
import json
import os
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from scanner_launch import FRESH_WINDOWS
from scanner_watchdog import (FILES, FRESH_AFTER, FRESH_UNTIL, WITHHOLD_AFTER, audit, client,
                              today_slots)

DEFAULT_REPO = "hsmun577-max/dual-market-scanner"


class DispatchLedger:
    """Record the attempt before the API call, even if its outcome is ambiguous."""

    def __init__(self, path):
        self.path = path
        with self.connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS attempts ("
                       "key TEXT PRIMARY KEY, tried_at TEXT NOT NULL, accepted INTEGER NOT NULL)")

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            yield db

    def claim(self, key, now):
        with self.connect() as db:
            db.execute("DELETE FROM attempts WHERE tried_at < ?",
                       ((now - timedelta(days=7)).isoformat(),))
            created = db.execute("INSERT OR IGNORE INTO attempts VALUES (?,?,0)",
                                 (key, now.isoformat())).rowcount == 1
            if created:
                return "new"
            return "accepted" if db.execute("SELECT accepted FROM attempts WHERE key=?",
                                            (key,)).fetchone()[0] else "unconfirmed"

    def confirm(self, key):
        with self.connect() as db:
            db.execute("UPDATE attempts SET accepted=1 WHERE key=?", (key,))


def check(now, *, repo, ledger, get_runs, dispatch, live, clock=None, missed_launch=None):
    slots = [(file, field, market, target)
             for file, field, market, _title, target in today_slots(now)]

    def dispatch_once(file, inputs):
        when = clock() if clock else now
        if file == "scanner.yml":
            active = [(market, target) for f, _field, market, target in slots
                      if f == file and target + FRESH_AFTER <= when <= target + FRESH_UNTIL]
            if not active:
                return "cutoff_elapsed_during_check"
            window, target = active[0]
            cutoff = target + FRESH_UNTIL
        else:
            field = "window" if "window" in inputs else "market"
            window = inputs[field]
            target = next(t for f, fl, w, t in slots if f == file and fl == field and w == window)
            if inputs.get("requested_now"):
                cutoff = target + FRESH_WINDOWS[window][1]
            else:
                cutoff = target - WITHHOLD_AFTER
        if when > cutoff:
            return "cutoff_elapsed_during_check"
        key = f"{repo}/{file}/{window}/{target.isoformat()}"
        claim = ledger.claim(key, now)
        if claim == "accepted":
            return "already_attempted_on_external_host"
        if claim == "unconfirmed":
            return "previous_attempt_unconfirmed"
        result = dispatch(file, inputs)
        if result == "accepted":
            ledger.confirm(key)
        return result

    return audit(now, get_runs=get_runs, dispatch=dispatch_once, enabled=live, clock=clock, missed_launch=missed_launch)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Allow recovery dispatches")
    parser.add_argument("--verify", action="store_true", help="Check Actions read access; never dispatch")
    parser.add_argument("--loop", action="store_true", help="Run a check every five minutes")
    parser.add_argument("--state", default="/state/dispatches.sqlite3")
    args = parser.parse_args()
    repo = os.environ.get("GITHUB_REPOSITORY", DEFAULT_REPO)
    token_file = os.environ.get("GH_TOKEN_FILE")
    token = (Path(token_file).read_text() if token_file else os.environ.get("GH_TOKEN", "")).strip()
    if not token:
        parser.error("Provide a repo-scoped GitHub token through GH_TOKEN_FILE or GH_TOKEN.")
    get, send, missed = client(repo, token)
    if args.verify:
        try:
            since = datetime.now(timezone.utc) - timedelta(hours=6)
            for file in FILES:
                get(file, since)
        except (OSError, ValueError, RuntimeError, TypeError, KeyError) as exc:
            print(json.dumps({"actions_readable": False, "error_type": type(exc).__name__}))
            raise SystemExit(1) from None
        print(json.dumps({"actions_readable": True, "workflow_count": len(FILES),
                          "dispatch_tested": False}))
        return
    ledger = DispatchLedger(args.state) if args.live else None
    while True:
        started = time.monotonic()
        now = datetime.now(timezone.utc)
        try:
            rows = check(now, repo=repo, ledger=ledger, get_runs=get,
                         dispatch=send, live=args.live, clock=lambda: datetime.now(timezone.utc),
                         missed_launch=missed)
            healthy = not any(row["reason"] == "github_api_unavailable" or
                              row.get("dispatch_run") == "previous_attempt_unconfirmed" for row in rows)
            message = {"checked_at": now.isoformat(), "dry_run": not args.live,
                       "healthy": healthy, "results": rows}
        except (OSError, sqlite3.Error, RuntimeError, ValueError) as exc:
            healthy = False
            message = {"checked_at": now.isoformat(), "dry_run": not args.live,
                       "healthy": False, "error_type": type(exc).__name__}
        print(json.dumps(message), flush=True)
        if not args.loop:
            raise SystemExit(0 if healthy else 1)
        time.sleep(max(1, 300 - (time.monotonic() - started)))


if __name__ == "__main__":
    main()
