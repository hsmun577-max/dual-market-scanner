import copy
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

import scanner
from discovery_rank import (BUY_BLOCKED_WARNING, DISCOVERY_COVERAGE_FLOOR, SECTION_HEADING,
                            attach, build_discovery_ranking, buy_blocked, discovery_score,
                            factor_tags, format_item, format_lines, format_section,
                            shown_codes)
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

    def test_buy_blocked_is_boolean_without_reason_text(self):
        blocked = make_row('A.KS', '손익비탈락', 60.0, decision='insufficient_expected_reward')
        blocked['reward_diagnostics'] = dict(net_reward_risk=1.20)
        self.assertTrue(buy_blocked(blocked))

        volume = make_row('C.KS', '거래량미달', 58.0, volume_ratio=.65,
                          decision='below_daily_volume_floor')
        self.assertTrue(buy_blocked(volume))
        thin = make_row('D.KS', '거래대금미달', 57.0, average_turnover=2_800_000_000,
                        decision='insufficient_liquidity')
        self.assertTrue(buy_blocked(thin))

        plan = make_row('E.KS', '계획있음', 60.0, decision='conditional_buy')
        self.assertFalse(buy_blocked(plan))
        unevaluated = make_row('F.KS', '미판정', 60.0, decision=None)
        self.assertFalse(buy_blocked(unevaluated))

        # JSON 항목은 불리언만: 상세 사유 문자열은 남기지 않는다.
        ranking = build_discovery_ranking(make_report([volume, plan]), 'KR')
        blocked_item = next(item for item in ranking['items'] if item['symbol'] == 'C.KS')
        plan_item = next(item for item in ranking['items'] if item['symbol'] == 'E.KS')
        self.assertTrue(blocked_item['buy_blocked'])
        self.assertEqual(blocked_item['preopen_decision'], 'below_daily_volume_floor')
        self.assertNotIn('exclusion_reason', blocked_item)
        self.assertFalse(plan_item['buy_blocked'])
        self.assertNotIn('exclusion_reason', plan_item)

        # 텔레그램 줄에는 긴 사유 없이 짧은 경고만 붙는다.
        line = format_item(blocked_item)
        self.assertIn(BUY_BLOCKED_WARNING, line)
        self.assertEqual(BUY_BLOCKED_WARNING, '⚠️ 사지 마!')
        self.assertNotIn('제외:', line)
        self.assertNotIn('거래량 0.65배', line)
        self.assertNotIn(BUY_BLOCKED_WARNING, format_item(plan_item))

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

    def test_theme_and_sector_and_warning_shown_in_item(self):
        row = make_row('A.KS', '테마주', 60.0, decision='composite_score_below_policy')
        report = make_report([row], theme_research_priority={
            'KR': [dict(symbol='A.KS', theme='2차전지')]})
        item = build_discovery_ranking(report, 'KR')['items'][0]
        self.assertEqual((item['theme'], item['sector']), ('2차전지', '미디어·엔터'))
        self.assertIn('theme:2차전지', item['factor_tags'])
        self.assertTrue(item['buy_blocked'])
        self.assertNotIn('exclusion_reason', item)
        line = format_item(item)
        self.assertIn('⚠️ 사지 마!', line)
        self.assertIn('테마 2차전지', line)
        self.assertNotIn('제외', line)
        self.assertNotIn('점수 60.0 <', line)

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
        self.assertFalse(ranking['items'][0]['buy_blocked'])
        self.assertEqual(ranking['items'][1]['preopen_decision'], 'below_daily_volume_floor')
        self.assertTrue(ranking['items'][1]['buy_blocked'])
        self.assertNotIn('exclusion_reason', ranking['items'][0])
        self.assertNotIn('exclusion_reason', ranking['items'][1])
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
        # ④ 매수 신호에 이미 나온 하이브는 ⑦에서 반복하지 않고 요약에만 남는다.
        self.assertNotIn('1. 하이브 (352820.KS)', message)
        self.assertIn('위 매수·관찰에 이미 포함된 상위 1건(하이브)은 생략', message)
        self.assertIn('2. SK하이닉스 (000660.KS)', message)
        # ④ 매수 신호 블록에 발굴 항목이 끼지 않고, ⑦은 그 뒤에 따로 붙는다.
        buy_part = message.split('④ 매수 신호', 1)[1].split(SECTION_HEADING, 1)[0]
        self.assertIn('진입 상한', buy_part)
        self.assertNotIn('상승 후보 TOP 10', buy_part)
        self.assertGreater(message.index(SECTION_HEADING), message.index('진입 상한'))

    def test_section_seven_skips_symbols_in_buy_and_observation_and_position(self):
        rows = [
            make_row('005930.KS', '삼성전자', 80.0, decision='conditional_buy'),
            make_row('196170.KQ', '알테오젠', 79.0, decision='below_daily_volume_floor'),
            make_row('035420.KS', 'NAVER', 78.0, decision='extended_price'),
            make_row('352820.KS', '하이브', 70.0, decision='composite_score_below_policy'),
            make_row('000660.KS', 'SK하이닉스', 60.0, decision='below_daily_volume_floor'),
        ]
        report = make_report(rows)
        ranking = build_discovery_ranking(report, 'KR', previous_session='2026-11-18')
        text = ordered_report(
            None, [], 'KR',
            decision=['🟡 장전 · 조건부 계획', '• 삼성전자 (005930)', '  진입 상한 70,000원'],
            observation=['• 알테오젠 (196170.KQ) · 52주 신고가'],
            positions=['• NAVER (035420) · 보유 감시'],
            concise_gaps=True, discovery=ranking)
        self.assertIn(SECTION_HEADING, text)
        # ④·⑤·⑥에 이미 나온 종목은 ⑦ 줄에서 빠진다(랭킹 번호는 유지).
        self.assertNotIn('1. 삼성전자 (005930.KS)', text)
        self.assertNotIn('2. 알테오젠 (196170.KQ)', text)
        self.assertNotIn('3. NAVER (035420.KS)', text)
        self.assertIn('4. 하이브 (352820.KS)', text)
        self.assertIn('5. SK하이닉스 (000660.KS)', text)
        # 이미 포함된 건수와 이름을 짧게 밝힌다.
        self.assertIn('위 매수·관찰에 이미 포함된 상위 3건(삼성전자·알테오젠·NAVER)은 생략', text)
        # 걸러진 종목은 짧은 경고만, 긴 사유는 없다.
        self.assertIn('⚠️ 사지 마!', text)
        self.assertNotIn('제외:', text)
        self.assertNotIn('거래량', text.split(SECTION_HEADING, 1)[1].split('4. 하이브')[0])
        # JSON은 TOP 10 후보 전체를 그대로 보존한다.
        self.assertEqual(len(ranking['items']), 5)
        self.assertEqual([i['symbol'] for i in ranking['items']],
                         ['005930.KS', '196170.KQ', '035420.KS', '352820.KS', '000660.KS'])

    def test_section_seven_all_duplicates_is_single_summary_line(self):
        rows = [make_row(f'{i:06d}.KS', f'종목{i}', 90.0 - i,
                         decision='insufficient_expected_reward') for i in range(10)]
        report = make_report(rows)
        ranking = build_discovery_ranking(report, 'KR', previous_session='2026-11-18')
        decision = [f'• 종목{i} ({i:06d})' for i in range(10)]
        text = ordered_report(None, [], 'KR', decision=decision, concise_gaps=True,
                              discovery=ranking)
        expected = '⑦ 상승 후보 TOP 10 · 발굴: 신규 추가 없음 (상위 10건 모두 위 매수·관찰에 포함)'
        self.assertIn(expected, text)
        self.assertEqual(text.count('⑦'), 1)
        self.assertNotIn(SECTION_HEADING, text)
        for i in range(10):
            self.assertNotIn(f'{i + 1}. 종목{i} ({i:06d}.KS)', text)
        # JSON에는 여전히 10건 전체가 남고, 상세 제외 사유는 없다.
        self.assertEqual(len(ranking['items']), 10)
        self.assertTrue(all('buy_blocked' in item for item in ranking['items']))
        self.assertTrue(all('exclusion_reason' not in item for item in ranking['items']))

    def test_shown_codes_normalizes_parenthesized_symbols(self):
        codes = shown_codes(['• 삼성전자 (005930)', '• 알테오젠 (196170.KQ)',
                             '  진입 상한 70,000원', '• NVIDIA (NVDA) · 관찰', None])
        self.assertEqual(codes, {'005930', '196170', 'NVDA'})
        self.assertEqual(format_section({'items': []}), [])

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



