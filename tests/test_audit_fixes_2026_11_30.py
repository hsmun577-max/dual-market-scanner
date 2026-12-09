"""2026-11-30 점검에서 확정된 네 가지 수정 (혜선 님 선택: "공급계약·임상만 갭업 +2% 허용").

1. 촉매 조건부 매수: 공급계약·임상 같은 비실적 촉매만 매수 상한을 전일 종가 +2%까지 연다.
   잠정실적(earnings_surprise)·실적 헤드라인은 전일 종가 이하 그대로이고, 청산 규칙(트레일링
   ·−3% 손절·5거래일)도 그대로다. 근거는 10년 백테스트: 미체결 갭업 계획 +3.27%(승률 61.0%),
   잠정실적 촉매 −0.04%.
2. 국고채·국공채·특수채·전단채 ETF가 채권 필터를 빠져나갔다(471230 KODEX 국고채10년액티브).
3. 증권업 재무 파싱: DART 전체재무제표 API가 금융업을 제공하지 않아 NH투자증권·삼성증권이
   점수 없이 사라졌다. 계정명 폴백과 기간 기준 보고서 선택을 고치고, 제공 범위 때문에 재무가
   비는 종목은 점수를 통째로 보류하지 않는다.
4. 시장 지수 하루 지연: 장전에서 지수만 다시 읽어 종목 데이터와 같은 세션으로 맞춘다.
"""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import unittest
from unittest.mock import patch

import pandas as pd

from candidate_selection import instrument_rejection_reason
from catalyst_track import is_earnings_catalyst, entry_ceiling_pct
from company_forecast import build_company_forecast
from kis_intraday import dart_quarterly_financials, latest_periodic_statement
from preopen_signals import catalyst_plan
from scanner import refresh_market_index, telegram_candidate_line
from tradable_signal import validate_entry

KST = ZoneInfo("Asia/Seoul")
AT = datetime(2026, 11, 30, 8, 50, tzinfo=KST)


def catalyst_row(**extra):
    """전일 종가 10,000원 · ATR 4% · 기준 시나리오 +6%.""" 
    base = dict(market="KR", symbol="005930.KS", name="가상종목", asset_type="stock_or_etf",
                indicators=dict(price=10000.0, atr14_pct=4.0, ma20=9800.0, data_date="2026-11-27"),
                company_analysis=dict(price_tick=10),
                company_forecast=dict(generated_at=AT.isoformat(), composite_score=64.0,
                                      base_price=10600.0, bull_price=11200.0))
    base.update(extra)
    return base


EARNINGS = dict(eligible=True, kind="earnings_surprise", summary="3분기 영업이익 전년 대비 +253%",
                observed_at="2026-11-29T17:30:00+09:00")
CONTRACT = dict(eligible=True, kind="confirmed_contract", summary="단일판매·공급계약 1,200억원 (매출대비 12.0%)",
                observed_at="2026-11-29T17:30:00+09:00")


