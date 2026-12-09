"""Predict a pre-breakout +10% move, as an uncalibrated ranking (not an order signal)."""
from functools import lru_cache
from pathlib import Path
import math
import json

HORIZON = 3
MOVE = .10
VERSION = 1
MODEL_PATH = Path(__file__).with_name("early_surge_weights.json")
FEATURES = ("distance_high", "return5", "relative5", "demand", "compression", "close_location",
            "distance_ma20", "liquidity_log", "index5")


def features(bars, benchmark):
    """Input: 21 completed OHLCV tuples and 6 aligned benchmark closes, oldest first."""
    if len(bars) != 21 or len(benchmark) != 6:
        return None
    if not all(math.isfinite(v) and v > 0 for b in bars for v in b) or not all(
            math.isfinite(v) and v > 0 for v in benchmark):
        return None
    if any(not l <= min(o,c) <= max(o,c) <= h for o,h,l,c,v in bars):
        return None
    close = bars[-1][3]
    high = max(x[1] for x in bars[:-1])
    gap = high/close-1
    if not .015 <= gap <= .18 or close <= 1000:
        return None
    average = sum(x[3]*x[4] for x in bars[:-1])/20
    if min(average, close*bars[-1][4]) < 4e9:
        return None
    slow = max(b[1] for b in bars[:-5])-min(b[2] for b in bars[:-5])
    if slow <= 0:
        return None
    fast = max(b[1] for b in bars[-5:])-min(b[2] for b in bars[-5:])
    r5 = close/bars[-6][3]-1
    idx5 = benchmark[-1]/benchmark[0]-1
    _, h, l, _, volume = bars[-1]
    return (gap, r5, r5-idx5, math.log(volume/(sum(b[4] for b in bars[:-1])/20)),
            fast/slow, (close-l)/(h-l) if h>l else .5,
            close/(sum(b[3] for b in bars[-20:])/20)-1, math.log(average/4e9), idx5)


def label(future):
    """Next-session open as proxy; stop first if the order of extremes is unknown."""
    if len(future) != HORIZON or not all(
            all(math.isfinite(v) and v > 0 for v in b) for b in future):
        return None
    entry = future[0][0]
    stop, target = entry*.97, entry*(1+MOVE)
    for opening, high, low, _, _ in future:
        if opening >= target:
            return 1
        if low <= stop:
            return 0
        if high >= target:
            return 1
    return 0


@lru_cache(maxsize=1)
def weights():
    try:
        model = json.loads(MODEL_PATH.read_text(encoding="utf-8"))
        if model["version"] != VERSION or tuple(model["features"]) != FEATURES:
            return None
        return model
    except (OSError, ValueError, TypeError, KeyError):
        return None


def score(values, as_of):
    """Report rank tier only; never report the fitted logistic output as a probability."""
    model = weights()
    if (not model or not isinstance(as_of,str) or as_of < model["available_from"]
            or values is None or len(values) != len(FEATURES)
            or any(not math.isfinite(x) for x in values)):
        return None
    z = model["intercept"] + sum(
        w*max(-5,min(5,(x-m)/s))
        for x,m,s,w in zip(values,model["mean"],model["scale"],model["coef"],strict=True))
    return dict(rank_score=round(z,5), high=z >= model["validation_cut"],
                validation=model["validation"], horizon_sessions=HORIZON, target_pct=10)
