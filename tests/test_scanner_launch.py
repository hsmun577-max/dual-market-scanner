from datetime import datetime
from pathlib import Path

import pytest
import yaml

from scanner_launch import plan


@pytest.mark.parametrize(("window", "time"), [
    ("NXT", "08:00"), ("KRX", "09:00"), ("KRX-leaders", "10:05"),
    ("KRX-afternoon", "13:15"),
])
def test_scheduled_backup_cannot_start_after_its_collection_window_opens(window, time):
    assert not plan(window, datetime.fromisoformat(f"2026-12-11T{time}:00+09:00"))["eligible"]


def test_us_previous_sessions_late_start_is_not_presented_as_a_buy_result():
    late = plan("US-open", datetime.fromisoformat("2026-12-10T23:25:30-05:00"))
    assert not late["eligible"]
    assert late["reason"] == "collection_window_already_started"
    assert late["session"] == "2026-12-10"
    assert not plan("US-open", datetime.fromisoformat("2026-12-12T06:17:00-05:00"))["eligible"]


def test_kr_both_schedules_admit_the_same_calendar_windows():
    workflow = yaml.load(Path(".github/workflows/kis-intraday.yml").read_text(), Loader=yaml.BaseLoader)
    for i, entry in enumerate(workflow["on"]["schedule"]):
        assert entry["timezone"] == "Asia/Seoul"
        minute, hour, *_ = entry["cron"].split()
        now = datetime.fromisoformat(f"2026-12-11T{int(hour):02}:{int(minute):02}:00+09:00")
        window = ("NXT","KRX","KRX-afternoon")[i//2]
        assert plan(window, now)["eligible"]
        if window == "KRX":
            assert plan("KRX-leaders", now)["eligible"]
    assert workflow["concurrency"]["cancel-in-progress"] == "false"
