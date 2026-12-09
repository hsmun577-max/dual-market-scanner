from datetime import date
import json

import kis_intraday as k
from theme_watch import add_watch_symbols, opening_watch, rank_watch


DAY = '2026-12-04'
TICKER = '263860.KQ'
PEER = '150900.KQ'


def scan_fixture():
    row = dict(market='KR', symbol=TICKER, name='지니언스', asset_type='stock_or_etf',
               signal={'score': 7}, indicators=dict(
                   data_date=DAY, price=54400, ma20=38245, ma60=26841, volume=6399077,
                   volume_ratio=1.7258, overheated=True, rebound=True,
                   average_turnover_20d=140_511_380_437, return_1d=.0979, return_5d=.3284,
                   return_20d=1.3755, relative_strength=.9762))
    theme = dict(name='보안·사이버보안', data_date=DAY, state='주도', dumping=False,
                 symbols=[TICKER, PEER], market_excess_pct=10.33, inflow_multiple=2.35)
    return dict(results=[row], theme_sectors=[dict(market='KR', data_date=DAY,
                intraday=False, benchmark_aligned=True, rows=[theme])])


def test_overheated_genians_enters_only_the_actual_opening_watch(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(k, 'KR_SYMBOL_NAMES', k.KR_SYMBOL_NAMES.copy())
    (tmp_path / 'opening-scan').mkdir()
    report = scan_fixture()
    (tmp_path / 'opening-scan/latest.json').write_text(json.dumps(report), encoding='utf-8')
    watch = {}
    normal = k.daily_candidates(date.fromisoformat(DAY), watch=watch)
    assert watch['263860']['theme'] == '보안·사이버보안'
    assert '263860' in add_watch_symbols(normal, watch)
    assert not report['results'][0].get('preopen_signal')
    crowded = [str(i) for i in range(20)]
    assert add_watch_symbols(crowded, watch) == crowded[:17] + ['263860']


def test_prior_watch_rejects_stale_future_weak_and_risky_inputs():
    for change in ('stale', 'intraday', 'risk', 'weak', 'not_leading', 'no_alignment'):
        report = scan_fixture()
        snapshot = report['theme_sectors'][0]
        row = report['results'][0]
        if change == 'risk':
            row['nonchart_risk'] = {'title': 'risk evidence'}
        elif change == 'weak':
            row['indicators']['volume_ratio'] = .5
        elif change == 'stale':
            snapshot['data_date'] = '2026-12-03'
        elif change == 'intraday':
            snapshot['intraday'] = True
        elif change == 'not_leading':
            snapshot['rows'][0]['state'] = '상대강세'
        else:
            snapshot['benchmark_aligned'] = False
        assert not opening_watch(report, DAY), change


def rank_row(symbol, name, gain, turnover=60_000_000_000):
    return dict(mksc_shrn_iscd=symbol, hts_kor_isnm=name, prdy_ctrt=str(gain),
                stck_prpr='63000', acml_tr_pbmn=str(turnover))


def test_live_rank_keeps_normal_cap_and_watches_hot_member_only_with_peer():
    gen = rank_row('263860', '지니언스', 15.8)
    peer = rank_row('150900', '파수AI', 5)
    assert k.select_intraday_leaders([gen, peer]) == {'150900': '파수AI'}
    assert not rank_watch([gen], fund_name=k.FUND_NAME)
    assert list(rank_watch([gen, peer], fund_name=k.FUND_NAME)) == ['263860']
    assert not rank_watch([gen, dict(peer, prdy_ctrt='-1')], fund_name=k.FUND_NAME)


def test_regular_rank_accepts_exactly_ten_and_reserves_liquid_unsupported_symbol():
    from theme_watch import rank_continuation_watch
    exact = rank_row('005490', 'POSCO홀딩스', 10)
    over = rank_row('004020', '현대제철', 10.01)
    thin = rank_row('011170', '롯데케미칼', 12, turnover=3_999_999_999)
    unknown = rank_row('999999', '모르는 종목', 13)
    rows = [exact, over, thin, unknown]
    assert '005490' in k.select_intraday_leaders(rows)
    assert '004020' not in k.select_intraday_leaders(rows)
    picked = rank_continuation_watch(rows, fund_name=k.FUND_NAME, listings={
        '005490': '005490.KS', '004020': '004020.KS', '011170': '011170.KS'})
    assert picked == {'004020': dict(symbol='004020.KS', name='현대제철', source='rank_continuation')}
