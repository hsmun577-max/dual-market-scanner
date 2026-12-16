"""One-at-a-time measured gate sensitivity, never counterfactual signals or P&L."""
import argparse
from collections import Counter
import json
from pathlib import Path

CORE = ("complete_bars", "same_slot_baseline", "quote_age_ok", "spread_ok")
TRIGGERS = ("slot_3_break", "slot_3_volume")
UNMEASURED = ("first_pullback", "daily_ma_alignment", "daily_trend_direction",
              "catalyst_validity", "net_risk_reward", "live_fill", "exit")


def analyze(payload):
    rows = payload.get("entry_gates") or {}
    stages = Counter()
    binding = Counter()
    variants = {key: 0 for key in TRIGGERS}
    for row in rows.values():
        if not isinstance(row, dict):
            stages["unmeasured"] += 1
            continue
        for key in CORE:
            if row.get(key) is not True:
                binding[key] += 1
        if row.get("context") != "supported":
            binding["context"] += 1
        if any(row.get(key) is not True for key in CORE) or row.get("context") != "supported":
            stages["core_unverified_or_not_passed"] += 1
            continue
        checks = dict(slot_3_break=row.get("slot_3_break"),
                      slot_3_volume=row.get("slot_3_volume_passed", row.get("slot_3_volume_2x")))
        if any(not isinstance(x, bool) for x in checks.values()):
            stages["trigger_unmeasured"] += 1
            continue
        failures = [key for key, passed in checks.items() if not passed]
        if not failures:
            stages["all_measured_gates_passed"] += 1
        else:
            stages["measured_trigger_not_passed"] += 1
        for key in failures:
            binding[key] += 1
        if len(failures) == 1:
            variants[failures[0]] += 1
    return dict(signal_at=payload.get("signal_at"), audited=len(rows), stages=dict(stages),
                archived_status=payload.get("counts"), measured_gate_failures=dict(binding),
                one_at_a_time_additional_measured_gate_passes=variants,
                untested=list(UNMEASURED), counterfactual_buy_count=None, net_return=None)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", nargs="+", type=Path)
    args = parser.parse_args()
    print(json.dumps([analyze(json.loads(p.read_text(encoding="utf-8"))) for p in args.files], indent=2))
