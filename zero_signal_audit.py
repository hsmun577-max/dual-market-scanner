"""Point-in-time diagnostic; never adjusts gates or promotes a signal."""
from collections import Counter

DATA_BLOCKS = frozenset({
    "stale_quote", "missing_quote", "quote_unavailable", "historical_volume_unverified",
    "missing_pullback_bars", "missing_bars", "incomplete_tape", "analysis_incomplete",
    "composite_assessment_incomplete", "continuation_reference_unverified",
    "experimental_pullback_volume_unconfirmed", "missing_opening_bars",
})
TIMING_BLOCKS = frozenset({"extended_price", "price_above_entry", "above_entry_limit",
                           "entry_price_exceeded", "gain_above_cap", "price_above_limit"})


def live(decisions, gates, *, conflicts=None, assigned=None):
    counts = Counter(decisions.values())
    unassigned = assigned is None
    return {
        "scope": "assigned_intraday_symbols",
        "assigned": None if unassigned else len(set(assigned)),
        "recorded": len(decisions),
        "no_decision_record": None if unassigned else len(set(assigned) - decisions.keys()),
        "buy_signals": counts["buy_signal"],
        "data_blocks": dict(sorted((k, v) for k, v in counts.items() if k in DATA_BLOCKS)),
        "timing_blocks": dict(sorted((k, v) for k, v in counts.items() if k in TIMING_BLOCKS)),
        "strategy_conflicts": dict(conflicts or {}),
        "status_counts": dict(sorted(counts.items())),
        "recorded_breakout": sum(row.get("slot_3_break") is True for row in gates.values()),
        "state": "no_decision_records" if not decisions else
                 "signal_recorded" if counts["buy_signal"] else "no_signal_in_recorded_scope",
        "marketwide_opportunity_absence_established": False,
    }


def full(freshness, funnels, evaluations):
    result = {}
    for market, price in freshness.items():
        funnel, evaluation = funnels.get(market) or {}, evaluations.get(market) or {}
        n = evaluation.get("evaluated", 0)
        result[market] = {
            "scope": "daily_analysis_not_live",
            "expected_session": price.get("expected_session"),
            "fresh": price.get("fresh"),
            "stale": price.get("stale"),
            "no_usable_history": price.get("no_usable_history"),
            "research_pool": funnel.get("entry_research_pool"),
            "not_selected_for_deep_analysis": funnel.get("not_selected_for_company_analysis"),
            "evaluated": n,
            "outcomes": dict(evaluation.get("counts") or {}),
            "live_decision": "not_run_by_full_daily_scan",
            "state": "conditional_analysis_recorded" if n else "not_evaluated",
        }
    return result


def mail_status(delivery):
    if delivery.get("sent") is True and (delivery.get("parts_sent") or 0) > 0:
        return "accepted_by_telegram"
    if (delivery.get("parts_sent") or 0) > 0:
        return "partial_acceptance"
    if delivery.get("suppressed_by_gate"):
        return "not_attempted_delivery_gate"
    return "acceptance_unconfirmed"


def volume_sensitivity(gates, floors=(1.2, 1.4, 1.5, 1.6, 1.8, 2.0)):
    import math
    pairs = [r for r in gates.values()
             if all(r.get(k) is True for k in ("complete_bars", "same_slot_baseline",
                                              "quote_age_ok", "spread_ok"))
             and type(r.get("same_slot_volume")) in (float, int)
             and math.isfinite(r["same_slot_volume"]) and r["same_slot_volume"] >= 0]
    return {"paired": len(pairs), "not_paired": len(gates) - len(pairs),
            "basis": "archived_same_session_same_slot",
            "profitability_evaluated": False,
            "grid": [{"floor": f, "volume_gate": sum(r["same_slot_volume"] >= f for r in pairs),
                      "volume_and_breakout": sum(r["same_slot_volume"] >= f and
                          r.get("slot_3_break") is True for r in pairs)} for f in floors]}
