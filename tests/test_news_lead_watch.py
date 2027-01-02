"""당일 특징주·정책·리포트 기사 후보(2026-12-29): 실제 12/29 기사 제목으로 고정한다."""
import unittest
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import news_lead_watch as nl

KST = ZoneInfo("Asia/Seoul")
SESSION = "2026-12-28"


def row(symbol, name, turnover=30e9, **extra):
    return dict(symbol=symbol, name=name, market="KR", asset_type="stock", **extra,
                indicators=dict(data_date=SESSION, price=20000, average_turnover_20d=turnover))


SCAN = {"results": [
    row("009830.KS", "한화솔루션"), row("322000.KS", "HD현대에너지솔루션", 12e9),
    row("010060.KS", "OCI홀딩스"), row("178320.KQ", "서진시스템", 20e9),
    row("000880.KS", "한화"), row("272210.KS", "한화시스템"),
    row("123456.KQ", "작은회사", 1e9), row("654321.KQ", "위험회사", nonchart_risk=True),
]}
THEMES = {"태양광·풍력": (("태양광", "해상풍력"), ("009830.KS", "322000.KS", "112610.KS"))}


def article(kind, title, hour, minute=0, url=None):
    return dict(kind=kind, title=title, url=url or f"https://example.com/{hour}{minute}{len(title)}",
                source="뉴스", published=datetime(2026, 12, 29, hour, minute, tzinfo=KST))


class DiscoverTests(unittest.TestCase):
    def test_pre_open_report_names_the_stock(self):
        news = [article("report", "[리포트 브리핑]서진시스템, '투자 매력 높아진 지금이 비중 확대 시점' "
                                  "목표가 70,000원 - SK증권", 8, 10)]
        found = nl.discover(SCAN, SESSION, datetime(2026, 12, 29, 8, 45, tzinfo=KST),
                            headlines=news, themes=THEMES)
        self.assertEqual(list(found), ["178320"])
        self.assertEqual(found["178320"]["basis"], "기사 종목")
        self.assertIn("report", found["178320"]["kinds"])

    def test_policy_headline_maps_to_theme_members_with_liquidity(self):
        news = [article("policy", "[특징주] 정부 태양광 보급 확대에 중국 구조조정까지…태양광株 급등", 10, 20)]
        found = nl.discover(SCAN, SESSION, datetime(2026, 12, 29, 10, 25, tzinfo=KST),
                            headlines=news, themes=THEMES)
        self.assertEqual(set(found), {"009830", "322000"})   # 112610 has no scan row
        self.assertTrue(found["009830"]["basis"].startswith("정책 테마"))

    def test_quality_limits(self):
        news = [article("feature", f"[특징주] {name} 강세", 9, i) for i, name in
                enumerate(("한화솔루션", "OCI홀딩스", "서진시스템", "한화시스템", "작은회사", "위험회사"))]
        found = nl.discover(SCAN, SESSION, datetime(2026, 12, 29, 9, 30, tzinfo=KST), headlines=news, themes=THEMES)
        self.assertEqual(len(found), 3)
        self.assertFalse({"123456", "654321"} & set(found))

    def test_negative_old_and_future_news_is_ignored(self):
        now = datetime(2026, 12, 29, 9, 30, tzinfo=KST)
        news = [article("feature", "[특징주] 한화솔루션 급락", 9, 0),
                dict(article("feature", "[특징주] OCI홀딩스 강세", 9), published=datetime(2026, 12, 28, 10, tzinfo=KST)),
                article("feature", "[특징주] 서진시스템 강세", 10, 0)]
        self.assertEqual(nl.discover(SCAN, SESSION, now, headlines=news, themes=THEMES), {})

    def test_longest_name_wins_and_already_watched_is_skipped(self):
        news = [article("feature", "[특징주] 한화시스템, 6295억 수주에 강세", 9, 5)]
        now = datetime(2026, 12, 29, 9, 30, tzinfo=KST)
        self.assertEqual(list(nl.discover(SCAN, SESSION, now, headlines=news, themes=THEMES)), ["272210"])
        self.assertEqual(nl.discover(SCAN, SESSION, now, headlines=news, themes=THEMES, exclude={"272210"}), {})

    def test_overnight_news_after_previous_close_counts(self):
        news = [dict(article("report", "서진시스템 목표주가 상향", 0),
                     published=datetime(2026, 12, 28, 17, 0, tzinfo=KST))]
        found = nl.discover(SCAN, SESSION, datetime(2026, 12, 29, 8, 45, tzinfo=KST), headlines=news, themes=THEMES)
        self.assertEqual(list(found), ["178320"])

    def test_rss_parsing(self):
        xml = (b"<rss><channel><item><title>[\xed\x8a\xb9\xec\xa7\x95\xec\xa3\xbc] x</title>"
               b"<link>https://n.example/1</link><pubDate>Tue, 29 Dec 2026 00:20:00 GMT</pubDate>"
               b"<source>A</source></item></channel></rss>")
        rows = nl.fetch_headlines(datetime(2026, 12, 29, 10, tzinfo=KST), getter=lambda q: xml)
        self.assertEqual(len(rows), len(nl.QUERIES))
        self.assertEqual(rows[0]["published"].astimezone(KST).hour, 9)

    def test_real_theme_table_has_solar_members(self):
        members = nl._theme_members()
        solar = [symbols for label, (words, symbols) in members.items() if "태양광" in words]
        self.assertTrue(solar and "009830.KS" in solar[0])


