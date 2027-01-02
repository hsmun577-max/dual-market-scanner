"""Private Telegram status for recorded scanner-signal positions, never account holdings."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from datetime import datetime, time, timedelta, timezone
import json
import math
import os
from pathlib import Path
import subprocess
import tempfile
from zoneinfo import ZoneInfo

from exit_watch import INTRADAY_SOURCES, position_key

KR_ZONE = ZoneInfo("Asia/Seoul")
REPO = "hsmun577-max/dual-market-scanner"
RETENTION = timedelta(days=15)
COVERAGE_AGE = timedelta(days=4)
SIGNAL_ASSUMPTION = "signal_limit_not_confirmed_fill"
PREOPEN_NAMES = tuple("preopen-delivery-" + lane for lane in INTRADAY_SOURCES)
STREAM_NAMES = tuple(dict.fromkeys(name for _, names, _ in INTRADAY_SOURCES.values() for name in names))
WORKFLOWS = ("preopen-delivery.yml",) + tuple(dict.fromkeys(workflow for workflow, _, _ in INTRADAY_SOURCES.values()))
ORIGINS = {origin for _, _, origins in INTRADAY_SOURCES.values() for origin in origins}


def positive(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def timestamp(value):
    try:
        clock = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return clock if clock.utcoffset() is not None else None
    except (ValueError, TypeError):
        return None


def merged_positions(states, at):
    """Tombstones and definite exits win even if older artifacts still show an entry."""
    positions, closed = {}, set()
    for state in states:
        closed.update((state.get("sent_exits") or {}).keys())
        for row in state.get("evaluated") or ():
            if (isinstance(row, dict) and row.get("status") == "exited"
                    and not row.get("provisional")
                    and row.get("entry_assumption") == SIGNAL_ASSUMPTION):
                closed.add(position_key(row))
        for row in state.get("positions") or ():
            if (not isinstance(row, dict) or row.get("entry_assumption") != SIGNAL_ASSUMPTION
                    or row.get("market") not in {"KR", "US"} or not positive(row.get("entry"))):
                continue
            entered = timestamp(row.get("entry_at"))
            key = position_key(row)
            if not key or entered is None or not at - RETENTION <= entered <= at:
                continue
            if row.get("status") == "exited":
                if not row.get("provisional"):
                    closed.add(key)
                continue
            if key not in positions or entered < positions[key][0]:
                positions[key] = entered, row
    return [row for _, row in sorted(
        (pair for key, pair in positions.items() if key not in closed),
        key=lambda pair: pair[0], reverse=True)]


def _json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _artifacts(name, at, runner):
    try:
        run = runner(["gh", "api", f"repos/{REPO}/actions/artifacts?name={name}&per_page=25"],
                     capture_output=True, text=True, timeout=8)
        if run.returncode != 0:
            return None
        listing = json.loads(run.stdout)
        current = []
        for item in listing["artifacts"]:
            created = timestamp(item.get("created_at"))
            run_info = item.get("workflow_run") or {}
            run_id = run_info.get("id")
            if (item.get("name") == name and not item.get("expired") and run_id
                    and run_info.get("head_branch") == "main"
                    and created is not None and at - RETENTION <= created <= at):
                current.append((created, run_id, name))
        return sorted(current, reverse=True)
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        return None


def _read_artifact(artifact, runner):
    _, run_id, name = artifact
    with tempfile.TemporaryDirectory(prefix="scanner-held-") as directory:
        try:
            got = runner(["gh", "run", "download", str(run_id), "-R", REPO, "-n", name,
                          "-D", directory], capture_output=True, text=True, timeout=9)
            if got.returncode != 0:
                return None
            folder = Path(directory)
            states, observed = [], set()
            if name in PREOPEN_NAMES:
                path = next(folder.rglob("preopen-analysis.json"), None)
                if path:
                    report = _json(path)
                    state = report.get("exit_watch_state")
                    if isinstance(state, dict):
                        states.append(dict(state, evaluated=report.get("exit_watch_evaluated", [])))
                        observed.add(name)
            else:
                for origin in ORIGINS:
                    path = next(folder.rglob(f"{origin}-intraday-entry-watch.json"), None)
                    if path:
                        states.append(_json(path))
                    if path or next(folder.rglob(f"{origin}-delivery.json"), None):
                        observed.add(origin)
            return states, observed
        except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
            return None


def _unfinished(workflow, runner):
    try:
        run = runner(["gh", "run", "list", "-R", REPO, "--workflow", workflow,
                      "--branch", "main", "--limit", "4", "--json", "status,conclusion,createdAt"],
                     capture_output=True, text=True, timeout=8)
        if run.returncode != 0:
            return None
        records = json.loads(run.stdout)
        if not isinstance(records, list):
            return None
        return [when for record in records
                if (record.get("status") != "completed" or record.get("conclusion") == "failure")
                and (when := timestamp(record.get("createdAt"))) is not None]
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        return None


def load_states(at, runner=subprocess.run):
    """Read finalized snapshots plus any newer completed run artifacts."""
    states, recent, known, missing = [], [], set(), False
    snapshots, stream_known = {}, set()
    with ThreadPoolExecutor(max_workers=8) as executor:
        names = PREOPEN_NAMES + STREAM_NAMES
        metadata = {n: executor.submit(_artifacts, n, at, runner) for n in names}
        attempts = {n: executor.submit(_unfinished, n, runner) for n in WORKFLOWS}
        found = {n: job.result() for n, job in metadata.items()}
        preopen = [a for n in PREOPEN_NAMES for a in (found[n] or ())[:2]]
        for artifact, result in zip(preopen, executor.map(lambda a: _read_artifact(a, runner), preopen)):
            if not result or not result[1]:
                continue
            observed, _, name = artifact
            # Only the newest readable snapshot in each stream owns its current state.
            if name in snapshots:
                continue
            snapshots[name] = observed
            states.extend(result[0])
            recent.append(observed)
            if at - observed <= COVERAGE_AGE:
                known.add(name)
        cutoff = min(snapshots.values(), default=at - RETENTION)
        # Allow a margin for uploads and early entry files dated before a preopen state.
        cutoff = max(at - RETENTION, cutoff - timedelta(days=2))
        streams = [a for name in STREAM_NAMES for a in (found[name] or ()) if a[0] >= cutoff]
        if len(streams) > 24:
            missing = True
        streams = sorted(streams, reverse=True)[:24]
        for artifact, result in zip(streams, executor.map(lambda a: _read_artifact(a, runner), streams)):
            if result is None:
                missing = True
                continue
            if result[1]:
                recent.append(artifact[0])
                states.extend(row for row in result[0] if isinstance(row, dict))
                if at - artifact[0] <= COVERAGE_AGE:
                    stream_known.update(result[1])
        latest = max(recent, default=at - COVERAGE_AGE)
        attempt_status = [job.result() for job in attempts.values()]
        awaiting = any(value is None or any(when > latest for when in value)
                       for value in attempt_status)
    fully_covered = (set(PREOPEN_NAMES) <= known and ORIGINS <= stream_known
                     and not missing and not awaiting
                     and all(found[name] is not None for name in names))
    return states, max(recent, default=None), fully_covered


NXT_AFTER_HOURS = (time(15, 40), time(20, 0))


def nxt_after_hours(market, at):
    """Whether NXT's after-market (15:40–20:00 KST) is trading on a KRX session day."""
    local = at.astimezone(KR_ZONE)
    if market != "KR" or not NXT_AFTER_HOURS[0] <= local.time() < NXT_AFTER_HOURS[1]:
        return False
    from exchange_calendars import get_calendar
    return bool(get_calendar("XKRX").is_session(local.date().isoformat()))


