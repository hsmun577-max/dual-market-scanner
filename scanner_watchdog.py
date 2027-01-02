"""Audit and recover missing scanner starts before their live slot. No broker access."""
import argparse
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from scanner_launch import FRESH_WINDOWS, WINDOWS

SEOUL = ZoneInfo("Asia/Seoul")
NY = ZoneInfo("America/New_York")
QUEUE_AGE = timedelta(minutes=22)
CHECK_LEAD = timedelta(minutes=85)
# Start preopen backup early enough to survive a missing cron wake without moving
# its actual delivery time. The preopen runner waits until target - 30 minutes.
PREOPEN_CHECK_LEAD = timedelta(minutes=150)
WITHHOLD_AFTER = timedelta(minutes=12)
# Independent new regular-session windows after a scheduled collection is missed.
FRESH_AFTER = timedelta(minutes=15)
FRESH_UNTIL = timedelta(minutes=120)
FRESH_MARKETS = frozenset(FRESH_WINDOWS)
FRESH_FILES = {"kis-intraday.yml", "kis-us-intraday.yml"}
FRESH_SUFFIX = "[fresh regular session]"
ACTIVE = {"in_progress","waiting","requested"}
KR = {"NXT","KRX","KRX-leaders","KRX-afternoon"}
US = {"US-early","US-late","US-open"}
SCANNER_FILE = "scanner.yml"
# The full scan has no launch gate/wait, so only recover it after its own slot and
# look only around that slot (several scanner slots share the same daily title).
SCANNER_LOOKBACK = timedelta(minutes=30)
SCANNER_SLOTS = (
    (0, 0, "scanner-00:00"),
    (6, 0, "scanner-06:00"),
    (9, 30, "scanner-09:30"),
    (15, 40, "scanner-15:40"),
)
# The [모의] AI pre-open list (ai-premarket.yml) sends once around 08:05 KST. On 12/29 its
# 08:05 and 08:35 crons started 5+ hours late and skipped as past 09:00, so nothing went out.
AI_FILE = "ai-premarket.yml"
AI_TITLE = "AI pre-open paper picks (KR)"
AI_MORNING = (8, 5)
FILES = ("kis-intraday.yml","kis-us-intraday.yml","preopen-delivery.yml",SCANNER_FILE,AI_FILE)


def today_slots(now):
    import exchange_calendars as exchange
    from delivery_policy import plan
    for market, (hour, minute, _lead) in WINDOWS.items():
        if market not in KR|US:
            continue
        zone = SEOUL if market in KR else NY
        wall = now.astimezone(zone)
        cal = exchange.get_calendar("XKRX" if market in KR else "XNYS")
        if not cal.is_session(wall.date().isoformat()):
            continue
        target = wall.replace(hour=hour,minute=minute,second=0,microsecond=0)
        if cal.session_open(wall.date().isoformat()).tz_convert(zone).time().isoformat() != (
                "09:00:00" if market in KR else "09:30:00"):
            # A late KRX open (10:00 on the year's first session) moves the KRX windows with
            # it, as the collector does; other changed-open days stay skipped.
            from scanner_launch import LATE_OPEN_WINDOWS, late_open_delay
            delay = late_open_delay(wall.date()) if market in KR else timedelta(0)
            if market == "KRX-afternoon" and delay > timedelta(0):
                pass
            elif market in LATE_OPEN_WINDOWS and delay > timedelta(0):
                target += delay
            else:
                continue
        if target+timedelta(minutes=45) >= cal.session_close(wall.date().isoformat()).to_pydatetime():
            continue
        if market in KR:
            yield FILES[0], "market", market, "Korea intraday "+market, target
        else:
            yield FILES[1], "window", market, "US premarket "+market, target
    kr_day = now.astimezone(SEOUL)
    if exchange.get_calendar("XKRX").is_session(kr_day.date().isoformat()):
        # Paper picks need only the previous session's data, so a late-open day still counts.
        yield AI_FILE, "mode", "morning", AI_TITLE, kr_day.replace(
            hour=AI_MORNING[0], minute=AI_MORNING[1], second=0, microsecond=0)
    for market in ("NXT","KRX","US_PRE","US"):
        row=plan(market,now)
        if row:
            yield FILES[2], "market", market, "Preopening analysis Telegram "+market, datetime.fromisoformat(row["target_at"])
    # scanner.yml is scheduled in UTC Mon-Fri; mirror those crons in KST.
    wall = now.astimezone(SEOUL)
    for hour, minute, market in SCANNER_SLOTS:
        target = wall.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if target.astimezone(timezone.utc).weekday() >= 5:
            continue
        yield SCANNER_FILE, "mode", market, "Dual Market Scanner", target


