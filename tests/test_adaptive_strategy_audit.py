"""Regression cases for the December 6 audit; synthetic cases are not profitability evidence."""
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

import pandas as pd
import pytest

from exit_policy import ExitTracker, STOCK_EXIT_POLICY, exit_contract_for
from exit_watch import evaluate_position, positions_from_report
from rebound_track import rebound_plan
from sec_financials import financials, instant_rows, quarterly_rows
from strategy_router import allows, route_strategies
from tradable_signal import validate_entry

AT = datetime(2026, 12, 4, 10, tzinfo=timezone(timedelta(hours=9)))


def row(**values):
    indicators = dict(price=10000, ma20=9900, ma60=9800, market_above_ma20=True,
                      volume=2000000, average_turnover_20d=20000000000,
                      volume_ratio=2, relative_strength=.04, obv_rising=True,
                      return_5d=.03, return_20d=.1, data_date='2026-12-03')
    indicators.update(values)
    return dict(symbol='005930.KS', name='삼성전자', market='KR', indicators=indicators,
                company_analysis=dict(event_analysis=dict(economic_graph={})),
                company_forecast=dict(generated_at=AT.isoformat(), composite_score=70,
                                      base_price=10600, bull_price=11000),
                preopen_signal=dict(status='conditional_buy', strategy='trend', entry_limit=10000,
                                    expires_session='2026-12-04'))


@pytest.mark.parametrize('direction,rs,volume,allowed', [
    (True, -.01, 1.5, True), (False, .04, 2, True),
    (False, -.01, 2, False), (False, .04, 1.5, False), (None, .04, 2, False),
])
def test_direction_and_observed_relative_demand_choose_trend_permission(direction, rs, volume, allowed):
    context = route_strategies(row(market_above_ma20=direction, relative_strength=rs, volume_ratio=volume), AT)
    assert allows(context, 'trend') == allowed
    assert context['validation_status'] == 'out_of_sample_edge_not_verified'


def test_inverse_uses_its_own_underlying_not_the_broad_index():
    item = row(market_above_ma20=True, inverse_underlying_below_ma20=True)
    item.update(symbol='SQQQ', market='US', asset_type='inverse_etf')
    assert allows(route_strategies(item, AT), 'trend')
    for direction in (False, None):
        item['indicators']['inverse_underlying_below_ma20'] = direction
        assert route_strategies(item, AT)['allowed_strategies'] == []


def test_stress_keeps_verified_catalyst_and_refuses_oversold_only_entry():
    context = route_strategies(row(volatility_20d=.06), AT)
    assert context['market_regime'] == 'stress'
    assert allows(context, 'earnings_catalyst')
    assert not allows(context, 'trend')
    assert not allows(context, 'oversold_rebound')


def test_dated_macro_pressure_changes_strategy_even_when_index_is_above_average():
    item = row()
    item['strategy_market_context'] = dict(observed_at=AT.isoformat(), sentiment=dict(
        vix=26, us10y_change_pt=.1,
        details=dict(vix=dict(data_date='2026-12-03'), us10y=dict(data_date='2026-12-03'))))
    context = route_strategies(item, AT)
    assert context['market_regime'] == 'stress'
    assert set(context['macro_headwinds']) == {'vix_elevated', 'yield_rising'}
    item['strategy_market_context']['observed_at'] = (AT + timedelta(minutes=1)).isoformat()
    assert route_strategies(item, AT)['market_regime'] == 'risk_on'


def test_fresh_wrapper_does_not_resurrect_old_or_future_vix():
    for day in ('2026-11-01', '2026-12-05'):
        item = row()
        item['strategy_market_context'] = dict(observed_at=AT.isoformat(), sentiment=dict(
            vix=40, details=dict(vix=dict(data_date=day))))
        assert route_strategies(item, AT)['market_regime'] == 'risk_on'


def test_stale_index_cannot_be_called_aligned():
    context = route_strategies(row(market_ma20_date='2026-12-02'), AT)
    assert context['market_regime'] == 'unknown'
    assert not allows(context, 'trend')


def test_an_old_plan_without_routing_metadata_cannot_bypass_missing_market_data():
    item = row(market_above_ma20=None)
    quote = dict(ask=10000, bid=9990, ask_size=10, bid_size=10,
                 observed_at=AT.isoformat(), trade_at=AT.isoformat())
    assert validate_entry(item, quote, AT, True)['reason'] == 'strategy_market_mismatch'


def test_preopen_and_execution_both_apply_strategy_switch():
    from preopen_signals import evaluate_preopen
    item = row(market_above_ma20=False, relative_strength=-.02)
    report = dict(results=[item], preopen_session='2026-12-04')
    evaluate_preopen(report, '2026-12-03', AT)
    assert 'preopen_signal' not in item
    assert item['strategy_context']['market_regime'] == 'risk_off'
    item = row()
    evaluate_preopen(dict(results=[item], preopen_session='2026-12-04'), '2026-12-03', AT)
    assert item['preopen_signal']['strategy_context']['market_regime'] == 'risk_on'
    item['indicators'].update(market_above_ma20=False, relative_strength=-.02)
    quote = dict(ask=10000, bid=9990, ask_size=10, bid_size=10,
                 observed_at=AT.isoformat(), trade_at=AT.isoformat())
    assert validate_entry(item, quote, AT, True)['reason'] == 'strategy_market_mismatch'


