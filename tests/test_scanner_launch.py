from datetime import datetime
from pathlib import Path

from zoneinfo import ZoneInfo

import pytest
import yaml

from scanner_launch import fresh_ready, plan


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


@pytest.mark.parametrize(("slot", "event", "attempt", "automatic", "fresh_rc", "expected"), [
    ("KRX-afternoon", "workflow_dispatch", "1", "false", 0, True),
    ("KRX-leaders", "workflow_dispatch", "1", "false", 0, True),
    ("KRX-afternoon", "workflow_dispatch", "1", "false", 1, False),
    ("KRX-afternoon", "workflow_dispatch", "2", "false", 0, False),
    ("KRX-afternoon", "workflow_dispatch", "1", "true", 0, False),
    ("KRX-afternoon", "schedule", "1", "false", 0, False),
    ("KRX", "workflow_dispatch", "1", "false", 0, True),
    ("KRX", "workflow_dispatch", "1", "false", 1, False),
    ("KRX", "workflow_dispatch", "2", "false", 0, False),
    ("KRX", "workflow_dispatch", "1", "true", 0, False),
    ("KRX", "schedule", "1", "false", 0, False),
    ("NXT", "workflow_dispatch", "1", "false", 0, False),
])
def test_watchdog_fresh_payload_reaches_real_workflow_collector_step(
    tmp_path, slot, event, attempt, automatic, fresh_rc, expected
):
    import os
    import subprocess

    from scanner_watchdog import dispatch_inputs

    workflow = yaml.load(Path(".github/workflows/kis-intraday.yml").read_text(), Loader=yaml.BaseLoader)
    step = next(s for s in workflow["jobs"]["collect"]["steps"] if s.get("name") == "Collect opening data and notify")
    payload = dispatch_inputs("kis-intraday.yml", "market", slot, True)
    # Use the workflow's actual shell block. Stub only external commands / live I/O.
    assert "env.SLOT == 'KRX-afternoon'" in step["env"]["AFTERNOON"]
    assert "env.SLOT == 'KRX-afternoon'" in step["env"]["CANDIDATE_SOURCE"]
    fake_bash_functions = """
    gh() { printf '%s\n' "$CREATED"; }
    python() {
        if [[ "$1" == signal_context.py ]]; then return 1; fi
        printf '%s\\n' "$*" >> "$CALLS"
        if [[ "$1" == scanner_launch.py ]]; then return "$FRESH_RC"; fi
        return 0
    }
    """
    created = "2026-12-18T00:39:51Z" if slot == "KRX" else "2026-12-17T04:35:00Z"
    if slot == "KRX":
        submitted = datetime.fromisoformat(created)
        assert payload == {"market": "KRX", "requested_now": True}
        assert fresh_ready(slot, datetime.fromisoformat("2026-12-18T00:40:18+00:00"), submitted)
        assert not fresh_ready(slot, datetime.fromisoformat("2026-12-18T02:00:01+00:00"), submitted)
    calls = tmp_path / "calls"
    result = subprocess.run(
        ["bash", "-eo", "pipefail", "-c", fake_bash_functions + step["run"]],
        cwd=tmp_path, capture_output=True, text=True,
        env={**os.environ, "SLOT": payload["market"], "REQUESTED_NOW": str(payload["requested_now"]).lower(),
             "CANDIDATE_SOURCE": "leaders" if slot.startswith("KRX-") else "daily",
             "AFTERNOON": str(slot == "KRX-afternoon").lower(), "MARKET": "NXT" if slot == "NXT" else "KRX",
             "GITHUB_EVENT_NAME": event, "GITHUB_RUN_ATTEMPT": attempt, "SCANNER_AUTO_RECOVERY": automatic,
             "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"), "SWING_RESEARCH_MODE": "",
             "FRESH_RC": str(fresh_rc), "CALLS": str(calls), "CREATED": created},
    )
    recorded = calls.read_text().splitlines() if calls.exists() else []
    if expected:
        suffix = " --afternoon" if slot == "KRX-afternoon" else ""
        assert result.returncode == 0, result.stderr
        route = "" if slot == "KRX" else " --intraday-leaders"
        assert recorded == [f"scanner_launch.py {slot} fresh {created}",
                            f"-u kis_intraday.py KRX{route} --requested-now" + suffix]
    else:
        assert result.returncode != 0
        assert not any("kis_intraday.py" in call for call in recorded)


