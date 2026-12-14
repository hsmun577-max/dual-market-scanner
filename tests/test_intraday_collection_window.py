"""개장 수집 창 — GitHub 크론 지연을 흡수해 늦게라도 그날 신호를 보낸다.

2026-12-02 08:17, 12-03 09:26, 12-04 09:14(개장 08:00·09:00)에 뜬 `collect (daily)` 잡이
`수집 창을 놓쳤거나 너무 이릅니다`로 사흘 연속 죽었다. 늦은 시작을 받아들이되, 모으는 봉은
완전한 5분봉이어야 하고, 두 경계(허용 시각과 수집 경계)는 서로 어긋나면 안 된다.
"""
import unittest
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import kis_intraday

KST = ZoneInfo("Asia/Seoul")


def at(hour, minute, second=0):
    return datetime(2026, 12, 4, hour, minute, second, tzinfo=KST)


class CollectionWindowTests(unittest.TestCase):
    def test_a_korean_start_that_lost_to_cron_delay_is_accepted(self):
        """12-03 09:26:35 실패 시각이 이제는 창 안에 들어온다."""
        earliest, latest = kis_intraday.collection_window("KRX", at(9, 0))
        self.assertTrue(earliest <= at(9, 26, 35) <= latest)

    def test_a_korean_start_beyond_the_late_allowance_is_still_rejected(self):
        _, latest = kis_intraday.collection_window("KRX", at(9, 0))
        self.assertEqual(latest, at(9, 35))
        self.assertGreater(at(9, 36), latest)

    def test_nxt_keeps_its_own_lead_and_late_allowance(self):
        earliest, latest = kis_intraday.collection_window("NXT", at(8, 0))
        self.assertEqual(earliest, at(6, 20))
        self.assertEqual(latest, at(8, 35))

    def test_intraday_leaders_keeps_its_longer_lead(self):
        earliest, _ = kis_intraday.collection_window("KRX", at(10, 5), intraday_leaders=True)
        self.assertEqual(earliest, at(10, 5) - timedelta(minutes=170))

    def test_us_premarket_window_is_unchanged(self):
        for market, opens in (("US-early", at(4, 0)), ("US-late", at(8, 20))):
            earliest, latest = kis_intraday.collection_window(market, opens)
            self.assertEqual(earliest, opens - timedelta(minutes=230))
            self.assertEqual(latest, opens + timedelta(minutes=14))

    def test_a_late_start_moves_to_the_next_complete_five_minute_bar(self):
        self.assertEqual(kis_intraday.collection_open(at(9, 0), at(9, 26, 35)), at(9, 30))
        self.assertEqual(kis_intraday.collection_open(at(9, 0), at(9, 14, 0)), at(9, 15))

    def test_the_latest_accepted_start_can_still_open_a_complete_bar(self):
        """허용 시각(+35분)과 수집 경계(+40분)가 서로 어긋나면 늦은 실행이 또 죽는다."""
        opens = at(9, 0)
        _, latest = kis_intraday.collection_window("KRX", opens)
        self.assertEqual(kis_intraday.collection_open(opens, latest), at(9, 40))

    def test_a_start_past_the_collection_limit_fails_loudly(self):
        with self.assertRaises(RuntimeError):
            kis_intraday.collection_open(at(9, 0), at(9, 40, 30))

    def test_an_early_start_keeps_the_scheduled_boundary(self):
        """이른 실행은 종전처럼 개장 봉부터 모은다(연결 준비 1분은 예전 규칙 그대로)."""
        self.assertEqual(kis_intraday.collection_open(at(9, 0), at(7, 30)), at(9, 0))
        self.assertEqual(kis_intraday.collection_open(at(9, 0), at(8, 58)), at(9, 0))


if __name__ == "__main__":
    unittest.main()


def test_requested_krx_window_starts_after_request_in_same_session():
    import pytest
    from datetime import datetime
    from kis_intraday import requested_krx_window

    opened = datetime.fromisoformat("2026-12-14T09:00:00+09:00")
    closed = datetime.fromisoformat("2026-12-14T15:30:00+09:00")
    now = datetime.fromisoformat("2026-12-14T10:13:30+09:00")
    assert requested_krx_window(now, opened, closed).isoformat() == "2026-12-14T10:15:00+09:00"
    for stamp in ("08:40:00", "14:30:00", "15:31:00"):
        with pytest.raises(ValueError):
            requested_krx_window(datetime.fromisoformat(f"2026-12-14T{stamp}+09:00"), opened, closed)