def test_rebound_gap_uses_signal_close_not_the_close_before_it():
    _, plan = rebound_plan(dict(strategy='bottom_rebound', label='R2', entry_offset_pct=-.02),
                          dict(price=10500, prev_close=10000), '2026-12-03', '2026-12-04', AT)
    assert plan['gap_reference_price'] == 10500
    item = row()
    item['preopen_signal'] = plan
    quote = dict(ask=10140, bid=10130, ask_size=10, bid_size=10, day_open=10350,
                 observed_at=AT.isoformat(), trade_at=AT.isoformat())
    assert validate_entry(item, quote, AT, True)['reason'] == 'rebound_gap_down_cancelled'
    item['company_forecast']['generated_at'] = (AT - timedelta(hours=6)).isoformat()
    assert validate_entry(item, quote, AT, True)['reason'] == 'stale_analysis'


def fact(value=1, *, end='2026-09-30', start='2026-07-01', filed='2026-11-01'):
    return dict(val=value, start=start, end=end, filed=filed)


def test_sec_filing_date_and_revisions_are_point_in_time():
    original, revised = fact(), fact(2, filed='2026-12-01')
    assert quarterly_rows([original], date(2026, 10, 1)) == []
    assert quarterly_rows([dict(original, filed=None)], date(2026, 12, 4)) == []
    assert quarterly_rows([revised, original], date(2026, 11, 20))[0][1] == 1
    assert quarterly_rows([original, revised], date(2026, 12, 4))[0][1] == 2
    assert len(quarterly_rows([original, revised], date(2026, 12, 4))) == 1
    assert instant_rows([dict(end='2026-09-30', filed='2026-11-01', val=10)], date(2026, 10, 1)) == []


def test_repeated_quarter_and_missing_quarter_cannot_form_ttm():
    from test_provider_fallbacks import companyfacts
    document = companyfacts()
    eps = document['facts']['us-gaap']['EarningsPerShareDiluted']['units']['USD/shares']
    for replacement in ([fact() for _ in range(4)], [eps[0], eps[1], eps[3], fact(start='2025-04-01', end='2025-06-30')]):
        document['facts']['us-gaap']['EarningsPerShareDiluted']['units']['USD/shares'] = replacement
        assert 'trailing_eps' not in financials(document, date(2026, 12, 4), 100)


def test_replay_uses_actual_stock_or_fund_stop_without_explicit_override():
    from backtest_intraday import replay
    from test_exit_policy import sample
    signal = datetime(2026, 11, 20, 9, 15, tzinfo=AT.tzinfo)
    recording = sample([dict(at=(signal-timedelta(seconds=1)).isoformat(), bid=10000, ask=10010),
                        dict(at=(signal+timedelta(seconds=1)).isoformat(), bid=10100, ask=10100),
                        dict(at=(signal+timedelta(minutes=2)).isoformat(), bid=9847, ask=9850)])
    # Decouple signal detection: this regression concerns the exit policy, not a new setup.
    with patch('backtest_intraday.candidate_metrics', return_value=(2, .1, 10100)):
        recording['asset_class'] = 'stock'
        stock = replay(recording, 0, exit_mode='policy')
        recording['asset_class'] = 'fund'
        fund = replay(recording, 0, exit_mode='policy')
    assert stock['status'] == 'held_past_horizon'
    assert fund['exit_reason'] == 'stop_loss'


@pytest.mark.parametrize('opening,high,low,close,fill', [
    (10000, 10100, 9500, 10000, 9700), (9400, 10000, 9300, 9900, 9400),
    (10000, 10800, 9500, 10700, 9700),
    (10000, 10100, 9500, 9600, 9700),
])
def test_bar_stop_recovery_gap_and_both_barriers_are_not_optimistic(opening, high, low, close, fill):
    decision = ExitTracker(10000, STOCK_EXIT_POLICY).observe_bar(
        AT, close, open=opening, high=high, low=low, volume=100)
    assert decision['exit_price'] == fill
    assert decision['reason'] == 'stop_loss'
    assert decision['bar_path_assumption'] == 'stop_first'


def test_rebound_monitor_uses_its_time_exit_contract_and_cannot_read_future_bars():
    item = row()
    item['preopen_signal'].update(track='rebound', strategy='bottom_rebound', stop_pct=None, take_profit_pct=None)
    assert positions_from_report(dict(results=[item]), 'KR') == []
    # Already persisted positions retain the legacy exit contract.
    position = dict(symbol=item['symbol'], market='KR', entry=10000,
                    entry_session='2026-12-04', exit_contract=exit_contract_for(item), stop_pct=None)
    assert position['exit_contract'] == exit_contract_for(item)
    assert position['stop_pct'] is None
    frame = pd.DataFrame(dict(Open=[10000, 9500], High=[10100, 9600], Low=[9400, 9000],
                              Close=[9500, 9100], Volume=[100, 100]),
                         index=pd.to_datetime(['2026-12-04', '2026-12-07']))
    result = evaluate_position(position, frame, AT)
    assert result['status'] == 'open'
    assert result['stop_price'] is None
    assert result['sessions_held'] == 1


def test_telegram_workflow_runs_listener_without_pending_gate():
    from pathlib import Path
    workflow = Path('.github/workflows/telegram-symbol-analysis.yml').read_text()
    assert '--serve --window ${{ github.event.repository.private && 600 || 7200 }}' in workflow
    assert 'cancel-in-progress: false' in workflow
    assert 'steps.telegram.outputs.pending' not in workflow
