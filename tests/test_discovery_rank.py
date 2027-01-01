import unittest
from datetime import datetime, timezone
from unittest.mock import patch

import scanner
from discovery_rank import (SECTION_HEADING, attach, build_discovery_ranking,
                            exclusion_reason, factor_tags, format_lines, format_item)
from preopen_signals import evaluate_preopen
from telegram_text import ordered_report, split_telegram_text

AT = datetime(2026, 11, 19, 0, tzinfo=timezone.utc)


def make_row(symbol='352820.KS', name='하이브', score=70.0, *, market='KR',
             price=10000, volume_ratio=2.0, relative_strength=.05, return_5d=.03,
             average_turnover=20_000_000_000, data_date='2026-11-18', decision='conditional_buy',
             **extra):
    indicators = dict(price=price, volume=2_000_000, volume_ratio=volume_ratio,
                      average_turnover_20d=average_turnover, ma20=9900, ma60=9800,
                      return_5d=return_5d, return_20d=.10, relative_strength=relative_strength,
                      obv_rising=True, breakout=True, market_above_ma20=True,
                      data_date=data_date, prior_52w_high=price * 1.03)
    indicators.update(extra.pop('indicators', {}))
    forecast = dict(assessment_status='complete', generated_at=AT.isoformat(),
                    composite_score=score, base_price=10600, bull_price=11000,
                    missing_dimensions=[], data_coverage=.90,
                    instrument='operating_company', catalyst_context={'eligible': False})
    forecast.update(extra.pop('company_forecast', {}))
    row = dict(symbol=symbol, name=name, market=market,
               signal=dict(confirmed=False, score=0), indicators=indicators,
               company_analysis=dict(event_analysis=dict(economic_graph={}),
                                     domestic_industry_name='미디어·엔터'),
               company_forecast=forecast, preopen_decision=decision)
    row.update(extra)
    return row


def make_report(rows, **extra):
    return dict(results=list(rows), sectors=[], preopen_session='2026-11-19',
                previous_session='2026-11-18', **extra)


