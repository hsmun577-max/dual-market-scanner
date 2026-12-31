"""[모의] Domestic fund buying signal for KRX stocks, kept on paper: no orders and no buy alert.

An addition beside the existing scanner, which it does not change. After each close it reads
KRX net buying by pension funds (연기금), investment trusts (투신) and private funds (사모) for every
stock, finds the signal below, and records what a limit order would have done. Nothing is sent
per signal; after the week's last session one weekly summary marked [모의] goes to Telegram.

Signal, known after the close of session t (research on all KOSPI/KOSDAQ stocks, rule chosen on
2025 and checked unchanged on 2026; see research-nonchart/fund_flow in the task notes):
* 20-day average turnover >= 37억 (2026-12-31) and close >= 1,000원 (the scanner's domestic floor)
* pension + investment trust + private fund net buying over 10 sessions, as a share of market
  cap, in the top 5% of those stocks that session
* close above its 20-day average, at most 15% above it, no single day up 20% or more in 10 sessions
* calm: the daily move's spread (standard deviation) over 20 sessions is at most 4%
* foreigners net buyers over 20 sessions
Each record is also tagged steady when its 60-session rise came from more up days than down days
(Da, Gurun & Warachka 2014); the weekly summary compares the groups. The tag filters nothing.
One signal per stock per 20 sessions (a base signal that is too jumpy to record still starts the wait).

Paper trade: a limit buy at the signal close -2%, good for the next 5 sessions (filled at the open
when it opens below the limit). From the fill the stock stop applies, -3% on the intraday low
(STOCK_STOP_PCT, unchanged), and the record closes at the 20th session's close. Cost 0.3%.
Historical return claims are unverified: the original PR and module reported different
results. Do not use either as validated performance without a reproducible, dated dataset.
"""
import argparse
import json
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

import ai_premarket as ap

FUND_TYPES = (("pen", "6000"), ("trust", "3000"), ("pef", "3100"))
FUND_SESSIONS = 60              # kept history; the signal needs 10
TOP_SHARE = .05
MAX_EXTENSION = 1.15
MAX_DAY_GAIN = .20
MAX_DAILY_SPREAD = .04
LIMIT_BELOW = .02
LIMIT_DAYS = 5
HOLD_DAYS = 20
COOLDOWN = 20
MIN_PRICE = 1000
FUND_COLUMNS = ["date", "code", "pen", "trust", "pef"]
VERIFIED = "all_groups_verified"
SIGNAL_FUND_SESSIONS = 10
SIGNAL_PRICE_SESSIONS = 21  # 20 daily returns need 21 valid closes.
STEADY_SESSIONS = 61        # the steady-gain tag needs 60 daily returns; a tag only, never a gate
STEADY_MAX_ID = 0.0
FINAL_PRICE_COLUMNS = "date code name mkt open high low close value cap frgn".split()
FINAL_PRICE_VERIFIED = "final_price_and_foreign_verified"
FINAL_DATA_HOUR = 20  # KRX final flow publication (KST); earlier snapshots are not final.


# ---------------------------------------------------------------- fund flows (KRX)
def investor_group(rows):
    # An empty group is not evidence that no investors traded. KRX may return []
    # for a not-yet-published session or an API error.
    if not isinstance(rows, list) or not rows:
        return None
    group = {}
    for r in rows:
        if not isinstance(r, dict) or not r.get("ISU_SRT_CD") or "NETBID_TRDVAL" not in r:
            return None
        ticker = str(r["ISU_SRT_CD"])
        value = ap._num(r["NETBID_TRDVAL"])
        if not np.isfinite(value) or (ticker in group and group[ticker] != value):
            return None
        group[ticker] = value
    return group


def read_group(day, code, fetch):
    s = day.strftime("%Y%m%d")
    return investor_group(fetch(dict(bld="dbms/MDC/STAT/standard/MDCSTAT02401", locale="ko_KR",
                                     mktId="ALL", invstTpCd=code, strtDd=s, endDd=s,
                                     share="2", money="3", csvxls_isNo="false")))


