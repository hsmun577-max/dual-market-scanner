"""블록 하나의 목표·손절은 계획마다가 아니라 한 번만 적는다(2026-11-30 지시).

"매수계획에 목표6 손절3이건 공통이니까 한번만 적어" — 2026-11-27 08:27 KRX 발송본은
`🟡 조건부 매수 계획` 아래 계획 다섯 건 모두에 `목표 +6%(5거래일) · 손절 −3%`를 붙였다.
숫자는 매도 규칙 하나이므로 블록 머리줄에서 한 번만 말하고, 계획이 한 건뿐이거나 목표가
갈리면 지금처럼 계획 줄에 그대로 남긴다(반복이 아니거나, 한 줄로 말할 수 없다).
"""
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import scanner
from kis_intraday import format_notification
from plan_rule import BlockRule, block_rule, shared_parts
from tradable_signal import format_requested_report, plan_line

KST = ZoneInfo('Asia/Seoul')


class BlockRuleTests(unittest.TestCase):
    def test_one_plan_is_not_a_repetition(self):
        self.assertIsNone(block_rule([(0.06, 0.03)]))

    def test_differing_targets_keep_the_per_plan_wording(self):
        # 목표가 갈리면 한 줄로 말할 수 없다 — 계획마다 적던 문구를 그대로 둔다.
        self.assertIsNone(block_rule([(0.06, 0.03), (0.05, 0.03)]))

    def test_a_plan_without_numbers_does_not_fake_a_shared_line(self):
        self.assertIsNone(block_rule([(0.06, 0.03), (None, None)]))

    def test_one_stop_is_said_once(self):
        rule = block_rule([(0.06, 0.03), (0.06, 0.03), (0.06, 0.03)])
        self.assertEqual(rule.text(), '공통 기준: 목표 +6%(5거래일) · 손절 −3%')

    def test_a_fund_stop_is_named_in_the_shared_line(self):
        rule = block_rule([(0.06, 0.03), (0.06, 0.02)])
        self.assertEqual(rule.text(), '공통 기준: 목표 +6%(5거래일) · 손절 −3% (ETF −2%)')
        self.assertTrue(rule.covers_stop(0.02))
        self.assertTrue(rule.covers_stop(0.03))
        self.assertFalse(rule.covers_stop(0.05))
        self.assertTrue(rule.covers_target(0.06))

    def test_a_plan_keeps_only_what_the_shared_line_does_not_say(self):
        rule = BlockRule(0.06, (0.03,))
        self.assertEqual(shared_parts(rule, 0.06, 0.03, '목표 +6%(5거래일)', '손절 −3%'), [])
        self.assertEqual(shared_parts(rule, 0.06, 0.02, '목표 +6%(5거래일)', '손절 −2%'),
                         ['손절 −2%'])
        # 공통 줄이 없으면 두 문구를 모두 남긴다 — 단독 호출의 지금 계약 그대로다.
        self.assertEqual(shared_parts(None, 0.06, 0.03, '목표 +6%(5거래일)', '손절 −3%'),
                         ['목표 +6%(5거래일)', '손절 −3%'])


def plan_row(symbol='009150.KS', name='삼성전기', score=65.2, **extra):
    base = dict(market='KR', symbol=symbol, name=name, signal=dict(confirmed=False),
                indicators=dict(price=760000., volume_ratio=1.9, ma20=700000.,
                                data_date='2026-11-24'),
                company_forecast=dict(composite_score=score, base_price=850000.,
                                      bull_price=960000., caveats=[]),
                preopen_signal=dict(status='conditional_buy', strategy='earnings_catalyst',
                                    entry_limit=778000, entry_floor=732000,
                                    reference_date='2026-11-24', expires_session='2026-11-25',
                                    take_profit_pct=0.06, stop_pct=0.03,
                                    catalyst=dict(summary='2026년 3분기 영업이익 전년 대비 +110% (DART 실적 공시)',
                                                  observed_at='2026-11-13T18:00:00+09:00')))
    base.update(extra)
    return base


