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
LEGACY_NAME_CAP = 9  # Five pre-open movers and up to four verified after-close events.
SUPPLY_CAP = 3  # Independent pre-rise observation lane; no trade qualification.
THEME_CAP = 2  # Independently measured peer demand; no additional stream slots.
NAME_CAP = LEGACY_NAME_CAP + SUPPLY_CAP + THEME_CAP
LEAD_SOURCES = {"supply_lead", "supply_lead_quiet", "theme_lead"}
RESERVE = 3
STREAM_CAP = 18
PROTECTED_RANK_HEAD = 12


def timestamp(value):
    try:
        stamp = datetime.fromisoformat(value)
        return stamp if stamp.utcoffset() is not None else None
    except (TypeError, ValueError):
        return None


def supply_lead_rows(report, session, previous, at):
    """Prior-session supply + compressed base: rank for fresh observation, never a buy.

    Retain the existing measured supply threshold and liquidity policy. Unlike the
    momentum screen, this lane does not require a volume spike or aligned averages.
    Prefer absolute verified net buying among stabilized, liquid candidates rather
    than ranking only by buying percentage. No future price or fixed ticker list.
    """
    from candidate_selection import (MIN_AVERAGE_TURNOVER, liquidity_rejection_reason,
                                     observation_liquidity_rejection_reason)
    from nonchart_evidence import MIN_SUPPLY_INTENSITY_PCT
    from research_asset import is_fund
    from supply_flow import number

    watch = report.get("supply_lead_watch") or {}
    observed = timestamp(report.get("supply_lead_watch_at"))
    if (watch.get("market") != "KR" or not observed or observed > at
            or not previous <= observed.astimezone(KST).date().isoformat() <= session):
        return []
    listings = {}
    for row in report.get("results") or ():
        symbol = row.get("symbol") or ""
        if row.get("market") == "KR" and LISTING.fullmatch(symbol):
            listings.setdefault(symbol[:6], []).append(row)
    ranked = []
    for item in watch.get("items") or ():
        if not isinstance(item, dict):
            continue
        symbol = item.get("symbol") or ""
        matches = listings.get(symbol[:6], ())
        if len(matches) != 1 or matches[0]["symbol"] != symbol:
            continue
        row = matches[0]
        v = row.get("indicators") or {}
        base = v.get("swing_base") or {}
        price, support, pivot = (number(x) for x in (v.get("price"), base.get("support"), base.get("pivot")))
        intensity, net = number(item.get("intensity_pct")), number(item.get("net_value"))
        catalyst = item.get("catalyst") or {}
        published = timestamp(catalyst.get("published_at"))
        # An amendment title alone is not evidence of a fresh material increase.
        # It may remain a watch item if independent compression/supply qualifies.
        verified_catalyst = (catalyst.get("kind") in {"contract", "license", "clinical", "buyback"}
                             and "정정" not in str(catalyst.get("title") or "")
                             and published is not None and published <= observed
                             and previous <= published.astimezone(KST).date().isoformat() <= session)
        compressed = (v.get("obv_rising") is True and (number(v.get("relative_strength")) or 0) > 0
                      and base.get("kind") == "compression" and None not in (price, support, pivot)
                      and 0 < support <= price < pivot)
        if (item.get("market") != "KR" or item.get("status") != "qualified"
                or item.get("disclosure_status") != "measured" or item.get("risk")
                or row.get("nonchart_risk") or is_fund(row)
                or item.get("reference_session") != previous or item.get("last_session") != previous
                or item.get("sessions") != 5 or (number(item.get("buy_days")) or 0) < 3
                or intensity is None or intensity < MIN_SUPPLY_INTENSITY_PCT or net is None or net <= 0
                or v.get("data_date") != previous or (number(v.get("average_turnover_20d")) or 0) < MIN_AVERAGE_TURNOVER["KR"]
                or observation_liquidity_rejection_reason(row, "KR")
                or v.get("breakdown") is not False or v.get("overheated") is not False
                or not (compressed or verified_catalyst)):
            continue
        # A prior-day liquidity refusal remains a live refusal; recheck quotes and
        # demand in shadow only when the name was discovered through this route.
        source = "supply_lead_quiet" if liquidity_rejection_reason(row, "KR") else "supply_lead"
        ranked.append((-net, -intensity, symbol, row.get("name") or symbol, source))
    result = []
    for _, _, symbol, name, source in sorted(ranked):
        if any(r["symbol"] == symbol for r in result):
            continue
        result.append(dict(symbol=symbol, name=name, observed_at=observed.isoformat(), source=source))
        if len(result) >= SUPPLY_CAP:
            break
    return result


