from datetime import date, datetime
import json

import pytest

import issuer_surge_watch as watch


DAY = '2026-12-04'
AT = datetime.fromisoformat('2026-12-07T07:50:00+09:00')
CODE = '053300.KQ'


def report():
    return dict(full_market_scan=True, results=[
        dict(symbol=CODE, name='한국정보인증', market='KR', asset_type='stock_or_etf',
             indicators=dict(data_date=DAY, price=8420, low=6530, volume=12_249_665,
                volume_ratio=27.1236, return_1d=.2994, average_turnover_20d=2_661_528_580,
                breakout=True, overheated=True, ma20=5703.5, ma60=5326.58,
                return_5d=.4772, return_20d=.7542, relative_strength=.1998))
    ])


NEWS = dict(headline='한국정보인증, 공동인증서용 ‘양자내성암호’ 솔루션 상용화',
            available_at='2026-12-04T14:57:00+09:00', source='동아일보',
            availability_basis='source_minute_next_minute',
            url='https://n.news.naver.com/article/020/0003767470')


def read(*_, article=NEWS):
    return dict(status='checked', articles=[article])


def test_low_average_turnover_stock_is_observed_without_a_buy(tmp_path, monkeypatch):
    import kis_intraday as intraday
    import scanner
    from candidate_selection import liquidity_rejection_reason, MIN_AVERAGE_TURNOVER
    from theme_watch import add_watch_symbols

    data = report()
    assert MIN_AVERAGE_TURNOVER['KR'] == 4_000_000_000
    assert liquidity_rejection_reason(data['results'][0], 'KR') == 'insufficient_liquidity'
    results = watch.attach(data, DAY, AT, lookup=read)
    assert results['checked'] == 1
    assert results['items'][0]['symbol'] == CODE
    assert results['items'][0]['buy_eligible'] is False
    assert not data['results'][0].get('preopen_signal')
    message = scanner.brief_preopen_message(data, 'KR')
    assert '새 호재·거래량 급증 · 관찰용' in message
    assert '한국정보인증 · 거래량 27.1배' in message
    assert '매수 대기' in message
    assert '한국정보인증' not in scanner.brief_preopen_message(data, 'US')
    monkeypatch.chdir(tmp_path)
    (tmp_path / 'opening-scan').mkdir()
    (tmp_path / 'opening-scan/latest.json').write_text(json.dumps(data), encoding='utf-8')
    observed = {}
    regular = intraday.daily_candidates(date.fromisoformat(DAY), watch=observed, issuer_at=AT)
    assert '053300' not in regular
    assert observed['053300']['source'] == watch.SOURCE
    assert '053300' in add_watch_symbols(regular, observed)
    assert watch.opening_symbols(data, '2026-12-07', AT) == {}


@pytest.mark.parametrize('edit', [
    {'headline': '한국정보인증, 양자암호 상용화 기대'},
    {'headline': '[특징주] 한국정보인증 강세, 양자암호 상용화'},
    {'headline': '다른기업, 한국정보인증과 협업한 제품 상용화'},
    {'headline': '한국정보인증, 양자암호 상용화 계획'},
    {'available_at': '2026-12-03T13:00:00+09:00'},
    {'available_at': '2026-12-07T09:00:00+09:00'},
    {'available_at': '2026-12-04T14:57:00'},
    {'availability_basis': 'estimated_time'},
    {'url': 'https://example.com/rumor'},
])
def test_rejects_unverified_stale_future_and_non_issuer_news(edit):
    data = report()
    assert watch.attach(data, DAY, AT, lookup=lambda *_: read(article={**NEWS, **edit}))['items'] == []


@pytest.mark.parametrize('change', [
    {'volume_ratio': .5}, {'data_date': '2026-12-03'}, {'volume': 10},
    {'average_turnover_20d': 100}, {'breakdown': True}, {'return_1d': -.01},
])
def test_screen_does_not_spend_news_quota_on_bad_input(change):
    data = report()
    data['results'][0]['indicators'].update(change)
    def forbidden(*_):
        pytest.fail('filtered symbols should not be queried')
    assert not watch.attach(data, DAY, AT, lookup=forbidden)['items']


def test_opening_revalidates_documented_risk_and_keeps_news_errors_separate():
    data = report()
    assert not watch.attach(data, DAY, AT, lookup=lambda *_: {'status': 'unavailable'})['items']
    assert data['issuer_surge_watch']['unavailable'] == 1
    watch.attach(data, DAY, AT, lookup=read)
    data['results'][0]['nonchart_risk'] = {'title': '유상증자'}
    assert watch.opening_symbols(data, DAY, AT) == {}


def test_news_provider_keeps_searching_after_nonmatching_headline(monkeypatch):
    import issuer_news

    def raw(title, article):
        return dict(officeId='020', articleId=article, title=title,
                    datetime='202612041456', officeName='동아일보')

    class Reply:
        status_code = 200
        def __init__(self, title, article):
            self.data = [raw(title, article)]
        def json(self):
            return self.data

    def get(url, params, **_):
        if 'front-api' in url:
            return Reply('한국정보인증, 양자암호 상용화 기대', '0003767471')
        return Reply(NEWS['headline'], '0003767470')

    monkeypatch.setattr(issuer_news.requests, 'get', get)
    data = report()
    assert watch.attach(data, DAY, AT)['items'][0]['news']['url'] == NEWS['url']
    assert watch.attach(data, DAY, AT, lookup=lambda *_: pytest.fail('use validated cache'))['reused'] == 1