def alert(*rows):
    report = dict(results=list(rows), sectors=[], preopen_session='2026-11-25')
    with patch.dict('os.environ', {'TELEGRAM_BOT_TOKEN': 'fake', 'TELEGRAM_CHAT_ID': 'fake',
                                   'DELIVERY_MARKET': 'KRX'}), \
            patch('scanner.delivery_status', return_value=(True, 'test')), \
            patch('scanner.requests.post') as post:
        post.return_value = Mock(status_code=200, json=lambda: {'ok': True})
        scanner.send_telegram_summary(report)
    return post.call_args.kwargs['json']['text']


class ScannerBlockTests(unittest.TestCase):
    def test_the_buy_plan_block_says_the_rule_once(self):
        rows = [plan_row(symbol=f'00000{index}.KS', name=f'종목{index}', score=65.0 - index)
                for index in range(5)]
        text = alert(*rows)
        self.assertIn('🟡 조건부 매수 계획', text)
        self.assertEqual(text.count('목표 +6%(5거래일)'), 1)
        self.assertEqual(text.count('손절 −3%'), 1)
        self.assertIn('공통 기준: 목표 +6%(5거래일) · 손절 −3%', text)
        # 공통 기준 줄은 블록 머리줄 바로 아래, 첫 계획 위에 온다.
        self.assertLess(text.index('공통 기준:'), text.index('• 종목0'))
        # 계획마다의 매수 가격과 강세 참고는 그대로 남는다.
        for index in range(5):
            self.assertIn(f'• 종목{index} (00000{index})', text)
        self.assertEqual(text.count('매수 732,000원~778,000원'), 5)
        self.assertEqual(text.count('강세 참고 960,000원'), 5)

    def test_an_etf_stop_is_named_once_in_the_shared_line(self):
        rows = [plan_row(symbol=f'00000{index}.KS', name=f'종목{index}', score=65.0 - index)
                for index in range(4)]
        rows.append(plan_row(symbol='069500.KS', name='KODEX 200', score=58.0, asset_type='etf'))
        text = alert(*rows)
        self.assertIn('공통 기준: 목표 +6%(5거래일) · 손절 −3% (ETF −2%)', text)
        self.assertEqual(text.count('ETF −2%'), 1)          # 공통 줄에서 한 번
        self.assertEqual(text.count('손절 −3%'), 1)
        # ETF 표시는 그 종목 줄에 남아 공통 줄의 예외가 어느 종목인지 알려 준다.
        self.assertIn('• KODEX 200 (069500) · 종합 58.0 · [실적·호재 촉매] · ETF', text)

    def test_a_single_plan_keeps_the_rule_on_its_own_line(self):
        text = alert(plan_row())
        self.assertNotIn('공통 기준', text)
        self.assertIn('목표 +6%(5거래일) · 손절 −3%', text)