def theme_lead_rows(report, session, previous, at):
    """Route the existing institution-confirmed theme research to live reassessment."""
    from candidate_selection import liquidity_rejection_reason
    from research_asset import is_fund
    from supply_flow import number

    observed = timestamp(report.get("company_analysis_at"))
    if (not observed or observed > at or
            not previous <= observed.astimezone(KST).date().isoformat() <= session):
        return []
    rows = {}
    for row in report.get("results") or ():
        symbol = row.get("symbol") or ""
        if row.get("market") == "KR" and LISTING.fullmatch(symbol):
            rows.setdefault(symbol[:6], []).append(row)
    ranked = []
    for item in (report.get("theme_research_priority") or {}).get("KR", ()):
        if not isinstance(item, dict):
            continue
        symbol = item.get("symbol") or ""
        matches = rows.get(symbol[:6], ())
        if len(matches) != 1 or matches[0]["symbol"] != symbol:
            continue
        row = matches[0]
        v = row.get("indicators") or {}
        strength = number(v.get("relative_strength"))
        turnover = number(v.get("average_turnover_20d"))
        if (item.get("market") != "KR" or item.get("session") != previous
                or item.get("institutional_buy") is not True or not item.get("buying_peers")
                or (number(item.get("outperformers")) or 0) < 3
                or (number(item.get("turnover_multiple")) or 0) <= 1
                or (number(item.get("market_excess_pct")) or 0) <= 0
                or v.get("data_date") != previous or row.get("nonchart_risk")
                or is_fund(row) or liquidity_rejection_reason(row, "KR")
                or turnover is None or strength is None or strength <= 0
                or v.get("breakdown") is not False or v.get("overheated") is not False):
            continue
        ranked.append((-strength, -turnover, symbol, row.get("name") or symbol))
    result = []
    for _, _, symbol, name in sorted(ranked):
        if any(item["symbol"] == symbol for item in result):
            continue
        result.append(dict(symbol=symbol, name=name, source="theme_lead", observed_at=observed.isoformat()))
        if len(result) >= THEME_CAP:
            break
    return result


def quiet_lead_recheck(gates, *, subscribed=True):
    """Report measured live inputs separately from buying eligibility."""
    if not subscribed:
        return "subscription_failed"
    if not gates.get("complete_bars"):
        return "missing_bars"
    if not gates.get("quote_age_ok"):
        return "stale_quote" if gates.get("spread_ok") is not None else "missing_quote"
    if gates.get("spread_ok") is not True:
        return "wide_spread"
    if not gates.get("same_slot_baseline"):
        return "historical_volume_unverified"
    return "observed"


