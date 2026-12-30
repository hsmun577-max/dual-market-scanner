"""[모의] Domestic fund buying signal for KRX stocks, kept on paper: no orders and no buy alert.

An addition beside the existing scanner, which it does not change. After each close it reads
KRX net buying by pension funds (연기금), investment trusts (투신) and private funds (사모) for every
stock, finds the signal below, and records what a limit order would have done. Nothing is sent
per signal; after the week's last session one weekly summary marked [모의] goes to Telegram.

Signal, known after the close of session t (research on all KOSPI/KOSDAQ stocks, rule chosen on
2025 and checked unchanged on 2026; see research-nonchart/fund_flow in the task notes):
* 20-day average turnover >= 40억 and close >= 1,000원 (the scanner's domestic floor)
* pension + investment trust + private fund net buying over 10 sessions, as a share of market
  cap, in the top 5% of those stocks that session
* close above its 20-day average, at most 15% above it, no single day up 20% or more in 10 sessions
* calm: the daily move's spread (standard deviation) over 20 sessions is at most 4%
* foreigners net buyers over 20 sessions
Each record is also tagged steady when its 60-session rise came from more up days than down days
(Da, Gurun & Warachka 2014); the weekly summary compares the two groups. The tag filters nothing.
One signal per stock per 20 sessions (a base signal that is too jumpy to record still starts the wait).

Paper trade: a limit buy at the signal close -2%, good for the next 5 sessions (filled at the open
when it opens below the limit). From the fill the stock stop applies, -3% on the intraday low
(STOCK_STOP_PCT, unchanged), and the record closes at the 20th session's close. Cost 0.3%.
2026 result of this rule: 37 trades, +3.2% per trade on average; 2025: 75 trades, +2.3%.
"""
import argparse
import json
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

import ai_premarket as ap

FUND_TYPES = (("pen", "6000"), ("trust", "3000"), ("pef", "3100"))
FUND_SESSIONS = 30              # kept history; the signal needs 10
TOP_SHARE = .05
MAX_EXTENSION = 1.15
MAX_DAY_GAIN = .20
MAX_DAILY_SPREAD = .04
LIMIT_BELOW = .02
LIMIT_DAYS = 5
HOLD_DAYS = 20
COOLDOWN = 20
MIN_PRICE = 1000
STEADY_MAX_ID = 0.0             # tag only: records are kept either way and compared in the summary
FUND_COLUMNS = ["date", "code", "pen", "trust", "pef"]


# ---------------------------------------------------------------- fund flows (KRX)
def fund_session(day, fetch=ap.krx):
    """Net buying (원) by pension funds, investment trusts and private funds for every stock."""
    s = day.strftime("%Y%m%d")
    flows = {}
    for kind, code in FUND_TYPES:
        rows = fetch(dict(bld="dbms/MDC/STAT/standard/MDCSTAT02401", locale="ko_KR", mktId="ALL",
                          invstTpCd=code, strtDd=s, endDd=s, share="2", money="3", csvxls_isNo="false"))
        if rows is None:
            return None
        flows[kind] = {r["ISU_SRT_CD"]: ap._num(r["NETBID_TRDVAL"]) for r in rows}
    codes = sorted(set().union(*flows.values()))
    return pd.DataFrame([(pd.Timestamp(day), c, *(flows[k].get(c, 0.0) for k, _ in FUND_TYPES)) for c in codes],
                        columns=FUND_COLUMNS)


def update_funds(funds, through, fetch=fund_session):
    wanted = ap.previous_sessions(through, FUND_SESSIONS)
    have = set(funds.date.dt.date) if len(funds) else set()
    frames, failed = [], 0
    for d in [d for d in wanted[-12:] if d not in have]:     # the signal needs only 10 sessions
        frame = fetch(d)
        if frame is not None:
            frames.append(frame)
            print(f"KRX funds {d}: {len(frame)} stocks", flush=True)
            failed = 0
        else:
            failed += 1
            print(f"KRX funds {d}: no data", flush=True)
            if failed >= 3:
                break
    if frames:
        funds = pd.concat([f for f in (funds, *frames) if len(f)], ignore_index=True)
    funds = funds[funds.date >= pd.Timestamp(wanted[0])].drop_duplicates(["date", "code"], keep="last")
    return funds.sort_values(["code", "date"]).reset_index(drop=True)


