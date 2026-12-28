"""Replay actual late watchdog checks without dispatching or using market data."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock
import json
import sys

import pytest
import yaml

import external_scanner_watchdog as external
import preopen_delivery
from scanner_watchdog import audit, recovery_lead


def read_time(value):
    return datetime.fromisoformat(value)


def preopen_requests(now, runs=(), *, enabled=True):
    dispatch = Mock(return_value="accepted")
    results = audit(now, get_runs=lambda *args: runs, dispatch=dispatch, enabled=enabled)
    sent = [c.args[1]["market"] for c in dispatch.call_args_list
            if c.args[0] == "preopen-delivery.yml"]
    return sent, results


def test_dec24_0623_watchdog_can_recover_both_preopen_slots():
    # Real check #51441237728 was earlier than the old -85 minute window.
    now = read_time("2026-12-24T06:23:12+09:00")
    sent, rows = preopen_requests(now)
    assert set(sent) == {"NXT", "KRX"}
    assert all(r["dispatch_run"] == "accepted" for r in rows
               if r["workflow"] == "preopen-delivery.yml")
    # Still cannot replay when the next watchdog (#51473490525) finally runs.
    assert preopen_requests(read_time("2026-12-24T09:30:16+09:00"))[0] == []


def test_dec23_0547_can_recover_nxt_and_completion_wake_can_recover_krx():
    sent, _ = preopen_requests(read_time("2026-12-23T05:47:00+09:00"))
    assert sent == ["NXT"]
    already = [{"display_title": "Preopening analysis Telegram NXT [recovery]",
                "created_at": "2026-12-23T05:47:10+09:00", "status": "completed"}]
    sent, _ = preopen_requests(read_time("2026-12-23T07:50:25+09:00"), already)
    assert sent == ["KRX"]


def test_live_and_queued_preopen_jobs_never_duplicate_and_dry_run_never_posts():
    now = read_time("2026-12-24T06:23:12+09:00")
    rows = [{"display_title": "Preopening analysis Telegram " + market,
             "created_at": now.isoformat(), "status": status}
            for market, status in [("NXT", "in_progress"), ("KRX", "queued")]]
    assert preopen_requests(now, rows)[0] == []
    assert preopen_requests(now, enabled=False)[0] == []


def test_actual_us_late_skipped_completion_can_wake_us_regular_before_open():
    now = read_time("2026-12-24T08:42:32-05:00")
    send = Mock(return_value="accepted")
    rows = audit(now, get_runs=lambda *args: [], dispatch=send, enabled=True)
    us_open = next(r for r in rows if r["window"] == "US-open")
    assert us_open["dispatch_run"] == "accepted"
    assert not any(r["window"] in {"US-early", "US-late"} for r in rows)
    assert recovery_lead("kis-us-intraday.yml", "US-early") == timedelta(minutes=230)


def test_workflow_run_accepts_trusted_recovery_completions_not_pull_request_code():
    body = yaml.load(Path(".github/workflows/scanner-watchdog.yml").read_text(), Loader=yaml.BaseLoader)
    assert {"Preopening analysis Telegram", "US premarket Telegram",
            "Dual Market Scanner"} <= set(body["on"]["workflow_run"]["workflows"])
    guard = body["jobs"]["check"]["if"]
    for required in ("head_repository.full_name == github.repository", "head_branch == 'main'",
                     "event == 'schedule'", "event == 'workflow_dispatch'", "[recovery]",
                     "[fresh regular session]", "name == 'Dual Market Scanner'"):
        assert required in guard
    step = next(s for s in body["jobs"]["check"]["steps"] if s.get("name") == "Check scanner run readiness")
    assert "github.event_name == 'workflow_dispatch' && !inputs.external_clock" in step["env"]["AUDIT_ONLY"]
    assert body["on"]["workflow_dispatch"]["inputs"]["external_clock"]["default"] == "false"
    assert "vars.SCANNER_EXTERNAL_WATCHDOG == 'true'" in step["env"]["AUDIT_ONLY"]


def test_late_preopen_attempt_persists_unsent_artifact_and_fails(tmp_path, monkeypatch):
    now = datetime.now(timezone.utc)
    window = {"market": "KRX", "target_at": (now-timedelta(minutes=5)).isoformat(),
              "expires_at": (now-timedelta(minutes=3)).isoformat()}
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(preopen_delivery, "plan", lambda *a: window)
    monkeypatch.setattr(sys, "argv", ["preopen_delivery.py", "KRX"])
    with pytest.raises(SystemExit, match="no stale resend"):
        preopen_delivery.main()
    result = json.loads(Path("preopen-delivery.json").read_text())
    assert result["sent"] is False and result["parts_sent"] == 0
    assert result["reason"] == "missed_delivery_window"
    assert not Path("preopen-analysis.json").exists()


def test_external_command_verify_uses_current_three_function_client(monkeypatch, capsys):
    get = Mock(return_value=[])
    dispatch = Mock()
    missed = Mock()
    monkeypatch.setenv("GH_TOKEN", "synthetic")
    monkeypatch.delenv("GH_TOKEN_FILE", raising=False)
    monkeypatch.setattr(external, "client", lambda *a: (get, dispatch, missed))
    monkeypatch.setattr(sys, "argv", ["external_scanner_watchdog.py", "--verify"])
    external.main()
    assert get.call_count == len(external.FILES)
    assert json.loads(capsys.readouterr().out)["actions_readable"]
    dispatch.assert_not_called()


def test_external_check_forwards_late_run_proof_and_clock(monkeypatch):
    now = read_time("2026-12-24T08:42:32-05:00")
    missed = Mock()
    clock = Mock(return_value=now)
    core = Mock(return_value=[])
    monkeypatch.setattr(external, "audit", core)
    external.check(now, repo=external.DEFAULT_REPO, ledger=None,
                   get_runs=Mock(), dispatch=Mock(), live=False, clock=clock,
                   missed_launch=missed)
    assert core.call_args.kwargs["missed_launch"] is missed
    assert core.call_args.kwargs["clock"] is clock


def test_late_preopen_run_ends_quietly_only_after_an_earlier_delivery(monkeypatch):
    from types import SimpleNamespace
    target = datetime(2026, 12, 27, 22, 50, tzinfo=timezone.utc)
    now = target + timedelta(minutes=25)
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GH_TOKEN", "x")

    def answer(runs):
        return lambda *a, **k: SimpleNamespace(raise_for_status=lambda: None,
                                               json=lambda: {"workflow_runs": runs})
    recovery = {"id": 7, "display_title": "Preopening analysis Telegram NXT [recovery]",
                "conclusion": "success", "updated_at": "2026-12-27T22:50:30Z"}
    assert preopen_delivery.delivered_earlier("NXT", target, now, get=answer([recovery])) == 7
    other = dict(recovery, display_title="Preopening analysis Telegram KRX [recovery]")
    assert preopen_delivery.delivered_earlier("NXT", target, now, get=answer([other])) is None
    yesterday = dict(recovery, updated_at="2026-12-26T22:50:30Z")
    assert preopen_delivery.delivered_earlier("NXT", target, now, get=answer([yesterday])) is None
    broken = lambda *a, **k: (_ for _ in ()).throw(OSError())
    assert preopen_delivery.delivered_earlier("NXT", target, now, get=broken) is None
    monkeypatch.delenv("GH_TOKEN")
    assert preopen_delivery.delivered_earlier("NXT", target, now, get=answer([recovery])) is None


def test_late_preopen_lookup_asks_github_in_utc(monkeypatch):
    from types import SimpleNamespace
    seen = {}
    def get(url, params, **kw):
        seen.update(params)
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"workflow_runs": []})
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GH_TOKEN", "x")
    target = datetime.fromisoformat("2026-12-28T08:50:00+09:00")
    preopen_delivery.delivered_earlier("KRX", target, target + timedelta(hours=1), get=get)
    # 08:50 KST minus 6 hours is 17:50 UTC the day before; the KRX recovery ran at 22:06 UTC.
    assert seen["created"] == ">=2026-12-27T17:50:00Z"