class CatalystChaseBandTests(unittest.TestCase):
    def plan(self, evidence, strategy="earnings_catalyst"):
        return catalyst_plan(catalyst_row(), catalyst_row()["company_forecast"], evidence,
                             AT, "2026-11-27", "2026-11-30", 64.0, strategy)

    def test_a_supply_contract_may_be_filled_up_to_two_percent_over_the_prior_close(self):
        status, plan = self.plan(CONTRACT)
        self.assertEqual(status, "conditional_buy")
        self.assertEqual(plan["prior_close_limit"], 10000)
        self.assertEqual(plan["entry_limit"], 10200)
        self.assertEqual(plan["entry_ceiling_pct"], 2.0)
        self.assertEqual(plan["entry_ceiling_basis"], "prior_close_plus_non_earnings_allowance")

    def test_a_clinical_or_policy_news_catalyst_gets_the_same_band(self):
        clinical = dict(eligible=True, kind="confirmed_news",
                        summary="A사, 식약처 품목허가 승인 · 3상 임상 성공")
        status, plan = self.plan(clinical)
        self.assertEqual(status, "conditional_buy")
        self.assertEqual(plan["entry_limit"], 10200)
        # 정책 근거(event_catalyst) 경로도 비실적 촉매다.
        status, plan = self.plan(dict(eligible=True), strategy="event_catalyst")
        self.assertEqual(status, "conditional_buy")
        self.assertEqual(plan["entry_limit"], 10200)

    def test_an_earnings_catalyst_keeps_the_prior_close_as_its_ceiling(self):
        status, plan = self.plan(EARNINGS)
        self.assertEqual(status, "conditional_buy")
        self.assertEqual(plan["entry_limit"], 10000)
        self.assertEqual(plan["prior_close_limit"], 10000)
        self.assertEqual(plan["entry_ceiling_pct"], 0.0)
        self.assertEqual(plan["entry_ceiling_basis"], "prior_close_earnings_catalyst")
        # 실적 헤드라인(공시가 아니라 기사)도 실적 재료다.
        headline = dict(eligible=True, kind="confirmed_news", summary="지니언스, 3분기 영업익 253% 급증")
        self.assertEqual(self.plan(headline)[1]["entry_limit"], 10000)

    def test_the_reward_gate_is_measured_on_the_prior_close_not_the_widened_cap(self):
        # +2% 상한으로 손익비를 재면 6,000원 목표는 3.9%로 남아 계획이 사라진다. 실제 체결가는
        # tradable_signal이 다시 확인하므로, 계획 단계의 손익비는 전일 종가로 잰다.
        status, plan = self.plan(CONTRACT)
        self.assertEqual(status, "conditional_buy")
        self.assertEqual(plan["entry_requirements"]["gross_reward_pct"], 6.0)
        self.assertTrue(plan["entry_requirements"]["allowed"])

    def test_the_exit_rule_and_the_band_floor_are_unchanged(self):
        _, plan = self.plan(CONTRACT)
        self.assertEqual(plan["entry_floor"], 9800)          # 전일 종가 − 0.5×ATR
        self.assertEqual(plan["take_profit_pct"], 0.06)      # 고정 브래킷으로 바꾸지 않는다
        self.assertEqual(plan["stop_pct"], 0.03)

    def test_is_earnings_catalyst_reads_the_content_of_a_headline(self):
        self.assertTrue(is_earnings_catalyst(EARNINGS))
        self.assertTrue(is_earnings_catalyst(dict(kind="confirmed_news", summary="3분기 매출 12.5% 증가")))
        self.assertFalse(is_earnings_catalyst(CONTRACT))
        self.assertEqual(entry_ceiling_pct(CONTRACT), 2.0)
        self.assertEqual(entry_ceiling_pct(EARNINGS), 0.0)

    def test_the_message_says_the_cap_is_open(self):
        _, plan = self.plan(CONTRACT)
        item = catalyst_row()
        item["preopen_signal"] = plan
        self.assertIn("전일 종가 +2%까지", telegram_candidate_line(item))
        _, earnings = self.plan(EARNINGS)
        item["preopen_signal"] = earnings
        self.assertNotIn("전일 종가 +2%까지", telegram_candidate_line(item))


