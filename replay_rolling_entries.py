"""Read-only replay: judge KRX candidates once per window or every five minutes, then
compare analysis-based exits with the fixed +6% take profit.

No orders, no Telegram, no secrets. Candidates are the symbols the live collector
actually judged (read from retained Korea intraday run logs), plus any symbols named
with ``--extra``. Five-minute bars come from Yahoo Finance, which keeps about 60 days.

Entry checks reuse the live functions ``evaluate_first_pullback`` and
``evaluate_resistance_hold`` unchanged. Bars carry no bid/ask, so the quote handed to
them is the confirmation close with zero spread; spread and quote-age checks therefore
pass in this replay and the result is an upper bound on what the live gate would allow.

Stops are the owner's: -3% on a single stock, -2% on a fund. They are never loosened.
"""
from __future__ import annotations

import argparse
import io
import json
import math
import os
import re
import subprocess
import zipfile
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from kis_intraday import evaluate_first_pullback, evaluate_resistance_hold

SEOUL = ZoneInfo("Asia/Seoul")
BAR = timedelta(minutes=5)
SLOTS = 5  # the live decision uses five five-minute bars (25 minutes)
# Window openings the live collector judges once: KRX daily, leaders, afternoon.
LIVE_ANCHORS = (time(9, 0), time(10, 5), time(13, 15))
FIRST_ANCHOR, LAST_ANCHOR = time(9, 0), time(14, 50)
STOCK_STOP, FUND_STOP = 0.03, 0.02
FUND_NAME = re.compile(r"KODEX|TIGER|KBSTAR|RISE|ACE|SOL|HANARO|KOSEF|ARIRANG|PLUS|TIMEFOLIO|ETF|ETN",
                       re.IGNORECASE)
VERDICT_LINE = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})\.\d+Z KRX ([0-9A-Z]{6}) 판정 (\S+)")
EXIT_MODES = ("fixed_6pct", "resistance", "atr", "volume_trail")


# ---------------------------------------------------------------- candidates

def judged_symbols(log_text):
    """{session date: {symbol: verdict}} from one collector log (KRX lines only)."""
    found = defaultdict(dict)
    for line in log_text.splitlines():
        match = VERDICT_LINE.match(line.lstrip("\ufeff"))
        if not match:
            continue
        stamp = datetime.fromisoformat(match.group(1) + "+00:00").astimezone(SEOUL)
        found[stamp.date()][match.group(2)] = match.group(3)
    return found


def logged_candidates(repo, start, end):
    """Every KRX symbol the live collector judged between ``start`` and ``end``."""
    runs = []
    for page in range(1, 30):
        batch = json.loads(subprocess.run(
            ["gh", "api", f"repos/{repo}/actions/workflows/kis-intraday.yml/runs?per_page=100&page={page}"
             f"&created={start.isoformat()}..{end.isoformat()}", "--jq", "[.workflow_runs[].id]"],
            check=True, capture_output=True, text=True).stdout)
        runs.extend(batch)
        if len(batch) < 100:
            break
    sessions = defaultdict(dict)
    for run in runs:
        raw = subprocess.run(["gh", "api", f"repos/{repo}/actions/runs/{run}/logs"],
                             capture_output=True).stdout
        try:
            archive = zipfile.ZipFile(io.BytesIO(raw))
        except zipfile.BadZipFile:
            continue
        for name in archive.namelist():
            if name.endswith(".txt") and "/" not in name:
                for day, rows in judged_symbols(archive.read(name).decode("utf-8", "replace")).items():
                    sessions[day].update(rows)
    return sessions


# ---------------------------------------------------------------- bars

def to_bars(frame):
    """Yahoo frame -> {session date: [bar dicts in time order]} in Seoul time."""
    days = defaultdict(list)
    for stamp, row in frame.iterrows():
        values = [row.get(key) for key in ("Open", "High", "Low", "Close", "Volume")]
        if any(v is None or (isinstance(v, float) and math.isnan(v)) for v in values):
            continue
        o, h, l, c, v = (float(x) for x in values)
        if v <= 0 or c <= 0:
            continue
        start = stamp.to_pydatetime().astimezone(SEOUL)
        days[start.date()].append(dict(start=start, open=o, high=h, low=l, close=c, volume=v,
                                       trade_value=v * (h + l + c) / 3))
    return dict(days)


