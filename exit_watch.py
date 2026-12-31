"""보유·매도 감시: 계획이 나간 뒤 다음 세션들에서 +6% · 트레일링 · −2/−3% 손절을 본다.

왜 필요한가: 장중 신호 뒤 30분(`kis_intraday.collect(followup_minutes=30)`)만 감시하고,
5거래일 보유 규칙의 익절·트레일링·손절을 **다음 날 이후에** 보는 코드가 없었다. 장전
조건부 계획(07:50·08:50)은 매도 감시에 아예 들어가지 않아, "샀다면 언제 팔라"는 알림이
나가지 않았다(2026-11-26 전수점검 6항).

무엇을 할 수 있고 무엇을 못 하는가:

* 할 수 있는 것 — 계획의 진입 지정가를 기준으로, 계획 세션 이후 일봉의 고가·저가·종가·거래량을
  사용자의 매도 규칙(`exit_policy`)에 그대로 넣어 목표·손절·트레일링·5거래일 만기 중 어느 것이
  먼저 닿았는지 계산한다.
* 못 하는 것 — 이 저장소는 계좌를 읽지 않으므로 **실제 체결 여부를 모른다**. 그래서 모든 줄은
  "계획 지정가에 샀다면"의 가정 위에서 계산하고, 그 가정을 메시지 머리줄에 밝힌다. 체결되지
  않은 계획이 섞여 있을 수 있고, 부분 체결·추가 매수도 반영할 수 없다.

일봉으로 계산하므로 트레일링의 '단기 급등' 판정 창은 한 세션으로 넓힌다(장중 30분 창은
분봉이 있어야 한다). 그 사실도 결과에 `surge_window_source`로 남긴다.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timedelta
from functools import lru_cache
import json
import math
import os
from pathlib import Path
import subprocess
import tempfile
from zoneinfo import ZoneInfo

from exit_policy import FUND_STOP_PCT, ExitTracker, exit_policy_for, exit_contract_for
from rebound_track import TRACKS as REBOUND_STRATEGIES
import today_buy

KST = ZoneInfo("Asia/Seoul")
NY = ZoneInfo("America/New_York")
# 사용자의 보유 기간: 다섯 거래일이 지나면 목표·손절에 닿지 않았어도 그날 종가로 정리한다.
HOLD_SESSIONS = 5
# 일봉 감시에서 '단기 급등' 창: 한 세션 안의 급등을 그 세션 종가에서 판정한다.
DAILY_SURGE_WINDOW = timedelta(hours=8)
HEADING = "[보유·매도 감시] · 체결 미확인 · 계획 진입가 가정"
FOOTNOTE = "※ 계좌 체결을 읽지 않으므로 계획 지정가에 샀다고 가정한 계산입니다. 실제 체결가·수량과 다를 수 있습니다."
EXIT_REASON_LABELS = {
    "take_profit": "목표 +6% 도달",
    "surge_trailing_exit": "급등 후 거래량 급감·고점 이탈",
    "trailing_floor_breached": "트레일링 바닥(+6%) 아래로",
    "stop_loss": "손절 도달",
    "hold_period_end": "보유기간 만기",
}


def _number(value):
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _day(value):
    """'2026-11-25' 또는 날짜 객체 → date. 모르는 값은 None."""
    if value is None:
        return None
    if hasattr(value, "date") and not isinstance(value, str):
        return value.date() if hasattr(value, "hour") else value
    text = str(value)[:10]
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError:
        return None


def positions_from_report(report, market=None):
    """분석 보고서의 조건부 계획을 보유 감시 대상으로 바꾼다.

    진입은 계획이 가리키는 세션의 지정가(`entry_limit`)이고, 그 가격에 샀다는 것은 가정이다.
    반등 모의계획은 제외한다. 만기 세션은 진입 세션부터 다섯 거래일이다.
    """
    report = report or {}
    positions = []
    entry_session = _day(report.get("preopen_session"))
    for row in report.get("results") or []:
        plan = (row or {}).get("preopen_signal") or {}
        if (plan.get("status") != "conditional_buy" or plan.get("track") == "rebound"
                or plan.get("strategy") in REBOUND_STRATEGIES):
            continue
        if market and row.get("market") != market:
            continue
        entry = _number(plan.get("entry_limit")) or _number(plan.get("flat_open_entry_limit"))
        if entry is None or entry <= 0:
            continue
        session = _day(plan.get("expires_session")) or entry_session
        if session is None:
            continue
        policy = exit_policy_for(row)
        contract = exit_contract_for(row, plan)
        positions.append(dict(
            symbol=row.get("symbol"), name=row.get("name") or row.get("symbol"),
            market=row.get("market") or market or "KR", strategy=plan.get("strategy"),
            entry=entry, entry_session=session.isoformat(),
            reference_date=plan.get("reference_date"),
            asset_class="fund" if policy.stop_pct == FUND_STOP_PCT else "stock",
            stop_pct=contract['stop_pct'], take_profit_pct=contract['take_profit_pct'],
            hold_sessions=contract['hold_sessions'], exit_contract=contract,
            entry_assumption="plan_limit_not_confirmed_fill"))
    return positions


def _policy_for(position):
    """그 종목의 매도 규칙 + 일봉 판정용 급등 창."""
    base = exit_policy_for({"asset_type": "etf" if position.get("asset_class") == "fund" else "stock"})
    try:
        from dataclasses import replace
        if position.get("strategy") == "prebreak_starter":
            from exit_policy import starter_exit_policy
            contract = position.get("exit_contract") or {}
            custom = starter_exit_policy(position.get("entry"),contract.get("stop_price"),
                                         contract.get("target_price"))
            if custom is not None:
                base = custom
        return replace(base, surge_window=DAILY_SURGE_WINDOW)
    except (TypeError, ValueError):
        return base


def _baseline_volume(frame, entry_session):
    """진입 세션 직전 20세션 평균 거래량(급등 판정의 기준)."""
    sessions = []
    for stamp, row in frame.iterrows():
        day = _day(stamp)
        volume = _number(row.get("Volume"))
        if day is not None and volume is not None and day < entry_session:
            sessions.append((day, volume))
    sessions.sort()
    sample = [volume for _, volume in sessions[-20:]]
    return sum(sample) / len(sample) if sample else None


@lru_cache(maxsize=512)
def regular_session_bounds(market, day):
    """Exact exchange-local session, including early closes and holidays."""
    if market not in {"KR", "US"}:
        return None
    import exchange_calendars as calendars
    cal = calendars.get_calendar("XKRX" if market == "KR" else "XNYS")
    zone = KST if market == "KR" else NY
    try:
        if cal.is_session(day.isoformat()):
            # KRX 2026-11-05 notice: CSAT equities/ETFs open and close one hour later.
            # The XKRX library still supplies the ordinary clock for this session.
            if market == "KR" and day.isoformat() == "2026-11-19":
                return (datetime.combine(day, time(10), zone),
                        datetime.combine(day, time(16, 30), zone))
            return (cal.session_open(day.isoformat()).to_pydatetime().astimezone(zone),
                    cal.session_close(day.isoformat()).to_pydatetime().astimezone(zone))
    except ValueError:
        # An out-of-range date does not prove a completed bar.
        pass
    return None


def evaluate_position(position, frame, now=None):
    """계획 세션 이후 일봉으로 지금 상태(보유/청산)를 낸다.

    OHLC의 손절·목표 도달을 반영한다. 동시 도달은 손절 우선이며 시가 갭은 시가로
    평가한다. 일봉만으로 급등 후 트레일링 전환을 소급하지 않는다. 반등은 고정
    손절·목표 없이 계획의 보유기간을 적용한다. 실제 체결 확인은 아니다.
    """
    now = now or datetime.now(KST)
    entry_session = _day(position.get("entry_session"))
    policy = _policy_for(position)
    time_only = (position.get('exit_contract') or {}).get('mode') == 'time_only'
    hold_sessions = (position.get('exit_contract') or {}).get('hold_sessions', HOLD_SESSIONS)
    zone = KST if str(position.get("market")) == "KR" else NY
    result = dict(symbol=position.get("symbol"), name=position.get("name"),
                  market=position.get("market"), strategy=position.get("strategy"),
                  entry=position.get("entry"), entry_session=position.get("entry_session"),
                  stop_pct=policy.stop_pct, take_profit_pct=policy.take_profit_pct,
                  stop_price=round(position["entry"] * (1 - policy.stop_pct), 4),
                  target_price=round(position["entry"] * (1 + policy.take_profit_pct), 4),
                  status="awaiting_session", sessions_held=0,
                  surge_window_source="one_daily_session",
                  entry_assumption=position.get("entry_assumption"))
    result.update(hold_sessions=hold_sessions, exit_mode='time_only' if time_only else 'instrument_policy',
                  price_basis='daily_ohlc_assumption', intrabar_sequence_verified=False)
    if time_only:
        result.update(stop_pct=None, take_profit_pct=None, stop_price=None, target_price=None)
    if now.utcoffset() is None or entry_session is None or frame is None or getattr(frame, "empty", True):
        return result
    bars = []
    for stamp, row in frame.iterrows():
        day = _day(stamp)
        if day is None or day < entry_session or day > now.astimezone(zone).date():
            continue
        bounds = regular_session_bounds(position.get("market"), day)
        if bounds is None or now < bounds[0]:
            continue
        opens, closes = bounds
        closing = _number(row.get("Close"))
        if closing is None or closing <= 0:
            continue
        if day == entry_session and position.get("entry_at"):
            # Entry was after (or near) the opening bell. Today's daily extremes/volume
            # can predate it; retain only the session's closing observation, once closed.
            if closes <= now:
                bars.append((day, opens, closes, closing, None, None, None, None))
        else:
            bars.append((day, opens, closes, closing, _number(row.get("High")), _number(row.get("Low")),
                         _number(row.get("Volume")), _number(row.get('Open'))))
    bars.sort(key=lambda item: item[0])
    if not bars:
        return result
    entry_at = datetime.fromisoformat(position["entry_at"]) if position.get("entry_at") else None
    tracker = ExitTracker(position["entry"], policy,
                          entry_at=entry_at or bars[0][1],
                          baseline_volume=_baseline_volume(frame, entry_session))
    decision = None
    held = 0
    for index, (day, _, closes, closing, high, low, volume, opening) in enumerate(bars, 1):
        at = min(closes, now)
        incomplete = now < closes
        if time_only:
            decision = dict(action='hold', reason='time_hold', mode='time_only', at=at.isoformat())
        else:
            if day == entry_session and entry_at:
                decision = tracker.observe(at, closing)
            else:
                decision = tracker.observe_bar(at, closing, open=opening, volume=volume, high=high, low=low)
        held = index
        if decision["action"] == "exit":
            break
        if index >= hold_sessions and not incomplete:
            # 만기: 목표에도 손절에도 닿지 않은 채 5거래일이 지나면 그 종가로 정리한다.
            decision = dict(decision, action="exit", reason="hold_period_end",
                            exit_price=closing, price=closing, at=at.isoformat(),
                            mode=decision.get("mode"), hold_rule_sessions=hold_sessions)
            break
    last = bars[-1]
    result.update(sessions_held=held, current_price=last[3],
                  current_return_pct=round((last[3] / position["entry"] - 1) * 100, 2))
    if decision is None:
        return result
    result["mode"] = decision.get("mode")
    result['bar_path_assumption'] = decision.get('bar_path_assumption')
    if decision["action"] == "exit":
        price = _number(decision.get("exit_price")) or last[3]
        result.update(status="exited", exit_reason=decision.get("reason"),
                      exit_at=decision.get("at"), exit_price=price,
                      exit_return_pct=round((price / position["entry"] - 1) * 100, 2),
                      sessions_held=held)
        # 마지막 봉이 아직 끝나지 않은 오늘 봉이면 그 청산은 잠정이다(장중에 다시 오를 수 있다).
        if incomplete:
            result.update(provisional=True, exit_at=now.isoformat())
    else:
        result.update(status="open")
    return result


def _price_text(value, market):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return ""
    suffix = "$" if str(market) == "US" else "원"
    return f"{suffix}{value:,.2f}" if str(market) == "US" else f"{value:,.0f}원"


def position_key(row):
    """A particular assumed entry, not just a symbol that can be entered again."""
    day = _day(row.get("entry_session"))
    if not (day and row.get("symbol")):
        return ""
    return ":".join((str(row.get("market") or ""), str(row["symbol"]), day.isoformat()))


def tracked_positions(report, market=None):
    """Carry open assumptions forward and add plans from the latest delivered analysis."""
    report = report or {}
    previous = report.get("exit_watch_state") or {}
    older = [row for row in previous.get("positions", []) if isinstance(row, dict)
             and (not market or row.get("market") == market)]
    current = positions_from_report(report, market) if previous.get("plan_delivered", True) else []
    if "shown_plan_symbols" in previous:
        shown = set(previous["shown_plan_symbols"] or [])
        current = [row for row in current if row.get("symbol") in shown]
    combined = {position_key(row): row for row in [*older, *current] if position_key(row)}
    # A confirmed intraday signal takes precedence over a conditional plan.
    for row in older:
        if row.get("entry_at") and position_key(row):
            combined[position_key(row)] = row
    return combined


def exit_state(prior, market, rows, now=None):
    """Only discard an exited assumption after its explicit notice is accepted."""
    now = now or datetime.now(KST)
    old = (prior or {}).get("exit_watch_state") or {}
    sent = {}
    for key, value in (old.get("sent_exits") or {}).items():
        day = _day(value)
        if day is not None and (now.date() - day).days <= 15:
            sent[key] = value
    by_key = tracked_positions(prior, market)
    kept = [by_key[key] for row in rows if (key := position_key(row)) in by_key and key not in sent]
    seen = {}
    for key, value in (old.get("intraday_seen") or {}).items():
        day = _day(value)
        if day is not None and (now.date() - day).days <= 15:
            seen[key] = value
    return {"positions": kept, "sent_exits": sent, "plan_delivered": False, "intraday_seen": seen}


def confirm_exit_notices(state, rows, at=None):
    """Called only after Telegram acknowledges the message containing the exit block."""
    at = at or datetime.now(KST)
    confirmed = {position_key(row) for row in rows
                 if row.get("status") == "exited" and not row.get("provisional")}
    confirmed.discard("")
    state["sent_exits"].update(dict.fromkeys(confirmed, at.date().isoformat()))
    state["positions"] = [row for row in state["positions"] if position_key(row) not in confirmed]


def brief_rows(rows):
    from telegram_holdings import SIGNAL_ASSUMPTION
    return [row for row in rows if row.get("entry_assumption") == SIGNAL_ASSUMPTION
            and not row.get("provisional")]


def exit_notice_lines(row, prefix=""):
    market = row.get("market")
    code = today_buy.code_for(row.get("symbol"), market)
    reason = EXIT_REASON_LABELS.get(row.get("exit_reason"), "매도 조건 충족")
    when = str(row.get("exit_at") or "")[:10][5:].replace("-", "/")
    price = _price_text(row.get("exit_price"), market)
    gain = row.get("exit_return_pct")
    gain_text = f" · 가정 수익률 {gain:+.1f}%" if isinstance(gain, (int, float)) else ""
    state = " · 장중 잠정" if row.get("provisional") else ""
    return (f"• {prefix}{row.get('name') or code} ({code}) · {reason}{state}",
            f"  청산 기준 {price or '미확인'} ({when or '시각 미확인'}){gain_text}")


def accepted_brief_exit_keys(rows, accepted_parts):
    # Match both lines, including when an accepted Telegram part ended between them.
    # The "today" badge is optional and does not change the row identity.
    lines = [line.replace("• " + today_buy.BADGE + " ", "• ", 1)
             for part in accepted_parts for line in part.splitlines()]
    pairs = set(zip(lines, lines[1:]))
    matches = {}
    for row in brief_rows(rows):
        key = position_key(row)
        if key and row.get("status") == "exited":
            matches.setdefault(exit_notice_lines(row), set()).add(key)
    return sorted(next(iter(keys)) for pair, keys in matches.items()
                  if len(keys) == 1 and pair in pairs)


def format_block(rows, at=None, limit=5):
    """Never use the optional holding-list limit to hide a sell signal.

    첫 줄은 시장 배지다. 한 시장만이면 `🇰🇷 국장`·`🇺🇸 미국장`을 붙이고, 두 시장이
    섞이면 맨 위는 `🇰🇷 국장 · 🇺🇸 미국장`에 더해 종목 줄마다 국기 태그와 시장별
    구분 머리를 붙인다(2026-12-31).
    """
    from market_labels import MIXED_BADGE, badge, section, tag
    rows = [row for row in (rows or []) if row]
    if not rows:
        return []
    at = at or datetime.now(KST)
    markets = [name for name in ("KR", "US")
               if any(isinstance(row, dict) and row.get("market") == name for row in rows)]
    mixed = len(markets) > 1
    head = badge(markets[0]) if len(markets) == 1 else MIXED_BADGE if mixed else ""
    prefix_of = (lambda row: (tag(row.get("market")) + " ") if mixed and tag(row.get("market")) else "")

    def grouped(sequence):
        """시장이 섞였으면 시장별 섹션 머리와 국기 태그를 붙여 한 목록씩 보여 준다."""
        if not mixed:
            return list(sequence)
        out = []
        for name in markets:
            part = [row for row in sequence if row.get("market") == name]
            if part:
                out.append(section(name))
                out.extend(part)
        return out

    exits = sorted((row for row in rows if row.get("status") == "exited"),
                   key=lambda row: (bool(row.get("provisional")), str(row.get("exit_at") or ""),
                                    str(row.get("symbol") or "")))
    positions = [row for row in rows if row.get("status") != "exited"]
    shown = sorted(positions, key=lambda row: (not today_buy.is_today_position(row, at),
                   row.get("status") != "open", -(row.get("current_return_pct") or 0)))[:limit]
    today_entries = today_buy.position_entries([*exits, *shown], at)
    lines = [(f"{head} · {HEADING}" if head else HEADING) + f" · {at.astimezone(KST):%m/%d %H:%M} 한국시간"]
    if exits:
        lines.append(f"🔴 매도 신호 {len(exits)}건 · 체결 미확인")
        for row in grouped(exits):
            if isinstance(row, str):
                lines.append(row)
            else:
                lines.extend(exit_notice_lines(row, prefix_of(row)))
    if shown:
        summary = today_buy.summary_line(today_entries)
        if summary:
            lines.append(summary)
        for row in grouped(shown):
            if isinstance(row, str):
                lines.append(row)
                continue
            market = row.get("market")
            prefix = prefix_of(row)
            code = today_buy.code_for(row.get("symbol"), market)
            name = row.get("name") or code
            if row.get("status") == "open":
                current = _price_text(row.get("current_price"), market)
                if row.get('exit_mode') == 'time_only':
                    detail = f"{row.get('sessions_held')}/{row.get('hold_sessions', HOLD_SESSIONS)}거래일"
                else:
                    detail = (f"목표 {_price_text(row.get('target_price'), market)} · "
                              f"손절 {_price_text(row.get('stop_price'), market)}")
                lines.extend([f"• {prefix}{name} ({code}) · 보유 감시 {current}", f"  {detail}"])
            else:
                lines.append(f"• {prefix}{name} ({code}) · 시세 미확인 · 매도 판정 보류")
    if len(positions) > limit:
        lines.append(f"   외 {len(positions) - limit}건")
    lines.append(FOOTNOTE)
    return today_buy.mark_lines(lines, today_entries)


def watch(report, market=None, now=None, downloader=None, limit=5, max_age_days=5):
    """보고서 한 부를 받아 매도 감시 줄과 계산 결과를 돌려준다.

    오래된 계획은 싣지 않는다: 진입 세션은 15일, 청산 기록은 `max_age_days`일까지.
    """
    sent = ((report or {}).get("exit_watch_state") or {}).get("sent_exits") or {}
    positions = [row for key, row in tracked_positions(report, market).items() if key not in sent]
    if not positions:
        return [], []
    now = now or datetime.now(KST)
    today = now.date()
    positions = [position for position in positions
                 if _day(position["entry_session"])
                 and (today - _day(position["entry_session"])).days <= 15]
    if not positions:
        return [], []
    symbols = list(dict.fromkeys(position["symbol"] for position in positions))
    frame_by_symbol = {}
    try:
        if downloader is not None:
            prices = downloader(symbols, market or positions[0]["market"])
        else:
            from scanner import yf_download
            prices = yf_download(symbols, period="2mo", interval="1d", auto_adjust=False,
                                 group_by="ticker", progress=False, threads=6, timeout=12,
                                 multi_level_index=True)
        for symbol in symbols:
            try:
                frame = prices[symbol]
            except (KeyError, IndexError, TypeError):
                continue
            if frame is not None and not getattr(frame, "empty", True):
                frame_by_symbol[symbol] = frame
    except Exception as exc:  # 시세 실패가 알림을 막지 않는다
        print(f"exit watch prices unavailable ({type(exc).__name__})")
    rows = [evaluate_position(position, frame_by_symbol.get(position["symbol"]), now)
            for position in positions]
    recent = []
    managed = "exit_watch_state" in (report or {})
    for row in rows:
        if row.get("status") == "exited":
            exited = _day(row.get("exit_at"))
            if not managed and exited is not None and (today - exited).days > max_age_days:
                continue
        recent.append(row)
    return format_block(recent, now, limit), recent


def previous_analysis(market, workflow="preopen-delivery.yml", runner=None, limit=10):
    """직전 성공 실행의 `preopen-analysis.json`을 gh로 내려받아 읽는다.

    이 저장소는 실행 사이 상태를 깃에 커밋하지 않고 산출물(artifact)로만 넘기므로
    (`composite-signal-check`도 같은 방식), 직전 계획은 그 산출물에서 읽는다.
    찾지 못하면 None을 돌려주고 호출부는 매도 감시를 생략한다(알림을 막지 않는다).
    """
    runner = runner or subprocess.run
    name = f"preopen-delivery-{market}"
    try:
        listing = runner(
            ["gh", "run", "list", "--workflow", workflow, "--status", "success",
             "--limit", str(limit), "--json", "databaseId,createdAt"],
            capture_output=True, text=True, timeout=60)
        runs = json.loads(getattr(listing, "stdout", "") or "[]")
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        print(f"exit watch artifact listing unavailable ({type(exc).__name__})")
        return None
    for run in sorted(runs or [], key=lambda item: str(item.get("createdAt") or ""), reverse=True):
        folder = tempfile.mkdtemp(prefix="exit-watch-")
        try:
            got = runner(["gh", "run", "download", str(run.get("databaseId")), "-n", name,
                          "-D", folder], capture_output=True, text=True, timeout=120)
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"exit watch artifact download failed ({type(exc).__name__})")
            continue
        if getattr(got, "returncode", 1) != 0:
            continue
        for path in Path(folder).rglob("preopen-analysis.json"):
            try:
                return json.loads(path.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                continue
    return None


INTRADAY_SOURCES = {
    "NXT": ("kis-intraday.yml", ("intraday-replay",), ("NXT",)),
    "KRX": ("kis-intraday.yml", ("intraday-replay", "intraday-replay-leaders", "intraday-replay-afternoon"), ("KRX",)),
    "US_PRE": ("kis-us-intraday.yml", ("intraday-replay",), ("US-early",)),
    "US": ("kis-us-intraday.yml", ("intraday-replay",), ("US-late", "US-open")),
}


def save_intraday_watch(market, decision_at, candidates, companies=None, *, completed_exits=(), append=False):
    """Record only signals already accepted by Telegram; no brokerage fills assumed."""
    import kis_intraday
    from json_utils import dump
    overseas = market.startswith("US-")
    local = decision_at.astimezone(NY if overseas else KST)
    positions = []
    for candidate in candidates:
        feed_symbol = candidate[0]
        entry = _number(candidate[4])
        if entry is None or entry <= 0:
            continue
        company = (companies or {}).get(feed_symbol)
        instrument = kis_intraday.intraday_instrument(feed_symbol, overseas, company)
        contract = exit_contract_for(instrument)
        starter = (company or {}).get("prebreak_starter") or {}
        if starter:
            from exit_policy import starter_exit_policy
            special = starter_exit_policy(entry, starter.get("exit_stop"), starter.get("target"))
            if special is not None:
                contract = dict(mode="instrument_policy",hold_sessions=3,**special.snapshot(),
                                stop_price=starter["exit_stop"],target_price=starter["target"])
        ticker = feed_symbol[4:] if overseas else feed_symbol + (
            ".KQ" if feed_symbol + ".KQ" in kis_intraday.KR_SYMBOL_NAMES else ".KS")
        positions.append(dict(
            symbol=ticker, feed_symbol=feed_symbol, name=instrument["name"],
            market="US" if overseas else "KR", entry=entry,
            entry_session=local.date().isoformat(), entry_at=local.isoformat(),
            strategy="prebreak_starter" if starter and contract.get("stop_price") else (company or {}).get("entry_strategy"),
            asset_class=kis_intraday.intraday_asset_class(feed_symbol,overseas,company),
            stop_pct=contract["stop_pct"], take_profit_pct=contract["take_profit_pct"],
            hold_sessions=contract["hold_sessions"], exit_contract=contract,
            entry_assumption="signal_limit_not_confirmed_fill"))
        if (company or {}).get("volume_alert_experiment"):
            positions[-1]["volume_alert_experiment"] = company["volume_alert_experiment"]
    path = Path(f"{market}-intraday-entry-watch.json")
    persisted={"positions": [], "sent_exits": {}}
    if append and path.is_file():
        # Refuse to overwrite an unreadable authoritative history on a retry.
        persisted = json.loads(path.read_text(encoding="utf-8"))
    by_key = {position_key(row): row for row in persisted["positions"]}
    for row in positions:
        key=position_key(row)
        if key not in persisted["sent_exits"]:
            by_key.setdefault(key,row)
    persisted["positions"]=list(by_key.values())
    dump(path,persisted)
    if completed_exits:
        mark_intraday_exits(market, completed_exits)
    return path


def mark_intraday_exits(market, decisions):
    """Persist the intraday exits only after their Telegram send succeeds."""
    from json_utils import dump
    path = Path(f"{market}-intraday-entry-watch.json")
    if not path.is_file():
        return
    data = json.loads(path.read_text(encoding="utf-8"))
    symbols = {row.get("symbol") for row in decisions
               if (row.get("decision") or {}).get("action") == "exit"}
    closed = [row for row in data["positions"] if row.get("feed_symbol") in symbols]
    data["sent_exits"].update({position_key(row): row["entry_session"] for row in closed})
    data["positions"] = [row for row in data["positions"] if row.get("feed_symbol") not in symbols]
    dump(path, data)


def import_intraday_watch(report, artifact_market, *, runner=None, now=None):
    """Merge unseen workflow artifacts linked to this preopen stream without mutating input."""
    source = INTRADAY_SOURCES.get(artifact_market)
    if source is None:
        return report
    now = now or datetime.now(KST)
    workflow, artifact_names, origins = source
    runner = runner or subprocess.run
    base = dict(report or {})
    stored = base.get("exit_watch_state") or {}
    if "plan_delivered" not in stored and report is not None:
        stored = dict(stored, plan_delivered=True)  # compatibility with earlier reports
    state = dict(stored, positions=list(stored.get("positions") or []),
                 sent_exits=dict(stored.get("sent_exits") or {}),
                 intraday_seen=dict(stored.get("intraday_seen") or {}))
    try:
        listed = runner(["gh", "run", "list", "--workflow", workflow, "--branch", "main",
                         "--status", "completed", "--limit", "8", "--json",
                         "databaseId,createdAt"],
                        capture_output=True, text=True, timeout=8)
        runs = json.loads(getattr(listed, "stdout", "") or "[]")
    except (OSError, subprocess.SubprocessError, ValueError):
        return report

    def load(job):
        run_id, name = job
        with tempfile.TemporaryDirectory(prefix="intraday-watch-") as folder:
            try:
                got = runner(["gh", "run", "download", str(run_id), "-n", name, "-D", folder],
                             capture_output=True, text=True, timeout=10)
                if getattr(got, "returncode", 1) != 0:
                    return None
                found = []
                for origin in origins:
                    target = next(Path(folder).rglob(f"{origin}-intraday-entry-watch.json"), None)
                    if target:
                        data = json.loads(target.read_text(encoding="utf-8-sig"))
                        if isinstance(data, dict):
                            found.append(data)
                return f"{run_id}/{name}", found
            except (OSError, subprocess.SubprocessError, ValueError):
                return None

    pending = [(run["databaseId"], name) for run in (runs or [])
               if isinstance(run, dict) and run.get("databaseId")
               and (created := _day(run.get("createdAt"))) is not None
               and (now.date() - created).days <= 15
               for name in artifact_names if f"{run['databaseId']}/{name}" not in state["intraday_seen"]][:16]
    imported = {}
    if pending:
        with ThreadPoolExecutor(max_workers=5) as pool:
            for result in pool.map(load, pending):
                if result is None:
                    continue
                key, datasets = result
                state["intraday_seen"][key] = now.date().isoformat()
                for data in datasets:
                    for row in data.get("positions", []):
                        if isinstance(row, dict) and row.get("entry_at") and position_key(row):
                            symbol_key = position_key(row)
                            existing = imported.get(symbol_key)
                            if existing is None or row["entry_at"] < existing["entry_at"]:
                                imported[symbol_key] = row
                    state["sent_exits"].update(data.get("sent_exits") or {})
    if not state["intraday_seen"] and not stored:
        return report
    # Merge against persisted positions. The first intraday alert that session is the
    # reference when two collection streams independently alert on the same security.
    for row in state["positions"]:
        key = position_key(row)
        new = imported.get(key)
        if new is None or (row.get("entry_at") and row["entry_at"] < new["entry_at"]):
            imported[key] = row
    state["positions"] = [row for key, row in imported.items() if key not in state["sent_exits"]]
    base["exit_watch_state"] = state
    return base


def _send(lines, parts_limit=3800):
    from telegram_text import split_telegram_text, telegram_stock_payload
    import requests
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        print("Telegram skipped: configuration not set")
        return 0
    sent = 0
    for part in split_telegram_text("\n".join(lines), limit=parts_limit):
        response = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                                 json=telegram_stock_payload(chat_id, part), timeout=10)
        if response.status_code != 200:
            raise RuntimeError(f"Telegram returned HTTP {response.status_code}")
        sent += 1
    return sent


def main():
    parser = argparse.ArgumentParser(description="계획 진입가 기준 보유·매도 감시")
    parser.add_argument("--analysis", help="장전/장중 분석 JSON (preopen-analysis.json 등)")
    parser.add_argument("--from-github", action="store_true",
                        help="직전 성공 실행의 preopen-analysis 산출물을 gh로 내려받아 쓴다")
    parser.add_argument("--workflow", default="preopen-delivery.yml")
    parser.add_argument("--market", default=None,
                        help="KR/US, 또는 산출물 이름(NXT·KRX·US_PRE·US)")
    parser.add_argument("--limit", type=int, default=5)
    parser.add_argument("--send", action="store_true", help="텔레그램으로 보낸다")
    parser.add_argument("--out", default="exit-watch.json")
    args = parser.parse_args()
    # `preopen-delivery`의 산출물 이름은 NXT·KRX·US_PRE·US이고, 보고서 안의 시장은 KR·US다.
    value = str(args.market or "").upper()
    report_market = "US" if value.startswith("US") else ("KR" if value else None)
    if args.from_github:
        if not args.market:
            raise SystemExit("--from-github requires --market")
        report = previous_analysis(args.market, args.workflow)
        if report is None:
            print("EXIT_WATCH=no_previous_analysis")
            return
    elif args.analysis:
        report = json.loads(Path(args.analysis).read_text(encoding="utf-8-sig"))
    else:
        raise SystemExit("give --analysis or --from-github")
    lines, rows = watch(report, report_market, limit=args.limit)
    Path(args.out).write_text(json.dumps(dict(generated_at=datetime.now(KST).isoformat(),
                                              positions=rows), ensure_ascii=False, indent=2),
                              encoding="utf-8")
    if not lines:
        print("EXIT_WATCH=no_conditional_plans")
        return
    print("\n".join(lines))
    if args.send:
        print(f"EXIT_WATCH=sent_parts:{_send(lines)}")


if __name__ == "__main__":
    main()
