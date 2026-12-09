import json

import pytest

import ignition_watch as watch
import kis_intraday
from candidate_selection import liquidity_rejection_reason
from scanner import brief_preopen_message, detailed_telegram_message


def actual_row(session):
    # Completed KRX scanner rows (Dec 1 and Dec 4 preopen archives respectively).
    compression = session == '2026-11-30'
    v = dict(data_date=session, price=3280 if compression else 3390,
             high=3325 if compression else 3390, ma5=3110 if compression else 3283,
             ma20=3045.25 if compression else 3078, ma60=3219.08, volume=90629 if compression else 70714,
             return_1d=.0234 if compression else .0431, return_5d=.1389 if compression else .0971,
             return_20d=.0632, relative_strength=.026, volume_ratio=2.3076 if compression else 1.6774,
             upper_wick_ratio=.30 if compression else 0, obv_rising=True,
             average_turnover_20d=119344520 if compression else 129895237.75,
             compression=compression, breakout=compression)
    return dict(market='KR', symbol='041460.KQ', name='한국전자인증', asset_type='stock_or_etf',
                indicators=v)


@pytest.mark.parametrize('session,setup,level', [
    ('2026-11-30', 'compression_breakout', 3325), ('2026-12-03', 'strong_close', 3390),
])
def test_historical_rows_enter_observation_without_bypassing_liquidity(session, setup, level, tmp_path, monkeypatch):
    monkeypatch.setenv('DELIVERY_MARKET', 'KR')
    row = actual_row(session)
    report = {'results': [row], 'buy_evaluation_by_market': {'KR': {'previous_session': session}}}
    assert liquidity_rejection_reason(row, 'KR') == 'insufficient_liquidity'
    result = watch.opening_watch(report, session)['041460']
    assert result['setup'] == setup and result['trigger'] == level
    data = tmp_path / 'latest.json'
    data.write_text(json.dumps(report), encoding='utf-8')
    assert watch.from_file(data, session) == {'041460': result}
    assert not watch.from_file(data, '2026-12-07')
    assert not watch.from_file(data, session, ['041460'])
    for text in (brief_preopen_message(report, 'KR'), detailed_telegram_message(report)):
        assert '초기 상승 감시 · 매수 아님' in text
        assert f'한국전자인증 (041460)' in text and f'전일 고점 {level:,}원' in text
    assert watch.SOURCE in kis_intraday.OBSERVATION_ONLY_SOURCES
    assert kis_intraday.OBSERVATION_STATUSES[watch.SOURCE] == 'early_momentum_observation_only'


@pytest.mark.parametrize('changes', [
    {'volume_ratio': .5}, {'average_turnover_20d': float('nan')}, {'breakdown': True},
    {'overheated': True}, {'return_1d': .09}, {'upper_wick_ratio': .65},
])
def test_ignition_rejects_weak_or_unconfirmed_data(changes):
    day = '2026-12-03'
    row = actual_row(day)
    row['indicators'].update(changes)
    assert not watch.opening_watch({'results': [row]}, day)
