import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import external_scanner_watchdog as ext


class TestExternalRecovery(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 11, 13, 0, tzinfo=timezone.utc)
        self.target = self.now + timedelta(minutes=20)
        self.file = "kis-us-intraday.yml"
        self.slot = (self.file, "window", "US-late", "US premarket US-late", self.target)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "attempts.db"
        self.ledger = ext.DispatchLedger(self.path)
        self.get = Mock(return_value=[])
        self.dispatch = Mock(return_value="accepted")

    def check(self, *, live=True, clock=None):
        with patch.object(ext, "today_slots", return_value=[self.slot]), patch(
                "scanner_watchdog.today_slots", return_value=[self.slot]):
            return ext.check(self.now, repo=ext.DEFAULT_REPO, ledger=self.ledger,
                             get_runs=self.get, dispatch=self.dispatch, live=live, clock=clock)

    def test_probe_only_never_dispatches_or_reserves_slot(self):
        self.assertNotIn("dispatch_run", self.check(live=False)[0])
        self.dispatch.assert_not_called()
        self.assertEqual(self.check()[0]["dispatch_run"], "accepted")
        self.dispatch.assert_called_once_with(self.file, {"window": "US-late", "automatic_recovery": True})

    def test_restarting_does_not_repeat_accepted_dispatch(self):
        self.check()
        self.ledger = ext.DispatchLedger(self.path)
        self.assertEqual(self.check()[0]["dispatch_run"], "already_attempted_on_external_host")
        self.assertEqual(self.dispatch.call_count, 1)

    def test_ambiguous_timeout_is_not_replayed(self):
        self.dispatch.side_effect = TimeoutError()
        self.assertEqual(self.check()[0]["reason"], "github_api_unavailable")
        self.ledger = ext.DispatchLedger(self.path)
        self.assertEqual(self.check()[0]["dispatch_run"], "previous_attempt_unconfirmed")
        self.assertEqual(self.dispatch.call_count, 1)

    def test_active_run_needs_no_recovery(self):
        self.get.return_value = [{"display_title": self.slot[3], "status": "in_progress",
                                  "created_at": self.now.isoformat()}]
        self.assertEqual(self.check()[0]["reason"], "runner_active")
        self.dispatch.assert_not_called()

    def test_cutoff_elapsed_during_lookup(self):
        result = self.check(clock=lambda: self.target - timedelta(minutes=11))[0]
        self.assertEqual(result["dispatch_run"], "cutoff_elapsed_during_check")
        self.dispatch.assert_not_called()

    def test_weekend_has_no_market_slots(self):
        saturday = list(ext.today_slots(self.now + timedelta(days=1)))
        self.assertEqual([slot for slot in saturday if slot[0] != "scanner.yml"], [])
        self.assertTrue(all(slot[0] == "scanner.yml" for slot in saturday))
        self.assertEqual(list(ext.today_slots(self.now + timedelta(days=2))), [])

    def test_fresh_dispatch_is_not_blocked_by_the_before_opening_cutoff(self):
        target = self.now - timedelta(minutes=20)
        slot = (self.file, "market", "KRX", "Korea intraday KRX", target)
        with patch.object(ext, "today_slots", return_value=[slot]), patch(
                "scanner_watchdog.today_slots", return_value=[slot]):
            result = ext.check(self.now, repo=ext.DEFAULT_REPO, ledger=self.ledger,
                               get_runs=self.get, dispatch=self.dispatch, live=True)
        self.assertEqual(result[0]["dispatch_run"], "accepted")
        self.dispatch.assert_called_once_with(self.file, {"market": "KRX", "requested_now": True})

    def test_real_calendar_dry_run_never_posts(self):
        result = ext.check(self.now, repo=ext.DEFAULT_REPO, ledger=None, get_runs=self.get,
                           dispatch=self.dispatch, live=False)
        late = next(row for row in result if row["window"] == "US-late")
        self.assertEqual(late["reason"], "recover_missing_or_failed_run")
        self.dispatch.assert_not_called()
