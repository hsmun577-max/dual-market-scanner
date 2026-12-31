from datetime import datetime
from unittest.mock import patch

import pytest

from reward_diagnostics import completed_structure, diagnostic
from telegram_symbol_analysis import KST, render
import test_preopen_signals as preopen_tests
from preopen_signals import evaluate_preopen


def row(asset="stock"):
    return dict(symbol="ASML", name="ASML", market="US", asset_type=asset,
                company_forecast={"base_price": 1441.13},
                indicators={"price": 1375.28, "data_date": "2026-12-30"})


def test_stock_two_to_one_cannot_fit_fixed_six_percent_after_costs():
    result = diagnostic(row(), 1375.28, bid=1375.28 * .995,
                        structural={"support": 1352.51, "resistance": 1441.13})
    assert result["stop_pct"] == .03
    assert result["theoretical_max_ratio"] == pytest.approx(1.5)
    assert result["alternatives"][-1]["scenario_cap"] is None
    assert not result["alternatives"][-1]["structural_band_exists"]
    assert result["actionable"] is False
    assert not result.get("trade_ready")


def test_fund_policy_is_not_replaced_by_stock_stop():
    result = diagnostic(row("etf"), 100, bid=99.5)
    assert result["stop_pct"] == .02
    assert result["theoretical_max_ratio"] > 2
    assert result["alternatives"][-1]["scenario_cap"] is not None


def test_no_invented_structure_or_target_from_missing_information():
    r = row()
    r["company_forecast"] = {}
    result = diagnostic(r, 100)
    assert result["base_scenario"] is None
    assert result["break_even_hit_rate"] is None
    assert all(a["scenario_cap"] is None and not a["structural_band_exists"]
               for a in result["alternatives"])
    assert diagnostic(r, float("nan")) == {}


def test_completed_extrema_exclude_unconfirmed_latest_bar():
    data = [(105, 95), (110, 96), (104, 90), (108, 95), (120, 94)]
    assert completed_structure(data, 100) == {
        "support": 90, "resistance": 110, "basis": "completed_daily_local_extrema",
        "sessions": 5}
    assert completed_structure([(100, 110)] * 3, 105) == {}


def test_no_plan_reply_explains_limit_without_recommending():
    r = row()
    r["reward_diagnostics"] = diagnostic(r, 1375.28, bid=1375.28*.995,
                                        structural={"support":1352.51,"resistance":1441.13})
    with patch("telegram_symbol_analysis.live_quote.session_state", return_value="closed"):
        text = render(r, datetime(2026,12,31,10,tzinfo=KST), reason="unconfirmed_uptrend")
    assert "매수 대기" in text and "손익비상 이론 상한" in text
    assert "매수 계획 아님" in text and "지지" in text and "저항" in text
    assert "매수 조건 충족" not in text


def test_comparison_is_not_an_execution_gate():
    test = preopen_tests.PreopenTests()
    r = test.row()
    r["company_forecast"]["base_price"] = 10200
    AT = preopen_tests.AT
    evaluate_preopen(test.report(r), "2026-11-18", AT)
    assert r["preopen_decision"] == "insufficient_expected_reward"
    assert "preopen_signal" not in r
    assert r["reward_diagnostics"]["baseline_decision"] == "insufficient_expected_reward"
    assert r["reward_diagnostics"]["mode"] == "comparison_only"
    assert r["reward_diagnostics"]["baseline_strategy"] is None
