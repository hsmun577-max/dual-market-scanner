"""Read-only before/after coverage on the same archived completed session."""
import argparse
from datetime import date
from pathlib import Path
import json


def main(source, target):
    import scanner
    from kis_daily_recovery import recover
    baseline = json.loads(source.read_text(encoding="utf-8-sig"))
    expected = baseline["price_freshness"]["US"]["expected_session"]
    if target.isoformat() != expected:
        raise ValueError("Archive US as-of date does not match the requested session")
    scanner.load_universe(("US",))
    stale = [r for r in baseline["results"] if r["market"] == "US"
             and r["indicators"].get("data_date") != expected
             and r["symbol"] in scanner.US_DAILY_ROUTES]
    stale.sort(key=lambda r:(-(r["indicators"].get("average_turnover_20d") or 0),r["symbol"]))
    # Sample only; do not infer the restoration rate for untested listings.
    sample = stale[:12]
    frames, measured = recover(sample, [], scanner.US_DAILY_ROUTES, target)
    result = dict(target_session=expected,
                  sampled=len(sample), archive_sample_current=0, kis_sample_current=len(frames),
                  archive_full_market_fresh=baseline["price_freshness"]["US"]["fresh"],
                  archive_attempted=baseline["market_summary"]["US"]["attempted"],
                  quality=measured, no_signals=True, no_telegram=True, no_profit_inference=True)
    print(json.dumps(result))
    Path("kis-daily-coverage-probe.json").write_text(json.dumps(result,indent=2)+"\n",encoding="utf-8")


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("source",type=Path)
    p.add_argument("session",type=date.fromisoformat)
    a=p.parse_args()
    main(a.source,a.session)
