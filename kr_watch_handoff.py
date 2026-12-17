"""Carry verified KRX watch names into bounded regular-session reassessment."""
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")
LISTING = re.compile(r"([0-9A-Z]{6})\.(?:KS|KQ)")
NAME_CAP = 9  # Five pre-open movers and up to four dated, verified after-close events.
RESERVE = 3
STREAM_CAP = 18
PROTECTED_RANK_HEAD = 12


def timestamp(value):
    try:
        stamp = datetime.fromisoformat(value)
        return stamp if stamp.utcoffset() is not None else None
    except (TypeError, ValueError):
        return None


def compact(report, session, previous, at, *, include_preopen=True):
    """Store symbols and timestamps only. Do not carry prices or buy eligibility."""
    listings = {}
    for row in report.get("results") or ():
        symbol = row.get("symbol") or ""
        if row.get("market") == "KR" and LISTING.fullmatch(symbol) and (row.get("indicators") or {}).get("data_date") == previous:
            listings.setdefault(symbol[:6], set()).add(symbol)
    sources = []
    watch = report.get("kr_premarket_watch") or {}
    if include_preopen and watch.get("session") == "nxt_premarket":
        sources.extend((r.get("code"), r.get("name"), r.get("observed_at"), "preopen")
                       for r in watch.get("items") or ())
    sources.extend((str(r.get("symbol") or "")[:6], r.get("name"), r.get("published_at"), "after_close")
                   for r in report.get("after_close_watch") or ()
                   if r.get("market") == "KR" and r.get("previous_session") == previous
                   and r.get("target_session") == session and r.get("status") == "conditional_watch"
                   and r.get("buy_eligible") is False and r.get("symbol") in listings.get(str(r.get("symbol") or "")[:6], set()))
    rows = {}
    for code, name, raw_time, source in sources:
        symbols = listings.get(code, ())
        observed = timestamp(raw_time)
        if len(symbols) != 1 or not observed or observed > at:
            continue
        day = observed.astimezone(KST).date().isoformat()
        if (source == "preopen" and day != session) or (source == "after_close" and not previous <= day <= session):
            continue
        rows.setdefault(code, dict(symbol=next(iter(symbols)), name=str(name or code)[:80],
                                   observed_at=observed.isoformat(), source=source))
    return dict(session=session, previous=previous, generated_at=at.isoformat(),
                rows=list(rows.values())[:NAME_CAP])


def validated(snapshot, session, previous, at):
    if not isinstance(snapshot, dict):
        return None
    generated = timestamp(snapshot.get("generated_at"))
    rows = snapshot.get("rows")
    if (snapshot.get("session") != session or snapshot.get("previous") != previous
            or not generated or generated.astimezone(KST).date().isoformat() != session
            or not timedelta(0) <= at - generated <= timedelta(hours=8)
            or not isinstance(rows, list) or len(rows) > NAME_CAP):
        return None
    checked = []
    for row in rows:
        if not isinstance(row, dict) or not LISTING.fullmatch(str(row.get("symbol") or "")):
            return None
        seen = timestamp(row.get("observed_at"))
        kind = row.get("source")
        if not seen or seen > generated or kind not in {"preopen", "after_close"}:
            return None
        day = seen.astimezone(KST).date().isoformat()
        if (kind == "preopen" and day != session) or (kind == "after_close" and not previous <= day <= session):
            return None
        checked.append(dict(symbol=row["symbol"], name=str(row.get("name") or row["symbol"][:6])[:80], source=kind))
    return checked


def fetch(session, previous, at, budget=12):
    """Try only the trusted default-branch workflow; bounded, no scheduler retry loop."""
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not repo or not os.environ.get("GH_TOKEN"):
        return "artifact_access_unavailable", []
    deadline = monotonic() + budget

    def gh(*args):
        return subprocess.check_output(["gh", *args, "--repo", repo],
                                       timeout=max(0.1, deadline - monotonic()), stderr=subprocess.DEVNULL)

    try:
        runs = json.loads(gh("run", "list", "--workflow", "preopen-delivery.yml", "--branch", "main",
                             "--limit", "10", "--json", "databaseId,displayTitle"))
        with TemporaryDirectory() as work:
            for row in runs:
                if (not row.get("displayTitle", "").strip().startswith("Preopening analysis Telegram KRX")
                        or type(row.get("databaseId")) is not int or monotonic() >= deadline):
                    continue
                path = Path(work) / str(row["databaseId"])
                try:
                    gh("run", "download", str(row["databaseId"]), "--name", "kr-watch-handoff", "--dir", str(path))
                    f = path / "kr-watch-handoff.json"
                    if f.stat().st_size > 16_000:
                        continue
                    rows = validated(json.loads(f.read_text(encoding="utf-8")), session, previous, at)
                    if rows is not None:
                        return "preopen_handoff_loaded", rows
                except (OSError, ValueError, subprocess.SubprocessError):
                    continue
    except (OSError, ValueError, subprocess.SubprocessError):
        return "artifact_query_unavailable", []
    return "same_session_handoff_missing", []


def allocate(symbols, rows, protected=(), wave=0):
    """At most three new slots per scan; retain the top ranked and protected names."""
    chosen = list(dict.fromkeys(symbols))
    old = set(chosen)
    watch = {row["symbol"][:6]: row for row in rows}
    locks = set(protected) | set(watch)
    missing = [code for code in watch if code not in old]
    shift = (wave * ((len(missing) + 2) // 3)) % len(missing) if missing else 0
    added = set()
    for code in (missing[shift:] + missing[:shift])[:RESERVE]:
        if len(chosen) >= STREAM_CAP:
            displaced = next((s for s in reversed(chosen[PROTECTED_RANK_HEAD:]) if s not in locks), None)
            if displaced is None:
                break
            chosen.remove(displaced)
        chosen.append(code)
        added.add(code)
    return chosen, {
        code: dict(row, status="already_assigned" if code in old else
                   "reserved_for_recheck" if code in added else "not_assigned")
        for code, row in watch.items()
    }
