"""PR #199 검토에서 나온 매수신호 P1·P2 후속 수정 (2026-12-31).

* P1-1 `event_catalyst` 경로에도 실적 헤드라인 구분이 생겨 전일 종가가 매수 상한이 된다.
  (`catalyst_policy.catalyst_context`가 `kind`·`summary`(헤드라인 원문)를 싣는다)
* P1-2 `evaluate_preopen_markets`가 시장별 계획 세션을 덮어쓰지 않고 `market_sessions`에
  보존한다. KRX 연말 휴장(2027-01-04)과 US(2026-12-31)가 섞이지 않는다.
* P2-3 `adaptive_context` 기준으로 죽은 `inverse_only` 분기와 "시장 역풍 보류" 문구를 정리.
* P2-4 `[하락장 관찰 후보]`는 게이트가 막은 이름만 싣고 유동성·과열 탈락은 뺀다.
* P2-5 일봉 신선도 요약이 1차 신선 봉과 같은 세션 재사용 봉을 구분해 보여 준다.
"""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo
import unittest

from catalyst_policy import catalyst_context
from catalyst_track import entry_ceiling_pct, is_earnings_catalyst
from preopen_signals import (evaluate_preopen, evaluate_preopen_markets, catalyst_plan,
                             preopen_session_for)
import headwind_watch
import scanner
import today_buy

AT = datetime(2026, 11, 19, 0, 40, tzinfo=timezone.utc)
HEADLINE_URL = 'https://www.korea.kr/news/policyNewsView.do?newsId=123'


def event_fixture(headline):
    """tests/test_catalyst_policy.fixture()와 같은 값 — 촉매 문맥이 eligible로 끝난다."""
    company = dict(market='KR', country='South Korea', sector='Communication Services',
        quarter='2026-09', available_at=(AT - timedelta(minutes=1)).isoformat(),
        operating_margin_pct=15, revenue_yoy_pct=25, operating_margin_yoy_pp=4,
        free_cash_flow_margin_pct=10, operating_cash_conversion=1.5, net_debt_to_equity=.1,
        trailing_pe=15, forward_pe=12, filing_status='checked', news_status='ok', price_tick=100,
        price_history=[
            dict(date='2026-11-17', close=150000, available_at='2026-11-18T00:00:00+09:00'),
            dict(date='2026-11-18', close=166600, available_at='2026-11-19T00:00:00+09:00')],
        event_analysis=dict(generated_at=AT.isoformat(), status='insufficient_causal_evidence',
            feed_coverage=[dict(status='checked')], unread_events=[],
            assessed_events=[dict(event_id='policy', url=HEADLINE_URL, headline=headline)],
            economic_graph=dict(links=[], expectation_links=[
                dict(event_id='policy', source_url=HEADLINE_URL,
                     available_at='2026-11-19T00:00:00+09:00', publication_verified=True,
                     body='정부가 다음 주 한중 문화교류 확대 방안을 발표할 예정이라고 밝혔다. ' * 12,
                     body_status='public_body',
                     availability_basis='date_only_next_local_day',
                     watch_bias='positive_policy_sympathy')])))
    indicators = dict(price=166600, ma20=157540, ma60=165923, return_5d=.1272, return_20d=-.0891,
        relative_strength=.0274, volume=661721, volume_ratio=2.3603,
        average_turnover_20d=43588543690, atr14_pct=5.9381, volatility_20d=.0439,
        market_return_20d=-.1165, obv_rising=True, breakout=False, breakdown=False,
        rebound=True, overheated=False, data_date='2026-11-18')
    sectors = [dict(market='KR', name='미디어·엔터', data_date='2026-11-18',
                    return_pct=3, market_excess_pct=2, turnover_ratio=2)]
    return company, indicators, sectors


EARNINGS_HEADLINE = '지니언스, 3분기 영업익 253% 급증… 잠정실적 발표'
POLICY_HEADLINE = '정부, 한중 문화교류 확대 방침 발표'


