"""Paired price-path diagnostic for archived R2/R3 plans; never a production backtest."""
import argparse
from collections import Counter, defaultdict
from datetime import datetime
import gzip
import json
import math
from pathlib import Path
from statistics import mean

import exchange_calendars as xc

from exit_policy import ExitTracker, exit_policy_for
from rebound_track import TRACKS, entry_state

CALENDARS = {"KR": "XKRX", "US": "XNYS"}


def stamp(value):
    try:
        at = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return at if at.utcoffset() is not None else None
    except ValueError:
        return None


def valid_bar(bar):
    if not bar or len(bar) < 5:
        return False
    o, h, l, c = bar[1:5]
    return (all(isinstance(v, (int, float)) and not isinstance(v, bool)
                and math.isfinite(v) and v > 0 for v in (o, h, l, c))
            and l <= min(o, c) <= max(o, c) <= h)


def compare(payloads, start, end, costs=(30, 60)):
    prices, plans, counts, groups = {}, {}, Counter(), defaultdict(list)
    for data in payloads:
        recorded = stamp(data.get("generated_at"))
        if recorded is None:
            counts["invalid_archive_time"] += 1
            continue
        for market, rows in data.get("prices", {}).items():
            for code, bar in rows.items():
                if not valid_bar(bar) or not start <= bar[0] <= end:
                    continue
                key = market, code, bar[0]
                if key not in prices or recorded < prices[key][0]:
                    prices[key] = recorded, bar
        for row in data.get("plans", ()):
            p, market, code = row["plan"], row["market"], row["symbol"]
            day = p.get("expires_session") or ""
            entered_plan = stamp(p.get("generated_at"))
            if (p.get("strategy") not in TRACKS or p.get("status") != "conditional_buy"
                    or not start <= day <= end or market not in CALENDARS):
                continue
            cal = xc.get_calendar(CALENDARS[market])
            if (entered_plan is None or not cal.is_session(day)
                    or max(recorded, entered_plan) >= cal.session_open(day)):
                counts["not_archived_before_open"] += 1
                continue
            key = market, code, day
            if key not in plans or recorded < plans[key][0]:
                plans[key] = recorded, row
    counts["archived_preopen_plans"] = len(plans)
    details = []
    for (market, code, day), (_, row) in sorted(plans.items()):
        p = row["plan"]
        cal = xc.get_calendar(CALENDARS[market])
        dates = [s.date().isoformat() for s in cal.sessions_in_range(day, cal.session_offset(day, 4))]
        bars = [prices.get((market, code, d), (None, None))[1] for d in dates]
        if not all(bars):
            counts["missing_full_five_session_path"] += 1
            continue
        opening = bars[0][1]
        state = entry_state(p["strategy"], p.get("gap_reference_price"), opening, market)
        limit = state["entry_limit"]
        if state["status"] != "limit_set":
            counts[state["status"]] += 1
            continue
        # Touch of a resting limit models a fill, but never confirms an actual fill.
        if bars[0][3] > limit:
            counts["limit_not_touched"] += 1
            continue
        if row.get("asset_type") == "stock_or_etf":
            # Keep unknown product classification out instead of guessing a stop percentage.
            from exit_policy import classify_asset
            if classify_asset(row)[1] == "unclassified":
                counts["asset_class_unverified"] += 1
                continue
        tracker = ExitTracker(limit, exit_policy_for(row))
        result = tracker.observe(cal.session_close(day).to_pydatetime(), bars[0][4])
        for bar in bars[1:]:
            if result["action"] == "exit":
                break
            _, o, h, l, c = bar[:5]
            result = tracker.observe_bar(cal.session_close(bar[0]).to_pydatetime(),
                                         c, open=o, high=h, low=l)
        old = bars[-1][4] / limit - 1
        new = result.get("exit_price", bars[-1][4]) / limit - 1
        groups[(market, p["strategy"])].append((old, new))
        details.append(dict(market=market, symbol=code, session=day, strategy=p["strategy"],
                            baseline_gross=old, protected_gross=new, exit=result["reason"]))
    def metrics(values):
        return {str(bps): dict(n=len(values), mean_net=mean(v-bps/10000 for v in values),
                               wins=sum(v > bps/10000 for v in values)) for bps in costs}
    return dict(start=start,end=end,counts=dict(counts),simulated_pairs=len(details),
                scope="retained archive plans, not necessarily displayed; OHLC touch proxy; no portfolio/OOS claim",
                results={f"{m}/{s}": dict(time_only=metrics([a for a,b in vals]),
                                         protected_shadow=metrics([b for a,b in vals]))
                         for (m,s),vals in sorted(groups.items())},
                details=details)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("payload_directory", type=Path)
    parser.add_argument("--start", required=True)
    parser.add_argument("--end", required=True)
    args = parser.parse_args()
    def read_payloads():
        for file in sorted(args.payload_directory.glob("*.json.gz")):
            with gzip.open(file, "rt", encoding="utf-8") as source:
                yield json.load(source)
    print(json.dumps(compare(read_payloads(), args.start, args.end), ensure_ascii=False, indent=2))