def observed_runs(rows, title, now, target, lookback=timedelta(hours=5)):
    """Do not let yesterday's or a different venue's success mask today's missing job."""
    names = {title, title+" [recovery]", title+" "+FRESH_SUFFIX}
    for row in rows:
        name=" ".join((row.get("display_title") or "").split())
        if name not in names:
            continue
        try:
            created=datetime.fromisoformat(row["created_at"])
            if created.utcoffset() is None or not target-lookback<=created<=now:
                continue
        except (ValueError, TypeError, KeyError):
            continue
        yield row,created,name.endswith(" [recovery]")


def recovery_lead(file, market):
    """Use the actual collector's safe prep lead, not one short global window."""
    if file == "preopen-delivery.yml":
        return PREOPEN_CHECK_LEAD
    if file in FRESH_FILES and market in WINDOWS:
        return max(CHECK_LEAD, timedelta(minutes=WINDOWS[market][2]))
    return CHECK_LEAD


def decision(rows, title, now, target, *, lead=CHECK_LEAD):
    if not target-lead <= now <= target-WITHHOLD_AFTER:
        return "outside_recovery_window"
    candidates=list(observed_runs(rows,title,now,target))
    if any(row.get("status") in ACTIVE for row,_,_ in candidates):
        return "runner_active"
    if any(recovery for _,_,recovery in candidates):
        return "recovery_already_requested"
    if any(row.get("status") in {"queued","pending"} and now-created<=QUEUE_AGE
           for row,created,_ in candidates):
        return "runner_queued_recently"
    # A completed result before its market opens is not proof it actually evaluated.
    # Recovery is also subject to the downstream time gate and venue lock.
    return "recover_missing_or_failed_run"


def missed_regular_collection(row, jobs, collector_step):
    """Only a scheduled first attempt explicitly marked late may be replaced."""
    if (row.get("event") != "schedule" or row.get("status") != "completed"
            or row.get("conclusion") != "failure" or row.get("run_attempt") != 1
            or len(jobs) != 1):
        return False
    job = jobs[0]
    if job.get("name") != "collect" or job.get("status") != "completed":
        return False
    steps = job.get("steps") or ()
    def verified(name, conclusion):
        matched = [step for step in steps if step.get("name") == name]
        return (len(matched) == 1 and matched[0].get("status") == "completed"
                and matched[0].get("conclusion") == conclusion)
    return (verified("Audit scheduled launch before preparation", "success")
            and verified(collector_step, "skipped")
            and verified("Mark a missed trading window as unsuccessful", "failure"))


def missed_krx_collection(row, jobs):
    return missed_regular_collection(row, jobs, "Collect opening data and notify")


def missed_us_open_collection(row, jobs):
    return missed_regular_collection(row, jobs, "Collect premarket data and notify")


def fresh_regular_reason(rows, title, now, target, lookback=timedelta(hours=5), proven_missed=None):
    for row, _, recovery in observed_runs(rows, title, now, target, lookback):
        if not recovery and proven_missed and proven_missed(row):
            continue
        return "regular_attempt_already_exists"
    return "recover_fresh_regular_session"


def ai_morning_decision(rows, now, target, *, lead=CHECK_LEAD):
    """Recover the morning list once; a sent morning is skipped by the run itself."""
    if not target-lead <= now <= target-WITHHOLD_AFTER:
        return "outside_recovery_window"
    recent = list(observed_runs(rows, AI_TITLE, now, target))
    if any(row.get("status") in ACTIVE | {"queued", "pending"} for row, _, _ in recent):
        return "runner_active"
    if any(row.get("event") == "workflow_dispatch" for row, _, _ in recent):
        return "recovery_already_requested"
    if any(row.get("event") == "schedule" and row.get("conclusion") == "success" for row, _, _ in recent):
        return "morning_already_ran"
    return "recover_missing_or_failed_run"


def dispatch_inputs(file, key, market, fresh):
    if file == SCANNER_FILE:
        return {"mode": "full"}
    if file == AI_FILE:
        return {"mode": "morning"}
    if fresh:
        return {key: market, "requested_now": True}
    return {key: market, "automatic_recovery": True}



