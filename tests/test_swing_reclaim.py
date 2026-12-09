from copy import deepcopy
import json

import pytest

from impulse_watch import RETEST_SOURCES
import swing_reclaim as watch
from scanner import brief_preopen_message


DAY = '2026-11-30'


def day_row(code, name, price, high, low, ma5, ma20, ma60, ratio, week, average):
    return dict(symbol=f'{code}.KS', market='KR', name=name, selection_filter='breakdown_or_rebound',
                indicators=dict(data_date=DAY, price=price, high=high, low=low, ma5=ma5, ma20=ma20,
                                ma60=ma60, volume=1000000, volume_ratio=ratio, return_1d=.03,
                                return_5d=week, average_turnover_20d=average, rebound=True,
                                obv_rising=True, breakdown=False))


def historical_set():
    return [
        day_row('005490','POSCO홀딩스',259500,263000,259000,254700,262825,293825,1.6074,.0701,56838685600),
        day_row('009150','삼성전기',915000,920000,830000,826600,867100,1197383,1.4071,.1761,793208835750),
        day_row('018260','삼성SDS',207000,207500,199800,195660,211950,214103,1.3471,.1682,61787083970),
        day_row('034020','두산에너빌리티',46800,46900,45100,42810,44972,65159,1.3654,.1788,119282060432),
        day_row('042660','한화오션',46400,46450,44550,43620,46152,63769,.7694,.1629,50385165367),
    ]


def test_rebounds_enter_watch_pool_before_long_average_is_reclaimed(tmp_path):
    report = {'results':historical_set(), 'buy_evaluation_by_market':{'KR':{'previous_session':DAY}}}
    pool = watch.ranked(report, DAY)
    assert list(pool) == ['009150','034020','018260','005490']
    assert pool['018260']['trigger'] == 211950  # Do not label a touch below the MA as a breakout.
    assert pool['005490']['trigger'] == 263000
    assert all(p['source'] in RETEST_SOURCES for p in pool.values())
    path = tmp_path/'daily.json'
    path.write_text(json.dumps(report),encoding='utf-8')
    assert list(watch.from_file(path, DAY, ['009150'])) == ['034020','018260','005490']
    assert not watch.from_file(path, '2026-12-01')
    m = brief_preopen_message(report, 'KR')
    assert '거래량 동반 반등 · 매수 아님' in m
    assert '한화오션' not in m and '삼성SDS' in m


@pytest.mark.parametrize('key,value', [
    ('volume_ratio', .5), ('volume_ratio', float('nan')), ('average_turnover_20d', 3_999_999_999),
    ('breakdown',True), ('data_date','2026-11-27'), ('obv_rising',False),
])
def test_missing_demand_risk_and_stale_bars_do_not_pass(key,value):
    row = deepcopy(historical_set()[1])
    row['indicators'][key] = value
    assert not watch.eligible(row, DAY)
