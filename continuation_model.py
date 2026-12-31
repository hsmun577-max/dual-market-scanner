"""Point-in-time KRX close-to-next-close continuation research; never emits orders.

Label: next regular session CLOSE is at least 10% above signal-day CLOSE.
Universe: common stocks; signal day >= +8%, price > KRW 1,000 and existing KR liquidity.
Daily-only. This model cannot answer an intraday decision before the signal close.
"""
import argparse
import json
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
from exchange_calendars import get_calendar

TZ = ZoneInfo("Asia/Seoul")
FEATURES = ("gain", "prior_5d", "prior_20d", "volume_log", "log_turnover",
            "close_location", "gap", "range_pct", "ma20_distance", "prior_volatility",
            "index_return", "index_5d", "locked_range", "kosdaq")
TARGET = 0.10
CANDIDATE_GAIN = 0.08
VOLUME_MIN = 3_700_000_000   # KR 20-day average turnover floor, 37억 (2026-12-31)
SCHEMA = "krx_next_close_continuation_v1"


def read_bars(path, *, equity=False):
    data = json.loads(Path(path).read_text())
    if equity and data.get("meta", {}).get("instrumentType") != "EQUITY":
        raise ValueError("Not an equity")
    quote = data["indicators"]["quote"][0]
    df = pd.DataFrame({k: quote[k] for k in ("open", "high", "low", "close", "volume")},
                      index=pd.to_datetime(data["timestamp"], unit="s", utc=True)
                      .tz_convert(TZ).tz_localize(None).normalize())
    return df.sort_index().loc[lambda x: ~x.index.duplicated(keep=False)].astype(float)


def build_examples(bars, benchmark, sessions, *, symbol, cutoff):
    """Missing exchange session remains missing; never use a later row as tomorrow."""
    sessions = sessions[sessions <= pd.Timestamp(cutoff)]
    data = bars.reindex(sessions)
    index_close = benchmark["close"].reindex(sessions)
    op, hi, lo, cl, v = (data[k] for k in ("open", "high", "low", "close", "volume"))
    prior = cl.shift()
    daily = cl / prior - 1
    amount = (cl * v).shift().rolling(20, min_periods=20).mean()
    vol_ref = v.shift().rolling(20, min_periods=20).mean()
    tomorrow = cl.shift(-1)
    tomorrow_high = hi.shift(-1)
    next_date = pd.Series(sessions, index=sessions).shift(-1)
    out = pd.DataFrame(dict(
        symbol=symbol, label_date=next_date, close=cl, gain=daily,
        prior_5d=prior / cl.shift(6) - 1, prior_20d=prior / cl.shift(21) - 1,
        volume_log=np.log(v.where(v > 0) / vol_ref.where(vol_ref > 0)),
        log_turnover=np.log(amount.where(amount > 0)),
        close_location=((cl - lo) / (hi - lo).where(hi > lo)).where(hi != lo, .5),
        locked_range=hi.eq(lo).astype(float), gap=op / prior - 1,
        range_pct=(hi - lo) / prior,
        ma20_distance=cl / prior.rolling(20, min_periods=20).mean() - 1,
        prior_volatility=daily.shift().rolling(20, min_periods=20).std(),
        index_return=index_close / index_close.shift() - 1,
        index_5d=index_close / index_close.shift(5) - 1,
        kosdaq=float(symbol.endswith(".KQ")),
        next_return=tomorrow / cl - 1, next_high_return=tomorrow_high / cl - 1,
    ), index=sessions)
    # Reject impossible or broken prints, and wild historical adjustment intervals.
    eligible = ((cl > 1000) & (amount >= VOLUME_MIN) & (cl * v >= VOLUME_MIN)
                & daily.between(CANDIDATE_GAIN - 1e-9, .305)
                & (lo > 0) & (hi >= cl) & (lo <= cl) & (hi >= op) & (lo <= op)
                & daily.shift().abs().rolling(20, min_periods=20).max().le(.305))
    out = out.loc[eligible].replace([np.inf, -np.inf], np.nan).dropna(subset=list(FEATURES)).copy()
    valid_next = out["next_return"].between(-.305, .305)
    out["label"] = np.where(valid_next, out["next_return"].ge(TARGET - 1e-9).astype(float), np.nan)
    out["touched"] = np.where(valid_next & out["next_high_return"].between(-.305, .305),
                              out["next_high_return"].ge(TARGET - 1e-9).astype(float), np.nan)
    return out


def _sigmoid(a):
    return 1 / (1 + np.exp(-np.clip(a, -35, 35)))


def _fit(x, y, l2=4.0):
    x = np.column_stack((np.ones(len(x)), x))
    w = np.zeros(x.shape[1])
    rate = np.clip(y.mean(), 1e-4, 1-1e-4)
    w[0] = np.log(rate/(1-rate))
    reg = np.eye(len(w)) * l2
    reg[0, 0] = 0
    for _ in range(40):
        p = _sigmoid(x @ w)
        h = x.T @ (x * (p * (1-p))[:, None]) + reg + 1e-8 * np.eye(len(w))
        step = np.linalg.solve(h, x.T @ (y-p) - reg @ w)
        # A rare-event sample must not diverge on a large Newton step.
        step /= max(1, np.linalg.norm(step) / 2)
        w += step
        if np.max(np.abs(step)) < 1e-7:
            break
    return w


