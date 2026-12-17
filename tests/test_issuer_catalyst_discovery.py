from datetime import datetime, timezone
from unittest.mock import patch

from issuer_catalyst_discovery import merge_candidates, read_rss


def test_published_issuer_news_is_selected_without_chart_confirmation():
    at = datetime(2026, 11, 24, tzinfo=timezone.utc)
    issuer = dict(symbol='310210.KQ', name='보로노이', indicators=dict(
        price=105000, average_turnover_20d=100_000_000_000, below_ma20=True))
    chart_pick = dict(symbol='000001.KS', discovery_tracks=['chart'])
    content = b'<rss><channel>' + ''.join(
        f'<item><title>{title}</title><pubDate>{date}</pubDate>'
        f'<link>https://example.com/{index}</link></item>'
        for index, (title, date) in enumerate([
            ('보로노이, 국가신약개발사업 과제 선정', 'Mon, 23 Nov 2026 09:39:00 +0900'),
            ('보로노이, 공급계약 체결', 'Wed, 25 Nov 2026 09:39:00 +0900'),
            ('보로노이, 정부과제 미선정', 'Mon, 23 Nov 2026 09:39:00 +0900'),
        ])).encode() + b'</channel></rss>'
    with patch('issuer_catalyst_discovery.requests.get') as get:
        get.return_value.content = content
        events, coverage = read_rss('news', 'KR', 'https://example.com', [issuer], at)
    assert coverage == 'ok'
    assert [event['url'] for event in events] == ['https://example.com/0']
    assert merge_candidates([chart_pick], [chart_pick, issuer], events, 'KR') == [chart_pick, issuer]
    assert chart_pick['discovery_tracks'] == ['chart']
    assert issuer['discovery_tracks'] == ['issuer_catalyst']
    assert 'preopen_signal' not in issuer


def test_posco_buyback_discovered_even_when_chart_has_no_uptrend():
    from issuer_catalyst_discovery import read_dart, opening_filing_watch, filing_watch_lines
    at = datetime(2026, 12, 8, 1, tzinfo=timezone.utc)
    posco = dict(market='KR', symbol='005490.KS', name='POSCO홀딩스', indicators=dict(
        price=267000, ma20=260282, ma60=285812, volume_ratio=1.02, average_turnover_20d=53e9))
    with patch('issuer_catalyst_discovery.requests.get') as get:
        get.return_value.json.return_value = dict(status='000', total_page=1, list=[
            dict(report_nm='주요사항보고서(자기주식취득결정)', stock_code='005490',
                 rcept_no='20261201000001', rcept_dt='20261201'),
            dict(report_nm='[기재정정]주요사항보고서(자기주식취득결정)', stock_code='005490',
                 rcept_no='20261208000002', rcept_dt='20261208'),
            dict(report_nm='주요사항보고서(자기주식취득결정)', stock_code='005490',
                 rcept_no='20261209000003', rcept_dt='20261209'),
        ])
        events, coverage = read_dart('Y', [posco], at, 'test', major=True)
        assert get.call_args.kwargs['params']['pblntf_detail_ty'] == 'B001'
    assert coverage == 'ok'
    assert len(events) == 1
    assert events[0]['filing_kind'] == 'buyback'
    assert merge_candidates([], [posco], events, 'KR') == [posco]
    assert posco['discovery_tracks'] == ['official_filing']
    assert 'preopen_signal' not in posco and 'issuer_catalyst_watch' not in posco
    assert '12/01 자사주 취득 결정' in filing_watch_lines([posco])[1]
    # Receipt date alone is not a historical publication timestamp.
    assert not opening_filing_watch([posco], at.replace(year=2025))
    posco['official_filing_watch']['available_at'] = at.isoformat()
    assert opening_filing_watch([posco], at)['005490']['buy_eligible'] is False
    posco['nonchart_risk'] = {'kind': 'dilution'}
    assert not opening_filing_watch([posco], at)
    assert not filing_watch_lines([posco])


def test_telegram_reports_verified_numbers_and_exact_missing_items_without_buy():
    from telegram_symbol_analysis import render
    at = datetime(2026, 12, 8, 2, tzinfo=timezone.utc)
    row = dict(symbol='005490.KS', name='POSCO홀딩스', market='KR',
               company_analysis=dict(quarter='2026-09', financial_source='DART 연결',
                    financial_filing_url='https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20261116000001',
                    financial_basis=dict(receipt_match='exact', revenue='three_month', scope='연결'),
                    revenue_three_month_amount=19_141_000_000_000, operating_income_amount=945_000_000_000,
                    filing_status='request_unavailable'),
               company_forecast=dict(missing_dimensions=['latest_report_not_in_financials']))
    reply = render(row, at, reason='analysis_incomplete')
    assert '매수 대기' in reply and '매수 조건 충족' not in reply
    assert '재무제표의 분기 불일치' in reply and '전자공시 조회 미완료' in reply
    assert '매출 191,410억 · 영업이익 9,450억' in reply
    row['company_analysis']['financial_basis']['receipt_match'] = 'period'
    assert '매출' not in render(row, at, reason='analysis_incomplete')


def test_date_only_dart_does_not_replace_publisher_timed_overnight_evidence():
    from issuer_catalyst_discovery import discover

    at = datetime(2026, 12, 17, 12, tzinfo=timezone.utc)
    security = dict(symbol="005490.KS", name="POSCO", market="KR")
    dart = dict(symbol=security["symbol"], market="KR", source="dart", headline="공급계약 체결",
                receipt_date="20261217", url="https://dart.fss.or.kr/test",
                available_at=at.isoformat())
    rss = dict(dart, source="thebionews", receipt_date=None, url="https://www.thebionews.net/news/test")
    def feeds(source, *_):
        return ([rss], "ok") if source == "thebionews" else ([], "ok")
    with patch.dict("os.environ", {"DART_API_KEY": "test"}), \
         patch("issuer_catalyst_discovery.read_dart", return_value=([dart], "ok")), \
         patch("issuer_catalyst_discovery.read_rss", side_effect=feeds):
        result = discover([security], at)
    assert result["items"] == [dart]  # Existing daytime ranking is unchanged.
    assert result["timed_news"] == [rss]