def daily_summary(days):
    """{date: (high, low, close)} from the five-minute bars of each session."""
    return {day: (max(b["high"] for b in bars), min(b["low"] for b in bars), bars[-1]["close"])
            for day, bars in days.items() if bars}


def atr(daily, before, length=14):
    dates = sorted(d for d in daily if d < before)[-(length + 1):]
    if len(dates) < 2:
        return None
    ranges = []
    for prev, cur in zip(dates, dates[1:]):
        high, low, _ = daily[cur]
        prev_close = daily[prev][2]
        ranges.append(max(high - low, abs(high - prev_close), abs(low - prev_close)))
    return sum(ranges) / len(ranges)


def same_slot_baseline(days, day, clock, sessions=5):
    """Mean volume of the bar starting at ``clock`` over the prior sessions."""
    volumes = []
    for prior in sorted(d for d in days if d < day)[-sessions:]:
        for bar in days[prior]:
            if bar["start"].time() == clock:
                volumes.append(bar["volume"])
                break
    return sum(volumes) / len(volumes) if len(volumes) >= 3 else None


# ---------------------------------------------------------------- entries

def window(bars, anchor):
    by_start = {b["start"].time(): b for b in bars}
    clock = datetime.combine(date(2000, 1, 1), anchor)
    picked = {}
    for slot in range(SLOTS):
        bar = by_start.get((clock + slot * BAR).time())
        if bar is None:
            return None
        picked[slot] = bar
    return picked


def judge(days, day, anchor, *, fund):
    """Live entry checks on the 25 minutes from ``anchor``. Returns a signal or None."""
    bars = window(days[day], anchor)
    if bars is None:
        return None
    at = bars[4]["start"] + BAR
    close = bars[4]["close"]
    quote = dict(bid=close, ask=close, spread_pct=0.0, event_time=at.isoformat())
    breakout_clock = (datetime.combine(day, anchor) + 2 * BAR).time()
    baseline = same_slot_baseline(days, day, breakout_clock)
    for name, check in (("first_pullback", evaluate_first_pullback),
                        ("resistance_hold", evaluate_resistance_hold)):
        status, metrics, limit = check(bars, quote, at, baseline, overseas=False, fund=fund)
        if metrics is not None:
            return dict(strategy=name, status=status, at=at, limit=float(limit),
                        volume_ratio=round(metrics[0], 3), resistance=max(bars[0]["high"], bars[1]["high"]))
    return None


def first_signal(days, day, anchors, *, fund):
    for anchor in anchors:
        signal = judge(days, day, anchor, fund=fund)
        if signal is not None:
            return signal
    return None


def rolling_anchors():
    clock = datetime.combine(date(2000, 1, 1), FIRST_ANCHOR)
    while clock.time() <= LAST_ANCHOR:
        yield clock.time()
        clock += BAR


# ---------------------------------------------------------------- exits

def resistance_target(daily, day, entry, fallback):
    prior = sorted(d for d in daily if d < day)
    levels = []
    if prior:
        levels.append(daily[prior[-1]][0])
        levels.append(max(daily[d][0] for d in prior[-20:]))
        levels.append(max(daily[d][0] for d in prior))
    above = [level for level in levels if level >= entry * 1.01]
    return min(above) if above else fallback


