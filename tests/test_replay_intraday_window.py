import json
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

import replay_intraday_window as replay


class WindowReplayTests(unittest.TestCase):
    def test_lanes_keep_skipped_and_expired_attempts_out_of_returns(self):
        def fake_gh(*args):
            if "--paginate" in args:
                us = any(
                    "kis-us-intraday.yml" in token for token in args)
                ids = (6,) if us else (5, 3, 2, 1, 4)
                titles = {1: "Korea intraday KRX-leaders",
                          2: "Korea intraday KRX-afternoon [fresh regular session]",
                          3: "Korea intraday KRX-afternoon", 4: "Korea intraday NXT",
                          5: "Korea intraday KRX-leaders [recovery]", 6: "US premarket US-open"}
                rows = [{"id": key, "created_at": "2026-12-18T00:20:00Z", "status": "completed",
                         "display_title": titles[key], "conclusion": "failure" if key == 3 else "success"}
                        for key in ids]
                return json.dumps([{"workflow_runs": rows[:2]}, {"workflow_runs": rows[2:]}])
            if args[0] == "api":
                key = int(args[1].split("/")[-2])
                name = ("intraday-replay-leaders" if key in (1, 5) else
                        "intraday-replay-afternoon" if key in (2, 3) else "intraday-replay")
                return json.dumps({"artifacts": [{"name": name, "expired": key == 4}]})
            key, folder = int(args[2]), Path(args[-1])
            if key == 3:
                (folder / "KRX-afternoon-launch-prep.json").write_text(json.dumps(
                    {"eligible": False, "reason": "collection_window_already_started"}))
                return ""
            market = "US-open" if key == 6 else "KRX"
            time = {1:"10:30:00+09:00", 2:"14:40:00+09:00", 5:"11:00:00+09:00", 6:"09:55:00-05:00"}[key]
            (folder / f"{market}-decisions-replay.json").write_text(json.dumps(
                {"signal_at": "2026-12-18T" + time, "symbols": {"X": "observed"}}))
            (folder / f"{market}-delivery.json").write_text(json.dumps({"sent": key != 2}))
            (folder / f"{market}-replay.json").write_text(json.dumps(
                {market: {"policy": {"closed_trades": int(key in (5, 6)), "winning_trades": 0}}}))
            return ""

        with patch.dict("os.environ", {"GITHUB_REPOSITORY": "owner/repo"}), patch.object(replay, "gh", fake_gh):
            output = replay.aggregate(date(2026, 12, 18), date(2026, 12, 18))
        runs = {row["run_id"]: row for row in output["runs"]}
        self.assertEqual(runs["3"]["status"], "skipped_collection")
        self.assertEqual(runs["4"]["status"], "expired_artifact")
        self.assertEqual(runs["5"]["status"], "duplicate_session_lane")
        self.assertTrue(runs["2"]["included"])
        self.assertFalse(runs["2"]["telegram_sent"])
        self.assertEqual(output["decision_attempts"], 4)
        self.assertEqual(output["skipped_collection_attempts"], 1)
        self.assertEqual(output["artifacts_with_replays"], 3)
        self.assertEqual(output["replay_windows_with_closed_trades"], 1)
        self.assertEqual({row["lane"] for row in output["results"]},
                         {"KRX-leaders", "KRX-afternoon", "US-open"})

    def test_blank_dates_roll_and_explicit_dates_must_be_paired(self):
        today = date(2026, 12, 20)
        self.assertEqual(replay.utc_run_dates(today, "", ""),
                         (date(2026, 12, 7), today))
        self.assertEqual(replay.utc_run_dates(today, "2026-11-06", "2026-11-20"),
                         (date(2026, 11, 6), date(2026, 11, 20)))
        with self.assertRaises(SystemExit):
            replay.utc_run_dates(today, "", "2026-11-20")

    def test_legacy_portfolio_of_artifacts_uses_per_archive_venue(self):
        def fake_gh(*args):
            if "--paginate" in args:
                if any("kis-us-intraday.yml" in token for token in args):
                    return '[{"workflow_runs":[]}]'
                return json.dumps([{"workflow_runs": [
                    {"id": key, "created_at": "2026-11-19T23:10:00Z", "status": "completed",
                     "display_title": "Korea intraday Telegram"} for key in (1, 2, 3)]}])
            if args[0] == "api":
                key = int(args[1].split("/")[-2])
                return json.dumps({"artifacts": [
                    {"id": 10 * key, "name": replay.BASE, "expired": False},
                    *([{"id": 11, "name": replay.BASE + "-leaders", "expired": False}] if key == 1 else [])
                ]})
            key, name, folder = int(args[2]), args[4], Path(args[-1])
            market = "NXT" if key != 1 else "KRX"
            (folder / f"{market}-decisions-replay.json").write_text(json.dumps(
                {"signal_at": "2026-11-20T09:15:00+09:00", "symbols": {"X": "observed"}}))
            (folder / f"{market}-replay.json").write_text(json.dumps(
                {market: {"policy": {"closed_trades": 0}}}))
            if key == 3:
                (folder / "KRX-decisions-replay.json").touch()
            return ""

        with patch.dict("os.environ", {"GITHUB_REPOSITORY": "owner/repo"}), patch.object(replay, "gh", fake_gh):
            output = replay.aggregate(date(2026, 11, 19), date(2026, 11, 20))
        self.assertEqual(output["workflow_runs_found"], 3)
        self.assertEqual(output["archive_records"], 4)
        self.assertEqual(output["decision_attempts"], 3)
        self.assertEqual(output["artifacts_with_replays"], 3)
        self.assertEqual(output["replay_windows_with_closed_trades"], 0)
        self.assertEqual({r["lane"] for r in output["results"]}, {"KRX", "KRX-leaders", "NXT"})
        self.assertTrue(all(r["session"] == "2026-11-20" for r in output["runs"] if r.get("included")))
        self.assertEqual(output["collection_issues"][0]["error"], "artifact_venue_mismatch")
