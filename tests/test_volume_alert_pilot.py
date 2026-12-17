from copy import deepcopy
from datetime import timedelta
from unittest.mock import patch

import kis_intraday as k
from test_operational_signal_summary import AT, sample
from volume_alert_pilot import decision


def verdict(volume, *, active=True, event=False, quote_change=None, stock_type="EQUITY",
            turnover=4_000_000_000, extra=None, low_hold=None):
    bars, quote, context, company = sample()
    bars[2].update(volume=volume, trade_value=bars[2]["close"] * volume)
    company["quote_type"] = stock_type
    company["price_indicators"]["average_turnover_20d"] = turnover
    company["price_indicators"]["data_date"] = k.last_completed_session("KR", AT).isoformat()
    if low_hold is not None:
        bars[3]["low"] = low_hold
    if quote_change:
        quote.update(quote_change)
    with patch("catalyst_track.confirmed_catalyst", return_value={"eligible": event}), patch.object(
        k, "build_company_forecast", return_value=dict(composite_score=75, base_price=10700)
    ):
        status, row = k.evaluate_candidate(bars, quote, AT, "KRX", "005930", context, False,
                          company=company, volume_baseline=100, require_pullback=True,
                          allow_resistance_hold=True, volume_alert_pilot=active, **(extra or {}))
    return status, row, company


def test_only_incremental_alerts_are_labelled_against_existing_policy():
    status, row, company = verdict(140)
    assert status == "buy_signal", status
    assert row[5] == row[4] * .97
    assert company["volume_alert_experiment"] == dict(route="early_breakout", floor=1.4, baseline_floor=2.0)
    msg = k.brief_intraday_message("KRX", [row], AT, {"005930": company})
    assert "실험 매수 알림 (수익성 미검증)" in msg and "1.4배 (기존 2배)" in msg
    assert "실험 매수" not in k.brief_intraday_message("KRX", [row], AT, {"005930": company}, expired=True)
    assert verdict(140, active=False)[0] != "buy_signal"
    assert verdict(139)[0] != "buy_signal"
    assert "volume_alert_experiment" not in verdict(200)[2]
    assert verdict(150, event=True)[0] == "buy_signal"
    assert verdict(150, event=True)[2]["volume_alert_experiment"]["floor"] == 1.5
    assert verdict(149, event=True)[0] != "buy_signal"


def test_liquidity_type_quote_support_and_continuation_gates_remain():
    assert verdict(140, turnover=3_999_999_999)[0] != "buy_signal"
    assert verdict(140, turnover=None)[0] != "buy_signal"
    assert verdict(140, stock_type="ETF")[0] != "buy_signal"
    assert verdict(140, stock_type=None)[0] != "buy_signal"
    assert verdict(140, quote_change={"event_time": (AT-timedelta(seconds=11)).isoformat()})[0] == "stale_quote"
    assert verdict(140, low_hold=9900)[0] != "buy_signal"
    assert verdict(140, extra={"continuation_watch": True})[0] != "buy_signal"


def test_window_and_measured_context_are_not_inferred():
    company = {"quote_type": "EQUITY", "price_indicators": {
        "data_date": "2026-12-16", "average_turnover_20d": 4_000_000_000}}
    args = dict(enabled=True, window="KRX", kind="stock", company=company,
                session="2026-12-16", ratio=1.45, original=2.0, catalyst=False)
    assert decision(**args)
    for bad in (dict(window="US-after-hours"), dict(ratio=None), dict(session="2026-12-15"),
                dict(kind="fund"), dict(enabled=False), dict(company=deepcopy(company) | {"quote_type": ""})):
        assert decision(**(args | bad)) is None