class DiscoveryRankTests(unittest.TestCase):
    def test_ranking_sorted_by_composite_score_then_tiebreaks(self):
        rows = [
            make_row('A.KS', '에이', 70.0, relative_strength=.05, volume_ratio=2.0,
                     average_turnover=30_000_000_000),
            make_row('B.KS', '비', 80.0),
            make_row('C.KS', '씨', 70.0, relative_strength=.09, volume_ratio=1.0,
                     average_turnover=10_000_000_000),
            make_row('D.KS', '디', 70.0, relative_strength=.05, volume_ratio=3.0,
                     average_turnover=10_000_000_000),
            make_row('E.KS', '이', 70.0, relative_strength=.05, volume_ratio=2.0,
                     average_turnover=40_000_000_000),
        ]
        ranking = build_discovery_ranking(make_report(rows), 'KR', previous_session='2026-11-18')
        self.assertEqual([item['symbol'] for item in ranking['items']],
                         ['B.KS', 'C.KS', 'D.KS', 'E.KS', 'A.KS'])
        self.assertEqual([item['rank'] for item in ranking['items']], [1, 2, 3, 4, 5])
        self.assertEqual(ranking['as_of_session'], '2026-11-18')
        self.assertTrue(ranking['read_only'])
        self.assertFalse(ranking['inline_signal'])

    def test_top10_limit_and_incomplete_rows_not_ranked(self):
        rows = [make_row(f'{i:06d}.KS', f'종목{i}', 90.0 - i) for i in range(12)]
        rows.append(make_row('STALE.KS', '오래됨', 99.0, decision='analysis_stale_or_missing'))
        rows.append(make_row('NONE.KS', '점수없음', None, decision='analysis_incomplete'))
        ranking = build_discovery_ranking(make_report(rows), 'KR')
        self.assertEqual(len(ranking['items']), 10)
        self.assertEqual(ranking['items'][0]['symbol'], '000000.KS')
        self.assertEqual(ranking['items'][-1]['symbol'], '000009.KS')
        symbols = {item['symbol'] for item in ranking['items']}
        self.assertNotIn('STALE.KS', symbols)
        self.assertNotIn('NONE.KS', symbols)
        self.assertEqual(ranking['excluded_incomplete'], 2)

    def test_ranking_is_market_specific_and_ignores_unanalysed_rows(self):
        kr = make_row('352820.KS', '하이브', 70.0, market='KR')
        us = make_row('NVDA', 'NVIDIA', 65.0, market='US')
        raw = dict(symbol='005930.KS', market='KR', name='삼성전자', indicators=dict(price=70000))
        report = make_report([kr, us, raw])
        ranking = attach(report)
        self.assertEqual([i['symbol'] for i in ranking['KR']['items']], ['352820.KS'])
        self.assertEqual([i['symbol'] for i in ranking['US']['items']], ['NVDA'])
        self.assertEqual(ranking['KR']['items'][0]['market'], 'KR')
        self.assertEqual(ranking['US']['items'][0]['market'], 'US')

    def test_exclusion_reason_exposes_only_present_evidence(self):
        reward = make_row('A.KS', '손익비탈락', 60.0, decision='insufficient_expected_reward')
        reward['reward_diagnostics'] = dict(net_reward_risk=1.20)
        self.assertEqual(exclusion_reason(reward), '손익비 1.20 < 1.42')

        low = make_row('B.KS', '점수미달', 54.0, decision='composite_score_below_policy')
        self.assertEqual(exclusion_reason(low), '점수 54.0 < 56')

        volume = make_row('C.KS', '거래량미달', 58.0, volume_ratio=.65,
                          decision='below_daily_volume_floor')
        self.assertEqual(exclusion_reason(volume), '거래량 0.65배 < 1.2배')

        thin = make_row('D.KS', '거래대금미달', 57.0, average_turnover=2_800_000_000,
                        decision='insufficient_liquidity')
        self.assertEqual(exclusion_reason(thin), '거래대금 28.0억 < 37.0억')

        plan = make_row('E.KS', '계획있음', 60.0, decision='conditional_buy')
        self.assertIsNone(exclusion_reason(plan))

        unknown = make_row('F.KS', '기타', 60.0, decision='extended_price')
        self.assertEqual(exclusion_reason(unknown), '과열·20일선 이격 과대')

        # 사유가 없는(근거 숫자가 없는) 경우 코드 이름만 남기고 숫자를 지어내지 않는다.
        bare = make_row('G.KS', '근거없음', 60.0, decision='insufficient_expected_reward')
        self.assertEqual(exclusion_reason(bare), '손익비 1.42 미달')

    def test_factor_tags_include_only_present_values(self):
        row = make_row('A.KS', '태그', 70.0, indicators=dict(
            breakout=True, volume_ratio=2.5, return_5d=.07, relative_strength=.04,
            obv_rising=True, prior_52w_high=10000, price=9700),
            company_forecast=dict(quality_grade='supply_inflow_quality',
                                  catalyst_context={'eligible': False}))
        tags = factor_tags(row, theme='반도체')
        self.assertEqual(tags, ['breakout', 'near_52w_high', 'volume_2x',
                                'return_5d_positive', 'rs_positive', 'obv_rising',
                                'quality:supply_inflow_quality', 'theme:반도체'])
        quiet = make_row('B.KS', '조용', 60.0, indicators=dict(
            breakout=False, volume_ratio=1.0, return_5d=-.02, relative_strength=-.01,
            obv_rising=False, prior_52w_high=20000, price=10000),
            company_forecast=dict(quality_grade=None,
                                  catalyst_context={'eligible': True, 'kind': 'event_catalyst'}))
        self.assertEqual(factor_tags(quiet), ['catalyst:event_catalyst'])

    def test_etf_inverse_and_missing_dimension_labels(self):
        row = make_row('114800.KS', 'KODEX 200선물인버스2X', 58.0, asset_type='inverse_etf',
                       company_forecast=dict(
                           instrument='listed_fund',
                           missing_dimensions=['valuation_outlook', 'latest_report_not_in_financials',
                                               'mystery_gap'],
                           data_coverage=.50))
        ranking = build_discovery_ranking(make_report([row]), 'KR')
        item = ranking['items'][0]
        self.assertEqual((item['asset_class'], item['instrument']), ('fund', 'listed_fund'))
        self.assertTrue(item['inverse'])
        self.assertEqual(item['missing_dimensions'],
                         ['밸류에이션', '최신 분기 재무', 'mystery_gap'])
        line = format_item(item)
        self.assertIn('114800.KS · ETF·인버스', line)
        self.assertIn('결측 밸류에이션·최신 분기 재무·mystery_gap', line)
        self.assertIn('커버리지 50%', line)

        stock = make_row('005930.KS', '삼성전자', 60.0)
        stock_item = build_discovery_ranking(make_report([stock]), 'KR')['items'][0]
        self.assertEqual((stock_item['asset_class'], stock_item['inverse']), ('stock', False))
        self.assertIn('005930.KS)', format_item(stock_item))
        self.assertNotIn('ETF', format_item(stock_item))

    def test_market_regime_carries_index_symbol_and_above_ma20(self):
        row = make_row('247540.KQ', '에코프로비엠', 66.0,
                       indicators=dict(market_above_ma20=False))
        item = build_discovery_ranking(make_report([row]), 'KR')['items'][0]
        self.assertEqual(item['market_regime'],
                         {'above_ma20': False, 'index_symbol': '^KQ11'})
        us = make_row('NVDA', 'NVIDIA', 66.0, market='US', indicators=dict(market_above_ma20=True))
        us_item = build_discovery_ranking(make_report([us]), 'US')['items'][0]
        self.assertEqual(us_item['market_regime'],
                         {'above_ma20': True, 'index_symbol': 'SPY'})

    def test_theme_and_sector_and_exclusion_shown_in_item(self):
        row = make_row('A.KS', '테마주', 60.0, decision='composite_score_below_policy')
        report = make_report([row], theme_research_priority={
            'KR': [dict(symbol='A.KS', theme='2차전지')]})
        item = build_discovery_ranking(report, 'KR')['items'][0]
        self.assertEqual((item['theme'], item['sector']), ('2차전지', '미디어·엔터'))
        self.assertIn('theme:2차전지', item['factor_tags'])
        line = format_item(item)
        self.assertIn('제외: 점수 60.0', line)
        self.assertIn('테마 2차전지', line)

    def test_empty_input_is_safe(self):
        self.assertEqual(build_discovery_ranking({}, 'KR')['items'], [])
        self.assertEqual(build_discovery_ranking(make_report([]), 'US')['items'], [])
        report = {}
        bucket = attach(report)
        self.assertEqual(bucket, {})
        self.assertEqual(format_lines(None), [])
        self.assertEqual(format_lines({}), [])
        self.assertEqual(format_lines({'items': []}), [])