class EventCatalystCeilingTests(unittest.TestCase):
    def context(self, headline):
        company, indicators, sectors = event_fixture(headline)
        return company, indicators, catalyst_context(company, indicators, indicators['price'], AT, sectors)

    def test_event_context_carries_kind_and_headline_for_the_ceiling_rule(self):
        _, _, context = self.context(EARNINGS_HEADLINE)
        self.assertTrue(context['eligible'])
        self.assertEqual(context['kind'], 'event_catalyst')
        self.assertEqual(context['summary'], EARNINGS_HEADLINE)
        self.assertEqual(context['observed_at'], context['available_at'])

    def test_an_earnings_headline_event_catalyst_is_capped_at_the_prior_close(self):
        self.assertEqual(entry_ceiling_pct(dict(eligible=True, kind='event_catalyst',
                                                summary=EARNINGS_HEADLINE)), 0.0)
        company, indicators, context = self.context(EARNINGS_HEADLINE)
        forecast = dict(generated_at=AT.isoformat(), composite_score=57.6,
                        base_price=176600.0, bull_price=185000.0)
        row = dict(market='KR', symbol='263860.KQ', name='지니언스', asset_type='stock_or_etf',
                   indicators=indicators, company_analysis=company, company_forecast=forecast)
        status, plan = catalyst_plan(row, forecast, context, AT, '2026-11-18', '2026-11-19',
                                     57.6, 'event_catalyst')
        self.assertEqual(status, 'conditional_buy')
        self.assertEqual(plan['entry_ceiling_pct'], 0.0)
        self.assertEqual(plan['entry_ceiling_basis'], 'prior_close_earnings_catalyst')
        self.assertEqual(plan['entry_limit'], plan['prior_close_limit'])

    def test_a_non_earnings_event_catalyst_keeps_the_two_percent_allowance(self):
        self.assertEqual(entry_ceiling_pct(dict(eligible=True, kind='event_catalyst',
                                                summary=POLICY_HEADLINE)), 2.0)
        company, indicators, context = self.context(POLICY_HEADLINE)
        forecast = dict(generated_at=AT.isoformat(), composite_score=57.6,
                        base_price=176600.0, bull_price=185000.0)
        row = dict(market='KR', symbol='263860.KQ', name='지니언스', asset_type='stock_or_etf',
                   indicators=indicators, company_analysis=company, company_forecast=forecast)
        status, plan = catalyst_plan(row, forecast, context, AT, '2026-11-18', '2026-11-19',
                                     57.6, 'event_catalyst')
        self.assertEqual(status, 'conditional_buy')
        self.assertEqual(plan['entry_ceiling_pct'], 2.0)
        self.assertEqual(plan['entry_ceiling_basis'], 'prior_close_plus_non_earnings_allowance')
        self.assertGreater(plan['entry_limit'], plan['prior_close_limit'])

    def test_a_legacy_event_context_without_a_headline_keeps_the_old_allowance(self):
        # 원문이 없는 옛 기록은 실적이라고 단정하지 않는다(기존 동작 유지).
        self.assertFalse(is_earnings_catalyst(dict(eligible=True, reason='supported_catalyst')))
        self.assertEqual(entry_ceiling_pct(dict(eligible=True, kind='event_catalyst')), 2.0)


MIXED_AT = datetime(2026, 12, 31, 2, 0, tzinfo=timezone.utc)  # 2026-12-31 11:00 KST


def mixed_stock(symbol, name, market, price=10000.0):
    return dict(symbol=symbol, market=market, name=name,
                signal=dict(confirmed=False, score=0),
                indicators=dict(price=price, volume=2000000, volume_ratio=2.4, return_1d=.032,
                                average_turnover_20d=20000000000 if market == 'KR' else 5e7,
                                ma20=price * .99, ma60=price * .98, return_5d=.03, return_20d=.15,
                                relative_strength=.124, obv_rising=True, breakout=True,
                                data_date='2026-12-30', market_above_ma20=True, atr14_pct=3.0),
                company_analysis=dict(event_analysis=dict(economic_graph={}),
                                      price_tick=100 if market == 'KR' else 0.01),
                company_forecast=dict(assessment_status='complete', generated_at=MIXED_AT.isoformat(),
                                      composite_score=70, base_price=price * 1.06,
                                      bull_price=price * 1.10, missing_dimensions=[], caveats=[]))


