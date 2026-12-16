from datetime import datetime, timedelta
from unittest.mock import Mock, patch

from scanner_launch import feed_is_silent
from scanner_watchdog import audit, decision, today_slots

TARGET=datetime.fromisoformat("2026-12-11T08:20:00-05:00")
NOW=TARGET-timedelta(minutes=30)
TITLE="US premarket US-late"


def sample(name=TITLE, status="in_progress", created=NOW-timedelta(minutes=5)):
    return {"display_title":name,"status":status,"created_at":created.isoformat()}


def test_missing_and_failed_jobs_can_recover_no_more_than_once():
    assert decision([],TITLE,NOW,TARGET)=="recover_missing_or_failed_run"
    assert decision([sample(status="completed")],TITLE,NOW,TARGET)=="recover_missing_or_failed_run"
    assert decision([sample(TITLE+" [recovery]",status="completed")],TITLE,NOW,TARGET)=="recovery_already_requested"


def test_live_running_job_and_a_recent_queue_are_not_dispatched_again():
    assert decision([sample()],TITLE,NOW,TARGET)=="runner_active"
    assert decision([sample(status="queued")],TITLE,NOW,TARGET)=="runner_queued_recently"
    assert decision([sample(status="queued",created=NOW-timedelta(hours=1))],TITLE,NOW,TARGET)=="recover_missing_or_failed_run"


def test_other_windows_previous_day_and_too_late_are_not_used():
    assert decision([sample("US premarket US-early"),sample(created=NOW-timedelta(days=1))],
                    TITLE,NOW,TARGET)=="recover_missing_or_failed_run"
    assert decision([],TITLE,TARGET-timedelta(minutes=5),TARGET)=="outside_recovery_window"


def test_audit_does_not_dispatch_when_api_failed_or_in_dry_run():
    slot=("kis-us-intraday.yml","window","US-late",TITLE,TARGET)
    dispatch=Mock(return_value="accepted")
    with patch("scanner_watchdog.today_slots",return_value=[slot]):
        assert audit(NOW,get_runs=lambda *a:[],dispatch=dispatch,enabled=False)[0]["reason"]=="recover_missing_or_failed_run"
        dispatch.assert_not_called()
        assert audit(NOW,get_runs=Mock(side_effect=OSError),dispatch=dispatch,enabled=True)[0]["reason"]=="github_api_unavailable"
        dispatch.assert_not_called()
        assert audit(NOW,get_runs=lambda *a:[],dispatch=dispatch,enabled=True)[0]["dispatch_run"]=="accepted"
        dispatch.assert_called_once_with("kis-us-intraday.yml",{"window":"US-late","automatic_recovery":True})


def test_market_calendars_keep_weekend_out_and_keep_local_clock():
    from zoneinfo import ZoneInfo
    slots = list(today_slots(datetime(2026,12,11,12,0,tzinfo=ZoneInfo("UTC"))))
    assert any(m=="US-late" and start==TARGET for _,_,m,_,start in slots)
    assert not list(today_slots(datetime(2026,12,12,12,0,tzinfo=ZoneInfo("UTC"))))


def test_heartbeat_uses_market_frames_not_http_socket_pings_or_the_opening_wait():
    opened = TARGET
    connected = TARGET-timedelta(minutes=2)
    closes = TARGET+timedelta(minutes=25)
    assert not feed_is_silent(opened-timedelta(seconds=1),opened,closes,connected)
    assert feed_is_silent(opened+timedelta(seconds=91),opened,closes,connected)
    assert not feed_is_silent(opened+timedelta(seconds=91),opened,closes,connected,opened+timedelta(seconds=30))
    assert not feed_is_silent(closes-timedelta(seconds=45),opened,closes,connected,opened+timedelta(seconds=30))