def test_missed_window_on_a_market_holiday_is_not_an_error(monkeypatch, capsys):
    import builtins
    from scanner_launch import missed_window
    missed = lambda day: [{"eligible": False, "reason": "collection_window_already_started", "session": day}]
    # Christmas: both NYSE and KRX were closed, so the 12/25 runs missed nothing.
    assert missed_window("US-late", missed("2026-12-25")) is None
    assert missed_window("KRX", missed("2026-12-25")) is None
    assert "market holiday" in capsys.readouterr().out
    # A real trading session that was missed stays an error.
    assert missed_window("US-open", missed("2026-12-24")).startswith("Trading window missed")
    assert missed_window("KRX-leaders", missed("2026-12-24")).startswith("Trading window missed")
    # Not a miss at all.
    assert missed_window("US-open", [{"eligible": True, "reason": "ready", "session": "2026-12-24"}]) is None
    assert missed_window("US-open", []) is None
    # Without a readable calendar a miss is never excused.
    real_import = builtins.__import__
    monkeypatch.setattr(builtins, "__import__", lambda name, *a, **k: (_ for _ in ()).throw(ImportError())
                        if name == "exchange_calendars" else real_import(name, *a, **k))
    assert missed_window("US-late", missed("2026-12-25")).startswith("Trading window missed")


def test_late_open_day_moves_the_krx_windows_with_the_open():
    """2027-01-04 opens at 10:00; the 07:02 cron still prepares and 09:00 is not 'already started'."""
    at = lambda t: datetime.fromisoformat(f"2027-01-04T{t}:00+09:00")
    early = plan("KRX", at("07:02"))
    assert early["eligible"] and early["collection_at"].startswith("2027-01-04T10:00")
    assert plan("KRX", at("09:05"))["eligible"]
    assert plan("KRX", at("10:01"))["reason"] == "collection_window_already_started"
    assert plan("KRX-leaders", at("10:30"))["collection_at"].startswith("2027-01-04T11:05")
    assert plan("KRX-afternoon", at("12:00"))["collection_at"].startswith("2027-01-04T13:15")
    assert plan("NXT", at("07:00"))["collection_at"].startswith("2027-01-04T08:00")
    assert plan("KRX", datetime.fromisoformat("2026-12-30T09:05:00+09:00"))["reason"] == "collection_window_already_started"


def test_watchdog_keeps_late_open_krx_slots_shifted():
    from scanner_watchdog import today_slots
    slots = {market: target for _, _, market, title, target in today_slots(datetime.fromisoformat("2027-01-04T06:00:00+09:00"))
             if title.startswith("Korea intraday")}
    assert slots["KRX"].strftime("%H:%M") == "10:00"
    assert slots["KRX-leaders"].strftime("%H:%M") == "11:05"
    assert slots["KRX-afternoon"].strftime("%H:%M") == "13:15"
    assert "NXT" not in slots


def test_late_run_is_not_an_error_when_a_recovery_already_collected(monkeypatch, capsys):
    """12/30: US-late/US-open crons started 4-5 hours late after the watchdog's recoveries had sent."""
    from scanner_launch import covered_by_other_run, missed_window
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r"); monkeypatch.setenv("GITHUB_RUN_ID", "9")
    monkeypatch.setenv("GH_TOKEN", "t")
    runs = [dict(id=9, display_title="US premarket US-open", conclusion="failure", created_at="2026-12-30T18:26:17Z"),
            dict(id=7, display_title="US premarket US-open [recovery]", conclusion="success", created_at="2026-12-30T13:01:10Z"),
            dict(id=6, display_title="US premarket US-early [recovery]", conclusion="success", created_at="2026-12-30T06:06:10Z"),
            dict(id=5, display_title="US premarket US-open", conclusion="success", created_at="2026-12-29T13:00:00Z")]
    collected = {7: "success", 6: "success", 5: "success"}

    def gh(path):
        if path == "repos/o/r/actions/runs/9":
            return {"workflow_id": 1}
        if path.startswith("repos/o/r/actions/workflows/1/runs"):
            return {"workflow_runs": runs}
        run = int(path.split("/")[-2])
        return {"jobs": [{"steps": [{"name": "Collect premarket data and notify", "conclusion": collected[run]}]}]}
    assert covered_by_other_run("US-open", "2026-12-30", gh=gh) == 7
    assert covered_by_other_run("US-late", "2026-12-30", gh=gh) is None       # nothing collected US-late
    collected[7] = "skipped"
    assert covered_by_other_run("US-open", "2026-12-30", gh=gh) is None       # its collect step did not run
    missed = [{"eligible": False, "reason": "collection_window_already_started", "session": "2026-12-30"}]
    assert missed_window("US-open", missed, covered=lambda w, s: 7) is None
    assert "already collected" in capsys.readouterr().out
    assert missed_window("US-open", missed, covered=lambda w, s: None).startswith("Trading window missed")
    broken = lambda path: (_ for _ in ()).throw(RuntimeError("HTTP 403"))
    assert covered_by_other_run("US-open", "2026-12-30", gh=broken) is None    # lookup fails: stays an error


def test_covered_check_needs_the_workflow_token(monkeypatch):
    from scanner_launch import covered_by_other_run
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r"); monkeypatch.setenv("GITHUB_RUN_ID", "9")
    assert covered_by_other_run("US-open", "2026-12-30", gh=lambda p: 1 / 0) is None