class DiscoveryWiringTests(unittest.TestCase):
    def plan_row(self):
        return make_row('352820.KS', '하이브', 70.0)

    def rejected_row(self):
        row = make_row('000660.KS', 'SK하이닉스', 59.4, decision=None,
                       indicators=dict(volume_ratio=.65))
        return row

    def report(self):
        return make_report([self.plan_row(), self.rejected_row()])

    def test_existing_buy_signal_and_evaluation_unchanged(self):
        report = self.report()
        baseline = evaluate_preopen(report, '2026-11-18', AT)
        baseline_signals = [(row['symbol'], row.get('preopen_decision'),
                             row.get('preopen_signal')) for row in report['results']]
        self.assertEqual(baseline['recommendations'], ['352820.KS'])

        with patch('discovery_rank.attach', side_effect=RuntimeError('boom')):
            other = self.report()
            without = evaluate_preopen(other, '2026-11-18', AT)
        self.assertEqual(without, baseline)
        self.assertEqual([(row['symbol'], row.get('preopen_decision'),
                           row.get('preopen_signal')) for row in other['results']],
                         baseline_signals)

        # 정상 경로: discovery가 붙어도 기존 판정·계획·추천은 같다.
        third = self.report()
        evaluated = evaluate_preopen(third, '2026-11-18', AT)
        self.assertEqual(evaluated, baseline)
        self.assertEqual([(row['symbol'], row.get('preopen_decision'),
                           row.get('preopen_signal')) for row in third['results']],
                         baseline_signals)
        ranking = third['discovery_ranking']['KR']
        self.assertEqual([item['symbol'] for item in ranking['items']],
                         ['352820.KS', '000660.KS'])
        self.assertEqual(ranking['items'][0]['preopen_decision'], 'conditional_buy')
        self.assertIsNone(ranking['items'][0]['exclusion_reason'])
        self.assertEqual(ranking['items'][1]['preopen_decision'], 'below_daily_volume_floor')
        self.assertIn('거래량 0.65배 < 1.2배', ranking['items'][1]['exclusion_reason'])
        # 읽기 전용: 주문·계획 필드가 섞이지 않는다.
        for key in ('entry_limit', 'entry_floor', 'take_profit_pct', 'stop_pct', 'target_price'):
            self.assertNotIn(key, ranking['items'][0])
        self.assertFalse(ranking['inline_signal'])

    def test_discovery_failure_never_breaks_preopen_evaluation(self):
        report = self.report()
        with patch('discovery_rank.build_discovery_ranking', side_effect=ValueError('bad')):
            result = evaluate_preopen(report, '2026-11-18', AT)
        self.assertEqual(result['recommendations'], ['352820.KS'])
        self.assertNotIn('discovery_ranking', report)

    def test_ordered_report_renders_section_seven_after_six(self):
        report = self.report()
        evaluate_preopen(report, '2026-11-18', AT)
        ranking = report['discovery_ranking']['KR']
        text = ordered_report(None, [], 'KR', decision=['확정 신호 없음'],
                              positions=['저장된 추적 없음'], concise_gaps=True,
                              discovery=ranking)
        self.assertIn(SECTION_HEADING, text)
        self.assertIn('④ 매수 신호', text)
        self.assertLess(text.index('⑥ 보유/매도 종목'), text.index(SECTION_HEADING))
        self.assertIn('1. 하이브 (352820.KS) 70.0', text)
        self.assertIn('주문·매수 계획 아님', text)
        self.assertIn('④ 매수 신호와 별개', text)
        # discovery 없이는 ⑦ 섹션이 붙지 않는다(기존 메시지 불변).
        plain = ordered_report(None, [], 'KR', decision=['확정 신호 없음'], concise_gaps=True)
        self.assertNotIn('⑦', plain)

    def test_brief_preopen_message_carries_discovery_section(self):
        report = self.report()
        evaluate_preopen(report, '2026-11-18', AT)
        message = scanner.brief_preopen_message(report, 'KR')
        self.assertIn(SECTION_HEADING, message)
        self.assertIn('하이브 (352820.KS)', message)
        # ④ 매수 신호 블록에 발굴 항목이 끼지 않고, ⑦은 그 뒤에 따로 붙는다.
        buy_part = message.split('④ 매수 신호', 1)[1].split(SECTION_HEADING, 1)[0]
        self.assertIn('진입 상한', buy_part)
        self.assertNotIn('상승 후보 TOP 10', buy_part)
        self.assertGreater(message.index(SECTION_HEADING), message.index('진입 상한'))

    def test_long_discovery_message_stays_within_telegram_split_limit(self):
        rows = []
        for i in range(10):
            row = make_row(f'{i:06d}.KS', f'아주긴종목이름테스트종목{i}', 90.0 - i,
                           decision='insufficient_expected_reward')
            row['reward_diagnostics'] = dict(net_reward_risk=1.10)
            rows.append(row)
        ranking = build_discovery_ranking(make_report(rows), 'KR')
        text = ordered_report(None, [], 'KR', decision=['확정 신호 없음', '계획 없음'],
                              concise_gaps=True, discovery=ranking)
        chunks = split_telegram_text(text)
        self.assertTrue(all(len(chunk) <= 3800 for chunk in chunks))
        joined = '\n'.join(chunks)
        for i in range(10):
            self.assertIn(f'{i + 1}. 아주긴종목이름테스트종목{i}', joined)
        self.assertIn(SECTION_HEADING, joined)


if __name__ == '__main__':
    unittest.main()