def audit(now, *, get_runs, dispatch, enabled, clock=None, missed_launch=None):
    cache = {}
    results=[]
    for file,key,market,title,target in today_slots(now):
        if file == SCANNER_FILE:
            scheduled = False
            fresh_after, fresh_until, lookback = FRESH_AFTER, FRESH_UNTIL, SCANNER_LOOKBACK
            fresh = target+fresh_after <= now <= target+fresh_until
        else:
            scheduled = target-recovery_lead(file, market) <= now <= target-WITHHOLD_AFTER
            fresh_after, fresh_until = FRESH_WINDOWS.get(market, (FRESH_AFTER, FRESH_UNTIL))
            lookback = timedelta(hours=5)
            fresh = file in FRESH_FILES and market in FRESH_MARKETS and target+fresh_after <= now <= target+fresh_until
        if not (scheduled or fresh):
            continue
        row={"workflow":file,"window":market,"target":target.isoformat(),
             "recovery_lane":"fresh_regular_session" if fresh else "before_opening"}
        try:
            if file not in cache:
                cache[file]=get_runs(file,now-timedelta(hours=7))
            if fresh:
                probe = missed_launch if file in FRESH_FILES and market in FRESH_MARKETS else None
                row["reason"]=fresh_regular_reason(cache[file],title,now,target,lookback,probe)
                if market == "KRX-leaders" and any(
                    prior.get("status") in ACTIVE | {"queued", "pending"}
                    for prior, _, _ in observed_runs(cache[file], "Korea intraday KRX", now, target)
                ):
                    row["reason"] = "krx_morning_runner_active"
                if row["reason"]=="recover_fresh_regular_session" and enabled:
                    if (clock() if clock else now)+timedelta(minutes=1) > target+fresh_until:
                        row["reason"]="cutoff_elapsed_during_check"
                    else:
                        row["dispatch_run"]=dispatch(file,dispatch_inputs(file,key,market,True))
            else:
                row["reason"]=(ai_morning_decision(cache[file],now,target) if file == AI_FILE else
                               decision(cache[file],title,now,target,lead=recovery_lead(file, market)))
                if row["reason"]=="recover_missing_or_failed_run" and enabled:
                    if (clock() if clock else now) > target-WITHHOLD_AFTER:
                        row["reason"]="cutoff_elapsed_during_check"
                    else:
                        row["dispatch_run"]=dispatch(file, dispatch_inputs(file,key,market,False))
        except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
            row["reason"]="github_api_unavailable"
            row["error_type"]=type(exc).__name__
        results.append(row)
    return results


def client(repo, token):
    import requests
    api="https://api.github.com/repos/"+repo+"/actions/workflows/"
    headers={"Authorization":"Bearer "+token,"Accept":"application/vnd.github+json",
             "X-GitHub-Api-Version":"2022-11-28"}
    def get(file, after):
        r=requests.get(api+file+"/runs",headers=headers,
                       params={"branch":"main","per_page":50,"created":">="+after.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")},timeout=12)
        if not r.ok:
            raise RuntimeError("workflow list unavailable")
        payload = r.json()
        rows = payload["workflow_runs"]
        if not isinstance(rows,list) or payload.get("total_count",len(rows)) > len(rows):
            raise RuntimeError("incomplete workflow run listing")
        return rows
    def dispatch(file, inputs):
        r=requests.post(api+file+"/dispatches",headers=headers,
                        json={"ref":"main","inputs":inputs},timeout=12)
        if r.status_code not in (200,201,202,204):
            raise RuntimeError("workflow dispatch not accepted")
        # A timeout is ambiguous: never send the same POST again in this run.
        return "accepted"
    def missed(row):
        run_id = row.get("id")
        if (type(run_id) is not int or run_id <= 0 or row.get("event") != "schedule"
                or row.get("status") != "completed" or row.get("conclusion") != "failure"
                or row.get("run_attempt") != 1):
            return False
        try:
            r = requests.get("https://api.github.com/repos/"+repo+
                             f"/actions/runs/{run_id}/attempts/1/jobs", headers=headers,
                             params={"per_page": 20}, timeout=5)
            if not r.ok:
                return False
            payload = r.json()
            jobs = payload.get("jobs")
            title = " ".join((row.get("display_title") or "").split())
            validate = missed_us_open_collection if title == "US premarket US-open" else missed_krx_collection
            return isinstance(jobs, list) and payload.get("total_count") == len(jobs) and validate(row, jobs)
        except (requests.RequestException, ValueError, AttributeError, TypeError):
            return False
    return get,dispatch,missed


def main():
    p=argparse.ArgumentParser()
    p.add_argument("--dry-run",action="store_true")
    args=p.parse_args()
    get,dispatch,missed=client(os.environ["GITHUB_REPOSITORY"],os.environ["GH_TOKEN"])
    results=audit(datetime.now(timezone.utc),get_runs=get,dispatch=dispatch,enabled=not args.dry_run,
                  clock=lambda: datetime.now(timezone.utc), missed_launch=missed)
    result={"checked_at":datetime.now(timezone.utc).isoformat(),"dry_run":args.dry_run,"results":results}
    Path("scanner-watchdog.json").write_text(json.dumps(result,indent=2)+"\n")
    print(json.dumps(result),flush=True)
    if any(row["reason"]=="github_api_unavailable" for row in results):
        raise SystemExit(1)


if __name__=="__main__":
    main()