class MarketSessionTests(unittest.TestCase):
    def report(self, **extra):
        kr = mixed_stock('352820.KS', '하이브', 'KR')
        us = mixed_stock('NVDA', 'NVIDIA', 'US', price=100.0)
        report = dict(results=[kr, us], sectors=[], **extra)
        merged, parts = evaluate_preopen_markets(report, MIXED_AT)
        return report, kr, us, parts

    def test_each_market_plan_expires_on_its_own_next_session(self):
        report, kr, us, parts = self.report()
        # 2026-12-31은 KRX 휴장 → KR 다음 거래일 2027-01-04, US는 2026-12-31 회원 거래일.
        self.assertEqual(report['market_sessions'], {'KR': '2027-01-04', 'US': '2026-12-31'})
        self.assertEqual(kr['preopen_signal']['expires_session'], '2027-01-04')
        self.assertEqual(us['preopen_signal']['expires_session'], '2026-12-31')
        # 보고서 전역 preopen_session은 마지막 시장(US)이 아니라 첫 시장(KR) 세션으로 남는다.
        self.assertEqual(report['preopen_session'], '2027-01-04')
        self.assertEqual(preopen_session_for(report, 'KR'), '2027-01-04')
        self.assertEqual(preopen_session_for(report, 'US'), '2026-12-31')
        self.assertEqual(preopen_session_for(report), '2027-01-04')
        self.assertEqual(parts['KR']['previous_session'], '2026-12-30')

    def test_brief_message_reads_the_session_of_the_market_it_is_for(self):
        report, _, _, _ = self.report()
        sessions = {}
        for market in ('KR', 'US'):
            with patch('scanner.ordered_report', return_value='body') as ordered:
                scanner.brief_preopen_message(report, market)
            sessions[market] = ordered.call_args.kwargs['session']
        self.assertEqual(sessions, {'KR': '2027-01-04', 'US': '2026-12-31'})

    def test_today_buy_fallback_uses_the_markets_own_session(self):
        report, kr, us, _ = self.report()
        # 옛 산출물: 계획에 expires_session이 없어 보고서 세션으로 판단해야 한다.
        for row in (kr, us):
            row['preopen_signal'].pop('expires_session')
        kst = ZoneInfo('Asia/Seoul')
        ny = ZoneInfo('America/New_York')
        self.assertEqual([e['code'] for e in today_buy.entries(
            report, 'KR', now=datetime(2027, 1, 4, 9, 5, tzinfo=kst))], ['352820'])
        self.assertEqual([e['code'] for e in today_buy.entries(
            report, 'US', now=datetime(2026, 12, 31, 10, 0, tzinfo=ny))], ['NVDA'])
        # US 세션(12-31)으로는 KR 계획이 오늘 것이 아니다.
        self.assertEqual(today_buy.entries(report, 'KR', now=datetime(2026, 12, 31, 9, 5, tzinfo=kst)), [])

    def test_a_caller_supplied_single_session_is_not_overwritten(self):
        report, kr, us, _ = self.report(preopen_session='2026-12-31')
        self.assertEqual(report['preopen_session'], '2026-12-31')
        self.assertEqual(report['market_sessions'], {'KR': '2026-12-31', 'US': '2026-12-31'})
        self.assertEqual(kr['preopen_signal']['expires_session'], '2026-12-31')


def headwind_row(symbol='352820.KS', name='하이브', **indicator_changes):
    values = dict(price=10000, volume=2000000, volume_ratio=2.4, return_1d=.032,
                  average_turnover_20d=20000000000, ma20=9900, ma60=9800,
                  return_5d=.03, return_20d=.15, relative_strength=.124,
                  obv_rising=True, breakout=True, data_date='2026-11-18',
                  market_above_ma20=False)
    values.update(indicator_changes)
    return dict(symbol=symbol, market='KR', name=name, signal=dict(confirmed=False, score=0),
                indicators=values,
                company_analysis=dict(event_analysis=dict(economic_graph={})),
                company_forecast=dict(assessment_status='complete', generated_at=AT.isoformat(),
                                      composite_score=50, base_price=10600, bull_price=11000,
                                      missing_dimensions=[]))