def fund_session(day, fetch=ap.krx):
    """Net buying (원) by pension funds, investment trusts and private funds for every stock."""
    flows = {}
    for kind, code in FUND_TYPES:
        group = read_group(day, code, fetch)
        if group is None:
            return None
        flows[kind] = group
    codes = sorted(set().union(*flows.values()))
    frame = pd.DataFrame([(pd.Timestamp(day), c, *(flows[k].get(c, 0.0) for k, _ in FUND_TYPES))
                          for c in codes], columns=FUND_COLUMNS)
    return frame.assign(**{VERIFIED: True})


def complete_fund_days(funds):
    if funds.empty:
        return set()
    valid = funds[["pen", "trust", "pef"]].apply(pd.to_numeric, errors="coerce")
    rows = np.isfinite(valid).all(axis=1)
    if VERIFIED in funds:
        rows &= funds[VERIFIED].eq(True)
    # A date is complete only when every row is verified; never treat partial data as zero.
    return set(rows.groupby(funds.date).all().loc[lambda s: s].index)


def update_funds(funds, through, fetch=fund_session, *, pending=()):
    wanted = ap.previous_sessions(through, FUND_SESSIONS)
    have = {pd.Timestamp(d).date() for d in complete_fund_days(funds)}
    # At least 14 sessions are needed to catch up five dates with a ten-session signal.
    start = max(0, len(wanted) - (SIGNAL_FUND_SESSIONS + 5 - 1))
    for d in pending:
        pending_date = pd.Timestamp(d).date()
        if pending_date in wanted:
            start = min(start, max(0, wanted.index(pending_date) - SIGNAL_FUND_SESSIONS + 1))
    frames, failed = [], 0
    for d in [d for d in wanted[start:] if d not in have]:
        frame = fetch(d)
        if frame is not None and len(frame) and pd.Timestamp(d) in complete_fund_days(frame):
            frames.append(frame.assign(**{VERIFIED: True}))
            print(f"KRX funds {d}: {len(frame)} stocks", flush=True)
            failed = 0
        else:
            failed += 1
            print(f"KRX funds {d}: unverified", flush=True)
            if failed >= 3:
                break
    if frames:
        # Replace whole dates, not only returned tickers: old incomplete rows must not survive.
        replaced = {d for frame in frames for d in frame.date}
        funds = pd.concat([f for f in (funds[~funds.date.isin(replaced)], *frames) if len(f)],
                          ignore_index=True)
    if funds.empty:
        return funds
    funds = funds[funds.date >= pd.Timestamp(wanted[0])].drop_duplicates(["date", "code"], keep="last")
    return funds.sort_values(["code", "date"]).reset_index(drop=True)


def load_funds(path):
    p = Path(path)
    if not p.exists():
        return pd.DataFrame(columns=[*FUND_COLUMNS, VERIFIED])
    frame = pd.read_csv(p, dtype={"code": str})
    frame["date"] = pd.to_datetime(frame.date)
    # Old caches cannot prove that all three investor groups were received.
    frame[VERIFIED] = frame[VERIFIED].eq(True) if VERIFIED in frame else False
    return frame


