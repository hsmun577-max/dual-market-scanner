from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml

from kis_intraday import OPEN_TIMES, collection_open, collection_window, record_us_open_status

NY = ZoneInfo("America/New_York")


@pytest.mark.parametrize("month,offset", [(12,-5), (7,-4)])
def test_shifted_cron_absorbs_long_observed_queue_delay_without_moving_market_clock(month, offset):
    with (Path(__file__).resolve().parents[1]/".github/workflows/kis-us-intraday.yml").open() as f:
        # BaseLoader avoids interpreting the GitHub 'on' key as a YAML 1.1 boolean.
        workflow = yaml.load(f, Loader=yaml.BaseLoader)
    schedules = workflow["on"]["schedule"]
    assert [r["cron"] for r in schedules[:4]] == ["30 0 * * 1-5", "33 1 * * 1-5", "50 4 * * 1-5", "11 7 * * 1-5"]
    assert len(schedules) == 6
    from scanner_launch import plan
    for regular in schedules[-2:]:
        assert regular["timezone"] == "America/New_York"
        minute, hour, *_ = regular["cron"].split()
        now = datetime(2026, month, 9, int(hour), int(minute), tzinfo=NY)
        opens = datetime.combine(now.date(), OPEN_TIMES["US-open"], NY)
        earliest, _ = collection_window("US-open", opens)
        assert now.utcoffset() == timedelta(hours=offset)
        assert plan("US-open", now)["eligible"]
        assert datetime.fromisoformat(plan("US-open", now)["collector_not_before"]) == earliest
        ready = max(earliest, now+timedelta(minutes=112+10))
        assert ready <= opens-timedelta(minutes=20)
        assert collection_open(opens, ready) == opens
    assert workflow["concurrency"]["cancel-in-progress"] == "false"


def test_status_distinguishes_not_evaluated_from_shifted_and_real_open(tmp_path, monkeypatch):
    import json
    monkeypatch.chdir(tmp_path)
    opens = datetime(2026, 12, 9, 9, 30, tzinfo=NY)
    late = opens + timedelta(minutes=27)
    dropped = record_us_open_status("not_evaluated", late, opens, reason="late_start")
    assert dropped["status"] == "not_evaluated"
    assert "decision_at" not in dropped
    assert "recommendations" not in dropped
    assert json.loads(Path("US-open-scan-status.json").read_text()) == dropped
    original = record_us_open_status("collector_started", opens-timedelta(minutes=2), opens,
                                     collection_at=opens, subscribed=18)
    assert original["window"] == "opening"
    assert original["decision_at"].endswith("09:55:00-05:00")
    shifted = record_us_open_status("collector_started", late, opens,
                                    collection_at=collection_open(opens, late))
    assert shifted["window"] == "shifted"
    assert shifted["decision_at"].endswith("10:25:00-05:00")


def test_manual_regular_us_start_is_fresh_and_keeps_whole_window_inside_session():
    import pytest
    from kis_intraday import requested_krx_window
    opened=datetime(2026,12,14,9,30,tzinfo=NY)
    closed=opened.replace(hour=13,minute=0)
    assert requested_krx_window(opened.replace(hour=10,minute=1),opened,closed,market="US-open")==opened.replace(hour=10,minute=5)
    for now in (opened-timedelta(seconds=1),closed-timedelta(minutes=60),closed):
        with pytest.raises(ValueError):
            requested_krx_window(now,opened,closed,market="US-open")