class CatalystExecutionBandTests(unittest.TestCase):
    """체결 단계: +1.5% 갭업은 비실적 촉매만 산다."""

    def row(self, strategy, evidence, limit):
        row = catalyst_row(preopen_signal=dict(
            status="conditional_buy", strategy=strategy, entry_limit=limit, entry_floor=9800,
            expires_session="2026-11-30", reference_price=10000, reference_date="2026-11-27",
            catalyst=evidence))
        row["company_forecast"] = dict(row["company_forecast"],
                                       assessment_status="complete", missing_dimensions=[],
                                       base_price=10750.0, bull_price=11500.0)
        if strategy == "event_catalyst":
            row["company_forecast"]["catalyst_context"] = dict(eligible=True)
        return row

    def quote(self):
        return dict(ask=10150, bid=10140, ask_size=100, bid_size=100,
                    observed_at=AT.isoformat(), trade_at=(AT - timedelta(seconds=30)).isoformat(),
                    day_open=10100, last_price=10150, volume_ratio=1.5)

    def test_a_supply_contract_plan_buys_a_one_and_a_half_percent_gap(self):
        signal = validate_entry(self.row("event_catalyst", CONTRACT, 10200), self.quote(), AT, True)
        self.assertTrue(signal["trade_ready"], signal)

    def test_event_contract_without_live_demand_is_not_trade_ready(self):
        row = self.row("event_catalyst", CONTRACT, 10200)
        for ratio, reason in ((0.5, "entry_volume_below_floor"), (None, "entry_volume_unverified")):
            quote = dict(self.quote(), volume_ratio=ratio)
            signal = validate_entry(row, quote, AT, True)
            self.assertFalse(signal["trade_ready"])
            self.assertEqual(signal["reason"], reason)

    def test_an_earnings_plan_is_still_waiting_at_the_same_gap(self):
        signal = validate_entry(self.row("earnings_catalyst", EARNINGS, 10000), self.quote(), AT, True)
        self.assertEqual(signal["reason"], "waiting_for_entry_price")

    def test_an_earnings_plan_below_the_prior_close_is_still_bought(self):
        quote = dict(self.quote(), ask=9990, bid=9980)
        signal = validate_entry(self.row("earnings_catalyst", EARNINGS, 10000), quote, AT, True)
        self.assertTrue(signal["trade_ready"], signal)


class BondEtfNameTests(unittest.TestCase):
    def test_government_and_special_bond_etfs_are_bond_products(self):
        for symbol, name in (("471230.KS", "KODEX 국고채10년액티브"),
                             ("305080.KS", "TIGER 국공채10년"),
                             ("152380.KS", "KODEX 국채선물10년"),
                             ("272560.KS", "KBSTAR 단기통안채"),
                             ("453850.KS", "TIGER 특수채액티브"),
                             ("452360.KS", "KODEX 전단채")):
            self.assertEqual(instrument_rejection_reason(symbol, name), "cash_or_bond_product", name)

    def test_an_equity_and_an_equity_index_fund_still_pass(self):
        for symbol, name in (("005930.KS", "삼성전자"), ("069500.KS", "KODEX 200"),
                             ("229200.KS", "KODEX 코스닥150")):
            self.assertIsNone(instrument_rejection_reason(symbol, name), name)


