from datetime import datetime, timedelta
from unittest.mock import Mock, patch

from scanner_launch import feed_is_silent, fresh_ready, kr_leaders_fresh_ready
from scanner_watchdog import FILES, audit, decision, today_slots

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
    saturday = list(today_slots(datetime(2026,12,12,12,0,tzinfo=ZoneInfo("UTC"))))
    assert {file for file,*_ in saturday} == {"scanner.yml"}
    assert not list(today_slots(datetime(2026,12,13,12,0,tzinfo=ZoneInfo("UTC"))))


def test_scanner_yml_slots_follow_its_utc_cron_in_kst():
    from zoneinfo import ZoneInfo
    seoul = ZoneInfo("Asia/Seoul")
    assert "scanner.yml" in FILES
    wednesday = [slot for slot in today_slots(datetime(2026,12,16,10,0,tzinfo=seoul))
                 if slot[0] == "scanner.yml"]
    assert [slot[2] for slot in wednesday] == [
        "scanner-00:00", "scanner-06:00", "scanner-09:30", "scanner-15:40"]
    targets = {slot[2]: slot[4].isoformat() for slot in wednesday}
    assert targets == {
        "scanner-00:00": "2026-12-16T00:00:00+09:00",
        "scanner-06:00": "2026-12-16T06:00:00+09:00",
        "scanner-09:30": "2026-12-16T09:30:00+09:00",
        "scanner-15:40": "2026-12-16T15:40:00+09:00",
    }
    assert all(slot[1] == "mode" and slot[3] == "Dual Market Scanner" for slot in wednesday)
    monday = [slot[2] for slot in today_slots(datetime(2026,12,14,10,0,tzinfo=seoul))
              if slot[0] == "scanner.yml"]
    assert monday == ["scanner-09:30", "scanner-15:40"]
    saturday = [slot[2] for slot in today_slots(datetime(2026,12,19,7,0,tzinfo=seoul))
                if slot[0] == "scanner.yml"]
    assert saturday == ["scanner-00:00", "scanner-06:00"]
    assert not [slot for slot in today_slots(datetime(2026,12,20,7,0,tzinfo=seoul))
                if slot[0] == "scanner.yml"]


def test_missed_scanner_scan_recovers_only_around_its_own_slot():
    target = datetime.fromisoformat("2026-12-16T09:30:00+09:00")
    slot = ("scanner.yml", "mode", "scanner-09:30", "Dual Market Scanner", target)
    send = Mock(return_value="accepted")
    at = target + timedelta(minutes=20)
    with patch("scanner_watchdog.today_slots", return_value=[slot]):
        rows = audit(at, get_runs=lambda *a: [], dispatch=send, enabled=True)
        assert rows[0]["reason"] == "recover_fresh_regular_session"
        send.assert_called_once_with("scanner.yml", {"mode": "full"})
        send.reset_mock()
        earlier = [sample("Dual Market Scanner", status="completed", created=target-timedelta(hours=3))]
        assert audit(at, get_runs=lambda *a: earlier, dispatch=send, enabled=True)[0]["dispatch_run"] == "accepted"
        send.reset_mock()
        current = [sample("Dual Market Scanner", status="in_progress", created=target+timedelta(minutes=5))]
        assert audit(at, get_runs=lambda *a: current, dispatch=send, enabled=True)[0]["reason"] == "regular_attempt_already_exists"
        assert not audit(target-timedelta(minutes=10), get_runs=lambda *a: [], dispatch=send, enabled=True)
        assert not audit(target+timedelta(minutes=121), get_runs=lambda *a: [], dispatch=send, enabled=True)
        send.assert_not_called()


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
    leaders=[record for record in results if record["window"]=="KRX-leaders"]
    assert len(leaders)==1
    assert leaders[0]["target"]=="2026-12-14T10:05:00+09:00"
    assert next(record for record in results if record["window"]=="KRX")["reason"]=="regular_attempt_already_exists"
    send.assert_called_once_with("kis-intraday.yml",
                                 {"market":"KRX-leaders","automatic_recovery":True})