def nxt_quote(symbol, at, client):
    """The NXT after-market last trade with a real two-sided book, or None.

    Only names listed on NXT trade there; any other name has no NXT book and keeps the
    KRX close.
    """
    import rest_fallback
    try:
        quote = rest_fallback.domestic_quote(client, symbol.split(".")[0], market="NXT")
    except Exception:
        return None
    value = positive((quote or {}).get("price"))
    if value is None:
        return None
    return value, f"{at.astimezone(KR_ZONE):%m/%d %H:%M} NXT 애프터장", at


def quote_for(market, symbol, at, client=None):
    from live_quote import fetch, session_state
    if session_state(market, at) == "open" and client is not None:
        tick = fetch(market, symbol, at, client=client)
        value = positive(tick.get("price")) if tick.get("status") == "observed" else None
        if value is not None:
            return value, f"{at.astimezone(KR_ZONE):%m/%d %H:%M} 장중 조회", at
    if client is not None and nxt_after_hours(market, at):
        after = nxt_quote(symbol, at, client)
        if after is not None:
            return after

    # Without a verified current quote, use only the most recent completed close.
    # A suspended name or a stale data provider is not advertised as current.
    from scanner import completed_daily_prices, last_completed_session, yf_download
    data = yf_download(symbol, period="10d", interval="1d", auto_adjust=False,
                       group_by="ticker", multi_level_index=True, progress=False,
                       threads=False, timeout=6)
    if data is None or data.empty:
        return None
    session = last_completed_session(market, at)
    data = completed_daily_prices(data[symbol], market, through=session)
    if data.empty or data.index[-1].date() != session:
        return None
    value = positive(data["Close"].iloc[-1])
    if value is None:
        return None
    from exchange_calendars import get_calendar
    close = get_calendar("XKRX" if market == "KR" else "XNYS").session_close(
        session.isoformat()).to_pydatetime()
    # During the session a close is not today's price: say the live read failed.
    missed = " · 현재가 조회 실패" if session_state(market, at) == "open" else ""
    return value, f"{session:%m/%d} 종가{missed}", close


