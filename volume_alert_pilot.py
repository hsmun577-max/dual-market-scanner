"""Explicitly authorized live alert pilot, separate from researched profitability."""
from candidate_selection import MIN_AVERAGE_TURNOVER
from math import isfinite
from volume_research_policy import HYPOTHESES

WINDOWS = frozenset({"KRX", "NXT", "US-early", "US-late", "US-open"})
# Trial floors selected within the user's proposed intervals, not fitted optima.
FLOORS = {"early_breakout": 1.4, "strong_catalyst": 1.5}
BANDS = {key: tuple(map(float, bounds)) for key, bounds in HYPOTHESES.items()}


def in_band(strategy, ratio):
    limits = BANDS.get(strategy)
    return bool(limits and type(ratio) in (int, float) and isfinite(ratio) and limits[0] <= ratio <= limits[1])


LABELS = {"early_breakout": "일반 초반 돌파", "strong_catalyst": "확인된 호재"}
STOCK_TYPES = frozenset({"EQUITY", "STOCK", "COMMON_STOCK", "COMMON STOCK"})


def verified_stock(window, kind, company, session):
    if window not in WINDOWS or kind != "stock":
        return False
    profile = company.get("profile")
    profile = profile if isinstance(profile, dict) else {}
    stock_type = str(company.get("quote_type") or profile.get("quote_type") or "").upper()
    if stock_type not in STOCK_TYPES:
        return False
    indicators = company.get("price_indicators") or {}
    if not session or indicators.get("data_date") != session:
        return False
    market = "US" if window.startswith("US-") else "KR"
    turnover = indicators.get("average_turnover_20d")
    return (type(turnover) in (int, float) and isfinite(turnover)
            and turnover >= MIN_AVERAGE_TURNOVER[market])


def decision(*, enabled, window, kind, company, session, ratio, original, catalyst):
    if not enabled or not verified_stock(window, kind, company, session):
        return None
    route = "strong_catalyst" if catalyst else "early_breakout"
    floor = FLOORS[route]
    if not in_band(route, ratio) or ratio >= original:
        return None
    return dict(route=route, floor=floor, baseline_floor=original)

def daily_observations(company):
    """Completed daily basis only; a watch label, never a live entry."""
    from early_entry_track import setup
    i = company.get("price_indicators") or {}
    if i.get("breakdown") or i.get("overheated") or company.get("nonchart_risk"):
        return []
    ratio = i.get("volume_ratio")
    if type(ratio) not in (int, float) or not isfinite(ratio):
        return []
    output = []
    structure = i.get("swing_base") or i.get("prebreak_watch") or {}
    relative = i.get("relative_strength")
    if (.8 <= ratio <= 1.2 and structure.get("kind") == "compression"
            and i.get("obv_rising") is True and type(relative) in (int, float)
            and isfinite(relative) and relative > 0):
        output.append(f"매집 관찰 {ratio:.2f}배")
    if 1.2 <= ratio <= 1.5 and setup(i, minimum_volume=1.2):
        output.append(f"추세 전환 관찰 {ratio:.2f}배")
    return output
