"""Explicitly authorized live alert pilot, separate from researched profitability."""
from candidate_selection import MIN_AVERAGE_TURNOVER
from math import isfinite

WINDOWS = frozenset({"KRX", "NXT", "US-early", "US-late", "US-open"})
# Trial floors selected within the user's proposed intervals, not fitted optima.
FLOORS = {"early_breakout": 1.4, "strong_catalyst": 1.5}
LABELS = {"early_breakout": "일반 초반 돌파", "strong_catalyst": "확인된 호재"}
STOCK_TYPES = frozenset({"EQUITY", "STOCK", "COMMON_STOCK", "COMMON STOCK"})


def decision(*, enabled, window, kind, company, session, ratio, original, catalyst):
    if not enabled or window not in WINDOWS or kind != "stock":
        return None
    profile = company.get("profile")
    profile = profile if isinstance(profile, dict) else {}
    stock_type = str(company.get("quote_type") or profile.get("quote_type") or "").upper()
    if stock_type not in STOCK_TYPES:
        return None
    indicators = company.get("price_indicators") or {}
    if not session or indicators.get("data_date") != session:
        return None
    market = "US" if window.startswith("US-") else "KR"
    turnover = indicators.get("average_turnover_20d")
    if type(turnover) not in (int, float) or not isfinite(turnover) or turnover < MIN_AVERAGE_TURNOVER[market]:
        return None
    route = "strong_catalyst" if catalyst else "early_breakout"
    floor = FLOORS[route]
    if (type(ratio) not in (int, float) or not isfinite(ratio)
            or not floor <= ratio < original):
        return None
    return dict(route=route, floor=floor, baseline_floor=original)