def supply_lead_lines(snapshot):
    rows = [r for r in (snapshot or {}).get("rows") or () if r.get("source") in LEAD_SOURCES]
    return (["[상승 전 수급 선행 재판정] · 매수 신호 아님"] +
            [f"• {r['name']} ({r['symbol'][:6]}) · "
             + ("업종 동반 기관매수" if r["source"] == "theme_lead" else "외인·기관 선행 수급")
             + ", 장중 가격·수급 재판정 (매수 아님)" for r in rows]) if rows else []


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
    retained = list(rows.values())[:LEGACY_NAME_CAP]
    known = {row["symbol"] for row in retained}
    retained.extend(row for row in supply_lead_rows(report, session, previous, at)
                    if row["symbol"] not in known)
    known = {row["symbol"] for row in retained}
    retained.extend(row for row in theme_lead_rows(report, session, previous, at)
                    if row["symbol"] not in known)
    return dict(session=session, previous=previous, generated_at=at.isoformat(), rows=retained)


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
        if not seen or seen > generated or kind not in {"preopen", "after_close"} | LEAD_SOURCES:
            return None
        day = seen.astimezone(KST).date().isoformat()
        if (kind == "preopen" and day != session) or (kind in {"after_close"} | LEAD_SOURCES and not previous <= day <= session):
            return None
        checked.append(dict(symbol=row["symbol"], name=str(row.get("name") or row["symbol"][:6])[:80], source=kind))
    return checked


def add_local_backup(handoff, base, session, previous, at):
    """Merge a previously downloaded report without remote calls or future observations."""
    if not isinstance(base, dict):
        return list(handoff), False
    generated = timestamp(base.get("generated_at"))
    if not generated or generated > at:
        return list(handoff), False
    backup = validated(compact(base, session, previous, at, include_preopen=False), session, previous, at)
    known = {row["symbol"][:6] for row in handoff}
    return [*handoff, *(row for row in backup or () if row["symbol"][:6] not in known)], bool(backup)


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


# Only compare actual earlier decision artifacts, never an initial/preparation-only file.
# These are decisions, not proof an alert was accepted for a particular symbol.
# Only use prior decisions to order a fresh collection, never to assume a buy/execution.
RETRYABLE = {"missing_bars", "missing_quote", "stale_quote", "historical_volume_unverified",
             "missing_pullback_bars", "subscription_failed", "incomplete_tape"}
WATCH_ARTIFACTS = {
    "KRX": "intraday-replay",
    "KRX-leaders": "intraday-replay-leaders",
    "KRX-afternoon": "intraday-replay-afternoon",
}


def read_progress(snapshot, session, at):
    if not isinstance(snapshot, dict) or snapshot.get("session") != session:
        return None
    decision = timestamp(snapshot.get("decision_at"))
    scheduled = timestamp(snapshot.get("scheduled_at"))
    watch = snapshot.get("watch")
    if (not decision or not scheduled or not scheduled < decision < at
            or decision.astimezone(KST).date().isoformat() != session
            or scheduled.astimezone(KST).date().isoformat() != session
            or not isinstance(watch, dict) or len(watch) > 2 * NAME_CAP):
        return None
    rows = {}
    for code, item in watch.items():
        if not isinstance(item, dict):
            return None
        symbol = str(item.get("symbol") or "")
        status, outcome = item.get("status"), item.get("outcome")
        if (not LISTING.fullmatch(symbol) or symbol[:6] != code
                or status not in ("already_assigned", "reserved_for_recheck", "not_assigned")
                or not isinstance(outcome, str) or not re.fullmatch(r"[a-z0-9_]{1,80}", outcome)):
            return None
        if outcome != "not_evaluated" and status != "not_assigned":
            rows[symbol] = (status, outcome, decision)
            continue
        older = timestamp(item.get("previous_decision_at"))
        prior_status = item.get("previous_assignment")
        prior_outcome = item.get("previous_outcome")
        if (older and older < decision and older.astimezone(KST).date().isoformat() == session
                and prior_status in ("already_assigned", "reserved_for_recheck")
                and isinstance(prior_outcome, str) and prior_outcome != "not_evaluated"
                and re.fullmatch(r"[a-z0-9_]{1,80}", prior_outcome)):
            rows[symbol] = (prior_status, prior_outcome, older)
    return decision, rows


