"""목표가 상승 후보: an additional KRX strategy beside the existing buy strategy.

It picks stocks that have room to reach a target, not stocks that merely jumped. After
each KRX session a stock is a candidate when all of these hold:

* the scanner's own company forecast scores it at or above the existing score floor
  (``entry_policy.score_floor``), so earnings, demand, sector, events and flows back it;
* it is in an uptrend (close above the 20-day average, the 20-day above the 60-day, and
  the 60-day rising) and the day was not a surge of 8% or more;
* its target is at least 5% above the close. The target is the nearest prior 60- or
  250-day high at least 3% above the close, and no higher than the forecast's base price
  when the forecast gives one;
* its 14-day ATR is at most 3% of the price, so the owner's -3% stock stop (-2% fund) is
  not inside its normal daily swing. Volatility is only a tolerance check, never the signal;
* the owner's 40억 20-day average trading value floor, and a fresh daily bar.

Backtest of the price part only (2026-01 to 2026-11, 358 KRX stocks, next-open entry,
-3% stop, 20 sessions): 173 entries, 46% reached the target, +2.5% average. The first half
of the period averaged +5.2% and the second half -0.3%, on 28 stocks, so the edge is not
established. The forecast-score part has no history here and is untested.
Alerts are off unless the repository variable TARGET_UPSIDE_ALERTS is "true".
"""
from __future__ import annotations

import argparse
import json
import os
import statistics as st
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

SEOUL = ZoneInfo("Asia/Seoul")
LABEL = "목표가 상승 후보"
MIN_AVG_TRADE_VALUE = 4_000_000_000
MIN_UPSIDE, MIN_RESISTANCE_GAP = 0.05, 0.03
MAX_ATR_PCT, MAX_DAY_GAIN = 0.03, 0.08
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


def assess(bars, forecast, *, floor, fund=False):
    """The candidate, or the first reason it is refused. ``bars`` end at the session."""
    t = len(bars) - 1
    if t < 80:
        return None, "history_short"
    close = bars[t][4]
    if st.mean(b[4] * b[5] for b in bars[t - 20:t]) < MIN_AVG_TRADE_VALUE:
        return None, "below_40eok"
    score = (forecast or {}).get("composite_score")
    if score is None or score < floor:
        return None, "score_below_floor"
    ma20 = st.mean(b[4] for b in bars[t - 19:t + 1])
    ma60 = st.mean(b[4] for b in bars[t - 59:t + 1])
    ma60_before = st.mean(b[4] for b in bars[t - 79:t - 19])
    if not (close > ma20 > ma60 and ma60 > ma60_before):
        return None, "not_uptrend"
    if close / bars[t - 1][4] - 1 >= MAX_DAY_GAIN:
        return None, "surge_day"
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


def run(scan_rows, bars_by_symbol, session, state, floor_for):
    picks, refused = [], {}
    sent = state.setdefault("sent", {})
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
        pick, reason = assess(bars, row.get("company_forecast"), floor=floor_for(row), fund=row.get("fund", False))
        if pick:
            picks.append(dict(pick, symbol=symbol, name=row.get("name") or symbol))
        else:
            refused[symbol] = reason
    picks.sort(key=lambda p: (-p["upside_pct"] * p["score"], p["symbol"]))
    for p in picks:
        sent[p["symbol"]] = session.isoformat()
    state.setdefault("log", []).append(dict(session=session.isoformat(), picks=picks,
                                            refused_counts={r: list(refused.values()).count(r) for r in set(refused.values())}))
    state["log"] = state["log"][-60:]
    state["last_session"] = session.isoformat()
    return picks


def alert_lines(picks):
    lines = [f"🎯 {LABEL} (추가 전략 · 시험 중)",
             "기존 매수 전략과 별개예요. 종합 점수와 목표가 여유로 고른 다음 거래일 후보예요.", ""]
    for p in picks:
        lines.append(f"• {p['name']} ({p['symbol'].split('.')[0]}) 종가 {p['close']:,.0f}원 · 목표 {p['target']:,}원"
                     f"(+{p['upside_pct']}%) · 점수 {p['score']} · 손절 -{p['stop_pct']:.0%} {p['stop_price']:,}원")
    lines += ["", "1년 시험에서 앞 6개월은 좋았지만 뒤 5개월은 손실이었어요. 아직 검증 중인 전략이에요."]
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
    parser.add_argument("--session", type=date.fromisoformat, default=datetime.now(SEOUL).date())
    args = parser.parse_args()
    import exchange_calendars as xcals
    if not xcals.get_calendar("XKRX").is_session(args.session.isoformat()):
        print(f"{args.session}: no KRX session")
        return
    state = json.loads(args.state.read_text(encoding="utf-8")) if args.state.exists() else {}
    if state.get("last_session") == args.session.isoformat():
        print(f"{args.session}: already processed")
        return
    if not args.scan.is_file():
        raise SystemExit("Latest full scan not restored")
    from entry_policy import score_floor
    from exit_policy import classify_asset
    report = json.loads(args.scan.read_text(encoding="utf-8-sig"))
    rows = [dict(row, fund=classify_asset(row)[0] == "fund") for row in report.get("results", [])
            if row.get("market") == "KR" and row.get("company_forecast")]
    picks = run(rows, daily_bars({r["symbol"] for r in rows}), args.session, state, score_floor)
    args.state.write_text(json.dumps(state, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(f"TARGET_UPSIDE rows={len(rows)} picks={len(picks)} " + ", ".join(p["symbol"] for p in picks))
    if picks and os.getenv("TARGET_UPSIDE_ALERTS", "false").lower() == "true":
        print(f"Telegram sent: {LABEL} ({send_lines(alert_lines(picks))} parts)")


if __name__ == "__main__":
    main()
