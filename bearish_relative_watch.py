"""KRX downside-regime, pre-breakout observation. Never returns a buy or an order."""
from collections import Counter
from datetime import datetime,timedelta
from statistics import median


from industry_flow import number as provider_number
from rest_fallback import _get, fresh_quote
from swing_entry import in_session, positive, tape_ok

INDEX = {".KS":"0001",".KQ":"1001"}
MIN_DAY_DROP = -.5
MIN_INDEX_EXCESS = .5
MIN_PEER_EXCESS = .2
MIN_VOLUME = 1.2
MAX_SPREAD = .5


def benchmark(payload, opens):
    """Exact first and last completed 1-min bars of the same first-20-minute window."""
    meta = payload.get("output1") or {}
    if not isinstance(meta,dict):
        return {}
    prior = provider_number(meta.get("prdy_nmix"))
    end = opens+timedelta(minutes=19)
    stamps = {opens.strftime("%H%M%S"):"first",end.strftime("%H%M%S"):"last"}
    points = {}
    for row in payload.get("output2") or ():
        if not isinstance(row,dict) or str(row.get("stck_bsop_date")) != opens.strftime("%Y%m%d"):
            continue
        key = stamps.get(str(row.get("stck_cntg_hour")))
        if key:
            price = provider_number(row.get("bstp_nmix_oprc" if key=="first" else "bstp_nmix_prpr"))
            if not positive(price) or (key in points and points[key] != price):
                return {}
            points[key] = price
    if not positive(prior) or len(points) != 2:
        return {}
    return dict(window=opens.isoformat(), move_pct=(points["last"]/points["first"]-1)*100,
                day_pct=(points["last"]/prior-1)*100)


def read_index(client, code, opens):
    return benchmark(_get(client,"/uapi/domestic-stock/v1/quotations/inquire-time-indexchartprice",
        "FHKUP03500200",dict(FID_COND_MRKT_DIV_CODE="U",FID_ETC_CLS_CODE="1",
          FID_INPUT_ISCD=code,FID_INPUT_HOUR_1="60",FID_PW_DATA_INCU_YN="N"),timeout=3),opens)


def tape_in_window(tape, opens, at):
    if not tape_ok(tape,at):
        return False
    return all(isinstance(b["last"],datetime) and
               opens+timedelta(minutes=5*i) <= b["last"] < opens+timedelta(minutes=5*(i+1)) <= at
               for i,b in tape.items())


def assess(pool, tapes, quotes, baseline, indices, opens, at, *, risk=()):
    """Only compare independently sampled peers with complete simultaneous KIS tapes."""
    if not in_session("KRX",at) or at < opens+timedelta(minutes=25):
        return dict(rows={},counts={},outcomes={})
    covered = {c:t for c,t in tapes.items() if c in pool and tape_in_window(t,opens,at)}
    moves = {c:(t[3]["close"]/t[0]["open"]-1)*100 for c,t in covered.items()}
    rows, outcomes = {}, {}
    for code, item in pool.items():
        setup = item.get("setup") or {}
        support,pivot = setup.get("support"),setup.get("pivot")
        if code in risk or not (positive(support) and positive(pivot) and support < pivot):
            continue
        idx = INDEX.get(item["symbol"][-3:])
        b = indices.get(idx) or {}
        if b.get("window") != opens.isoformat():
            outcomes[code]="index_unverified"
            continue
        if b["day_pct"] > MIN_DAY_DROP:
            outcomes[code]="index_not_weak"
            continue
        if code not in covered or not positive(baseline.get(code)):
            outcomes[code]="tape_or_same_clock_volume_unverified"
            continue
        tape=covered[code]
        if moves[code]-b["move_pct"] < MIN_INDEX_EXCESS:
            outcomes[code]="index_excess_not_met"
            continue
        theme_checks = []
        for theme in item.get("themes",()):
            peers = [k for k in moves if k != code and k not in risk and theme in pool[k].get("themes",())]
            if len(peers) >= 2:
                theme_checks.append((len(peers),theme,median(moves[k] for k in peers)))
        if not theme_checks:
            outcomes[code]="independent_peers_unverified"
            continue
        # Fix the peer set by coverage, not by picking the most favorable theme.
        count,theme,peer_move = sorted(theme_checks,key=lambda x:(-x[0],x[1]))[0]
        if moves[code]-peer_move < MIN_PEER_EXCESS:
            outcomes[code]="peer_excess_not_met"
            continue
        if (min(tape[i]["low"] for i in (2,3,4)) < support or
                max(t["high"] for t in tape.values()) >= pivot or tape[4]["close"] <= tape[3]["close"]):
            outcomes[code]="support_or_prebreak_not_confirmed"
            continue
        ratio = (tape[2]["volume"]+tape[3]["volume"])/(2*baseline[code])
        if ratio < MIN_VOLUME:
            outcomes[code]="below_1_2"
            continue
        old,new = tape[1].get("kis_execution"),tape[3].get("kis_execution")
        if not old or not new or any(a>b for a,b in zip(old,new)):
            outcomes[code]="execution_flow_unverified"
            continue
        buy,sell = (b-a for a,b in zip(old,new))
        if buy <= sell:
            outcomes[code]="buy_flow_not_confirmed"
            continue
        q = quotes.get(code) or {}
        if not (fresh_quote(q,at) and 0 < support <= q["bid"] < q["ask"] < pivot
                and q["spread_pct"] <= MAX_SPREAD):
            outcomes[code]="fresh_book_or_price_unverified"
            continue
        outcomes[code]="observe"
        rows[code]=dict(name=item["name"],theme=theme,peer_count=count,index=idx,
                        index_day_pct=round(b["day_pct"],2),index_excess=round(moves[code]-b["move_pct"],2),
                        peer_excess=round(moves[code]-peer_move,2),volume_ratio=round(ratio,2),
                        buy_share=round(buy/(buy+sell),3),support=support,pivot=pivot)
    return dict(rows=dict(sorted(rows.items(),key=lambda kv:(-kv[1]["index_excess"],kv[0]))),
                counts=dict(Counter(outcomes.values())),outcomes=outcomes)


def evidence(row):
    return (f"하락장 돌파 전 · 지수 대비 +{row['index_excess']:.2f}%p · "
            f"{row['theme']} 동종 {row['peer_count']}개 대비 +{row['peer_excess']:.2f}%p · "
            f"동시간 거래량 {row['volume_ratio']:.2f}배 · 매수 체결 우위")