def _predict_logit(x, weights):
    return weights[0] + x @ weights[1:]


def _measure(y, probability, base):
    order = np.argsort(-probability, kind="stable")
    ranking = y[order]
    # Close ties together so row order cannot improve average precision.
    sorted_p = probability[order]
    end = np.r_[np.flatnonzero(sorted_p[:-1] != sorted_p[1:]), len(y)-1]
    tp = ranking.cumsum()[end]
    increments = np.diff(np.r_[0, tp])
    ap = np.sum(increments * tp / (end + 1)) / max(1, np.sum(y))
    count = max(1, (len(y) + 9) // 10)
    top = probability >= sorted_p[count-1]
    bins = [{"count": int(mask.sum()), "predicted": float(probability[mask].mean()),
             "observed": float(y[mask].mean())}
            for ids in np.array_split(order, min(len(y), 5))
            if (mask := np.isin(np.arange(len(y)), ids)).any()]
    return {"rows": len(y), "positives": int(y.sum()), "base_rate": float(y.mean()),
            "constant_calibration_rate": float(base),
            "brier": float(np.mean((y-probability)**2)),
            "constant_brier": float(np.mean((y-base)**2)),
            "average_precision": float(ap), "top_decile_precision": float(y[top].mean()),
            "top_decile_sample": int(top.sum()), "bins": bins}



def _brier_improvement_interval(y, probability, base, days):
    """Five-session block bootstrap of the Brier improvement on the holdout."""
    groups = pd.Series((y-base)**2-(y-probability)**2, index=days).groupby(level=0)
    totals = groups.sum().to_numpy()
    counts = groups.size().to_numpy()
    block_count = (len(totals)+4)//5
    blocks = (np.random.default_rng(163).integers(0, len(totals), (600, block_count, 1))
              + np.arange(5)) % len(totals)
    estimated = totals[blocks].sum(axis=(1,2)) / counts[blocks].sum(axis=(1,2))
    return [float(v) for v in np.quantile(estimated, [.025,.975])]

def fit_validate(rows):
    labeled = rows.loc[rows["label"].notna()].sort_index()
    dates = labeled.index.unique()
    if len(dates) < 90:
        return {"status": "insufficient_history", "labeled_rows": len(labeled)}
    cal_begin, test_begin = dates[int(.60*len(dates))], dates[int(.80*len(dates))]
    # Embargo by actual label date, not by the count of rows.
    train = labeled.loc[(labeled.index < cal_begin) & (labeled["label_date"] < cal_begin)]
    cal = labeled.loc[(labeled.index >= cal_begin) & (labeled.index < test_begin)
                      & (labeled["label_date"] < test_begin)]
    test = labeled.loc[labeled.index >= test_begin]
    def stats(q):
        return {"rows": len(q), "positives": int(q["label"].sum()),
                "first": str(q.index.min().date()), "last": str(q.index.max().date())}
    sizes = {k:stats(q) for k,q in (("train",train),("calibration",cal),("holdout",test))}
    meta = {"schema": SCHEMA, "partitions": sizes, "labeled_rows": len(labeled),
            "feature_names": list(FEATURES)}
    if any(len(q) < n or min(q["label"].sum(), len(q)-q["label"].sum()) < p
           for q,n,p in ((train,200,25),(cal,100,15),(test,150,20))):
        return dict(meta, status="insufficient_events")
    raw = train.loc[:, FEATURES].to_numpy()
    mu, sigma = raw.mean(axis=0), np.maximum(raw.std(axis=0), 1e-9)
    x = lambda q: np.clip((q.loc[:, FEATURES].to_numpy()-mu)/sigma, -5, 5)
    y = lambda q: q["label"].to_numpy()
    weights = _fit(x(train), y(train))
    calibration = _fit(_predict_logit(x(cal), weights).reshape(-1,1), y(cal), l2=2.0)
    p = _sigmoid(calibration[0] + calibration[1] * _predict_logit(x(test), weights))
    metrics = _measure(y(test), p, y(cal).mean())
    above_ten = test["gain"].to_numpy() >= .10 - 1e-9
    ten = test.loc[above_ten]
    cal_ten = cal.loc[cal["gain"] >= .10 - 1e-9, "label"]
    ten_base = cal_ten.mean() if len(cal_ten) else y(cal).mean()
    ten_metrics = _measure(y(test)[above_ten], p[above_ten], ten_base) if len(ten) else {}
    metrics["bootstrap_brier_improvement_95pct"] = _brier_improvement_interval(
        y(test), p, y(cal).mean(), test.index)
    sds = test.loc[test["symbol"] == "018260.KS"]
    gate = (calibration[1] > 0 and metrics["brier"] < metrics["constant_brier"]
            and metrics["average_precision"] > metrics["base_rate"]
            and metrics["top_decile_precision"] > metrics["base_rate"])
    return dict(meta, status="shadow_pass" if gate else "failed_validation",
                holdout=metrics, holdout_current_gain_at_least_10=ten_metrics,
                sds_holdout=[{"day": str(i.date()), "gain": r.gain, "next_close_return": r.next_return,
                              "touched_10": None if pd.isna(r.touched) else bool(r.touched)}
                             for i,r in sds.tail(8).iterrows()],
                parameters={"mean":mu.tolist(), "scale":sigma.tolist(), "weights":weights.tolist(),
                            "calibration":calibration.tolist()},
                probability_display=False, actionable=False)


def assess_close(model, example, *, session):
    """Shadow-only score; reject a stale row, old model, or unvalidated model."""
    if model.get("schema") != SCHEMA or model.get("status") != "shadow_pass":
        return None
    session = pd.Timestamp(session).normalize()
    held_out = pd.Timestamp(model["partitions"]["holdout"]["last"])
    if (example.name != session or session <= held_out or session-held_out > pd.Timedelta(days=45)):
        return None
    x = example.loc[list(FEATURES)].to_numpy(dtype=float)
    if not np.isfinite(x).all():
        return None
    p = model["parameters"]
    logit = _predict_logit(np.clip((x-np.array(p["mean"]))/p["scale"],-5,5),np.array(p["weights"]))
    return {"score": float(_sigmoid(p["calibration"][0]+p["calibration"][1]*logit)),
            "stage": "close_shadow_only", "probability_display": False, "actionable": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--cutoff", required=True, help="Last verified completed KRX date, YYYY-MM-DD")
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--context-report", type=Path, help="Optional scanner latest.json for non-chart evidence")
    parser.add_argument("--context-symbol", help="KR listing symbol, e.g. 018260.KS")
    parser.add_argument("--context-at", help="Timezone-aware time the source report was available")
    args = parser.parse_args()
    if any((args.context_report, args.context_symbol, args.context_at)) and not all(
            (args.context_report, args.context_symbol, args.context_at)):
        parser.error("--context-report, --context-symbol and --context-at must be supplied together")
    roster = json.loads((args.directory/"roster.json").read_text())
    benchmarks = {suffix: read_bars(args.directory/(ticker+".json"))
                  for suffix,ticker in ((".KS","^KS11"),(".KQ","^KQ11"))}
    start = min(b.index.min() for b in benchmarks.values())
    sessions = get_calendar("XKRX").sessions_in_range(start, args.cutoff).tz_localize(None)
    examples = []
    failures = []
    for ticker in sorted(roster):
        if not ticker.endswith((".KS",".KQ")):
            continue
        try:
            bars = read_bars(args.directory/(ticker+".json"), equity=True)
        except (OSError,ValueError,KeyError,TypeError):
            failures.append(ticker)
            continue
        examples.append(build_examples(bars, benchmarks[ticker[-3:]], sessions,
                                       symbol=ticker, cutoff=args.cutoff))
    if not examples:
        raise SystemExit("No usable common-stock histories")
    report = fit_validate(pd.concat(examples))
    report.update(cutoff=args.cutoff, downloaded=len(examples), unavailable=len(failures),
                  source="Yahoo Finance KRX daily OHLCV and benchmark; supplied roster",
                  limitations=["Current roster can introduce survivorship bias",
                               "Daily close, not intraday 8% decision or live fills",
                               "No point-in-time corporate filings, themes, or order book in training",
                               "Price prediction task, not strategy P&L"])
    if args.context_report:
        from continuation_context import collect_context, localized_day
        from datetime import datetime
        stamp = datetime.fromisoformat(args.context_at.replace("Z", "+00:00"))
        if stamp.utcoffset() is None or localized_day(stamp, "KR").isoformat() < args.cutoff:
            parser.error("Context time must have a timezone and cannot predate the model cutoff")
        scan = json.loads(args.context_report.read_text(encoding="utf-8-sig"))
        generated = datetime.fromisoformat(scan["generated_at"].replace("Z", "+00:00"))
        if generated.utcoffset() is None or generated > stamp:
            parser.error("Context report is later than context time")
        row = next((r for r in scan.get("results", ()) if r.get("symbol") == args.context_symbol
                    and r.get("market") == "KR"), None)
        report["context_review"] = (collect_context(
            row, stamp, args.cutoff, regime=scan.get("asset_regime"),
            snapshots=scan.get("theme_sectors") or (),
            consensus=(row.get("company_forecast") or {}).get("analyst_consensus"))
            if row else {"status": "symbol_missing", "actionable": False})
    args.output.write_text(json.dumps(report,indent=2,ensure_ascii=False,allow_nan=False)+"\n")


if __name__ == "__main__":
    main()