def fetch_progress(session, at, budget=6):
    """Read most recent actual same-day watch decisions from trusted branch only."""
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not repo or not os.environ.get("GH_TOKEN"):
        return None
    deadline = monotonic() + budget

    def gh(*args):
        return subprocess.check_output(["gh", *args, "--repo", repo],
                                       timeout=max(0.1, deadline - monotonic()), stderr=subprocess.DEVNULL)

    completed = []
    try:
        runs = json.loads(gh("run", "list", "--workflow", "kis-intraday.yml", "--branch", "main",
                             "--limit", "14", "--json", "databaseId,displayTitle,createdAt,status"))
        with TemporaryDirectory() as work:
            for row in runs:
                if not isinstance(row, dict):
                    continue
                seen = timestamp(row.get("createdAt"))
                title = str(row.get("displayTitle") or "").split()
                slot = title[2] if title[:2] == ["Korea", "intraday"] and len(title) > 2 else None
                rid = row.get("databaseId")
                if (slot not in WATCH_ARTIFACTS or row.get("status") != "completed"
                        or not seen or seen >= at or seen.astimezone(KST).date().isoformat() != session
                        or type(rid) is not int or str(rid) == os.getenv("GITHUB_RUN_ID")
                        or monotonic() >= deadline):
                    continue
                path = Path(work) / str(rid)
                try:
                    gh("run", "download", str(rid), "--name", WATCH_ARTIFACTS[slot], "--dir", str(path))
                    f = path / "KRX-watch-recheck.json"
                    if f.stat().st_size > 32_000:
                        continue
                    checked = read_progress(json.loads(f.read_text(encoding="utf-8")), session, at)
                    if checked is not None:
                        completed.append(checked)
                except (OSError, ValueError, subprocess.SubprocessError):
                    continue
    except (OSError, TypeError, ValueError, subprocess.SubprocessError):
        return None
    if not completed:
        return None
    accumulated = {}
    for decision, rows in sorted(completed, key=lambda block: block[0]):
        for symbol, row in rows.items():
            if symbol not in accumulated or row[2] > accumulated[symbol][2]:
                accumulated[symbol] = row
    return max(decision for decision, _ in completed), accumulated


def prioritize(rows, progress):
    """Keep all current watch names visible; preferentially recheck pending over completed."""
    if progress is None:
        return rows
    _, prior = progress
    pending = []
    for row in rows:
        item = dict(row)
        status, reason, decision = prior.get(item["symbol"], ("not_assigned", "not_evaluated", None))
        if item["symbol"] in prior:
            item.update(previous_decision_at=decision.isoformat(), previous_outcome=reason)
        item["previous_assignment"] = status
        pending.append(item)
    return sorted(pending, key=lambda row: (
        0 if "previous_outcome" not in row else 1 if row["previous_outcome"] in RETRYABLE else 2,
        row.get("previous_decision_at", ""),
    ))


def allocate(symbols, rows, protected=(), wave=0):
    """At most three new slots per scan; retain the top ranked and protected names."""
    chosen = list(dict.fromkeys(symbols))
    old = set(chosen)
    watch = {row["symbol"][:6]: row for row in rows}
    locks = set(protected) | set(watch)
    missing = [code for code in watch if code not in old]
    shift = (wave * ((len(missing) + 2) // 3)) % len(missing) if missing else 0
    ordered = missing[shift:] + missing[:shift]
    # Guarantee a genuine early-supply observation slot when available without
    # increasing the 18-stream or three replacement budgets. Preserve two slots
    # for the existing watch lanes, and rotate within each via prior outcomes.
    supply = [code for code in ordered if watch[code].get("source") in LEAD_SOURCES]
    legacy = [code for code in ordered if watch[code].get("source") not in LEAD_SOURCES]
    if supply:
        ordered = supply[:1] + legacy[:RESERVE-1] + supply[1:] + legacy[RESERVE-1:]
    added = set()
    for code in ordered[:RESERVE]:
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
