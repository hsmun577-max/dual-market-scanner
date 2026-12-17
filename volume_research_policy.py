"""Strategy-specific hypotheses, for research only; never imported by live routing."""
from decimal import Decimal

# The ranges are bounds to test, not buy floors. Pullback and resumption are
# different observation stages and must not share a threshold.
HYPOTHESES = {
    "accumulation": ("0.8", "1.2"),
    "bottom_reversal": ("1.1", "1.5"),
    "trend_reversal": ("1.2", "1.5"),
    "sector_rotation": ("1.2", "1.5"),
    "early_breakout": ("1.4", "1.8"),
    "strong_catalyst": ("1.5", "2.5"),
    "first_pullback": ("0.5", "1.0"),
    "pullback_resumption": ("1.2", "1.6"),
}

STRATEGIES_WITHOUT_PRIOR_RANGE = (
    "post_crash_rebound", "prebreak_compression", "surge_continuation", "closing_entry",
)


def grid(low, high):
    bounds = tuple(int(Decimal(x) * 10) for x in (low, high))
    return [f"{Decimal(x) / 10:.1f}" for x in range(bounds[0], bounds[1] + 1)]


def manifest():
    common = dict(no_volume_control=True, operating_rules_changed=False,
                  selection_basis="cost_adjusted_walk_forward_and_untouched_holdout",
                  fallback_when_unproven="existing_operating_rules")
    return {
        **common,
        "research_only": True,
        "global_grid": grid("0.5", "3.0"),
        "upper_tail": ">=3.0",
        "strategies": {
            **{key: {"hypothesis_low": values[0], "hypothesis_high": values[1],
                      "priority_grid": grid(*values),
                      "direction": "quiet_consolidation" if key == "first_pullback" else "measure_not_assume"}
               for key, values in HYPOTHESES.items()},
            **{key: {"priority_grid": [], "direction": "measure_not_assume"}
               for key in STRATEGIES_WITHOUT_PRIOR_RANGE},
        },
    }
