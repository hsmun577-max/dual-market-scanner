from datetime import datetime, timedelta

import pandas as pd

from kr_opening_context import KST, active, collect, overnight_sox, sample_peer, slots, universe
from nonchart_evidence import classify
from preopen_signals import evaluate_preopen

NOW = datetime(2026, 12, 10, 8, 31, tzinfo=KST)
PRIOR = '2026-12-09'
THEME = 'HBM·메모리 반도체'


def row(symbol, name, price, risk=None):
    data = dict(symbol=symbol, name=name, market='KR',
                indicators=dict(price=price, volume=1_000_000, volume_ratio=.56,
                                ma20=price, ma60=price, return_5d=0., return_20d=0.,
                                relative_strength=0., data_date=PRIOR, average_turnover_20d=price*900_000))
    if risk:
        data['nonchart_risk'] = dict(kind=risk)
    return data


def test_opening_peer_confirmation_feeds_recheck_and_keeps_risk_gate():
    risky = '005930.KS'
    weak_previous = '000660.KS'
    rows = {r['symbol']: dict(symbol=r['symbol'], name=r['name'],
                             risk=(r.get('nonchart_risk') or {}).get('kind'),
                             close=r['indicators']['price'], themes=(THEME,))
            for r in (row(risky, '삼성전자', 182400, 'subsidiary_financing'),
                      row(weak_previous, 'SK하이닉스', 1229000))}
    last = (NOW-timedelta(minutes=1)).isoformat()
    index = dict(symbol='^SOX', date=PRIOR, return_pct=2.22)
    bars = {risky: {6: dict(last=last, close=189300, volume=100)},
            weak_previous: {6: dict(last=last, close=1290000, volume=100)}}
    context = sample_peer(rows, bars, NOW, PRIOR, index)
    report = dict(results=[], kr_opening_context=context)
    result = evaluate_preopen(report, PRIOR, NOW+timedelta(minutes=19))
    assert result['recommendations'] == []
    assert not result['live_execution_confirmed']
    status = {r['symbol']:r['status'] for r in result['nxt_recheck']}
    assert status == {risky:'risk_disclosure_excluded', weak_previous:'opening_live_recheck'}
    assert list(slots(context, PRIOR, NOW, ['123456']*17)) == ['000660']
    assert slots(context, PRIOR, NOW, ['123456']*18) == {}
    assert not active(context, PRIOR, NOW+timedelta(minutes=36))
    assert not active(context, '2026-12-08', NOW)


def test_future_stale_or_missing_independent_peer_never_confirms():
    rows = {symbol:dict(name=symbol, close=100, themes=(THEME,)) for symbol in ('A', 'B')}
    good = dict(last=(NOW-timedelta(minutes=1)).isoformat(), close=104, volume=100)
    for change in (dict(last=(NOW+timedelta(minutes=1)).isoformat()),
                   dict(last=(NOW-timedelta(days=1)).isoformat()),
                   dict(last=(NOW-timedelta(minutes=7)).isoformat()),
                   dict(volume=0), dict(close=100)):
        assert not sample_peer(rows, {'A':{0:good}, 'B':{0:{**good, **change}}}, NOW, PRIOR)['items']


def test_overnight_requires_exact_session():
    frame = pd.DataFrame({'Close': [100, 102.5]}, index=pd.to_datetime(['2026-12-08', PRIOR]))
    assert overnight_sox(NOW, lambda *a, **k:frame)['return_pct'] == 2.5
    assert overnight_sox(NOW, lambda *a, **k:frame.iloc[:1]) is None


def test_separate_subsidiary_scope_without_removing_financing_block():
    assert classify('삼성전자 유상증자결정(종속회사의 주요경영사항)')['kind'] == 'subsidiary_financing'
    assert classify('삼성전자 유상증자결정(종속회사의 주요경영사항)')['bucket'] == 'risk'
    assert classify('상장사 유상증자결정')['kind'] == 'dilution'


def test_dynamic_universe_uses_exact_session_and_listing():
    rows = [row('005930.KS', '대형 기술주 A', 180000), row('000660.KS', '대형 기술주 B', 1000000)]
    selected = universe(dict(results=rows), PRIOR, NOW)
    assert set(selected) == {'005930.KS','000660.KS'}
    assert not universe(dict(results=rows), '2026-12-08', NOW)
    assert collect(dict(results=rows), PRIOR, NOW.replace(hour=9)) == {}


def test_production_collect_uses_closed_nxt_tape_before_buy_evaluation(monkeypatch):
    import industry_flow
    import kr_opening_context
    import rest_fallback

    attempts = []

    def tape(client, code, opens, closes, market):
        attempts.append(code)
        assert market == 'NXT'
        assert (opens.hour, opens.minute) == (8, 0)
        assert closes == NOW
        return {5: dict(last=(NOW-timedelta(minutes=2)).isoformat(),
                        volume=100, close={'005930':189300,'000660':1290000}[code])}

    monkeypatch.setattr(industry_flow, 'Client', object)
    monkeypatch.setattr(rest_fallback, 'domestic_bars', tape)
    monkeypatch.setattr(kr_opening_context, 'overnight_sox', lambda at:None)
    report = dict(results=[row('005930.KS', '삼성전자', 182400, 'subsidiary_financing'),
                           row('000660.KS', 'SK하이닉스', 1229000)])
    report['kr_opening_context'] = collect(report, PRIOR, NOW)
    assert sorted(attempts) == ['000660', '005930']
    assert report['kr_opening_context']['covered'] == 2
    assert evaluate_preopen(report, PRIOR, NOW)['nxt_recheck'][0]['symbol'] == '000660.KS'
