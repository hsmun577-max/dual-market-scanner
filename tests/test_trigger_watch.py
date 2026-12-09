from datetime import date

import pandas as pd

import issuer_consensus
from scanner import brief_preopen_message, calculate_indicators, detailed_telegram_message
import trigger_watch as w


def row(code, name, **values):
    return dict(market='KR', symbol=code + '.KS', name=name,
                indicators=dict(data_date='2026-12-08', price=5000, **values))


def dated_report(code, broker, day, id_):
    return dict(cd=code, bnm=broker, wdt=day, tit='리포트', id=id_)


def test_three_distinct_triggers_and_duplicate_rendering(monkeypatch):
    monkeypatch.setenv('DELIVERY_MARKET', 'KR')
    a = row('457190','이수스페셜티케미컬',return_1d=.153,volume_ratio=3.03,volume=500000,
            high=6000,prior_52w_high=5900)
    b = row('244920','에이플러스에셋',high=6010,prior_52w_high=6000)
    c = row('047050','포스코인터내셔널')
    reports = [dated_report('047050', broker, '20261130', i) for i,broker in enumerate(
        ['하나증권','미래에셋증권','신한투자증권'], 1)]
    reports += [dated_report('047050','하나증권','20261208', 4),
                dated_report('047050','유안타증권','20261208', 5),
                dated_report('047050','미래증권','20261209', 6),
                dated_report('047051','다른증권','20261208', 7)]
    c['company_forecast'] = {'analyst_consensus': {'recent_research': reports}}
    r = dict(results=[a,b,c], preopen_session='2026-12-09',
             buy_evaluation_by_market={'KR': {'previous_session': '2026-12-08'}},
             issuer_surge_watch={'items': [dict(name=a['name'],volume_ratio=3.03,news={'headline':'검증된 호재'})]})
    triggers = w.select(r, '2026-12-08', date(2026,12,9))
    assert len(triggers['457190']['tags']) == 2
    assert triggers['047050']['tags'] == ['증권사 4곳 최근 10일 리포트']
    assert not w.select(r, '2026-12-07', date(2026,12,9))
    for message in (brief_preopen_message(r,'KR'), detailed_telegram_message(r)):
        assert '종목 포착 · 관찰용' in message
        assert message.count(a['name']) == 1
        assert message.count('거래량 3.0배') == 1
        assert '검증된 호재' in message
        assert '52주 신고가' in message and '종가는 돌파선 아래' in message


def test_high_needs_full_history_and_excludes_current_bar():
    days = pd.bdate_range(end='2026-12-08', periods=270)
    s = pd.Series(100, index=days, dtype=float)
    s.iloc[-1] = 120
    assert w.previous_52w_high(s) == 100
    assert w.previous_52w_high(s.iloc[-100:]) is None
    assert w.previous_52w_high(s.iloc[::-1]) is None
    assert calculate_indicators(pd.DataFrame(dict(High=s, Low=s-1, Close=s, Volume=1000)))['prior_52w_high'] == 100


def test_live_low_volume_and_duplicate_buy_label():
    bars = {i: {'close': 5600, 'high': 5700, 'volume': 200} for i in range(5)}
    prior = dict(price=5000, high=5500, prior_52w_high=5600)
    assert w.live_tags(bars, prior, None) == ['52주 신고가 5,700원']
    assert len(w.live_tags(bars, prior, 100)) == 2
    msg = w.live_summary('매수 신호\n• 주식 (000011)\n진입가', {
        '000011': {'name':'주식', 'tags':['52주 신고가']},
        '000022': {'name':'다른종목', 'tags':['급상승']},
    }, {'000011'})
    assert msg.count('(000011)') == 1 and '관찰: 52주 신고가' in msg
    assert '이번 감시 구간 · 매수 아님' in msg


def test_reports_without_consensus_target_are_preserved(monkeypatch):
    reports = [dated_report('047050','하나증권','20261208',1)]
    monkeypatch.setattr(issuer_consensus, 'naver_consensus',
                        lambda symbol: dict(recent_research=reports))
    result = issuer_consensus.consensus_for(row('047050', '포스코인터내셔널'))
    assert result['status']=='unavailable' and result['recent_research'] == reports



def test_broker_attention_does_not_require_chart_candidate():
    weak_chart = row('047050', '포스코인터내셔널', volume=200000, return_1d=-.01, volume_ratio=.8)
    weak_chart['selection_filter'] = 'unconfirmed_uptrend'
    low_turnover = row('111110', '다른종목', volume=100)
    stale = row('111111', '과거종목', volume=200001)
    stale['indicators']['data_date'] = '2026-12-07'
    r = {'results': [weak_chart, low_turnover, stale]}
    session = '2026-12-08'
    assert w.broker_shortlist(r['results'], session, {'KS':1}) == ['047050']
    lookup = lambda code, timeout: dict(recent_research=[
        dated_report(code, '하나증권', '20261208', 1),
        dated_report(code, '유안타증권', '20261208', 2),
    ] if code=='047050' else [], research_source_available=True)
    w.attach_broker_research(r, session, lookup=lookup)
    assert r['trigger_broker_coverage'] == dict(requested=2,provider_confirmed=2,
                                             reports_present=1,session=session)
    assert w.select(r, session, date(2026,12,9))['047050']['tags'] == ['증권사 2곳 최근 10일 리포트']