def final_price_session(day, fetch=ap.krx):
    """Separate final-session price/foreign cache, never use the AI intraday price cache.
    Caller must request only past final sessions (final_session)."""
    rows = fetch(dict(bld="dbms/MDC/STAT/standard/MDCSTAT01501", locale="ko_KR",
                      mktId="ALL", trdDd=day.strftime("%Y%m%d"), share="1", money="1",
                      csvxls_isNo="false"))
    if not isinstance(rows, list) or not rows:
        return None
    foreign = read_group(day, "9000", fetch)
    if foreign is None:
        return None
    result, seen = [], set()
    fields = ("TDD_OPNPRC", "TDD_HGPRC", "TDD_LWPRC", "TDD_CLSPRC", "ACC_TRDVAL", "MKTCAP")
    for row in rows:
        if not isinstance(row, dict):
            return None
        if row.get("MKT_ID") not in ("STK", "KSQ"):
            continue
        ticker, name = row.get("ISU_SRT_CD"), row.get("ISU_ABBRV")
        if not ticker or not name or ticker in seen:
            return None
        seen.add(ticker)
        values = [ap._num(row.get(field)) for field in fields]
        # KRX lists suspended/nontraded stocks too. Do not fabricate their bars.
        if not all(np.isfinite(v) for v in values):
            continue
        o, h, l, c, value, cap = values
        if not (0 < l <= min(o, c) <= max(o, c) <= h and value > 0 and cap > 0):
            continue
        result.append((pd.Timestamp(day), str(ticker), name, row["MKT_ID"], *values,
                       foreign.get(str(ticker), 0.0)))
    if not result:
        return None
    return pd.DataFrame(result, columns=FINAL_PRICE_COLUMNS).assign(**{FINAL_PRICE_VERIFIED: True})


def load_final_panel(path):
    p = Path(path)
    if not p.exists():
        return pd.DataFrame(columns=[*FINAL_PRICE_COLUMNS, FINAL_PRICE_VERIFIED])
    frame = pd.read_csv(p, dtype={"code": str})
    frame["date"] = pd.to_datetime(frame.date)
    # Explicit evidence is mandatory. An AI price cache can contain intraday bars and
    # substituted zero foreign flow, so legacy/no-provenance rows must never be reused.
    if FINAL_PRICE_VERIFIED not in frame:
        raise ValueError("Not a verified final-price cache; use a separate --panel path")
    return frame[frame[FINAL_PRICE_VERIFIED].eq(True)].copy()


def update_final_panel(panel, through, fetch=final_price_session, *, pending=()):
    wanted = ap.previous_sessions(through, ap.HISTORY_SESSIONS)
    have = set(panel.date.dt.date) if len(panel) else set()
    start = max(0, len(wanted) - (max(SIGNAL_PRICE_SESSIONS, STEADY_SESSIONS) + 5 - 1))
    for d in pending:
        d = pd.Timestamp(d).date()
        if d in wanted:
            start = min(start, max(0, wanted.index(d) - SIGNAL_PRICE_SESSIONS + 1))
    frames, failed = [], 0
    for d in [d for d in wanted[start:] if d not in have]:
        frame = fetch(d)
        if frame is not None and len(frame) and frame[FINAL_PRICE_VERIFIED].eq(True).all():
            frames.append(frame)
            print(f"KRX final price/foreign {d}: {len(frame)} stocks", flush=True)
            failed = 0
        else:
            failed += 1
            print(f"KRX final price/foreign {d}: unverified", flush=True)
            if failed >= 3:
                break
    if frames:
        panel = pd.concat([f for f in (panel, *frames) if len(f)], ignore_index=True)
    if panel.empty:
        return panel
    return panel[panel.date >= pd.Timestamp(wanted[0])].drop_duplicates(
        ["date", "code"], keep="last").sort_values(["code", "date"]).reset_index(drop=True)