class DiscoveryCoverageCorrectionTests(unittest.TestCase):
    """PR5 — 발굴 랭킹 한정 결측치 감점 보정(매수 심사는 그대로)."""

    def test_positive_missing_dimension_is_corrected_at_or_above_coverage_floor(self):
        # direction .20, coverage .80, priced_in .20 → 50*.20*(1/.80−1)*(1−.20) = +2.0점
        adjusted = make_row('A.KS', '결측보정', 60.0, company_forecast=dict(
            direction_score=.20, data_coverage=.80, priced_in_fraction=.20,
            missing_dimensions=['events']))
        untouched = make_row('B.KS', '완전', 61.0, company_forecast=dict(
            direction_score=.30, data_coverage=1.0, priced_in_fraction=.0,
            missing_dimensions=[]))
        # 하한 미만(0.50)은 보정했다면 74.0점이 되어 1위로 뛰었을 행 — 보정하지 않는다.
        below_floor = make_row('C.KS', '하한미만', 59.0, company_forecast=dict(
            direction_score=.30, data_coverage=.50, priced_in_fraction=.0,
            missing_dimensions=['sector_pressure', 'events']))
        ranking = build_discovery_ranking(make_report([adjusted, untouched, below_floor]), 'KR')
        self.assertEqual([item['symbol'] for item in ranking['items']], ['A.KS', 'B.KS', 'C.KS'])
        first = ranking['items'][0]
        self.assertEqual(first['composite_score'], 60.0)        # 기존 필드: 원래 종합점수 보존
        self.assertEqual(first['discovery_score'], 62.0)       # 보정 후 랭킹 점수
        self.assertEqual(first['score_adjustment'], 2.0)
        self.assertTrue(first['coverage_adjusted'])
        self.assertEqual(first['data_coverage'], .80)
        self.assertEqual(first['missing_dimensions'], ['이벤트'])
        self.assertIn('62.0 (보정 전 60.0)', format_item(first))
        self.assertIn('커버리지 80%', format_item(first))
        self.assertEqual(ranking['coverage_floor'], DISCOVERY_COVERAGE_FLOOR)
        self.assertEqual(ranking['ranking_basis'], 'discovery_score_desc')

        second = ranking['items'][1]
        self.assertEqual((second['composite_score'], second['discovery_score']), (61.0, 61.0))
        self.assertEqual(second['score_adjustment'], 0.0)
        self.assertFalse(second['coverage_adjusted'])
        self.assertNotIn('보정 전', format_item(second))

        third = ranking['items'][2]
        self.assertEqual((third['composite_score'], third['discovery_score']), (59.0, 59.0))
        self.assertFalse(third['coverage_adjusted'])
        self.assertNotIn('보정 전', format_item(third))

    def test_discovery_score_formula_and_boundary(self):
        # priced_in .0 → 50*.20*(1/.80−1) = +2.5점
        self.assertEqual(discovery_score(dict(
            composite_score=60.0, direction_score=.20, data_coverage=.80,
            priced_in_fraction=.0)), (62.5, True, 2.5))
        # 정확해야 하는 경계 0.70: 50*.20*(1/.70−1) = +4.2857 → +4.3점
        self.assertEqual(discovery_score(dict(
            composite_score=60.0, direction_score=.20, data_coverage=.70,
            priced_in_fraction=.0)), (64.3, True, 4.3))
        # 100점 상한 유지
        score, adjusted, adjustment = discovery_score(dict(
            composite_score=99.0, direction_score=.90, data_coverage=.70,
            priced_in_fraction=.0))
        self.assertEqual((score, adjusted, adjustment), (100.0, True, 1.0))

    def test_coverage_below_floor_or_missing_inputs_not_corrected(self):
        for coverage in (.69, .62, .50):
            self.assertEqual(discovery_score(dict(
                composite_score=55.0, direction_score=.30, data_coverage=coverage,
                priced_in_fraction=.0)), (55.0, False, 0.0))
        # direction_score/priced_in_fraction 없는 옛·합성 입력은 보정하지 않는다.
        self.assertEqual(discovery_score(dict(composite_score=55.0, data_coverage=.90)),
                         (55.0, False, 0.0))
        self.assertEqual(discovery_score(dict(composite_score=None, data_coverage=.90)),
                         (None, False, 0.0))
        self.assertEqual(discovery_score(None), (None, False, 0.0))

    def test_negative_direction_or_weak_score_not_corrected(self):
        # 음의 방향: 더 떨어뜨리지도, 완화하지도 않는다.
        self.assertEqual(discovery_score(dict(
            composite_score=40.0, direction_score=-.20, data_coverage=.80,
            priced_in_fraction=.0)), (40.0, False, 0.0))
        # 방향 0
        self.assertEqual(discovery_score(dict(
            composite_score=50.0, direction_score=.0, data_coverage=.80,
            priced_in_fraction=.0)), (50.0, False, 0.0))
        # 방향은 양수지만 원점수가 50 미만(약세) — 음수 완화 금지
        self.assertEqual(discovery_score(dict(
            composite_score=47.0, direction_score=.10, data_coverage=.80,
            priced_in_fraction=.0)), (47.0, False, 0.0))

        weak = make_row('W.KS', '약세', 44.0, company_forecast=dict(
            direction_score=-.25, data_coverage=.80, priced_in_fraction=.0,
            missing_dimensions=['events']))
        strong = make_row('S.KS', '강세', 60.0, company_forecast=dict(
            direction_score=.20, data_coverage=.80, priced_in_fraction=.0,
            missing_dimensions=['events']))
        ranking = build_discovery_ranking(make_report([weak, strong]), 'KR')
        weak_item = next(item for item in ranking['items'] if item['symbol'] == 'W.KS')
        self.assertEqual((weak_item['composite_score'], weak_item['discovery_score']), (44.0, 44.0))
        self.assertFalse(weak_item['coverage_adjusted'])
        self.assertNotIn('보정 전', format_item(weak_item))
        self.assertEqual([item['symbol'] for item in ranking['items']], ['S.KS', 'W.KS'])

    def test_correction_stays_out_of_buy_decision_thresholds_and_exit_policy(self):
        from entry_policy import (EARLY_ENTRY_SCORE_FLOOR, FUND_SCORE_FLOOR,
                                  MIN_CATALYST_COMPOSITE_SCORE, MIN_COMPOSITE_SCORE,
                                  MIN_NET_REWARD_RISK)
        from exit_policy import FUND_STOP_PCT, STOCK_STOP_PCT
        self.assertEqual((MIN_COMPOSITE_SCORE, FUND_SCORE_FLOOR, EARLY_ENTRY_SCORE_FLOOR,
                          MIN_CATALYST_COMPOSITE_SCORE, MIN_NET_REWARD_RISK),
                         (56.0, 53.0, 53.0, 50.0, 1.42))
        self.assertEqual((FUND_STOP_PCT, STOCK_STOP_PCT), (.02, .03))

        # 원점수 55.6(<56, 문턱 미달)이지만 보정하면 57.9(≥56)가 되는 종목.
        row = make_row('000001.KS', '경계', 55.6, company_forecast=dict(
            direction_score=.20, data_coverage=.80, priced_in_fraction=.10))
        forecast_before = copy.deepcopy(row['company_forecast'])
        report = make_report([row])
        evaluate_preopen(report, '2026-11-18', AT)
        # 기존 매매 판정·원점수·예측 객체는 변하지 않는다.
        self.assertEqual(row['preopen_decision'], 'composite_score_below_policy')
        self.assertIsNone(row.get('preopen_signal'))
        self.assertEqual(row['company_forecast'], forecast_before)
        item = report['discovery_ranking']['KR']['items'][0]
        self.assertEqual((item['composite_score'], item['discovery_score']), (55.6, 57.9))
        self.assertTrue(item['coverage_adjusted'])
        self.assertTrue(item['buy_blocked'])

        # discovery가 없을 때와 판정·추천이 완전히 같다.
        plain = make_report([make_row('000001.KS', '경계', 55.6, company_forecast=dict(
            direction_score=.20, data_coverage=.80, priced_in_fraction=.10))])
        baseline = evaluate_preopen(plain, '2026-11-18', AT)
        self.assertEqual(report['buy_evaluation'], baseline)
        self.assertEqual(plain['results'][0]['preopen_decision'], 'composite_score_below_policy')


if __name__ == '__main__':
    unittest.main()