def quotes_for(rows, at):
    from live_quote import _client, session_state
    client = None
    if any(session_state(row["market"], at) == "open" or nxt_after_hours(row["market"], at)
           for row in rows):
        client, _ = _client()

    def worker(row):
        try:
            return quote_for(row["market"], row["symbol"], at, client=client)
        except Exception:
            # The existing symbol subprocess timeout still caps the entire lookup.
            return None

    with ThreadPoolExecutor(max_workers=5) as pool:
        return list(pool.map(worker, rows))


def manual_lines(market, at, compact):
    """The user's own registered holdings; never fails the scanner part of the reply."""
    try:
        from manual_holdings import market_lines
        return market_lines(market, at, compact=compact)
    except Exception as exc:
        print(f"Manual holdings unavailable ({type(exc).__name__})", flush=True)
        return ["직접 등록한 보유 종목을 읽지 못했어요."]


def reply(at, load=load_states, lookup=quotes_for, manual=None):
    own = (manual or manual_lines)(None, at, False)
    scanner = scanner_reply(at, load, lookup)
    return "\n\n".join([*(["\n".join(own)] if own else []), scanner])


def scanner_reply(at, load=load_states, lookup=quotes_for):
    states, newest, complete = load(at)
    if newest is None:
        return "스캐너 보유 기록을 확인할 수 없어요. 실제 보유 여부를 뜻하지 않아요."
    rows = merged_positions(states, at)
    stamp = newest.astimezone(KR_ZONE).strftime("%m/%d %H:%M")
    from market_labels import MIXED_BADGE, badge, tag
    markets = [name for name in ("KR", "US") if any(row.get("market") == name for row in rows)]
    mixed = len(markets) > 1
    head = badge(markets[0]) if len(markets) == 1 else MIXED_BADGE if mixed else ""
    lines = [((head + " · ") if head else "") + f"스캐너 보유 감시 {len(rows)}건 · 저장 기록 {stamp} (한국시간)",
             "매수 신호 기준 가정 · 실제 체결 미확인 · 진행 중 알림 미반영"]
    if not complete:
        lines.append("일부 감시 기록을 확인하지 못했어요.")
    if not rows:
        return "\n".join([*lines, "확인된 보유 감시 종목이 없어요."])
    prices = lookup(rows, at)
    shown_return = False
    for row, tick in zip(rows, prices, strict=True):
        us = row["market"] == "US"
        prefix = (tag(row["market"]) + " ") if mixed and tag(row["market"]) else ""
        def fmt(value):
            if value is None:
                return "미확인"
            return f"${value:,.2f}" if us else f"{value:,.0f}원"

        contract = row.get("exit_contract") or {}
        entry = positive(row["entry"])
        stop_rate = positive(contract.get("stop_pct", row.get("stop_pct")))
        target_rate = positive(contract.get("take_profit_pct", row.get("take_profit_pct")))
        expiry = contract.get("hold_sessions", row.get("hold_sessions"))
        code = row["symbol"] if us else row["symbol"].split(".")[0]
        entered = timestamp(row.get("entry_at"))
        lines += ["", f"• {prefix}{row.get('name') or code} ({code}) · {entered.astimezone(KR_ZONE):%m/%d}",
                  f"  매수가(신호) {fmt(entry)}"]
        if contract.get("mode") == "time_only":
            lines.append(f"  목표·고정 손절 없음 · {expiry or '미확인'}거래일 기준")
        else:
            lines.append(f"  목표 {fmt(entry * (1 + target_rate) if target_rate else None)}"
                         f" · 손절 {fmt(entry * (1 - stop_rate) if stop_rate and stop_rate < 1 else None)}")
        lines.append("  매도가 없음 (저장된 매도 신호 없음)")
        if tick and positive(tick[0]) and entered <= tick[2] <= at:
            gain = (tick[0] / entry - 1) * 100
            lines.append(f"  {fmt(tick[0])} ({tick[1]}) · 가정 수익률 {gain:+.2f}%")
            shown_return = True
        else:
            lines.append("  진입 후 시세·수익률 미확인")
    if shown_return:
        lines.extend(["", "수수료·세금·환율 미반영."])
    return "\n".join(lines)