def test_krx_and_afternoon_missed_scans_recover_with_fresh_regular_windows():
    target=datetime.fromisoformat("2026-12-14T09:00:00+09:00")
    now=target+timedelta(minutes=20)
    slot=("kis-intraday.yml","market","KRX","Korea intraday KRX",target)
    send=Mock(return_value="accepted")
    with patch("scanner_watchdog.today_slots",return_value=[slot]):
        result=audit(now,get_runs=lambda *a:[],dispatch=send,enabled=True)
        assert result[0]["reason"]=="recover_fresh_regular_session"
        send.assert_called_once_with("kis-intraday.yml",{"market":"KRX","requested_now":True})
        send.reset_mock()
        existing=[sample("Korea intraday KRX",status="completed",created=target+timedelta(minutes=2))]
        assert audit(now,get_runs=lambda *a:existing,dispatch=send,enabled=True)[0]["reason"]=="regular_attempt_already_exists"
        assert not audit(target+timedelta(minutes=10),get_runs=lambda *a:[],dispatch=send,enabled=True)
        assert not audit(target+timedelta(minutes=121),get_runs=lambda *a:[],dispatch=send,enabled=True)
        send.assert_not_called()

    afternoon=datetime.fromisoformat("2026-12-14T13:15:00+09:00")
    at=afternoon+timedelta(minutes=20)
    slot=("kis-intraday.yml","market","KRX-afternoon","Korea intraday KRX-afternoon",afternoon)
    with patch("scanner_watchdog.today_slots",return_value=[slot]):
        result=audit(at,get_runs=lambda *a:[],dispatch=send,enabled=True)
        assert result[0]["reason"]=="recover_fresh_regular_session"
        send.assert_called_once_with("kis-intraday.yml",{"market":"KRX-afternoon","requested_now":True})
        send.reset_mock()
        assert not audit(afternoon+timedelta(minutes=14),get_runs=lambda *a:[],dispatch=send,enabled=True)
        assert not audit(afternoon+timedelta(minutes=61),get_runs=lambda *a:[],dispatch=send,enabled=True)
        send.assert_not_called()

    assert fresh_ready("KRX",now,now-timedelta(minutes=3))
    assert not fresh_ready("KRX",now,now-timedelta(minutes=16))
    assert not fresh_ready("KRX",target+timedelta(minutes=121),target+timedelta(minutes=120))
    assert fresh_ready("KRX-afternoon",at,at-timedelta(minutes=2))
    assert not fresh_ready("KRX-afternoon",afternoon+timedelta(minutes=61),at)
    assert not fresh_ready("NXT",now,now-timedelta(minutes=2))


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
            ("Korea intraday KRX  [fresh regular session]", "in_progress", "krx_morning_runner_active"),
        ]:
            runs = [sample(name, status=status, created=at-timedelta(minutes=1))]
            assert audit(at, get_runs=lambda *a: runs, dispatch=send, enabled=True)[0]["reason"] == reason
        assert not audit(target+timedelta(minutes=111), get_runs=lambda *a: [], dispatch=send, enabled=True)
        send.assert_not_called()
    assert kr_leaders_fresh_ready(at, at-timedelta(minutes=3))
    assert not kr_leaders_fresh_ready(at, at-timedelta(minutes=16))
    assert not kr_leaders_fresh_ready(at+timedelta(days=1), at)
    assert not kr_leaders_fresh_ready(target+timedelta(minutes=111), target+timedelta(minutes=109))


def test_proven_late_krx_run_can_be_replaced_but_only_before_fresh_cutoff():
    from scanner_watchdog import missed_krx_collection, fresh_regular_reason
    target = datetime.fromisoformat("2026-12-17T13:15:00+09:00")
    now = target + timedelta(minutes=16)
    title = "Korea intraday KRX-afternoon"
    row = dict(event="schedule", status="completed", conclusion="failure", run_attempt=1,
               display_title=title, created_at=now.isoformat())
    jobs = [dict(name="collect", status="completed", steps=[
        dict(name="Audit scheduled launch before preparation", status="completed", conclusion="success"),
        dict(name="Collect opening data and notify", status="completed", conclusion="skipped"),
        dict(name="Mark a missed trading window as unsuccessful", status="completed", conclusion="failure"),
    ])]
    probe = lambda run: missed_krx_collection(run, jobs)
    assert fresh_regular_reason([row], title, now, target, proven_missed=probe) == "recover_fresh_regular_session"
    assert fresh_regular_reason([row, dict(row, event="workflow_dispatch")], title, now, target,
                                proven_missed=probe) == "regular_attempt_already_exists"
    assert not missed_krx_collection(row, [])
    assert not missed_krx_collection(dict(row, run_attempt=2), jobs)
    jobs[0]["steps"][1]["conclusion"] = "success"
    assert fresh_regular_reason([row], title, now, target, proven_missed=probe) == "regular_attempt_already_exists"


