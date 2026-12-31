# Reward/risk comparison, 2026-12-31 (KST)

The owner's existing policy stays unchanged: single stock -3%, listed fund -2%,
base take profit +6% plus existing surge/trailing logic, liquidity floor KRW 4bn,
and existing executable quote and order-book checks. The main entry policy still
uses net 1.42:1; structural starter/recovery rules retain their separate 2:1 gate.
No new live strategy is activated. These are separate entry-stage thresholds,
not probabilities. A two-outcome break-even hit rate ignores partial exits,
time exits, gaps and trailing outcomes; it is not an estimated win rate.

## Why not remove the gate or enforce 2:1 everywhere?

At 0.30% costs, a fixed +6% / -3% stock setup has maximum net payoff 1.727:1;
at 0.60% costs it has 1.500:1. The 2:1 requirement cannot pass at either cost
unless the stop or exit model is actually different. The diagnostic preserves
this distinction rather than manufacturing a target. A lower ratio can be
profitable with sufficiently strong win/loss distributions, but deleting a
gate is not evidence of a profitable strategy.

Earlier read-only domestic research (332 sessions, Aug 2025–Dec 2026; 1,645
modeled entries; chronological split, final six months held out) used daily
OHLC proxies, actual prior resistance, 5 sessions, stock -3% stop, 0.60%
round-trip costs, gap-aware stops and stop-first same-bar tie handling:

| Net payoff minimum | Final holdout n | Win rate | Mean net return |
|---|---:|---:|---:|
| positive net upside only |433|34.87%|-0.792%|
| 1:1 |320|29.06%|-0.908%|
| 1.42:1 |241|29.05%|-0.766%|
| 2:1 |146|28.77%|-0.514%|

All negative. No threshold shown is validated for production. The 2:1 versus
positive-upside-only difference was inconclusive (95% interval -0.334 to
+0.948 percentage points). Actual fills, US/ETF generalization, verified
intraday order books, and strategy-specific out-of-sample profitability remain
unverified. Do not infer probabilities from these values.

## Operational improvement

* Preserve independent diagnostic comparison at 1, 1.42 and 2 on each
  freshness-validated preopen candidate. Record baseline decision and strategy
  separately; none of these flags may promote a candidate.
* Calculate completed-daily local extrema with a confirmed bar on each side.
  Do not extrapolate resistance or confuse a model scenario with a verified
  near-term target. Compute theoretical cost-adjusted ceilings, distinct from
  approved entry plans, and compare against support/resistance.
* On-demand Telegram replies explain missing ranges with the actual gate,
  separately labelled forecast scenario, structural levels and theoretical cap.
  A price study is not a buy, and stale/incomplete analysis does not produce a
  fresh range. Live reward rejections preserve the actual ask/spread diagnostic.
* Dec 30 archived US preopen re-evaluation (two retained archives, 62 rows,
  31 per archive): before/after decisions and plans identical in every row.
  42 freshness-validated diagnostics (21 per archive), only two distinct
  names rejected by reward gate (PRCH and SMA); archived rows predate the
  new daily-extrema field, so archived structural range is unverified.
  PRCH ratio 1.0135, SMA 0.8752. Not a profitability validation or a claim
  that actual first-session quotes would have filled.