class SecuritiesIncomeStatementTests(unittest.TestCase):
    """증권업 손익계산서: '영업수익'을 매출로 읽고, 기간이 새 보고서를 고른다."""

    def response(self, rows):
        return dict(status="000", list=rows)

    def row(self, account_id, name, amount, receipt, **extra):
        return dict(account_id=account_id, account_nm=name, sj_div="IS", rcept_no=receipt,
                    thstrm_amount=str(amount), **extra)

    def test_the_newer_period_wins_over_a_restated_half_year_filed_later(self):
        filings = [dict(form="[기재정정]반기보고서 (2026.06)", filing_date="2026-11-19",
                        url="https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20261119000345"),
                   dict(form="분기보고서 (2026.09)", filing_date="2026-11-16",
                        url="https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20261116001244")]
        report, period = latest_periodic_statement(filings)
        self.assertEqual(period, ("2026", "09"))
        self.assertIn("20261116001244", report["url"])

    def test_a_broker_income_statement_is_read_by_account_name(self):
        receipt = "20261113000872"
        rows = [self.row("-표준계정코드 미사용-", "영업수익", 1_000_000_000_000, receipt,
                         thstrm_add_amount="3000000000000", frmtrm_q_amount="800000000000"),
                self.row("dart_OperatingIncomeLoss", "영업이익", 100_000_000_000, receipt,
                         thstrm_add_amount="300000000000", frmtrm_q_amount="70000000000")]
        with patch("kis_intraday.requests.get") as get:
            get.return_value.json.return_value = self.response(rows)
            value = dart_quarterly_financials(
                "fake", "00123456",
                [dict(form="분기보고서 (2026.09)", url="https://dart.fss.or.kr/?rcpNo=" + receipt)])
        self.assertEqual(value["quarter"], "2026-09")
        self.assertEqual(value["revenue_amount"], 1e12)
        self.assertEqual(value["operating_income_amount"], 1e11)
        self.assertEqual(value["operating_margin_pct"], 10.0)
        self.assertEqual(value["revenue_yoy_pct"], 25.0)
        self.assertEqual(value["financial_basis"]["receipt_match"], "exact")
        self.assertEqual(value["financial_basis"]["statement_accounts"]["revenue"], "영업수익")

    def test_a_restated_report_with_another_receipt_is_read_as_the_same_period(self):
        rows = [self.row("ifrs-full_Revenue", "매출액", 1e12, "20261116001244"),
                self.row("dart_OperatingIncomeLoss", "영업이익", 1e11, "20261116001244")]
        with patch("kis_intraday.requests.get") as get:
            get.return_value.json.return_value = self.response(rows)
            value = dart_quarterly_financials(
                "fake", "00123456",
                [dict(form="분기보고서 (2026.09)",
                      url="https://dart.fss.or.kr/?rcpNo=20261119000345")])
        self.assertEqual(value["revenue_amount"], 1e12)
        self.assertEqual(value["financial_basis"]["receipt_match"], "period")

    def test_an_unsupported_industry_returns_nothing_instead_of_a_wrong_statement(self):
        with patch("kis_intraday.requests.get") as get:
            get.return_value.json.return_value = dict(status="013", list=[])
            value = dart_quarterly_financials(
                "fake", "00123456",
                [dict(form="분기보고서 (2026.09)",
                      url="https://dart.fss.or.kr/?rcpNo=20261113000872")])
        self.assertEqual(value, {})


class FinancialIssuerWithoutStatementTests(unittest.TestCase):
    """제공처가 금융업 재무를 주지 않는다는 사유가 기록되면 점수를 보류하지 않는다."""

    def company(self, **extra):
        base = dict(market="KR", company_name="NH투자증권", domestic_industry_name="증권",
                    sector="Financial Services", trailing_pe=8.2, price_to_book=0.9,
                    filing_status="checked", news_status="no_recent_articles",
                    event_analysis=dict(generated_at=AT.isoformat(),
                                        status="no_material_events_identified",
                                        feed_coverage=[dict(status="checked")],
                                        unread_events=[]))
        base.update(extra)
        return base

    def indicators(self):
        return dict(data_date="2026-11-27", price=20000.0, ma20=19500.0, return_5d=0.03,
                    relative_strength=0.02, volume_ratio=1.5, market_return_20d=-0.1,
                    volatility_20d=0.03)

    def test_a_broker_is_scored_on_the_evidence_it_has(self):
        forecast = build_company_forecast(
            self.company(financial_statement_scope="provider_excludes_financial_industry"),
            self.indicators(), 20000.0, AT)
        self.assertIsNotNone(forecast["composite_score"])
        self.assertNotIn("financial_statements", forecast["score_withheld_reasons"])
        self.assertNotIn("current_financial_period", forecast["score_withheld_reasons"])
        self.assertIn("income_statement_not_served_for_financial_industry",
                      forecast["missing_dimensions"])
        self.assertEqual(forecast["financial_statement_scope"],
                         "provider_excludes_financial_industry")
        self.assertEqual(forecast["assessment_basis"],
                         "market_demand_and_valuation_without_income_statement")

    def test_without_that_reason_the_score_is_still_withheld(self):
        # 업종만으로는 넘기지 않는다: 제공처 장애나 일시 결측은 지금처럼 점수를 보류한다.
        forecast = build_company_forecast(self.company(), self.indicators(), 20000.0, AT)
        self.assertIsNone(forecast["composite_score"])
        self.assertIn("financial_statements", forecast["score_withheld_reasons"])