class RequestedReportTests(unittest.TestCase):
    at = datetime(2026, 11, 20, 11, 10, tzinfo=timezone(timedelta(hours=9)))

    def signal(self, symbol, name, stop):
        return dict(symbol=symbol, name=name, trade_ready=True, score=65.0, track='trend',
                    entry_limit=10000, base_target=10600, bull_target=11000, take_profit_price=10600,
                    stop_pct=stop, take_profit_pct=0.06, stop_price=int(10000 * (1 - stop)),
                    valid_until=(self.at + timedelta(seconds=30)).isoformat(),
                    asset_class='stock')

    def test_the_signal_block_says_the_stop_once(self):
        text = format_requested_report(['[섹터]'],
                                       [self.signal('005930.KS', '삼성전자', .03),
                                        self.signal('000660.KS', 'SK하이닉스', .03)],
                                       dict(completed=True), self.at)
        self.assertEqual(text.count('손절 −3%'), 1)
        self.assertIn('공통 기준: 목표 +6%(5거래일) · 손절 −3%', text)
        # 종목마다의 목표 금액은 이름마다 다르므로 그대로 남는다.
        self.assertEqual(text.count('익절 기준 10,600원'), 2)

    def test_one_signal_still_names_its_own_stop(self):
        text = format_requested_report(['[섹터]'], [self.signal('005930.KS', '삼성전자', .03)],
                                       dict(completed=True), self.at)
        self.assertNotIn('공통 기준', text)
        self.assertIn('손절 −3%', text)

    def test_a_plan_line_leaves_out_the_shared_rule(self):
        plan = dict(symbol='009150.KS', name='삼성전기', market='KR',
                    strategy='earnings_catalyst', entry_limit=778000, entry_floor=732000,
                    composite_score=65.2, take_profit_pct=0.06, stop_pct=0.03,
                    bull_target=960000)
        self.assertIn('목표 +6%(5거래일)', plan_line(plan))
        shared = block_rule([(0.06, 0.03), (0.06, 0.03)])
        self.assertNotIn('목표', plan_line(plan, shared))
        self.assertNotIn('손절', plan_line(plan, shared))
        self.assertIn('매수 732,000원~778,000원', plan_line(plan, shared))

    def test_the_plan_block_of_a_closed_session_says_the_rule_once(self):
        plans = [dict(symbol='123456.KS', name='가상 검증종목', market='KR',
                      label='실적·호재 촉매', entry_limit=10000, entry_floor=9800,
                      composite_score=65.0, take_profit_pct=0.06, stop_pct=0.03,
                      bull_target=11000, hold_reason='market_closed'),
                 dict(symbol='654321.KS', name='두번째종목', market='KR',
                      label='실적·호재 촉매', entry_limit=5000, entry_floor=4900,
                      composite_score=63.0, take_profit_pct=0.06, stop_pct=0.03,
                      bull_target=5500, hold_reason='market_closed')]
        text = format_requested_report(['[섹터]'],
                                       [dict(symbol='123456.KS', name='가상 검증종목',
                                             trade_ready=False, reason='market_closed')],
                                       dict(completed=True), self.at, plans=plans)
        self.assertIn('🟡 조건부 계획', text)
        self.assertEqual(text.count('목표 +6%(5거래일)'), 1)
        self.assertEqual(text.count('손절 −3%'), 1)
        self.assertIn('공통 기준: 목표 +6%(5거래일) · 손절 −3%', text)


class IntradayBlockTests(unittest.TestCase):
    def candidates(self, codes):
        return [(code, 2., .1, 10000., 10020., 9819.6, None) for code in codes]

    def companies(self, codes):
        return {code: {'forecast': dict(composite_score=68. - index, base_price=107000.,
                                        bull_price=110000.)}
                for index, code in enumerate(codes)}

    def test_the_intraday_signal_block_says_the_rule_once(self):
        closes = datetime(2026, 11, 30, 9, 15, tzinfo=KST)
        codes = ['005930', '000660']
        text = format_notification('KRX', self.candidates(codes), closes,
                                   self.companies(codes))
        self.assertEqual(text.count('목표 +6%'), 1)
        self.assertEqual(text.count('손절 −3%'), 1)
        self.assertIn('공통 기준: 목표 +6%(5거래일) · 손절 −3%', text)
        self.assertEqual(text.count('매수 상한 10,020원'), 2)

    def test_a_single_intraday_signal_keeps_its_own_rule(self):
        closes = datetime(2026, 11, 30, 9, 15, tzinfo=KST)
        codes = ['005930']
        text = format_notification('KRX', self.candidates(codes), closes,
                                   self.companies(codes))
        self.assertNotIn('공통 기준', text)
        self.assertIn('목표 +6% · 손절 −3%', text)
        self.assertIn('5거래일 보유', text)


if __name__ == '__main__':
    unittest.main()
