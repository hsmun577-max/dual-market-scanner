"""Positive issuer catalyst or verified theme peers plus matched KIS volume, observation only."""
from collections import Counter
from datetime import datetime, timedelta
import math

from catalyst_track import confirmed_catalyst
from swing_entry import stamp

MIN_RATIO = 1.2
LIMIT = 5


def positive(value):
    try:
        return not isinstance(value,bool) and math.isfinite(value) and value > 0
    except (TypeError, ValueError):
        return False


def bar_time(value):
    if isinstance(value,datetime):
        return value if value.utcoffset() is not None else None
    return stamp(value)


def assess(companies, tapes, history, at, *, start=None, peer_context=None):
    """Both decision slots must be completed, the baseline is the KIS 10-min average divided by two."""
    outcomes, rows = {}, {}
    for code, company in companies.items():
        if company.get("nonchart_risk"):
            outcomes[code] = "known_risk"
            continue
        catalyst = confirmed_catalyst(company,at,"KR")
        if not catalyst.get("eligible"):
            peer = (peer_context or {}).get(code) or {}
            independent = set(peer.get("peers") or ()) - {code}
            if not peer.get("theme") or len(independent) < 2:
                outcomes[code] = "catalyst_not_confirmed"
                continue
            catalyst = {"kind":"peer_theme", "summary":f"{peer['theme']} 동종 {len(independent)}종목 동반 강세"}
        bar = tapes.get(code) or {}
        samples = [bar.get(2),bar.get(3)]
        if (not all(isinstance(b,dict) and positive(b.get("volume")) for b in samples)
                or (start and not all((event := bar_time(b.get("last"))) is not None and
                    start+timedelta(minutes=5*i) <= event < start+timedelta(minutes=5*(i+1)) <= at
                    for i,b in zip((2,3),samples)))):
            outcomes[code] = "same_window_trades_unverified"
            continue
        ref = history.get(code)
        if not positive(ref):
            outcomes[code] = "same_clock_history_unverified"
            continue
        ratio = (samples[0]["volume"]+samples[1]["volume"])/(2*ref)
        if ratio < MIN_RATIO:
            outcomes[code] = "below_1_2"
            continue
        outcomes[code] = "observe"
        rows[code] = dict(name=company.get("name") or code, volume_ratio=round(ratio,3),
                          basis=catalyst["kind"], why=catalyst["summary"],
                          source=catalyst.get("source"), evidence_at=catalyst.get("observed_at"))
    return dict(rows=dict(sorted(rows.items(),key=lambda x:(-x[1]["volume_ratio"],x[0]))),
                counts=dict(Counter(outcomes.values())), outcomes=outcomes)


def lines(report, excluded=(), limit=LIMIT):
    report = report or {}
    rows = [(code,row) for code,row in (report.get("rows") or {}).items() if code not in excluded]
    output = [f"• {row['name']} ({code}) · 동시간 거래량 {row['volume_ratio']:.2f}배 · {row['why']}"
              for code,row in rows[:limit]]
    if output:
        output.insert(0,"상승 재료·거래량 1.2배 이상 · 매수 신호 아님")
        if len(rows)>limit:
            output.append(f"  외 {len(rows)-limit}종목")
    counts = report.get("counts") or {}
    missing = counts.get("same_window_trades_unverified",0)+counts.get("same_clock_history_unverified",0)
    if missing:
        output.append(f"상승 재료는 확인 · 동시간 거래량 재확인 {missing}종목")
    return output