class MarketIndexRefreshTests(unittest.TestCase):
    """장전에서 지수만 다시 읽어 종목 데이터와 같은 세션으로 맞춘다.

    2026-11-30 08:50 산출물과 같은 모양: 종목은 11-27, 지수는 11-26에 멈춰 있었고, 11-27
    코스닥이 20일선을 되찾은 사실이 시장 국면에 반영되지 않았다.
    """

    def setUp(self):
        import scanner
        scanner._market_index_refresh_cache.clear()

    @staticmethod
    def frame(last, previous=5000.0):
        days = pd.date_range(end="2026-11-27", periods=28, freq="B")
        return pd.DataFrame({"Close": [previous] * 27 + [last]}, index=days)

    def prices(self, symbol, period="6mo"):
        return self.frame(4800.0) if symbol == "^KS11" else self.frame(700.0, previous=680.0)

    def report(self):
        regime = dict(index_symbol="^KS11", above_ma20=False, index_ma20=5154.25,
                      index_date="2026-11-26", lag_sessions=1, observed=True,
                      headwind_skipped=0, indices={})
        indicators = dict(data_date="2026-11-27", market_above_ma20=False, market_ma20=5154.25,
                          market_ma20_date="2026-11-26", market_lag_sessions=1)
        kosdaq = dict(indicators, data_date="2026-11-27")
        return dict(market_regime={"KR": regime},
                    results=[dict(market="KR", symbol="005930.KS",
                                  selection_filter="market_headwind", indicators=indicators),
                             dict(market="KR", symbol="035720.KQ",
                                  selection_filter="eligible", indicators=kosdaq)])

    def test_each_listing_gets_its_own_index_on_the_previous_session(self):
        with patch("scanner.download_prices", side_effect=self.prices) as download:
            report = self.report()
            record = refresh_market_index(report, "KR", at=AT)
        self.assertEqual(download.call_count, 2)  # ^KS11 + ^KQ11
        refreshed = [row for row in record if row["status"] == "refreshed"]
        self.assertEqual(len(refreshed), 2)
        self.assertTrue(all(row["index_date"] == "2026-11-27" for row in refreshed))
        self.assertTrue(all(row["lag_sessions"] == 0 for row in refreshed))
        kospi, kosdaq = report["results"]
        # 코스피는 20일선 아래 그대로, 코스닥은 20일선을 되찾은 것으로 바뀐다.
        self.assertFalse(kospi["indicators"]["market_above_ma20"])
        self.assertTrue(kosdaq["indicators"]["market_above_ma20"])
        self.assertEqual(kosdaq["indicators"]["market_ma20_date"], "2026-11-27")
        self.assertEqual(report["market_regime"]["KR"]["index_date"], "2026-11-27")
        self.assertFalse(report["market_regime"]["KR"]["above_ma20"])
        # 코스닥 국면이 바뀌었으니 역풍으로 보류된 종목 수를 다시 센다.
        self.assertEqual(report["market_regime"]["KR"]["headwind_skipped"], 1)
        self.assertEqual(report["market_regime"]["KR"]["indices"]["^KQ11"]["above_ma20"], True)

    def test_the_index_is_not_fetched_twice_inside_the_cache_window(self):
        with patch("scanner.download_prices", side_effect=self.prices) as download:
            refresh_market_index(self.report(), "KR", at=AT)
            refresh_market_index(self.report(), "KR", at=AT + timedelta(seconds=30))
        self.assertEqual(download.call_count, 2)

    def test_an_unavailable_index_leaves_the_scan_reading_alone(self):
        report = self.report()
        with (patch("scanner.download_prices", side_effect=RuntimeError("no data")),
              patch("kr_index_prices.naver_closes", return_value=pd.DataFrame())):
            record = refresh_market_index(report, "KR", at=AT)
        self.assertTrue(record)
        self.assertTrue(all(row["status"] == "unavailable" for row in record))
        self.assertEqual(report["market_regime"]["KR"]["index_date"], "2026-11-26")
        self.assertEqual(report["results"][0]["indicators"]["market_ma20_date"], "2026-11-26")