# ---------------------------------------------------------------- signal
def signal_frame(panel, funds):
    """Per stock and session: what the signal needs, known after that session's close."""
    P = panel.sort_values(["code", "date"]).copy()
    P["date"] = pd.to_datetime(P.date)
    verified_days = complete_fund_days(funds)
    complete = funds[funds.date.isin(verified_days)].copy()
    complete["date"] = pd.to_datetime(complete.date)
    P = P.merge(complete, on=["date", "code"], how="left")
    for c in ("pen", "trust", "pef"):         # KRX lists only the stocks each type traded that day
        P[c] = pd.to_numeric(P[c], errors="coerce").fillna(0.0)
    P["has_funds"] = P.date.isin(verified_days)
    g = P.groupby("code", sort=False)
    P["price_start21"] = g.date.shift(SIGNAL_PRICE_SESSIONS - 1)
    P["val20"] = g.value.transform(lambda s: s.rolling(20, min_periods=15).mean())
    P["ma20"] = g.close.transform(lambda s: s.rolling(20).mean())
    P["chg"] = g.close.transform(lambda s: s.pct_change())
    P["spread20"] = g.chg.transform(lambda s: s.rolling(20).std())
    P["maxday10"] = g.chg.transform(lambda s: s.rolling(10).max())
    P["frgn20"] = g.frgn.transform(lambda s: s.rolling(20).sum())
    # Steady gain ("frog in the pan", Da, Gurun & Warachka 2014): over 60 sessions, a rise made of
    # more up days than down days. id60 = sign(60-day return) x (% down days - % up days); <= 0 is
    # steady. Needs 61 valid closes; with fewer the tag stays unknown. It filters nothing.
    P["ret60"] = g.close.transform(lambda s: s / s.shift(STEADY_SESSIONS - 1) - 1)
    up = (P.chg > 0).astype(float).groupby(P.code, sort=False).transform(
        lambda s: s.rolling(STEADY_SESSIONS - 1).mean())
    down = (P.chg < 0).astype(float).groupby(P.code, sort=False).transform(
        lambda s: s.rolling(STEADY_SESSIONS - 1).mean())
    P["id60"] = np.sign(P.ret60) * (down - up)
    P["dom"] = P.pen + P.trust + P.pef
    P["dom10"] = g.dom.transform(lambda s: s.rolling(10).sum())
    P["fund_days"] = g.has_funds.transform(lambda s: s.astype(float).rolling(10).sum())
    P["dom10c"] = P.dom10 / P.cap
    return P


def base_signals(F, asof, recent_codes=(), *, expected_price_start=None):
    """Stocks that meet the rule apart from the calm filter after the close of `asof`. Each starts
    the 20-session wait, as in the research, whether or not it is calm enough to record."""
    day = F[(F.date == asof) & (F.val20 >= ap.MIN_AVG_TURNOVER) & (F.close >= MIN_PRICE)
            & (F.fund_days >= 10) & F.dom10c.notna()].copy()
    if expected_price_start is not None:
        day = day[day.price_start21 == expected_price_start]
    if day.empty:
        return day.assign(rank=pd.Series(dtype=float), calm=pd.Series(dtype=bool))
    day["rank"] = day.dom10c.rank(pct=True)
    hit = day[(day["rank"] >= 1 - TOP_SHARE) & (day.dom10 > 0)
              & (day.close > day.ma20) & (day.close <= day.ma20 * MAX_EXTENSION)
              & (day.maxday10 < MAX_DAY_GAIN)
              & (day.frgn20 > 0) & ~day.code.isin(set(recent_codes))].copy()
    hit["calm"] = hit.spread20 <= MAX_DAILY_SPREAD
    return hit.sort_values("dom10c", ascending=False)


def signals(F, asof, recent_codes=()):
    """Stocks to record after the close of `asof`: the base signal and calm."""
    hit = base_signals(F, asof, recent_codes)
    return hit[hit.calm]


def recent_codes(state, F, asof):
    """Stocks with a base signal in the last COOLDOWN sessions before `asof`."""
    days = sorted(F.date.unique())
    if pd.Timestamp(asof) not in days:
        return set()
    i = days.index(pd.Timestamp(asof))
    start = days[max(0, i - COOLDOWN + 1)]
    codes = {t["code"] for t in state.get("trades", []) if start <= pd.Timestamp(t["signal_date"]) < pd.Timestamp(asof)}
    for day, got in state.get("evenings", {}).items():
        if start <= pd.Timestamp(day) < pd.Timestamp(asof) and isinstance(got, dict):
            codes |= set(got.get("base", []))
    return codes


