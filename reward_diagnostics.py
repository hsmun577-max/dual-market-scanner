"""Read-only entry economics; never promote an observation into a buy signal."""
import math

from entry_policy import MIN_NET_REWARD_RISK, ROUND_TRIP_COST_FLOOR, reward_check
from exit_policy import exit_policy_for

# Comparison hypotheses only. Production policy remains in entry_policy.
COMPARISON_FLOORS = (1.0, MIN_NET_REWARD_RISK, 2.0)


def positive(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value > 0)


def completed_structure(bars, price):
    """Nearest confirmed daily swing levels from completed bars, without future bars.

    A local extremum has a completed candle on each side. No visible local target
    means no target; a historical resistance is never extrapolated beyond the data.
    """
    if not positive(price) or len(bars) < 3 or any(
            len(b) != 2 or not all(map(positive, b)) or b[1] > b[0] for b in bars):
        return {}
    highs = [bars[i][0] for i in range(1, len(bars)-1)
             if bars[i][0] > max(bars[i-1][0], bars[i+1][0], price)]
    lows = [bars[i][1] for i in range(1, len(bars)-1)
            if bars[i][1] < min(bars[i-1][1], bars[i+1][1], price)]
    return dict(support=max(lows, default=None), resistance=min(highs, default=None),
                basis="completed_daily_local_extrema", sessions=len(bars))


def upper_bound(target, policy, cost, minimum_ratio):
    """Raw theoretical cap before tick rounding, market/price/quote checks."""
    required = minimum_ratio * (policy.stop_pct + cost) + cost
    if not positive(target) or required > policy.take_profit_pct + 1e-12:
        return None
    return target / (1 + required)


def diagnostic(row, reference, *, bid=None, structural=None):
    """Explain the effect of costs and targets, not a prediction or a live entry.

    Forecast and chart target are labelled separately; no price is manufactured
    from a failed gate. A structural band is a mathematical study, not a plan.
    """
    if not positive(reference):
        return {}
    policy = exit_policy_for(row)
    forecast = row.get("company_forecast") or {}
    scenario = forecast.get("base_price")
    result = reward_check(row, reference, scenario, bid)
    # Use the exact cost rather than rounding the gate's display value.
    cost = ROUND_TRIP_COST_FLOOR
    if positive(bid) and bid <= reference:
        from entry_policy import NON_SPREAD_COST
        cost = max(cost, (reference - bid) / reference + NON_SPREAD_COST)
    structure = structural or {}
    support, resistance = structure.get("support"), structure.get("resistance")
    support = support if positive(support) and support < reference else None
    resistance = resistance if positive(resistance) and reference < resistance else None
    target = min(scenario, resistance) if positive(scenario) and resistance else None
    # Both the forecast and actual nearest overhead level must be known for a
    # structural comparison. Neither an analyst 12-month target nor +6% creates one.
    if target is not None and target <= 0:
        target = None
    from tradable_signal import floor_order_price
    order = dict(overseas=row.get("market") == "US", fund=policy.stop_pct == .02)

    def cap_for(value, floor):
        raw = upper_bound(value, policy, cost, floor)
        return floor_order_price(raw, **order) if raw and raw > 0 else None

    def compare(floor):
        scenario_cap = cap_for(scenario, floor)
        structural_cap = cap_for(target, floor)
        # Strict stop below known support; rounded/execution stop must still be
        # verified at the later quote. Don't advertise this as a permitted order.
        support_ceiling = (
            support / (1 - policy.stop_pct) if support else None)
        if structural_cap and support_ceiling:
            structural_cap = min(structural_cap, floor_order_price(support_ceiling, **order))
            # A rounded tick at the support ceiling is not strictly below support.
            from tradable_signal import krx_tick
            if structural_cap * (1-policy.stop_pct) >= support - 1e-9:
                step = .01 if order["overseas"] else krx_tick(structural_cap, fund=order["fund"])
                structural_cap = floor_order_price(structural_cap-step, **order)
        feasible = bool(support and structural_cap and structural_cap > support)
        # Compare at exactly the same reference price and assumed spread. These
        # booleans compare economics only; they do not evaluate entry conditions.
        ref_reward = min(scenario/reference-1, policy.take_profit_pct) if positive(scenario) else None
        net_ratio = ((ref_reward-cost)/(policy.stop_pct+cost)
                     if ref_reward is not None else None)
        return dict(minimum_ratio=floor, scenario_cap=scenario_cap,
                    structural_cap=structural_cap, structural_band_exists=feasible,
                    economics_pass_at_reference=(net_ratio is not None and net_ratio >= floor-1e-9))

    reward = result["gross_reward_pct"]
    net_gain = reward/100 - cost if reward is not None else None
    loss = policy.stop_pct + cost
    # Two-outcome break-even hit rate, not an estimated chance of success.
    break_even = loss/(loss+net_gain) if net_gain is not None and net_gain > 0 else None
    return dict(mode="comparison_only", actionable=False, reference=reference,
                reference_basis="actual_ask" if positive(bid) and bid <= reference else "reference_close",
                stop_pct=policy.stop_pct, default_take_profit_pct=policy.take_profit_pct,
                base_scenario=scenario if positive(scenario) else None,
                support=support, resistance=resistance, cost_pct=cost*100,
                net_reward_risk=result["net_reward_risk"], break_even_hit_rate=break_even,
                theoretical_max_ratio=(policy.take_profit_pct-cost)/loss,
                alternatives=[compare(floor) for floor in COMPARISON_FLOORS])
