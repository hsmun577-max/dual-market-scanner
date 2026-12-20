"""Aggregate quote-based 30-minute replays from retained intraday Actions artifacts."""
import json
import os
import subprocess
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo


WORKFLOWS = ("kis-intraday.yml", "kis-us-intraday.yml")
BASE = "intraday-replay"
ARTIFACTS = {
    "kis-intraday.yml": {"KRX-leaders": BASE + "-leaders", "KRX-afternoon": BASE + "-afternoon",
                         "KRX": BASE, "NXT": BASE},
    "kis-us-intraday.yml": {"US-open": BASE, "US-early": BASE, "US-late": BASE},
}


def gh(*args):
    result = subprocess.run(["gh", *args], check=True, capture_output=True, text=True)
    return result.stdout


def read_json(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def timestamp(value):
    try:
        at = datetime.fromisoformat(value)
        return at if at.utcoffset() is not None else None
    except (TypeError, ValueError):
        return None


def archive_targets(workflow, run, metadata):
    lanes = ARTIFACTS[workflow]
    matches = [part for part in (run.get("display_title") or "").split() if part in lanes]
    if len(matches) == 1:
        lane = matches[0]
        return [(lanes[lane], (lane,))]
    if matches or workflow != WORKFLOWS[0]:
        return []
    # Legacy Korean workflow runs can contain independent jobs for multiple lanes.
    names = {entry.get("name") for entry in metadata.get("artifacts", [])}
    return [(name, tuple(lane for lane, label in lanes.items() if label == name))
            for name in sorted(names & set(lanes.values()))]


def archive_attempt(run_id, metadata, folder, name, possible_lanes):
    attempt = {"artifact": name}
    if len(possible_lanes) == 1:
        attempt["lane"] = possible_lanes[0]
    artifacts = [item for item in metadata.get("artifacts", []) if item.get("name") == name]
    available = [item for item in artifacts if item.get("expired") is False]
    if len(available) != 1:
        attempt["status"] = ("ambiguous_artifact" if available else "expired_artifact"
                             if artifacts else "missing_artifact")
        return attempt, None
    if available[0].get("id") is not None:
        attempt["artifact_id"] = available[0]["id"]
    try:
        gh("run", "download", run_id, "--name", name, "--dir", str(folder))
    except subprocess.CalledProcessError:
        attempt["status"] = "artifact_download_failed"
        return attempt, None
    known_venues = {"KRX", "NXT", "US-open", "US-early", "US-late"}
    markets = {item: ("KRX" if item.startswith("KRX") else item) for item in possible_lanes}
    decision_venues = {venue for venue in known_venues
                       if (folder / f"{venue}-decisions-replay.json").is_file()}
    if decision_venues and (len(decision_venues) != 1 or not decision_venues <= set(markets.values())):
        attempt["status"] = "artifact_venue_mismatch"
        return attempt, None
    eligible = [lane for lane, venue in markets.items() if venue in decision_venues]
    if not decision_venues:
        eligible = [lane for lane in possible_lanes if any(
            (folder / f"{lane}-launch-{phase}.json").is_file() for phase in ("prep", "collect"))]
    if len(possible_lanes) == 1:
        lane = possible_lanes[0]
    elif len(eligible) == 1:
        lane = eligible[0]
    else:
        attempt["status"] = "unknown_artifact_lane"
        return attempt, None
    market = markets[lane]
    attempt["lane"] = lane
    launch = read_json(folder / f"{lane}-launch-collect.json") or read_json(folder / f"{lane}-launch-prep.json")
    decision = read_json(folder / f"{market}-decisions-replay.json")
    at = timestamp(decision.get("signal_at"))
    symbols = decision.get("symbols")
    attempt["launch_reason"] = launch.get("reason")
    attempt["telegram_sent"] = read_json(folder / f"{market}-delivery.json").get("sent")
    if at is None or not isinstance(symbols, dict) or not symbols:
        attempt["status"] = "skipped_collection" if launch.get("eligible") is False else "decision_missing"
        return attempt, None
    zone = ZoneInfo("America/New_York" if lane.startswith("US-") else "Asia/Seoul")
    session = at.astimezone(zone).date().isoformat()
    attempt.update(session=session, decision_at=at.isoformat(), decision_symbols=len(symbols))
    if launch.get("session") not in {None, session}:
        attempt["status"] = "session_mismatch"
        return attempt, None
    report = read_json(folder / f"{market}-replay.json")
    if (set(report) & known_venues) - {market}:
        attempt["status"] = "artifact_venue_mismatch"
        return attempt, None
    strategies = report.get(market)
    if not isinstance(strategies, dict) or not strategies:
        attempt["status"] = "decision_without_replay"
        return attempt, None
    attempt["status"] = "replay_available"
    # One representation per intended lane/session. Fresh recovery can have a
    # different actual sample time. Do not choose duplicates based on outcomes.
    return attempt, ((session, lane), at, market, strategies)


def aggregate(start: date, end: date):
    repository = os.environ["GITHUB_REPOSITORY"]
    totals = defaultdict(lambda: {"closed_trades": 0, "winning_trades": 0,
                                  "counts": defaultdict(int), "runs": set()})
    runs_seen, chosen, issues = [], {}, []
    workflow_runs_found = 0
    for workflow in WORKFLOWS:
        feed = "repos/" + repository + "/actions/workflows/" + workflow + "/runs"
        runs = json.loads(gh("api", "--paginate", "--slurp", "--method", "GET", feed,
                             "-f", "branch=main", "-f", "per_page=100",
                             "-f", f"created={start.isoformat()}..{end.isoformat()}"))
        for run in (row for page in runs for row in page.get("workflow_runs", [])):
            raw = run.get("created_at", "")
            if not raw or not start <= date.fromisoformat(raw[:10]) <= end:
                continue
            if run.get("status") != "completed":
                continue
            run_id = str(run["id"])
            details = {"run_id": run_id, "workflow": workflow, "created_at": raw,
                       "title": run.get("display_title"), "conclusion": run.get("conclusion")}
            metadata = json.loads(gh("api", f"repos/{repository}/actions/runs/{run_id}/artifacts"))
            targets = archive_targets(workflow, run, metadata)
            workflow_runs_found += 1
            if not targets:
                runs_seen.append({**details, "status": "unknown_lane"})
                issues.append({"run_id": run_id, "error": "unknown_lane"})
            for name, lanes in targets:
                with TemporaryDirectory(prefix="intraday-replay-") as temp:
                    attempt, replay = archive_attempt(run_id, metadata, Path(temp), name, lanes)
                entry = {**details, **attempt}
                runs_seen.append(entry)
                if replay is None:
                    if attempt["status"] != "skipped_collection":
                        issues.append({"run_id": run_id, "artifact": name, "error": attempt["status"]})
                    continue
                slot, at, market, strategies = replay
                rank = (at, int(run_id), name)
                if slot not in chosen or rank < chosen[slot][0]:
                    chosen[slot] = (rank, entry, market, strategies)
    exit_windows = set()
    for slot, (_, details, market, strategies) in sorted(chosen.items()):
        run_id = details["run_id"]
        details["included"] = True
        for strategy, metrics in strategies.items():
            if not isinstance(metrics, dict):
                continue
            bucket = totals[(market, details["lane"], strategy)]
            bucket["runs"].add(run_id)
            n = int(metrics.get("closed_trades") or 0)
            if n:
                exit_windows.add(slot)
            bucket["closed_trades"] += n
            bucket["winning_trades"] += int(metrics.get("winning_trades") or 0)
            for status, count in (metrics.get("counts") or {}).items():
                bucket["counts"][status] += int(count)
            mean = metrics.get("mean_net_return_pct")
            if isinstance(mean, (int, float)) and n:
                bucket.setdefault("weighted_return_sum", 0.0)
                bucket["weighted_return_sum"] += mean * n
    for run in runs_seen:
        if run["status"] == "replay_available" and not run.get("included"):
            run["status"] = "duplicate_session_lane"
    results = []
    for (market, lane, strategy), bucket in sorted(totals.items()):
        n = bucket["closed_trades"]
        wins = bucket["winning_trades"]
        results.append({
            "market": market, "lane": lane, "strategy": strategy, "runs_with_samples": len(bucket["runs"]),
            "closed_trades": n, "winning_trades": wins, "losing_trades": n - wins,
            "win_rate_pct": round(100 * wins / n, 2) if n else None,
            "mean_net_return_pct": round(bucket.get("weighted_return_sum", 0.0) / n, 4) if n else None,
            "sample_status_counts": dict(sorted(bucket["counts"].items())),
        })
    return {
        "period": [start.isoformat(), end.isoformat()],
        "method": ("Archived five-minute bars and timestamped bid/ask quotes; baseline entries are closed by the "
                   "legacy +2% target/30-minute rule, policy entries by exit_policy.py's instrument stop "
                   "(−2% fund / −3% single stock), +6% take profit and surge trailing exit; estimated fees "
                   "from each source replay."),
        "scope": ("Completed attempts in the UTC run-date range, separately counting decisions and exit replays. "
                  "At most one replay per local session and intended lane, earliest measured decision first. "
                  "Missing artifacts and Telegram failures are not trading results."),
        "workflow_runs_found": workflow_runs_found, "archive_records": len(runs_seen), "artifacts_with_replays": len(chosen),
        "decision_attempts": sum("decision_symbols" in r and r["status"] not in {"session_mismatch", "artifact_venue_mismatch"} for r in runs_seen),
        "skipped_collection_attempts": sum(r["status"] == "skipped_collection" for r in runs_seen),
        "replay_windows_with_closed_trades": len(exit_windows),
        "runs": runs_seen, "results": results, "collection_issues": issues,
        "verdict": ("no_evaluated_trades" if not any(row["closed_trades"] for row in results)
                    else "measured_but_not_statistically_validated"),
        "limitations": [
            "Overlapping candidate samples are individual hypothetical trades, not portfolio-level returns.",
            "A two-week date range does not imply a two-week sample; report the actual run and closed-trade counts.",
            "No out-of-sample win-rate claim is made from a small sample.",
            "Policy-mode positions still open when the 30-minute quote horizon ends are counted as "
            "held_past_horizon and marked to market, not closed as trades.",
            "The surge trailing exit needs five-minute volume after the signal (post_bars); samples without it "
            "fall back to the +6% take profit and cannot show a trailing exit.",
        ],
    }


def utc_run_dates(today, start_raw, end_raw):
    if bool(start_raw) != bool(end_raw):
        raise SystemExit("Provide both START_DATE and END_DATE, or leave both empty")
    start = date.fromisoformat(start_raw) if start_raw else today - timedelta(days=13)
    end = date.fromisoformat(end_raw) if end_raw else today
    if start > end:
        raise SystemExit("START_DATE must be on or before END_DATE")
    return start, end


def main():
    start, end = utc_run_dates(datetime.now(timezone.utc).date(),
                               os.environ.get("START_DATE"), os.environ.get("END_DATE"))
    result = aggregate(start, end)
    Path("intraday-two-week-replay.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as out:
            out.write("## Intraday replay\n\n")
            out.write(json.dumps({"period": result["period"], "scope": result["scope"],
                                  "workflow_runs_found": result["workflow_runs_found"],
                                  "archive_records": result["archive_records"],
                                  "artifacts_with_replays": result["artifacts_with_replays"],
                                  "decision_attempts": result["decision_attempts"],
                                  "skipped_collection_attempts": result["skipped_collection_attempts"],
                                  "replay_windows_with_closed_trades": result["replay_windows_with_closed_trades"],
                                  "results": result["results"], "verdict": result["verdict"],
                                  "collection_issues": result["collection_issues"]},
                                 ensure_ascii=False, indent=2))
            out.write("\n")


if __name__ == "__main__":
    main()