# ---------------------------------------------------------------- paper log
def settle(state, panel, *, sessions=None):
    """Work out each record from the prices again, so a second run on the same day changes nothing."""
    P = panel.sort_values(["code", "date"])
    by_code = {c: g.reset_index(drop=True) for c, g in P.groupby("code")}
    days = sorted({pd.Timestamp(d) for d in (P.date if sessions is None else sessions)})
    for t in state.get("trades", []):
        rows = by_code.get(t["code"])
        day = pd.Timestamp(t["signal_date"])
        if not days or P.empty or day < max(days[0], P.date.min()):
            continue  # Prior records outside retained history must not be reclassified.
        expected = [d for d in days if d > day][:LIMIT_DAYS + HOLD_DAYS - 1]
        by_day = {} if rows is None else {pd.Timestamp(r.date): r for _, r in rows.iterrows()}
        path = []
        for d in expected:
            if d not in by_day:
                break
            path.append(by_day[d])
        incomplete = len(path) < len(expected)
        after = pd.DataFrame(path, columns=P.columns).reset_index(drop=True)
        for k in ("fill_date", "entry", "exit_date", "exit", "why", "ret", "last", "days"):
            t.pop(k, None)
        t["status"] = "대기"
        fill_i = None
        for i, r in after.head(LIMIT_DAYS).iterrows():
            if r.open <= t["limit"]:
                fill_i, price = i, float(r.open)
            elif r.low <= t["limit"]:
                fill_i, price = i, float(t["limit"])
            if fill_i is not None:
                break
        if fill_i is None:
            if len(after) >= LIMIT_DAYS:
                t["status"] = "미체결"
            elif incomplete:
                t["status"] = "경로 미확인"
            continue
        t.update(fill_date=after.date[fill_i].date().isoformat(), entry=price, status="보유")
        stop = price * (1 - ap.STOCK_STOP_PCT)
        held = after.iloc[fill_i:fill_i + HOLD_DAYS]
        for n, (_, r) in enumerate(held.iterrows(), start=1):
            t["last"], t["days"] = float(r.close), n
            if r.low <= stop:
                out = min(float(r.open), stop) if n > 1 else stop
                t.update(exit_date=r.date.date().isoformat(), exit=out, why="손절", status="끝")
                break
            if n == HOLD_DAYS:
                t.update(exit_date=r.date.date().isoformat(), exit=float(r.close), why="20거래일", status="끝")
        if t.get("exit") is not None:
            t["ret"] = round((t["exit"] / price - 1 - ap.ROUND_TRIP_COST) * 100, 2)
        elif incomplete:
            t["status"] = "경로 미확인"
    return state