def test_fresh_regular_can_replace_only_explicit_launch_only_failures():
    from scanner_watchdog import missed_krx_collection, missed_us_open_collection

    for slot, collector_step, verify in (
        (("kis-us-intraday.yml", "window", "US-open", "US premarket US-open",
          datetime.fromisoformat("2026-12-17T09:30:00-05:00")),
         "Collect premarket data and notify", missed_us_open_collection),
        (("kis-intraday.yml", "market", "KRX", "Korea intraday KRX",
          datetime.fromisoformat("2026-12-18T09:00:00+09:00")),
         "Collect opening data and notify", missed_krx_collection),
    ):
        file, key, market, title, target = slot
        at = target + timedelta(minutes=25)
        row = dict(event="schedule", status="completed", conclusion="failure", run_attempt=1,
                   display_title=title, created_at=(target-timedelta(hours=2)).isoformat())
        steps = [
            dict(name="Audit scheduled launch before preparation", status="completed", conclusion="success"),
            dict(name=collector_step, status="completed", conclusion="skipped"),
            dict(name="Mark a missed trading window as unsuccessful", status="completed", conclusion="failure"),
        ]
        jobs = [dict(name="collect", status="completed", steps=steps)]
        prior = [row]
        send = Mock(return_value="accepted")
        with patch("scanner_watchdog.today_slots", return_value=[slot]):
            def check():
                return audit(at, get_runs=lambda *a: prior, dispatch=send, enabled=True,
                             missed_launch=lambda item: verify(item, jobs))[0]

            assert check()["dispatch_run"] == "accepted"
            send.assert_called_once_with(file, {key: market, "requested_now": True})
            send.reset_mock()
            for other in (
                dict(row, status="in_progress"),
                dict(row, event="workflow_dispatch", display_title=title+" [fresh regular session]"),
                # The legacy green result is not proof of why collection skipped.
                dict(row, conclusion="success"),
                dict(row, run_attempt=2),
            ):
                prior[:] = [row, other]
                assert check()["reason"] == "regular_attempt_already_exists"
            prior[:] = [row]
            for conclusion in ("success", "failure", "cancelled"):
                steps[1]["conclusion"] = conclusion
                assert check()["reason"] == "regular_attempt_already_exists"
            steps[1]["conclusion"] = "skipped"
            steps.pop()
            assert check()["reason"] == "regular_attempt_already_exists"
            assert not audit(target+timedelta(minutes=121), get_runs=lambda *a: prior,
                             dispatch=send, enabled=True, missed_launch=lambda item: True)
            send.assert_not_called()


def test_ai_morning_list_is_recovered_once_before_0805():
    from zoneinfo import ZoneInfo
    from scanner_watchdog import AI_FILE, AI_TITLE, ai_morning_decision, dispatch_inputs
    seoul = ZoneInfo("Asia/Seoul")
    target = datetime(2026, 12, 30, 8, 5, tzinfo=seoul)
    now = datetime(2026, 12, 30, 7, 10, tzinfo=seoul)

    def run(event, status="completed", conclusion="success", created=now - timedelta(minutes=20)):
        return {"display_title": AI_TITLE, "event": event, "status": status, "conclusion": conclusion,
                "created_at": created.isoformat()}
    assert ai_morning_decision([], now, target) == "recover_missing_or_failed_run"
    # Yesterday's late 13:34 morning cron and an evening run are outside the lookback.
    assert ai_morning_decision([run("schedule", created=now - timedelta(hours=18))], now, target) \
        == "recover_missing_or_failed_run"
    assert ai_morning_decision([run("workflow_dispatch")], now, target) == "recovery_already_requested"
    assert ai_morning_decision([run("schedule")], now, target) == "morning_already_ran"
    assert ai_morning_decision([run("schedule", conclusion="failure")], now, target) == "recover_missing_or_failed_run"
    assert ai_morning_decision([run("schedule", status="in_progress", conclusion=None)], now, target) == "runner_active"
    assert ai_morning_decision([], target - timedelta(minutes=5), target) == "outside_recovery_window"
    assert dispatch_inputs(AI_FILE, "mode", "morning", False) == {"mode": "morning"}


def test_ai_morning_slot_on_kr_sessions_only_including_late_open():
    from zoneinfo import ZoneInfo
    from scanner_watchdog import AI_FILE
    seoul = ZoneInfo("Asia/Seoul")

    def ai_slots(day):
        return [row for row in today_slots(datetime(*day, 7, 0, tzinfo=seoul)) if row[0] == AI_FILE]
    assert len(ai_slots((2026, 12, 30))) == 1
    assert ai_slots((2026, 12, 31)) == [] and ai_slots((2027, 1, 1)) == []
    slot, = ai_slots((2027, 1, 4))              # KRX opens at 10:00 that day
    assert slot[4].hour == 8 and slot[4].minute == 5
