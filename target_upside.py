"""목표가 상승 후보: an additional KRX strategy beside the existing buy strategy.

It picks stocks that have room to reach a target, not stocks that merely jumped. After
each KRX session a stock is a candidate when all of these hold:

* the scanner's own company forecast scores it at or above the existing score floor
  (``entry_policy.score_floor``), so earnings, demand, sector, events and flows back it;
* it is in an uptrend (close above the 20-day average, the 20-day above the 60-day, and
  the 60-day rising). A big up day is kept when the target is still far enough away;
* its target is at least 5% above the close. The target is the nearest prior 60- or
  250-day high at least 3% above the close, and no higher than the forecast's base price
  when the forecast gives one;
* its 14-day ATR is at most 3% of the price, so the owner's -3% stock stop (-2% fund) is
  not inside its normal daily swing. Volatility is only a tolerance check, never the signal;
* the owner's 37억 (2026-12-31) 20-day average trading value floor, and a fresh daily bar.

Backtest of the price part only (2026-01 to 2026-11, 358 KRX stocks, next-open entry,
-3% stop, 20 sessions): 173 entries, 46% reached the target, +2.5% average. The first half
of the period averaged +5.2% and the second half -0.3%, on 28 stocks, so the edge is not
established. The forecast-score part has no history here and is untested.
The workflow sends alerts; the repository variable TARGET_UPSIDE_ALERTS="false" turns them off.

Market mood (``market_mood``) decides which candidates are sent, from 6 years of daily bars:
Korea sends 목표가 상승 후보 only when the stock's own index is 강한 상승 (it lost in every
other mood) and records the rest. The US run (after the US close) sends 목표가 상승 후보 in
강한 상승 and 횡보, and 조용한 상승 in 횡보 only; in 하락 or VIX 25+ it sends nothing new.
When a mood cannot be read the candidate is recorded, not sent.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics as st
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from candidate_selection import MIN_AVERAGE_TURNOVER

SEOUL = ZoneInfo("Asia/Seoul")
LABEL = "목표가 상승 후보"
MIN_AVG_TRADE_VALUE = MIN_AVERAGE_TURNOVER["KR"]   # 37억 (2026-12-31)
US_MIN_AVG_TRADE_VALUE = 50_000_000
QUIET_LABEL = "조용한 상승 (미국)"
# Moods in which each strategy is sent; the research is in market_mood's docstring.
SEND_MOODS = {("KR", "target"): {"강한 상승"},
              ("US", "target"): {"강한 상승", "횡보"},
              ("US", "quiet"): {"횡보"}}
MIN_UPSIDE, MIN_RESISTANCE_GAP = 0.05, 0.03
MAX_ATR_PCT = 0.03
STOCK_STOP, FUND_STOP = 0.03, 0.02
REPEAT_DAYS = 14


def atr14(bars, t):
    return st.mean(max(bars[k][2] - bars[k][3], abs(bars[k][2] - bars[k - 1][4]), abs(bars[k][3] - bars[k - 1][4]))
                   for k in range(t - 13, t + 1))


def technical_target(bars, t):
    """Nearest prior 60- or 250-day high at least 3% above the close."""
    close = bars[t][4]
    highs = [max(b[2] for b in bars[max(0, t - n):t]) for n in (60, 250)]
    above = [h for h in highs if h >= close * (1 + MIN_RESISTANCE_GAP)]
    return min(above) if above else None


def assess(bars, forecast, *, floor, fund=False, min_value=MIN_AVG_TRADE_VALUE):
    """The candidate, or the first reason it is refused. ``bars`` end at the session."""
    t = len(bars) - 1
    if t < 80:
        return None, "history_short"
    close = bars[t][4]
    if st.mean(b[4] * b[5] for b in bars[t - 20:t]) < min_value:
        return None, "below_turnover_floor"
    score = (forecast or {}).get("composite_score")
    if score is None or score < floor:
        return None, "score_below_floor"
    ma20 = st.mean(b[4] for b in bars[t - 19:t + 1])
    ma60 = st.mean(b[4] for b in bars[t - 59:t + 1])
    ma60_before = st.mean(b[4] for b in bars[t - 79:t - 19])
    if not (close > ma20 > ma60 and ma60 > ma60_before):
        return None, "not_uptrend"
    target = technical_target(bars, t)
    base = (forecast or {}).get("base_price")
    if target and isinstance(base, (int, float)) and base >= close * (1 + MIN_RESISTANCE_GAP):
        target = min(target, base)
    if not target or target / close - 1 < MIN_UPSIDE:
        return None, "upside_below_5pct"
    atr_pct = atr14(bars, t) / close
    if atr_pct > MAX_ATR_PCT:
        return None, "too_volatile_for_stop"
    stop_pct = FUND_STOP if fund else STOCK_STOP
    return dict(close=close, target=round(target), upside_pct=round((target / close - 1) * 100, 1),
                atr_pct=round(atr_pct * 100, 2), score=score, stop_pct=stop_pct,
                stop_price=round(close * (1 - stop_pct))), None


def quiet_uptrend(bars, *, min_value=US_MIN_AVG_TRADE_VALUE, fund=False):
    """조용한 상승: steady small gains near the 20-day high on shrinking ranges.

    Four or more up closes in five, each day between -1% and +4%, +3% to +12% over five
    sessions, the close within 3% of the 20-day high, and a narrower range than before.
    """
    t = len(bars) - 1
    if t < 25:
        return None, "history_short"
    close = bars[t][4]
    if st.mean(b[4] * b[5] for b in bars[t - 20:t]) < min_value:
        return None, "below_liquidity"
    changes = [bars[t - 4 + k][4] / bars[t - 5 + k][4] - 1 for k in range(5)]
    ranges = lambda window: st.mean((b[2] - b[3]) / b[4] for b in window)
    if not (sum(c > 0 for c in changes) >= 4 and all(-0.01 <= c <= 0.04 for c in changes)
            and 0.03 <= close / bars[t - 5][4] - 1 <= 0.12
            and close >= max(b[2] for b in bars[t - 20:t]) * 0.97
            and ranges(bars[t - 4:t + 1]) < ranges(bars[t - 20:t - 5])):
        return None, "not_quiet_uptrend"
    stop_pct = FUND_STOP if fund else STOCK_STOP
    return dict(close=close, gain5_pct=round((close / bars[t - 5][4] - 1) * 100, 1),
                stop_pct=stop_pct, stop_price=round(close * (1 - stop_pct), 2)), None


def run(scan_rows, bars_by_symbol, session, state, floor_for, *, market="KR", moods=None):
    """Candidates for the session. ``moods`` maps a mood key to its mood; without it every
    candidate is sent (tests and manual runs). A candidate whose mood does not allow its
    strategy is recorded with ``send`` False and does not start the repeat window."""
    from market_mood import index_key
    picks, refused = [], {}
    sent = state.setdefault("sent", {})
    min_value = US_MIN_AVG_TRADE_VALUE if market == "US" else MIN_AVG_TRADE_VALUE
    for row in scan_rows:
        symbol = row["symbol"]
        bars = bars_by_symbol.get(symbol)
        if not bars or bars[-1][0] != session:
            refused[symbol] = "stale_bar"
            continue
        last = sent.get(symbol)
        if last and session - date.fromisoformat(last) < timedelta(days=REPEAT_DAYS):
            refused[symbol] = "recently_sent"
            continue
        mood = (moods or {}).get(index_key(symbol, market))
        pick, reason = assess(bars, row.get("company_forecast"), floor=floor_for(row),
                              fund=row.get("fund", False), min_value=min_value)
        strategy = "target"
        if not pick and market == "US":
            pick, quiet_reason = quiet_uptrend(bars, fund=row.get("fund", False))
            strategy = "quiet"
            reason = reason if not pick else None
        if pick:
            allowed = moods is None or mood in SEND_MOODS.get((market, strategy), ())
            picks.append(dict(pick, symbol=symbol, name=row.get("name") or symbol, market=market,
                              strategy=strategy, mood=mood, send=allowed))
        else:
            refused[symbol] = reason
    picks.sort(key=lambda p: (p["strategy"] != "target", -p.get("upside_pct", 0) * p.get("score", 0),
                              -p.get("gain5_pct", 0), p["symbol"]))
    for p in picks:
        if p["send"]:
            sent[p["symbol"]] = session.isoformat()
    state.setdefault("log", []).append(dict(session=session.isoformat(), market=market, moods=moods, picks=picks,
                                            refused_counts={r: list(refused.values()).count(r) for r in set(refused.values())}))
    state["log"] = state["log"][-120:]
    state.setdefault("last_session_by_market", {})[market] = session.isoformat()
    if market == "KR":
        state["last_session"] = session.isoformat()
    return [p for p in picks if p["send"]] if moods is not None else picks


def _money(value, market):
    return f"${value:,.2f}" if market == "US" else f"{value:,.0f}원"


def alert_lines(picks):
    lines = []
    targets = [p for p in picks if p.get("strategy", "target") == "target"]
    quiet = [p for p in picks if p.get("strategy") == "quiet"]
    moods = sorted({p["mood"] for p in picks if p.get("mood")})
    if targets:
        lines += [f"🎯 {LABEL} (추가 전략 · 시험 중)",
                  "기존 매수 전략과 별개예요. 종합 점수와 목표가 여유로 고른 다음 거래일 후보예요.", ""]
        for p in targets:
            m = p.get("market", "KR")
            lines.append(f"• {p['name']} ({p['symbol'].split('.')[0]}) 종가 {_money(p['close'], m)} · "
                         f"목표 {_money(p['target'], m)}(+{p['upside_pct']}%) · 점수 {p['score']} · "
                         f"손절 -{p['stop_pct']:.0%} {_money(p['stop_price'], m)}")
    if quiet:
        lines += ([""] if lines else []) + [f"📈 {QUIET_LABEL} (추가 전략 · 시험 중)",
                                           "작게 꾸준히 오르며 20일 고점 근처에 있는 종목이에요.", ""]
        for p in quiet:
            lines.append(f"• {p['name']} ({p['symbol']}) 종가 {_money(p['close'], 'US')} · 5일 +{p['gain5_pct']}% · "
                         f"손절 -{p['stop_pct']:.0%} {_money(p['stop_price'], 'US')}")
    if moods:
        lines += ["", "시장 분위기: " + ", ".join(moods) + ". 분위기에 맞는 전략만 보내요."]
    lines += ["아직 검증 중인 전략이에요. 과거 시험의 평균 이익은 작고 해마다 달랐어요."]
    return lines


def daily_bars(symbols):
    import yfinance as yf
    out = {}
    for symbol in sorted(symbols):
        frame = yf.Ticker(symbol).history(period="2y", interval="1d", auto_adjust=False)
        if frame is not None and not frame.empty:
            out[symbol] = [(stamp.date(), float(r.Open), float(r.High), float(r.Low), float(r.Close), float(r.Volume))
                           for stamp, r in frame.iterrows() if r.Volume > 0 and r.Close > 0]
    return out


def send_lines(lines):
    from telegram_text import split_telegram_text, telegram_stock_payload
    import requests
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        print("Telegram skipped: configuration not set")
        return 0
    sent = 0
    for part in split_telegram_text("\n".join(lines), limit=3800):
        response = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                                 json=telegram_stock_payload(chat_id, part), timeout=10)
        if response.status_code != 200:
            raise RuntimeError(f"Telegram returned HTTP {response.status_code}")
        sent += 1
    return sent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scan", type=Path, default=Path("opening-scan/latest.json"))
    parser.add_argument("--state", type=Path, default=Path("target-upside-state.json"))
    parser.add_argument("--market", choices=("KR", "US"), default="KR")
    parser.add_argument("--session", type=date.fromisoformat, default=None)
    args = parser.parse_args()
    import exchange_calendars as xcals
    from market_mood import current, index_key
    import pandas as pd
    zone = ZoneInfo("America/New_York") if args.market == "US" else SEOUL
    calendar = xcals.get_calendar("XNYS" if args.market == "US" else "XKRX")
    # The latest session that closed at least 45 minutes ago, so one workflow can run both
    # markets at either market's hour without reading a session that is still open.
    session = args.session or calendar.previous_close(
        pd.Timestamp.now(tz="UTC") - pd.Timedelta(minutes=45)).tz_convert(zone).date()
    state = json.loads(args.state.read_text(encoding="utf-8")) if args.state.exists() else {}
    done = state.get("last_session_by_market", {}).get(args.market)
    if done == session.isoformat() or (args.market == "KR" and state.get("last_session") == session.isoformat()):
        print(f"{session}: {args.market} already processed")
        return
    if not args.scan.is_file():
        raise SystemExit("Latest full scan not restored")
    from entry_policy import score_floor
    from exit_policy import classify_asset
    report = json.loads(args.scan.read_text(encoding="utf-8-sig"))
    rows = [dict(row, fund=classify_asset(row)[0] == "fund") for row in report.get("results", [])
            if row.get("market") == args.market and row.get("company_forecast")]
    keys = sorted({index_key(r["symbol"], args.market) for r in rows}) or (["US"] if args.market == "US" else ["KS"])
    # The mood is read from the session itself, after its close.
    moods = current(keys, session + timedelta(days=1))
    bars = daily_bars({r["symbol"] for r in rows})
    if rows and not any(b and b[-1][0] == session for b in bars.values()):
        print(f"{session}: {args.market} daily bars not published yet; not marked processed")
        return
    picks = run(rows, bars, session, state, score_floor, market=args.market, moods=moods)
    args.state.write_text(json.dumps(state, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    recorded = state["log"][-1]["picks"]
    print(f"TARGET_UPSIDE market={args.market} moods={moods} rows={len(rows)} recorded={len(recorded)} "
          f"send={len(picks)} " + ", ".join(f"{p['symbol']}:{p['strategy']}" for p in recorded))
    if picks and os.getenv("TARGET_UPSIDE_ALERTS", "false").lower() == "true":
        print(f"Telegram sent: {LABEL} ({send_lines(alert_lines(picks))} parts)")


if __name__ == "__main__":
    main()