def summary_lines(state, today, days=7):
    start = (today - timedelta(days=days - 1)).isoformat()
    # Legacy or pending evaluations are not counted as evidence of a completed signal.
    evenings = state.get("evenings", {})
    pending = [d for d, row in evenings.items() if row.get("status") != "complete"]
    trades = [t for t in state.get("trades", []) if t["signal_date"] not in pending]
    new = [t for t in trades if t["signal_date"] >= start]
    done = [t for t in trades if t.get("exit_date") and t["exit_date"] >= start]
    held = [t for t in trades if t.get("status") == "보유"]
    total = [t for t in trades if t.get("ret") is not None]
    from market_labels import badge
    lines = [f"{badge('KR')} · 🧪 [모의] 국내 기관 펀드 신호 주간 기록 · {today.isoformat()}",
             "실제 매수 신호가 아니에요. 신호대로 지정가로 샀다면 어땠는지만 기록해요.",
             f"이번 주 신호 {len(new)}건, 체결 {sum(1 for t in new if t.get('entry'))}건",
             f"미판정 {len(pending)}거래일 · 경로 미확인 {sum(t.get('status') == '경로 미확인' for t in trades)}건 · 사후 재현 {sum(bool(t.get('retrospective')) for t in new)}건(실시간 성과 아님)",
             f"이번 주 끝난 기록 {len(done)}건"
             + (f", 평균 {np.mean([t['ret'] for t in done]):+.2f}%, 승 {sum(t['ret'] > 0 for t in done)}건" if done else ""),
             f"보유 중 {len(held)}건"
             + (f", 평가 평균 {np.mean([(t['last'] / t['entry'] - 1) * 100 for t in held]):+.2f}%" if held else ""),
             f"시작 뒤 끝난 기록 {len(total)}건"
             + (f", 평균 {np.mean([t['ret'] for t in total]):+.2f}%" if total else "")]
    for label, want in (("꾸준한 상승", True), ("그 밖", False), ("표시 미확인", None)):
        group = [t for t in total if t.get("steady") is want]
        if group or want is not None:
            lines.append(f"  {label}: 끝난 기록 {len(group)}건"
                         + (f", 평균 {np.mean([t['ret'] for t in group]):+.2f}%" if group else ""))
    tag = lambda t: " · 꾸준한 상승" if t.get("steady") is True else ""
    for t in done[:10]:
        lines.append(f"• {t['name']} ({t['code']}){tag(t)} · {t['why']} · {t['ret']:+.2f}% ({t['days']}일)")
    for t in [t for t in new if not t.get("exit_date")][:10]:
        lines.append(f"• 신호 {t['signal_date']} {t['name']} ({t['code']}){tag(t)} · 지정가 {t['limit']:,.0f}원 · {t['status']}")
    lines.append("규칙: 연기금·투신·사모 10일 순매수 상위 5%, 20일선 위, 하루 변동 4% 이하, 외국인 20일 순매수 · "
                 "신호 종가 -2% 지정가 5일 · 손절 -3% · 20거래일 뒤 종가")
    return lines


def load_state(path):
    p = Path(path)
    return json.loads(p.read_text()) if p.exists() else {"trades": [], "evenings": {}}


# ---------------------------------------------------------------- run
def run_evening(today, panel, funds, state, catch_up=5, *, sessions=None, observed_at=None):
    """Record only complete windows, revisit gaps in chronological order, and retain an audit.
    A recovered historical signal is explicitly retrospective, not a live recommendation."""
    today = pd.Timestamp(today)
    F = signal_frame(panel, funds) if not panel.empty else panel
    price_days = set(panel.date)
    fund_days = complete_fund_days(funds)
    days = sorted({pd.Timestamp(d) for d in (sessions if sessions is not None else panel.date)
                   if pd.Timestamp(d) <= today})
    evenings = state.setdefault("evenings", {})
    if not days:
        return []
    if not evenings:
        todo = days[-1:]
    else:
        # Include unverified legacy results and any holes since the oldest retained record.
        first = min(pd.Timestamp(d) for d in evenings)
        recent_start = days[max(0, len(days) - catch_up)]
        pending = [pd.Timestamp(d) for d, record in evenings.items()
                   if isinstance(record, dict) and record.get("status") == "pending"]
        last = max(pd.Timestamp(d) for d in evenings)
        # Respect the bounded history, but do not silently skip an interval after a late run.
        start = min([max(first, recent_start), last, *pending])
        scope = [d for d in days if d >= start]
        first_gap = next((d for d in scope if evenings.get(d.date().isoformat(), {}).get("status")
                          != "complete"), None)
        todo = [d for d in scope if first_gap is not None and d >= first_gap]
    added, blocked = [], False
    for session in todo:
        day = session.date().isoformat()
        end = days.index(session) + 1
        window = days[max(0, end - SIGNAL_FUND_SESSIONS):end]
        missing_funds = [d.date().isoformat() for d in window if d not in fund_days]
        price_window = days[max(0, end - SIGNAL_PRICE_SESSIONS):end]
        missing_prices = [d.date().isoformat() for d in price_window if d not in price_days]
        reason = ("earlier_session_pending" if blocked else
                  "incomplete_window" if len(window) < SIGNAL_FUND_SESSIONS or missing_funds or missing_prices
                  or len(price_window) < SIGNAL_PRICE_SESSIONS
                  else None)
        old = evenings.get(day, {})
        if reason:
            # Keep any old paper record for audit, but it is no longer a completed evaluation.
            evenings[day] = {**old, "status": "pending", "reason": reason,
                             "missing_funds": missing_funds, "missing_prices": missing_prices}
            blocked = True
            continue
        # Rebuild this and later records in order, so cooldown never reads future signals.
        prior_trades = [t for t in state["trades"] if t["signal_date"] == day]
        if old or prior_trades:
            state.setdefault("superseded", []).append({"date": day, "evening": old,
                                                      "trades": prior_trades})
        state["trades"] = [t for t in state["trades"] if t["signal_date"] != day]
        hits = base_signals(F, session, recent_codes(state, F, session),
                            expected_price_start=price_window[0])
        new = []
        retrospective = (session < today or (observed_at is not None and
                         pd.Timestamp(observed_at).date() > session.date()))
        for _, r in hits[hits.calm].iterrows():
            new.append(dict(code=r.code, name=r["name"], signal_date=day,
                            close=float(r.close), limit=round(float(r.close) * (1 - LIMIT_BELOW), 2),
                            rank=round(float(r["rank"]), 4), spread20=round(float(r.spread20) * 100, 2),
                            id60=None if pd.isna(r.id60) else round(float(r.id60), 3),
                            steady=None if pd.isna(r.id60) else bool(r.id60 <= STEADY_MAX_ID),
                            retrospective=retrospective,
                            recorded_at=observed_at))
        state["trades"].extend(new)
        evenings[day] = {"status": "complete", "base": hits.code.tolist(),
                         "recorded": [t["code"] for t in new], "recorded_at": observed_at,
                         "retrospective": retrospective}
        added += new
    if not panel.empty:
        settle(state, panel[panel.date <= today], sessions=days)
    return added


