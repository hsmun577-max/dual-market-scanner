from datetime import datetime
from pathlib import Path

from zoneinfo import ZoneInfo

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


def test_kr_backup_starts_stay_on_monday_after_utc_conversion():
    workflow = yaml.load(Path(".github/workflows/kis-intraday.yml").read_text(), Loader=yaml.BaseLoader)
    windows = ("NXT","KRX","KRX-leaders","KRX-afternoon")
    assert len(workflow["on"]["schedule"]) == 2 * len(windows)
    for i, entry in enumerate(workflow["on"]["schedule"]):
        assert "timezone" not in entry
        minute, hour, _, _, days = entry["cron"].split()
        assert days in ("0-4", "1-5")
        day = 13 if days == "0-4" else 14
        now = datetime.fromisoformat(f"2026-12-{day}T{int(hour):02}:{int(minute):02}:00+00:00")
        assert now.astimezone(ZoneInfo("Asia/Seoul")).strftime("%A") == "Monday"
        assert plan(windows[i//2], now)["eligible"]
    assert workflow["concurrency"]["cancel-in-progress"] == "false"
