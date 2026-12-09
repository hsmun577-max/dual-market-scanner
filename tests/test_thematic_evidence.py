from copy import deepcopy
from datetime import datetime, timezone

import pytest

import thematic_evidence as ev
from scanner import brief_preopen_message, detailed_telegram_message
from theme_sectors import theme_membership, themes_for, theme_sector_snapshot

AT = datetime(2026, 12, 8, tzinfo=timezone.utc)
RECEIPT = '20261116001234'
SYMBOL = '018261.KS'
DOC = '''<DOCUMENT><TITLE>2. 주요 제품 및 서비스</TITLE>
<P>당사는 양자내성암호 솔루션을 공급합니다.</P>
<P>당사는 기업용 AI 플랫폼을 고객에게 제공합니다.</P>
<P>당사는 경쟁사의 초고압 변압기를 구매합니다.</P>
<P>당사는 산업용 로봇 생산을 검토 중입니다.</P>
<P>당사는 고대역폭 메모리 공급망을 검토합니다.</P>
<P>경쟁사 주요제품: 초고압 변압기를 제조하고 있습니다.</P>
<TITLE>3. 원재료</TITLE><P>당사는 고대역폭 메모리를 생산합니다.</P></DOCUMENT>'''.encode()


def data():
    return {'results': [
        {'market': 'KR', 'symbol': SYMBOL, 'name': '테스트에스디에스', 'asset_type': 'stock',
         'company_analysis': {'source_symbol': SYMBOL, 'filings': [
             {'form': '분기보고서 (2026.09)', 'source': 'DART', 'url': ev.DART + RECEIPT}],
            'news': [{'headline': '테스트에스디에스, 산업용 로봇 관련주',
                      'available_at': '2026-12-07T12:00:00+09:00'}]}}]}


def test_document_requires_owned_existing_business_and_allows_multiple_themes():
    assert ev.document_links(DOC, '테스트에스디에스') == {
        '보안·사이버보안': '양자내성암호', 'AI 소프트웨어': '기업용 AI 플랫폼'}
    with pytest.raises(ValueError):
        ev.document_links(b'<document><title>other</title></document>', 'name')


def test_verified_enters_theme_roster_but_headline_never_does(monkeypatch):
    monkeypatch.setenv("DELIVERY_MARKET", "KR")
    report = data()
    block = ev.collect(report, AT, lookup=lambda r: DOC)
    assert block['checked'] == 1
    assert block['requested'] == 1
    assert {r['theme'] for r in block['verified']} == {'보안·사이버보안', 'AI 소프트웨어'}
    assert block['news_only'][0]['theme'] == '휴머노이드·로봇·액추에이터'
    assert set(theme_membership('KR', block['verified'])[SYMBOL]) == {'보안·사이버보안', 'AI 소프트웨어'}
    assert SYMBOL not in theme_membership('US', block['verified'])
    seen = []
    theme_sector_snapshot('KR', AT, business_links=block['verified'],
                          downloader=lambda syms, market: seen.extend(syms))
    assert SYMBOL in seen
    for msg in (brief_preopen_message(report, 'KR'), detailed_telegram_message(report)):
        assert '공시로 확인한 사업 테마' not in msg
        assert '테스트에스디에스 · 보안·사이버보안' not in msg
        assert '테스트에스디에스 · AI 소프트웨어' not in msg
        assert '기사 언급만 확인' in msg
    # A reread of the same report does not redownload unchanged evidence.
    assert ev.collect(report, AT, lookup=lambda r: pytest.fail('already checked'))['requested'] == 0


@pytest.mark.parametrize('change', ['wrong_source', 'future', 'same_day', 'fund', 'different_issuer'])
def test_unverifiable_filing_cannot_affect_membership(change):
    report = data()
    row = report['results'][0]
    company = row['company_analysis']
    filing = company['filings'][0]
    if change == 'wrong_source':
        filing['url'] = 'https://example.org/' + RECEIPT
    elif change in ('future', 'same_day'):
        filing['url'] = ev.DART + ('20261209' if change == 'future' else '20261208') + '000001'
    elif change == 'fund':
        row['asset_type'] = 'etf'
    else:
        company['source_symbol'] = '018260.KS'
    block = ev.collect(report, AT, lookup=lambda r: pytest.fail('not an eligible document'))
    assert block['verified'] == []


def test_provider_failure_falls_back_and_successful_read_negates_old_link():
    report = data()
    block = ev.collect(report, AT, lookup=lambda r: DOC)
    clean = deepcopy(report)
    company = clean['results'][0]['company_analysis']
    company['filings'][0]['url'] = ev.DART + '20261130000001'
    block = ev.collect(clean, AT, lookup=lambda r: b'unavailable')
    assert len(block['verified']) == 2 and block['unavailable'] == 1
    block = ev.collect(clean, AT, lookup=lambda r: '''<D><TITLE>사업의 개요</TITLE>
        <P>당사는 물류 서비스를 제공합니다.</P></D>'''.encode())
    assert block['verified'] == [] and block['checked'] == 1
    assert ev.collect(clean, AT, lookup=lambda r: pytest.fail('already checked'))['requested'] == 0