def final_session(now):
    # Before the final KRX data release only the previous completed session is eligible.
    cutoff_day = now.date() if now.hour >= FINAL_DATA_HOUR else now.date() - timedelta(days=1)
    return ap.previous_sessions(cutoff_day, 1)[-1]


def maybe_send_summary(state, today, status, send=None):
    if (not ap.ends_week(today) or status != "complete"
            or state.get("summaries", {}).get(today.isoformat())):
        return False
    sender = ap.send if send is None else send
    if sender(summary_lines(state, today)) <= 0:
        print("Weekly summary not sent; retry remains pending")
        return False
    state.setdefault("summaries", {})[today.isoformat()] = True
    return True


def main():
    ap_ = argparse.ArgumentParser()
    ap_.add_argument("--panel", default="fund-flow-final-price-panel.csv.gz")
    ap_.add_argument("--funds", default="fund-flow-panel.csv.gz")
    ap_.add_argument("--state", default="fund-flow-state.json")
    args = ap_.parse_args()
    now = datetime.now(ap.KST)
    today = final_session(now)
    state = load_state(args.state)
    pending = [day for day, row in state.get("evenings", {}).items()
               if row.get("status") != "complete"]
    bounded_fetch = lambda form: ap.krx(form, attempts=2)
    panel = update_final_panel(load_final_panel(args.panel), today,
                               fetch=lambda d: final_price_session(d, bounded_fetch), pending=pending)
    panel.to_csv(args.panel, index=False)
    funds = update_funds(load_funds(args.funds), today,
                         fetch=lambda d: fund_session(d, bounded_fetch), pending=pending)
    funds.to_csv(args.funds, index=False)
    sessions = ap.previous_sessions(today, ap.HISTORY_SESSIONS)
    added = run_evening(today, panel, funds, state, sessions=sessions, observed_at=now.isoformat())
    Path(args.state).write_text(json.dumps(state, ensure_ascii=False, indent=1))
    status = state.get("evenings", {}).get(today.isoformat(), {}).get("status", "pending")
    print(f"[모의] fund signals through {today}: {status}: {[(t['code'], t['name'], t['limit']) for t in added]}")
    if maybe_send_summary(state, today, status):
        Path(args.state).write_text(json.dumps(state, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