def simulate(path, entry, stop_pct, mode, *, target=None, atr_value=None):
    """Walk bars after the fill; a bar that reaches the stop and a target counts as the stop."""
    stop = entry * (1 - stop_pct)
    peak = entry
    peak_volume = 0.0
    for bar in path:
        if bar["low"] <= stop:
            return min(bar["open"], stop), bar["start"], "stop"
        peak = max(peak, bar["high"])
        peak_volume = max(peak_volume, bar["volume"])
        if mode == "fixed_6pct" and bar["high"] >= entry * 1.06:
            return max(bar["open"], entry * 1.06), bar["start"], "target"
        if mode == "resistance" and target and bar["high"] >= target:
            return max(bar["open"], target), bar["start"], "target"
        if mode == "atr" and atr_value:
            if bar["high"] >= entry + 2 * atr_value:
                return max(bar["open"], entry + 2 * atr_value), bar["start"], "target"
            if peak >= entry + atr_value:
                stop = max(stop, peak - atr_value)
        if mode == "volume_trail" and peak >= entry * 1.02:
            if bar["volume"] <= 0.5 * peak_volume and bar["close"] <= peak * 0.985:
                return bar["close"], bar["start"], "trail"
    return path[-1]["close"], path[-1]["start"], "time"


def trade(days, daily, day, signal, *, fund, hold_sessions, cost_bps):
    sessions = [d for d in sorted(days) if d >= day][:hold_sessions]
    path = [bar for d in sessions for bar in days[d] if bar["start"] >= signal["at"]]
    if not path or path[0]["low"] > signal["limit"]:
        return None  # the limit order would not have filled on the next bar
    entry = min(path[0]["open"], signal["limit"])
    stop_pct = FUND_STOP if fund else STOCK_STOP
    atr_value = atr(daily, day)
    fallback = entry + 2 * atr_value if atr_value else entry * 1.06
    target = resistance_target(daily, day, entry, fallback)
    result = dict(entry=round(entry, 2), entry_at=path[0]["start"].isoformat(), stop_pct=stop_pct,
                  exits={})
    for mode in EXIT_MODES:
        price, when, reason = simulate(path, entry, stop_pct, mode, target=target, atr_value=atr_value)
        net = (price / entry - 1) * 100 - cost_bps / 100
        result["exits"][mode] = dict(exit=round(price, 2), at=when.isoformat(), reason=reason,
                                     net_pct=round(net, 2))
    return result


# ---------------------------------------------------------------- report

def summarize(trades):
    out = {}
    for mode in EXIT_MODES:
        nets = [t["exits"][mode]["net_pct"] for t in trades]
        if not nets:
            out[mode] = dict(trades=0)
            continue
        wins = sum(1 for n in nets if n > 0)
        out[mode] = dict(trades=len(nets), win_rate=round(wins / len(nets) * 100, 1),
                         avg_net_pct=round(sum(nets) / len(nets), 2),
                         total_net_pct=round(sum(nets), 2), worst_pct=min(nets), best_pct=max(nets))
    return out


def markdown(report):
    names = {"fixed_6pct": "+6% 고정 익절", "resistance": "저항선 매도", "atr": "변동성(ATR) 매도",
             "volume_trail": "거래량 꺾임 추적"}
    lines = ["# 장중 반복 판정·매도 방식 비교 (읽기 전용 재현)", "",
             f"기간 {report['start']} ~ {report['end']}, 후보 {report['candidate_rows']}건, "
             f"5분봉 확보 {report['symbols_with_bars']}종목", ""]
    for entry_mode, label in (("live", "지금 방식 (창 시작 25분에 한 번)"), ("rolling", "장중 5분마다 판정")):
        block = report[entry_mode]
        lines += [f"## {label}: 매수 신호 {block['signals']}건, 체결 {len(block['trades'])}건", "",
                  "| 매도 방식 | 거래 | 승률 | 평균(비용 후) | 합계 | 최악 |", "|---|---|---|---|---|---|"]
        for mode in EXIT_MODES:
            s = block["summary"][mode]
            if not s.get("trades"):
                lines.append(f"| {names[mode]} | 0 | - | - | - | - |")
                continue
            lines.append(f"| {names[mode]} | {s['trades']} | {s['win_rate']}% | {s['avg_net_pct']}% | "
                         f"{s['total_net_pct']}% | {s['worst_pct']}% |")
        lines.append("")
    if report["watched"]:
        lines += ["## 지정 종목", ""]
        for row in report["watched"]:
            lines.append(f"- {row['symbol']} {row['session']} {row['mode']}: {row['result']}")
    lines += ["", "호가가 없어 스프레드·호가 시각 검사는 통과로 처리했습니다. 실제보다 신호가 많게 나올 수 있습니다."]
    return "\n".join(lines) + "\n"