def load_funds(path):
    p = Path(path)
    if not p.exists():
        return pd.DataFrame(columns=FUND_COLUMNS)
    frame = pd.read_csv(p, dtype={"code": str})
    frame["date"] = pd.to_datetime(frame.date)
    return frame


# ---------------------------------------------------------------- signal
def signal_frame(panel, funds):
    """Per stock and session: what the signal needs, known after that session's close."""
    P = panel.sort_values(["code", "date"]).copy()
    P = P.merge(funds, on=["date", "code"], how="left")
    for c in ("pen", "trust", "pef"):         # KRX lists only the stocks each type traded that day
        P[c] = P[c].fillna(0.0)
    P["has_funds"] = P.date.isin(set(funds.date))
    g = P.groupby("code", sort=False)
    P["val20"] = g.value.transform(lambda s: s.rolling(20, min_periods=15).mean())
    P["ma20"] = g.close.transform(lambda s: s.rolling(20).mean())
    P["chg"] = g.close.transform(lambda s: s.pct_change())
    P["spread20"] = g.chg.transform(lambda s: s.rolling(20).std())
    P["maxday10"] = g.chg.transform(lambda s: s.rolling(10).max())
    P["frgn20"] = g.frgn.transform(lambda s: s.rolling(20).sum())
    # Steady gain ("frog in the pan", Da, Gurun & Warachka 2014): over 60 sessions, a rise made of
    # more up days than down days. id60 = sign(60-day return) x (% down days - % up days); <= 0 is steady.
    P["ret60"] = g.close.transform(lambda s: s / s.shift(60) - 1)
    up = (P.chg > 0).astype(float).groupby(P.code, sort=False).transform(lambda s: s.rolling(60).mean())
    down = (P.chg < 0).astype(float).groupby(P.code, sort=False).transform(lambda s: s.rolling(60).mean())
    P["id60"] = np.sign(P.ret60) * (down - up)
    P["dom"] = P.pen + P.trust + P.pef
    P["dom10"] = g.dom.transform(lambda s: s.rolling(10).sum())
    P["fund_days"] = g.has_funds.transform(lambda s: s.astype(float).rolling(10).sum())
    P["dom10c"] = P.dom10 / P.cap
    return P


def base_signals(F, asof, recent_codes=()):
    """Stocks that meet the rule apart from the calm filter after the close of `asof`. Each starts
    the 20-session wait, as in the research, whether or not it is calm enough to record."""
    day = F[(F.date == asof) & (F.val20 >= ap.MIN_AVG_TURNOVER) & (F.close >= MIN_PRICE)
            & (F.fund_days >= 10) & F.dom10c.notna()].copy()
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
    codes = {t["code"] for t in state.get("trades", []) if pd.Timestamp(t["signal_date"]) >= start}
    for day, got in state.get("evenings", {}).items():
        if pd.Timestamp(day) >= start and isinstance(got, dict):
            codes |= set(got.get("base", []))
    return codes


# ---------------------------------------------------------------- paper log
def settle(state, panel):
    """Work out each record from the prices again, so a second run on the same day changes nothing."""
    P = panel.sort_values(["code", "date"])
    by_code = {c: g.reset_index(drop=True) for c, g in P.groupby("code")}
    for t in state.get("trades", []):
        rows = by_code.get(t["code"])
        if rows is None:
            continue
        after = rows[rows.date > pd.Timestamp(t["signal_date"])].reset_index(drop=True)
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
    return state


