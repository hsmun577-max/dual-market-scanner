"""시장 분위기: one of four moods per market, from the market's own index.

* 강한 상승: index close above its 20-day average, the 20-day above the 60-day, and the
  20-day higher than five sessions ago;
* 하락: the mirror of that;
* 변동성 큼: neither, and volatility is high. Korea: the index's 20-day realized volatility
  is in the top 20% of the past year. US: VIX closed at 25 or more;
* 횡보: everything else.

Korean stocks use their own market's index (KOSPI for .KS, KOSDAQ for .KQ); US stocks use
SPY with VIX. Only completed sessions before the decision day are read.

Research behind the switching rules (6 years of daily bars, next-open entry, -3% stop):
Korea's 목표가 상승 후보 averaged +0.45% in 강한 상승 and lost elsewhere (횡보 -0.66%);
US 목표가 상승 후보 averaged +0.54% in 강한 상승 and +1.76% in 횡보, US 조용한 상승 +0.99%
in 횡보; in US 하락 or VIX 25+ no strategy beat buying any stock. Small, year-dependent
edges on today's universe (delisted stocks missing), so these are tested rules, not proof.
"""
from __future__ import annotations

import math
import statistics as st
from datetime import date

STRONG_UP, RANGE, DOWN, VOLATILE = "강한 상승", "횡보", "하락", "변동성 큼"
MOODS = (STRONG_UP, RANGE, DOWN, VOLATILE)
INDEX = {"KS": "^KS11", "KQ": "^KQ11", "US": "SPY"}
VIX_HIGH = 25.0


def _ma(closes, t, n):
    return sum(closes[t - n + 1:t + 1]) / n


def classify(bars, *, vix=None):
    """Mood at the last bar. ``bars`` are (date, open, high, low, close[, volume]) oldest first.

    With ``vix`` (the latest VIX close) the US volatility test is used; without it, the
    index's own 20-day volatility against its past year.
    """
    closes = [b[4] for b in bars]
    t = len(closes) - 1
    if t < 65:
        return None
    m20, m60, m20_before = _ma(closes, t, 20), _ma(closes, t, 60), _ma(closes, t - 5, 20)
    if closes[t] > m20 > m60 and m20 > m20_before:
        return STRONG_UP
    if closes[t] < m20 < m60 and m20 < m20_before:
        return DOWN
    if vix is not None:
        high = vix >= VIX_HIGH
    else:
        returns = [closes[i] / closes[i - 1] - 1 for i in range(1, len(closes))]

        def vol(end):  # 20 returns ending at close ``end``
            return st.pstdev(returns[end - 20:end]) * math.sqrt(252)

        past = [vol(k) for k in range(max(21, t - 250), t)]
        high = len(past) >= 60 and vol(t) >= sorted(past)[int(len(past) * 0.8)]
    return VOLATILE if high else RANGE


def index_key(symbol, market):
    if market == "US":
        return "US"
    return "KQ" if str(symbol).upper().endswith(".KQ") else "KS"


def _history(ticker, before):
    import yfinance as yf
    frame = yf.Ticker(ticker).history(period="2y", interval="1d", auto_adjust=True)
    return [(stamp.date(), float(r.Open), float(r.High), float(r.Low), float(r.Close))
            for stamp, r in frame.iterrows() if r.Close > 0 and stamp.date() < before]


def current(keys, before: date, history=_history):
    """Moods for the given index keys from sessions before ``before``; None where unavailable."""
    out = {}
    vix = None
    if "US" in keys:
        try:
            rows = history("^VIX", before)
            vix = rows[-1][4] if rows else None
        except Exception as error:  # a missing VIX must not invent a calm market
            print(f"market mood: VIX unavailable ({type(error).__name__})")
    for key in keys:
        try:
            bars = history(INDEX[key], before)
            out[key] = (classify(bars, vix=vix) if key == "US" and vix is not None
                        else None if key == "US" else classify(bars))
        except Exception as error:
            print(f"market mood: {INDEX[key]} unavailable ({type(error).__name__})")
            out[key] = None
    return out
