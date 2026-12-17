"""Audit archived, measured opening gates. Not a signal replay or a P&L model."""

import argparse
from collections import Counter
from datetime import datetime
from decimal import Decimal
import json
from math import isfinite
from pathlib import Path
from statistics import median
from zoneinfo import ZoneInfo

from replay_gate_removals import CORE
from volume_research_policy import manifest

WINDOWS = {"KRX", "KRX-leaders", "KRX-afternoon", "NXT", "US-open", "US-early", "US-late"}
FLOORS = tuple(Decimal(i) / 10 for i in range(5, 31))


def audit(snapshots):
    groups, seen = {}, set()
    for window, snapshot in snapshots:
        if window not in WINDOWS:
            raise ValueError("explicit venue/session window required")
        at = datetime.fromisoformat(snapshot["signal_at"])
        if at.utcoffset() is None:
            raise ValueError("decision time must include an offset")
        zone = ZoneInfo("America/New_York" if window.startswith("US-") else "Asia/Seoul")
        at = at.astimezone(zone)
        if snapshot.get("entry_gates") is None:
            continue  # No scan is not a zero-result scan.
        key = (window, at.isoformat())
        if key in seen:
            raise ValueError(f"duplicate decision: {window} {at.isoformat()}")
        seen.add(key)
        group = groups.setdefault(window, {"windows": 0, "stages": Counter(), "samples": []})
        group["windows"] += 1
        stages = group["stages"]
        for row in snapshot["entry_gates"].values():
            stages["archived"] += 1
            if not isinstance(row, dict) or any(row.get(k) is not True for k in CORE):
                stages["core_missing_or_failed"] += 1
                continue
            if row.get("context") != "supported":
                context = row.get("context")
                stages["event_risk_excluded" if context == "event_risk" else "context_missing_or_not_supported"] += 1
                continue
            ratio, brk = row.get("same_slot_volume"), row.get("slot_3_break")
            if (type(ratio) not in (int, float) or not isfinite(ratio) or ratio < 0 or type(brk) is not bool):
                stages["ratio_or_breakout_unmeasured"] += 1
                continue
            group["samples"].append((Decimal(str(ratio)), brk))

    report = {}
    for window, group in sorted(groups.items()):
        samples = group["samples"]
        low_to_high = sorted(r for r, _ in samples)
        bands = Counter(">=3.0" if r >= 3 else "<0.5" if r < Decimal("0.5")
                        else f"{int(r * 10) / 10:.1f}" for r, _ in samples)
        report[window] = {
            "decision_windows": group["windows"], "stages": dict(group["stages"]),
            "paired_samples": len(samples), "median_measured_ratio": float(median(low_to_high)) if samples else None,
            "band_counts": dict(sorted(bands.items())),
            "measured_breakouts": sum(brk for _, brk in samples),
            "floor_sweep": {f"{f:.1f}": {
                "volume_alone": sum(r >= f for r, _ in samples),
                "measured_volume_and_breakout": sum(r >= f and brk for r, brk in samples),
            } for f in FLOORS},
            "counterfactual_buys": None, "net_return": None,
        }
    return {"basis": "archived_same_clock_ratios; measured_gates_only", "by_window": report,
            "strategy_research_plan": manifest(), "strategy_results": None}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshots", nargs="+", help="WINDOW=/path/to/decisions-replay.json")
    args = parser.parse_args()
    snapshots = []
    for spec in args.snapshots:
        window, path = spec.split("=", 1)
        snapshots.append((window, json.loads(Path(path).read_text(encoding="utf-8"))))
    print(json.dumps(audit(snapshots), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