def run(sessions, frames, *, extra, hold_sessions, cost_bps, funds):
    for day in list(sessions):
        for symbol in extra:
            sessions[day].setdefault(symbol, "extra")
    report = dict(candidate_rows=sum(len(v) for v in sessions.values()), symbols_with_bars=len(frames),
                  live=dict(signals=0, trades=[]), rolling=dict(signals=0, trades=[]), watched=[])
    for day, symbols in sorted(sessions.items()):
        for symbol in sorted(symbols):
            days = frames.get(symbol)
            if not days or day not in days:
                continue
            daily = daily_summary(days)
            fund = symbol in funds
            for mode, anchors in (("live", LIVE_ANCHORS), ("rolling", tuple(rolling_anchors()))):
                signal = first_signal(days, day, anchors, fund=fund)
                outcome = None
                if signal is not None:
                    report[mode]["signals"] += 1
                    outcome = trade(days, daily, day, signal, fund=fund, hold_sessions=hold_sessions,
                                    cost_bps=cost_bps)
                    if outcome is not None:
                        outcome.update(symbol=symbol, session=day.isoformat(), strategy=signal["strategy"],
                                       signal_at=signal["at"].isoformat(), volume_ratio=signal["volume_ratio"])
                        report[mode]["trades"].append(outcome)
                if symbol in extra:
                    report["watched"].append(dict(
                        symbol=symbol, session=day.isoformat(), mode=mode,
                        result="신호 없음" if signal is None else
                        ("미체결" if outcome is None else
                         f"{signal['at'].strftime('%H:%M')} 신호, " + ", ".join(
                             f"{m} {outcome['exits'][m]['net_pct']}%" for m in EXIT_MODES))))
    for mode in ("live", "rolling"):
        report[mode]["summary"] = summarize(report[mode]["trades"])
    return report


def download(symbols):
    """Yahoo five-minute bars and fund flags; tries KOSPI (.KS) then KOSDAQ (.KQ)."""
    import yfinance as yf
    frames, funds = {}, set()
    for symbol in sorted(symbols):
        for suffix in (".KS", ".KQ"):
            ticker = yf.Ticker(symbol + suffix)
            frame = ticker.history(period="60d", interval="5m", auto_adjust=False, prepost=False)
            if frame is not None and not frame.empty:
                frames[symbol] = to_bars(frame)
                try:
                    info = ticker.get_info() or {}
                except Exception:  # profile lookups are optional; the stock stop is the fallback
                    info = {}
                label = " ".join(str(info.get(k) or "") for k in ("quoteType", "shortName", "longName"))
                if "ETF" in label.upper() or FUND_NAME.search(label):
                    funds.add(symbol)
                break
    return frames, funds


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    today = datetime.now(SEOUL).date()
    parser.add_argument("--start", type=date.fromisoformat, default=today - timedelta(days=14))
    parser.add_argument("--end", type=date.fromisoformat, default=today)
    parser.add_argument("--extra", default="034020,011070")
    parser.add_argument("--hold-sessions", type=int, default=3)
    parser.add_argument("--cost-bps", type=float, default=25.0)
    parser.add_argument("--output", type=Path, default=Path("rolling-entry-replay.json"))
    args = parser.parse_args()
    extra = [s.strip() for s in args.extra.split(",") if s.strip()]
    sessions = logged_candidates(os.environ["GITHUB_REPOSITORY"], args.start, args.end)
    symbols = {s for rows in sessions.values() for s in rows} | set(extra)
    frames, funds = download(symbols)
    report = run(sessions, frames, extra=extra, hold_sessions=args.hold_sessions,
                 cost_bps=args.cost_bps, funds=funds)
    report.update(start=args.start.isoformat(), end=args.end.isoformat(), orders_sent=False,
                  telegram_sent=False)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    text = markdown(report)
    print(text)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
            summary.write(text)


if __name__ == "__main__":
    main()