class HeadwindGateTests(unittest.TestCase):
    def evaluate(self, *rows):
        report = dict(results=list(rows), preopen_session='2026-11-19', sectors=[])
        result = evaluate_preopen(report, '2026-11-18', AT)
        return report, result

    def test_gate_held_accepts_trend_gate_reasons_and_refuses_safety_drops(self):
        row = headwind_row()
        self.assertTrue(headwind_watch.gate_held(row, 'composite_score_below_policy'))
        self.assertTrue(headwind_watch.gate_held(row, 'strategy_market_mismatch'))
        for status in ('insufficient_liquidity', 'extended_price', 'breakdown',
                       'risk_disclosure_excluded', 'below_daily_volume_floor'):
            self.assertFalse(headwind_watch.gate_held(row, status), status)
        self.assertFalse(headwind_watch.gate_held(
            headwind_row(overheated=True), 'composite_score_below_policy'))

    def test_a_liquidity_or_overheated_dropout_is_not_a_headwind_watch_candidate(self):
        thin = headwind_row('001080.KS', 'MH머트리얼즈', average_turnover_20d=1_000_000_000)
        hot = headwind_row('002020.KS', '코오롱', overheated=True, return_5d=.30)
        report, result = self.evaluate(thin, hot)
        self.assertEqual(thin['preopen_decision'], 'insufficient_liquidity')
        self.assertEqual(hot['preopen_decision'], 'extended_price')
        self.assertEqual(result['headwind_watch'], [])
        self.assertNotIn('001080.KS', [row['symbol'] for row in report['results']
                                       if row.get('preopen_decision') == 'conditional_buy'])

    def test_a_name_held_by_the_score_gate_still_appears(self):
        held = headwind_row()
        _, result = self.evaluate(held)
        self.assertEqual(held['preopen_decision'], 'composite_score_below_policy')
        self.assertEqual([item['symbol'] for item in result['headwind_watch']], ['352820.KS'])


class FreshnessTests(unittest.TestCase):
    def test_counts_split_primary_reused_and_recovered(self):
        rows = [
            dict(indicators=dict(data_date='2026-12-30')),
            dict(indicators=dict(data_date='2026-12-30'), price_source='kis_daily_recovery'),
            dict(indicators=dict(data_date='2026-12-30'), price_source='same_session_screen_reuse'),
            dict(indicators=dict(data_date='2026-12-30'), price_source='same_session_screen_reuse'),
            dict(indicators=dict(data_date='2026-12-29')),
        ]
        counts = scanner.freshness_counts(rows, '2026-12-30')
        self.assertEqual(counts, dict(fresh=4, stale=1, reused_from_same_session=2,
                                      recovered=1, primary_fresh=1, restored=3))

    def test_freshness_line_names_reuse_and_primary(self):
        line = scanner.freshness_line(dict(expected_session='2026-12-30', fresh=3899, stale=2,
                                           primary_fresh=1160, reused_from_same_session=2554,
                                           recovered=185))
        self.assertEqual(line, '일봉 기준일 12-30 · 확인 3,899종목 '
                               '(1차 신선 1,160 · 이전 스캔 재사용 2,554 · 복구 185) · 이전 일봉만 2종목')

    def test_reuse_is_shown_even_when_no_stale_bar_exists(self):
        line = scanner.freshness_line(dict(expected_session='2026-12-30', fresh=10, stale=0,
                                           primary_fresh=4, reused_from_same_session=6,
                                           recovered=0))
        self.assertIn('이전 스캔 재사용 6', line)
        self.assertIn('이전 일봉만 0종목', line)

    def test_old_artifacts_keep_the_old_wording_and_a_clean_day_has_no_line(self):
        self.assertEqual(scanner.freshness_line(dict(expected_session='2026-12-30', fresh=100, stale=1)),
                         '일봉 기준일 12-30 · 확인 100종목 · 이전 일봉만 1종목')
        self.assertIsNone(scanner.freshness_line(dict(expected_session='2026-12-30', fresh=100, stale=0)))


class RegimeWordingTests(unittest.TestCase):
    def test_regime_note_does_not_call_inverse_blocks_a_market_headwind(self):
        lines = scanner.market_regime_note({'market_regime': {
            'KR': {'above_ma20': False, 'observed': True, 'headwind_skipped': 2,
                   'indices': {'^KS11': {'above_ma20': False}}}}}, 'KR')
        text = '\n'.join(lines)
        self.assertNotIn('추세 통과', text)
        self.assertNotIn('시장 역풍', text)
        self.assertIn('인버스 기초지수 방향 조건 미충족 2종목', text)


if __name__ == '__main__':
    unittest.main()
