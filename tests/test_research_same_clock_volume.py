from copy import deepcopy

import pytest

from research_same_clock_volume import audit


def snap():
    core = dict(complete_bars=True, quote_age_ok=True, same_slot_baseline=True,
                spread_ok=True, context="supported", slot_3_break=True)
    return {"signal_at": "2026-12-17T09:25:00+09:00", "entry_gates": {
        "pass": {**core, "same_slot_volume": 1.2},
        "volume_only": {**core, "same_slot_volume": 3.05, "slot_3_break": False},
        "no_book": {**core, "same_slot_volume": 2, "quote_age_ok": False},
        "missing": core,
        "event": {**core, "same_slot_volume": 3.5, "context": "event_risk"},
    }}


def test_thresholds_keep_missing_and_breakout_separate():
    row = audit([("KRX", snap())])["by_window"]["KRX"]
    assert len(row["floor_sweep"]) == 26
    assert row["floor_sweep"]["1.2"] == {"volume_alone": 2, "measured_volume_and_breakout": 1}
    assert row["floor_sweep"]["3.0"] == {"volume_alone": 1, "measured_volume_and_breakout": 0}
    assert row["band_counts"] == {"1.2": 1, ">=3.0": 1}
    assert row["stages"] == {"archived": 5, "core_missing_or_failed": 1, "event_risk_excluded": 1,
                             "ratio_or_breakout_unmeasured": 1}
    assert row["counterfactual_buys"] is row["net_return"] is None


def test_market_windows_are_separate_and_duplicate_decisions_fail():
    payload = snap()
    assert set(audit([("KRX", payload), ("NXT", deepcopy(payload))])["by_window"]) == {"KRX", "NXT"}
    with pytest.raises(ValueError, match="duplicate"):
        audit([("KRX", payload), ("KRX", deepcopy(payload))])
    assert not audit([("KRX", {"signal_at": payload["signal_at"]})])["by_window"]


def test_requested_strategy_ranges_are_research_only():
    result = audit([("KRX", snap())])
    plan = result["strategy_research_plan"]
    assert plan["research_only"] and plan["no_volume_control"]
    assert not plan["operating_rules_changed"]
    assert result["strategy_results"] is None
    assert len(plan["strategies"]) == 12
    assert plan["strategies"]["first_pullback"]["priority_grid"] == [
        "0.5", "0.6", "0.7", "0.8", "0.9", "1.0"]
    assert plan["strategies"]["pullback_resumption"]["priority_grid"][-1] == "1.6"
    assert plan["strategies"]["strong_catalyst"]["priority_grid"][-1] == "2.5"
    assert plan["strategies"]["post_crash_rebound"]["priority_grid"] == []