def test_krx_leaders_can_recover_independently_after_daily_cutoff():
    now=datetime.fromisoformat("2026-12-14T09:33:00+09:00")
    primary={"display_title":"Korea intraday KRX","status":"in_progress",
             "created_at":"2026-12-14T07:02:00+09:00"}
    send=Mock(return_value="accepted")
    results=audit(now,get_runs=lambda *a:[primary],dispatch=send,enabled=True)
    assert [record["window"] for record in results]==["KRX-leaders"]
    assert results[0]["target"]=="2026-12-14T10:05:00+09:00"
    send.assert_called_once_with("kis-intraday.yml",
                                 {"market":"KRX-leaders","automatic_recovery":True})


def test_slow_listing_cannot_dispatch_after_real_cutoff():
    slot=("kis-us-intraday.yml","window","US-late",TITLE,TARGET)
    send=Mock()
    with patch("scanner_watchdog.today_slots",return_value=[slot]):
        rows=audit(NOW,get_runs=lambda *a:[],dispatch=send,enabled=True,
                   clock=lambda:TARGET-timedelta(minutes=11))
    assert rows[0]["reason"]=="cutoff_elapsed_during_check"
    send.assert_not_called()


def test_delayed_watchdog_uses_a_fresh_regular_window_not_a_stale_open():
    target=datetime.fromisoformat("2026-12-14T09:30:00-05:00")
    now=target+timedelta(minutes=33)
    slot=("kis-us-intraday.yml","window","US-open","US premarket US-open",target)
    send=Mock(return_value="accepted")
    with patch("scanner_watchdog.today_slots",return_value=[slot]):
        checks=audit(now,get_runs=lambda *a:[],dispatch=send,enabled=True)
        assert checks[0]["reason"]=="recover_fresh_regular_session"
        send.assert_called_once_with(slot[0],{"window":"US-open","requested_now":True})
        send.reset_mock()
        for name in [slot[3], slot[3]+" [recovery]",slot[3]+"  [fresh regular session]"]:
            rows=[sample(name,status="completed",created=now-timedelta(minutes=3))]
            checks=audit(now,get_runs=lambda *a:rows,dispatch=send,enabled=True)
            assert checks[0]["reason"]=="regular_attempt_already_exists"
        assert not audit(target+timedelta(minutes=121),get_runs=lambda *a:[],dispatch=send,enabled=True)
        assert not audit(target+timedelta(minutes=10),get_runs=lambda *a:[],dispatch=send,enabled=True)
        send.assert_not_called()


def test_krx_leaders_fresh_window_recovers_missing_scan_but_never_duplicates():
    from scanner_launch import kr_leaders_fresh_ready

    at = datetime.fromisoformat("2026-12-16T10:51:00+09:00")
    target = at.replace(hour=10, minute=5)
    slot = ("kis-intraday.yml", "market", "KRX-leaders", "Korea intraday KRX-leaders", target)
    send = Mock(return_value="accepted")
    with patch("scanner_watchdog.today_slots", return_value=[slot]):
        result = audit(at, get_runs=lambda *a: [], dispatch=send, enabled=True)
        assert result[0]["dispatch_run"] == "accepted"
        send.assert_called_once_with(slot[0], {"market": "KRX-leaders", "requested_now": True})
        send.reset_mock()
        for name, status, reason in [
            (slot[3] + " [fresh regular session]", "completed", "regular_attempt_already_exists"),
            (slot[3] + " [recovery]", "in_progress", "regular_attempt_already_exists"),
            ("Korea intraday KRX", "in_progress", "krx_morning_runner_active"),
        ]:
            runs = [sample(name, status=status, created=at-timedelta(minutes=1))]
            assert audit(at, get_runs=lambda *a: runs, dispatch=send, enabled=True)[0]["reason"] == reason
        assert not audit(target+timedelta(minutes=111), get_runs=lambda *a: [], dispatch=send, enabled=True)
        send.assert_not_called()
    assert kr_leaders_fresh_ready(at, at-timedelta(minutes=3))
    assert not kr_leaders_fresh_ready(at, at-timedelta(minutes=16))
    assert not kr_leaders_fresh_ready(at+timedelta(days=1), at)
    assert not kr_leaders_fresh_ready(target+timedelta(minutes=111), target+timedelta(minutes=109))