def summary_lines(state, today, days=7):
    start = (today - timedelta(days=days - 1)).isoformat()
    trades = state.get("trades", [])
    new = [t for t in trades if t["signal_date"] >= start]
    done = [t for t in trades if t.get("exit_date") and t["exit_date"] >= start]
    held = [t for t in trades if t.get("status") == "보유"]
    total = [t for t in trades if t.get("ret") is not None]
    lines = [f"🧪 [모의] 국내 기관 펀드 신호 주간 기록 · {today.isoformat()}",
             "실제 매수 신호가 아니에요. 신호대로 지정가로 샀다면 어땠는지만 기록해요.",
             f"이번 주 신호 {len(new)}건, 체결 {sum(1 for t in new if t.get('entry'))}건",
             f"이번 주 끝난 기록 {len(done)}건"
             + (f", 평균 {np.mean([t['ret'] for t in done]):+.2f}%, 승 {sum(t['ret'] > 0 for t in done)}건" if done else ""),
             f"보유 중 {len(held)}건"
             + (f", 평가 평균 {np.mean([(t['last'] / t['entry'] - 1) * 100 for t in held]):+.2f}%" if held else ""),
             f"시작 뒤 끝난 기록 {len(total)}건"
             + (f", 평균 {np.mean([t['ret'] for t in total]):+.2f}%" if total else "")]
    for label, keep in (("꾸준한 상승", True), ("그 밖", False)):
        group = [t for t in total if bool(t.get("steady")) == keep]
        lines.append(f"  {label}: 끝난 기록 {len(group)}건"
                     + (f", 평균 {np.mean([t['ret'] for t in group]):+.2f}%" if group else ""))
    for t in done[:10]:
        tag = " · 꾸준한 상승" if t.get("steady") else ""
        lines.append(f"• {t['name']} ({t['code']}){tag} · {t['why']} · {t['ret']:+.2f}% ({t['days']}일)")
    for t in [t for t in new if not t.get("exit_date")][:10]:
        tag = " · 꾸준한 상승" if t.get("steady") else ""
        lines.append(f"• 신호 {t['signal_date']} {t['name']} ({t['code']}){tag} · 지정가 {t['limit']:,.0f}원 · {t['status']}")
    lines.append("규칙: 연기금·투신·사모 10일 순매수 상위 5%, 20일선 위, 하루 변동 4% 이하, 외국인 20일 순매수 · "
                 "신호 종가 -2% 지정가 5일 · 손절 -3% · 20거래일 뒤 종가")
    return lines


def load_state(path):
    p = Path(path)
    return json.loads(p.read_text()) if p.exists() else {"trades": [], "evenings": {}}


# ---------------------------------------------------------------- run
def run_evening(today, panel, funds, state, catch_up=5):
    """Record the signals of every session not yet recorded (at most the last `catch_up`, so a
    late or missed run is made up), then settle every record."""
    F = signal_frame(panel, funds)
    ready = sorted(set(panel.date) & set(funds.date))
    ready = [d for d in ready if d <= pd.Timestamp(today)]
    done = set(state["evenings"])
    last = max(done) if done else None
    todo = [d for d in ready[-catch_up:] if d.date().isoformat() not in done
            and (last is None or d.date().isoformat() > last)]
    if last is None:
        todo = todo[-1:]          # first run: start from the newest session only
    added = []
    for session in todo:
        hits = base_signals(F, session, recent_codes(state, F, session))
        day = session.date().isoformat()
        new = []
        for _, r in hits[hits.calm].iterrows():
            new.append(dict(code=r.code, name=r["name"], signal_date=day,
                            close=float(r.close), limit=round(float(r.close) * (1 - LIMIT_BELOW), 2),
                            rank=round(float(r["rank"]), 4), spread20=round(float(r.spread20) * 100, 2),
                            id60=None if pd.isna(r.id60) else round(float(r.id60), 3),
                            steady=bool(pd.notna(r.id60) and r.id60 <= STEADY_MAX_ID)))
        state["trades"].extend(new)
        state["evenings"][day] = {"base": hits.code.tolist(), "recorded": [t["code"] for t in new]}
        added += new
    settle(state, panel)
    return added


def main():
    ap_ = argparse.ArgumentParser()
    ap_.add_argument("--panel", default="ai-premarket-panel.csv.gz")
    ap_.add_argument("--funds", default="fund-flow-panel.csv.gz")
    ap_.add_argument("--state", default="fund-flow-state.json")
    args = ap_.parse_args()
    now = datetime.now(ap.KST)
    day = ap.last_closed_session(now)       # a late run after midnight records the session before
    panel = ap.load_panel(args.panel)
    if panel.empty or panel.date.max().date() < day:
        panel, _ = ap.update_panel(panel, day)
        panel.to_csv(args.panel, index=False)
    if panel.empty or panel.date.max().date() != day:
        print(f"Price history has no {day} session yet; that session waits for the next run")
    funds = update_funds(load_funds(args.funds), day)
    funds.to_csv(args.funds, index=False)
    state = load_state(args.state)
    added = run_evening(day, panel, funds, state)
    Path(args.state).write_text(json.dumps(state, ensure_ascii=False, indent=1))
    print(f"[모의] fund signals through {day}: {[(t['code'], t['name'], t['limit']) for t in added]}")
    summaries = state.setdefault("summaries", {})
    if ap.ends_week(day) and day.isoformat() in state["evenings"] and day.isoformat() not in summaries:
        ap.send(summary_lines(state, day))
        summaries[day.isoformat()] = True
        Path(args.state).write_text(json.dumps(state, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