if __name__ == "__main__":
    unittest.main()


DEFENSE = {"방산·수출": (("방산", "방위산업"), ("272210.KS", "000880.KS", "012450.KS")), **THEMES}


class AiLinkTests(unittest.TestCase):
    """2026-12-30 "ai가 분석하고 연결하도록해": a headline that names no stock reaches a theme via the AI."""
    now = datetime(2026, 12, 29, 8, 45, tzinfo=KST)
    strike = [article("macro", "트럼프 \"미국, 쿠바 공습 개시\"…F-35로 드론·미사일 시설 타격", 1, 20)]

    def test_ai_link_adds_theme_members_that_pass_the_quality_screen(self):
        seen = {}

        def call(system, content, schema):
            seen.update(content=content, enum=schema["properties"]["links"]["items"]["properties"]["theme"]["enum"])
            return {"links": [{"theme": "방산·수출", "headline": 0, "confidence": "high",
                               "reason": "미국 군사 행동으로 방산 수요 기대"}]}
        found = nl.discover(SCAN, SESSION, self.now, headlines=[], themes=DEFENSE,
                            macro_headlines=self.strike, ai_call=call)
        self.assertIn("쿠바 공습", seen["content"])
        self.assertEqual(set(seen["enum"]), set(DEFENSE))
        self.assertEqual(set(found), {"272210", "000880"})          # 012450 has no scan row
        self.assertEqual(found["272210"]["ai"]["confidence"], "high")
        self.assertTrue(found["272210"]["basis"].startswith("AI 연결 방산"))
        self.assertIn("방산 수요", nl.log_line("KRX", found))

    def test_named_stocks_rank_ahead_of_ai_theme_members(self):
        news = [article("report", "서진시스템 목표가 상향 - SK증권", 8, 10),
                article("feature", "[특징주] OCI홀딩스 강세", 8, 20)]
        call = lambda *a: {"links": [{"theme": "방산·수출", "headline": 0, "confidence": "medium", "reason": "r"}]}
        found = nl.discover(SCAN, SESSION, self.now, headlines=news, themes=DEFENSE,
                            macro_headlines=self.strike, ai_call=call, limit=3)
        self.assertEqual(list(found)[:2], ["178320", "010060"])

    def test_bad_answers_and_low_confidence_add_nothing(self):
        for answer in ({"links": [{"theme": "없는테마", "headline": 0, "confidence": "high", "reason": "r"}]},
                       {"links": [{"theme": "방산·수출", "headline": 5, "confidence": "high", "reason": "r"}]},
                       {"links": [{"theme": "방산·수출", "headline": 0, "confidence": "low", "reason": "r"}]},
                       None):
            found = nl.discover(SCAN, SESSION, self.now, headlines=[], themes=DEFENSE,
                                macro_headlines=self.strike, ai_call=lambda *a, answer=answer: answer)
            self.assertEqual(found, {})

    def test_no_key_skips_the_ai_step(self):
        import os
        old = os.environ.pop("GEMINI_API_KEY", None)
        try:
            self.assertEqual(nl.ai_links(self.strike, DEFENSE, nl.session_start(SESSION), self.now), [])
        finally:
            if old is not None:
                os.environ["GEMINI_API_KEY"] = old
