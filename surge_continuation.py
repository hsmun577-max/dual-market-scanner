"""Conservative overnight continuation filter, not a calibrated probability model."""
from datetime import date, datetime, time
from decimal import Decimal
from zoneinfo import ZoneInfo

from candidate_selection import liquidity_rejection_reason, MIN_DEMAND_VOLUME_RATIO
from catalyst_policy import stamp
from supply_flow import number

GAIN_CAP = 10
KST = ZoneInfo("Asia/Seoul")


def above_gain_cap(ask, prior_close):
    ask, prior_close = number(ask), number(prior_close)
    return (ask is not None and prior_close is not None and ask > 0 and prior_close > 0
            and Decimal(str(ask)) > Decimal(str(prior_close)) * (1 + Decimal(GAIN_CAP) / 100))


def assess(company, instrument, bars, quote, volume_ratio, at, previous, catalyst):
    """Only a recent verified catalyst plus sustained participation can qualify.

    Pre-open, historical, or future information never substitutes for a live
    entry. The caller separately applies its usual cost, routing and stop checks.
    """
    from preopen_signals import next_session

    indicators = company.get("price_indicators") or {}
    if (company.get("filing_status") != "checked" or indicators.get("data_date") != previous
            or number(indicators.get("price")) is None or company.get("nonchart_risk")):
        return "continuation_evidence_unverified", {}
    if liquidity_rejection_reason({**instrument, "indicators": indicators}, "KR"):
        return "continuation_liquidity", {}
    if (number(indicators.get("volume_ratio")) or 0) < MIN_DEMAND_VOLUME_RATIO:
        return "continuation_previous_volume", {}
    known = stamp(catalyst.get("observed_at"))
    recent_since = datetime.combine(date.fromisoformat(previous), time(15, 30), KST)
    if (catalyst.get("eligible") is not True or not catalyst.get("source") or not known
            or not recent_since <= known <= at):
        return "continuation_catalyst_unverified", {}
    # Use the existing same-clock comparison for the breakout. The two later
    # bars need not exceed the breakout, but cannot lose most of their volume.
    if set(bars) != set(range(5)) or volume_ratio < 2:
        return "continuation_demand_unconfirmed", {}
    high, low = max(b["high"] for b in bars.values()), min(b["low"] for b in bars.values())
    if (high <= low
            or min(bars[4]["close"], quote["bid"]) < low + (high - low) * .75
            or bars[3]["volume"] + bars[4]["volume"] < bars[2]["volume"]
            or min(bars[3]["close"], bars[4]["close"]) < bars[0]["open"]):
        return "continuation_demand_unconfirmed", {}
    return None, {"next_session": next_session(at.astimezone(KST).date().isoformat(), "KR"),
                  "catalyst_kind": catalyst.get("kind"), "catalyst_at": known.isoformat(),
                  "assessment": "positive_continuation_setup", "probability_calibrated": False}