if __name__ == "__main__":
    with open(os.devnull, "w", encoding="utf-8") as diagnostics, redirect_stdout(diagnostics):
        result = reply(datetime.now(timezone.utc))
    print(json.dumps(result, ensure_ascii=False))


def compact_report_rows(market, at, load=load_states, manual=None):
    """The user's registered holdings first, then saved scanner signals."""
    own = (manual or manual_lines)(market, at, True)
    return [*own, *scanner_report_rows(market, at, load)]


def scanner_report_rows(market, at, load=load_states):
    """Read saved scanner signals only; ongoing actions and fills are not inferred."""
    from exit_watch import format_block
    try:
        states, observed, complete = load(at)
    except (OSError,RuntimeError,ValueError,TypeError):
        return []
    if not observed:
        return []
    rows = [r for r in merged_positions(states,at) if r["market"]==market]
    prior_exits = {}
    for state in states:
        for row in state.get("evaluated") or ():
            when = timestamp(row.get("exit_at"))
            if (row.get("entry_assumption")==SIGNAL_ASSUMPTION and row.get("status")=="exited"
                    and not row.get("provisional") and row.get("market")==market
                    and when is not None and when<=at
                    and when.astimezone(KR_ZONE).date()==at.astimezone(KR_ZONE).date()):
                prior_exits[position_key(row)] = row
    lines = [f"저장 기록 {observed.astimezone(KR_ZONE):%m/%d %H:%M} · 실제 체결 아님"]
    if not complete:
        lines.append("일부 감시 기록 미확인")
    for row in rows[:5]:
        code = row["symbol"].split(".")[0] if market=="KR" else row["symbol"]
        price = f"${row['entry']:,.2f}" if market=="US" else f"{row['entry']:,.0f}원"
        lines.append(f"• {row.get('name') or code} ({code}) · 보유 감시 · 신호가 {price}")
    if len(rows)>5:
        lines.append(f"외 {len(rows)-5}종목")
    if not rows:
        lines.append("확인된 보유 감시 없음")
    exits = format_block(list(prior_exits.values()),at)
    if exits:
        lines.extend(exits[1:-1])
    else:
        lines.append("오늘 확인된 매도 신호 없음")
    return lines
