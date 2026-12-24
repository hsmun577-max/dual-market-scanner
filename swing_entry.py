"""Independent, opt-in Korean swing entry paths. Not a return predictor or order API."""
from datetime import datetime, time, timedelta
from math import isfinite
from statistics import median
from zoneinfo import ZoneInfo
import json
import re

from candidate_selection import MIN_AVERAGE_TURNOVER, liquidity_rejection_reason
from prebreak_watch import COST_RATE, RISK_BUDGET_KRW, NOTIONAL_LIMIT_KRW, net_reward_risk
from tradable_signal import floor_order_price, round_trigger
from surge_continuation import above_gain_cap

KST = ZoneInfo("Asia/Seoul")
LABELS = {"fundamental": "실적·재료 지속", "rotation": "순환매 돌파 전", "rebound": "급락 뒤 회복", "demand": "가격 압축·매수세 확인"}
SLOTS = set(range(5))


def number(v):
    return float(v) if isinstance(v, (float, int)) and not isinstance(v, bool) and isfinite(v) else None


def stamp(v):
    try:
        t = datetime.fromisoformat(v)
        return t if t.utcoffset() is not None else None
    except (TypeError, ValueError):
        return None


def positive(v):
    return (number(v) or 0) > 0


def in_session(venue, at):
    if at.utcoffset() is None:
        return False
    t = at.astimezone(KST).time()
    if venue == "NXT":
        return time(8) <= t < time(8, 50)
    return venue == "KRX" and time(9) <= t < time(15, 30)


def daily_structure(bars):
    """Completed daily base; separate from the strict legacy 20-day breakout watch."""
    if len(bars)<15 or any(len(b)!=4 or not all(map(positive,b))
                    or not b[2]<=min(b[0],b[3])<=max(b[0],b[3])<=b[1] for b in bars):
        return {}
    older,base=bars[:-5],bars[-5:]
    prior_ranges=[max(b[1] for b in older[i:i+5])-min(b[2] for b in older[i:i+5])
                  for i in range(len(older)-4)]
    width=max(b[1] for b in base)-min(b[2] for b in base)
    checks=(0<width<=median(prior_ranges)*.9,
            min(b[2] for b in base[-2:])>=min(b[2] for b in base[:3]),
            base[-1][3]>median(b[3] for b in base))
    # Actual compression is mandatory; stabilization can appear as higher lows or stronger closes.
    if not checks[0] or not (checks[1] or checks[2]):
        return {}
    tops=sorted(b[1] for b in older if b[1]>max(x[1] for x in base))
    return dict(kind="compression",pivot=tops[0],support=min(b[2] for b in base[-2:])) if tops else {}


def liquid(instrument, values):
    # No proxy from yesterday's price×volume is allowed to replace the actual 20-day average.
    average=number(values.get("average_turnover_20d"))
    return (average is not None and average>=MIN_AVERAGE_TURNOVER["KR"] and
            not liquidity_rejection_reason(dict(instrument,indicators=values),"KR"))


def universe(path, session, at):
    """Read the full dated archive for discovery, not just prior buy plans."""
    from research_asset import is_fund
    from theme_sectors import theme_membership
    from thematic_evidence import valid
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    membership = theme_membership("KR", valid((report.get("business_theme_links") or {}).get("verified"), at))
    universe = {}
    for r in report.get("results", ()):
        s, v = r.get("symbol", ""), r.get("indicators") or {}
        if (r.get("market") != "KR" or not re.fullmatch(r"[0-9]{6}\.K[QS]", s)
                or is_fund(r) or r.get("nonchart_risk") or v.get("data_date") != session
                or not liquid(r,v)):
            continue
        aligned_days = number(v.get("ma5_above_ma20_days"))
        rising = v.get("obv_rising") is True and positive(v.get("relative_strength"))
        base = v.get("swing_base") or v.get("prebreak_watch") or {}
        crossing_base = (base.get("kind") == "compression" and v.get("ma20_cross_up") is True
                         and positive(v.get("relative_strength")))
        transition = ((rising or crossing_base) and not v.get("overheated") and not v.get("breakdown")
                      and (v.get("ma20_cross_up") is True
                           or (aligned_days is not None and 1 <= aligned_days <= 3)))
        universe[s[:6]] = dict(symbol=s, name=r.get("name") or s, price=v["price"],
                              themes=sorted(set(membership.get(s, ()))),
                              setup=base,
                              rebound=v.get("rebound") is True,
                              transition=transition, rising=rising,
                              quiet=number(v.get("volume_ratio")) is not None and v["volume_ratio"] < 1.2,
                              relative_strength=number(v.get("relative_strength")) or 0,
                              extended=bool(v.get("overheated") or v.get("breakdown")),
                              catalyst=bool(r.get("issuer_catalyst_watch")),
                              turnover=v.get("average_turnover_20d") or 0,
                              return_1d=number(v.get("return_1d")),
                              market_return_1d=number(v.get("market_return_1d")),
                              volume_ratio=number(v.get("volume_ratio")),
                              aligned_market=v.get("market_ma20_date")==session and v.get("market_lag_sessions")==0,
                              checked_at=r.get("data_checked_at"))
    generated = stamp(report.get("generated_at"))
    if generated and generated <= at:
        point_in_time = {code:row for code,row in universe.items()
                         if (checked := stamp(row.get("checked_at"))) is not None and checked <= at}
        for code, evidence in peer_lead_lag(point_in_time).items():
            universe[code]["peer_lead_lag"] = evidence
    return universe


def peer_lead_lag(pool):
    """Paper-inspired peer underreaction hypothesis (daily, observation only).

    Chordia & Swaminathan (2000), JF 55:913-935: liquid portfolios led
    lower-volume portfolios at daily/weekly horizons. These are theme
    peers, not proven customer/supplier ties or a calibrated return model.
    """
    groups = {}
    for code,row in pool.items():
        if (not row.get("aligned_market") or not positive(row.get("turnover"))
                or number(row.get("return_1d")) is None or number(row.get("market_return_1d")) is None
                or not positive(row.get("volume_ratio"))):
            continue
        for name in row.get("themes", ()):
            groups.setdefault(name, {})[code] = row
    observations = {}
    for name,members in groups.items():
        if len(members) < 4:
            continue
        # Stable turnover rank, rather than choosing tomorrow's winner.
        rank = sorted(members,key=lambda code:(-members[code]["turnover"],code))
        leaders = rank[:max(2,len(rank)//3)]
        excess = lambda row: row["return_1d"]-row["market_return_1d"]
        excesses=[excess(members[code]) for code in leaders]
        leader_excess = median(excesses)
        if leader_excess <= 0 or sum(x>0 for x in excesses)*3 < len(leaders)*2:
            continue
        strict_leaders=all(excess(members[code])>0 and members[code]["volume_ratio"]>1 for code in leaders)
        for code in rank[len(leaders):]:
            row=members[code]
            if (row.get("extended") or not (row.get("setup") or row.get("transition"))
                    or excess(row)>=leader_excess):
                continue
            evidence=dict(theme=name,leaders=leaders,leader_excess=leader_excess,
                          relative_gap=leader_excess-excess(row),volume_ratio=row["volume_ratio"],
                          status="research_only",member_count=len(members),
                          strict_volume=bool(strict_leaders and row["volume_ratio"]<1))
            if (code not in observations or
                    (evidence["strict_volume"], evidence["relative_gap"]) >
                    (observations[code]["strict_volume"], observations[code]["relative_gap"])):
                observations[code]=evidence
    return observations


def additions(pool, existing, capacity=18):
    """Use spare slots only; add missing independent peers before a solo name."""
    selected = list(dict.fromkeys(existing))
    incoming = []
    group = {}
    for s, row in pool.items():
        for theme in row["themes"]:
            group.setdefault(theme, set()).add(s)
    rank = lambda s: (-pool[s]["turnover"], s)
    ideas = sorted((s for s, row in pool.items() if not row.get("extended") and (row["catalyst"] or row["setup"] or row.get("rebound") or row.get("transition"))),
                   key=lambda s: (s not in selected, not pool[s]["catalyst"], *rank(s)))
    for s in ideas:
        if len(selected) >= capacity:
            break
        if s not in selected:
            incoming.append(s)
            selected.append(s)
        for theme in pool[s]["themes"]:
            if len(group[theme]) < 3:
                continue
            peers = group[theme] - {s}
            shortage = max(0, 2-len(peers.intersection(selected)))
            for peer in sorted(peers-set(selected), key=rank)[:min(shortage,capacity-len(selected))]:
                selected.append(peer)
                incoming.append(peer)
            break
    return incoming


def discovery_routes(row):
    """Explain all prospective routes without assuming an executable entry."""
    if row.get("extended"):
        return []
    return [name for name, qualifies in (
        ("catalyst", row.get("catalyst")),
        ("quiet_compression", row.get("quiet") and row.get("rising")
         and (row.get("setup") or {}).get("kind") == "compression"),
        ("transition", row.get("transition")),
        ("rebound", row.get("rebound")),
        ("peer_lead_lag", row.get("peer_lead_lag")),
        ("daily_structure", row.get("setup")),
    ) if qualifies]


def discovery_audit(pool, assigned):
    """Retain candidates beyond the stream cap so unassigned never means rejected."""
    assigned = set(assigned)
    return {code: dict(name=row.get("name", code), routes=routes,
                       status="assigned" if code in assigned else "not_assigned",
                       peer_lead_lag=row.get("peer_lead_lag"))
            for code, row in sorted(pool.items())
            if (routes := discovery_routes(row))}


def reserve_candidates(pool, existing, protected=(), *, reserve=3, wave=0):
    """Reserve separate discovery routes within the existing cap; never qualify a buy."""
    selected = list(dict.fromkeys(existing))
    protected = set(protected)
    available = [s for s in reversed(selected) if s not in protected]
    capacity = min(reserve, len(available))
    eligible = {s:r for s,r in pool.items() if s not in selected and not r.get("extended")
                and (r["catalyst"] or r["setup"] or r.get("rebound") or r.get("transition"))}
    ranked = sorted(eligible, key=lambda s: (not pool[s]["catalyst"], not bool(pool[s]["setup"]),
                     -pool[s]["turnover"], s))
    new = []
    def lane(predicate):
        rows = sorted((s for s,r in eligible.items() if predicate(r) and s not in new),
                      key=lambda s: (-pool[s].get("relative_strength", 0), -pool[s]["turnover"], s))
        if rows and len(new) < capacity:
            new.append(rows[wave % len(rows)])
    # A daily catalyst retains priority; reserve independent discovery so absolute
    # turnover cannot crowd out a quiet base or an early trend recovery every window.
    lane(lambda r: r["catalyst"])
    discovery_lanes = ["quiet_compression", "transition", "rebound"]
    for name in discovery_lanes[wave % 3:] + discovery_lanes[:wave % 3]:
        lane(lambda r: name in discovery_routes(r))
    new.extend([s for s in ranked if s not in new][:max(0, capacity-len(new))])
    remove = set(available[:len(new)])
    return [s for s in selected if s not in remove] + new, new


def tape_ok(tape, at=None, *, require_cash=True):
    keys = ("open", "high", "low", "close", "volume") + (("trade_value",) if require_cash else ())
    if set(tape) != SLOTS:
        return False
    for b in tape.values():
        if (not all(positive(b.get(k)) for k in keys)
                or not b["low"] <= min(b["open"], b["close"]) <= max(b["open"], b["close"]) <= b["high"]):
            return False
        if at is not None:
            last = b.get("last")
            last = last if isinstance(last, datetime) else stamp(last)
            if not last or last.utcoffset() is None or not at-timedelta(minutes=26) <= last < at:
                return False
    return True


def rotation(symbol, pool, tapes, baselines, at):
    """Same cohort and venue; sampled turnover share, not actual fund transfers."""
    theme_map = pool.get(symbol, {}).get("themes", ())
    cohort = {s: b for s, b in tapes.items() if s != symbol and s in pool
              and tape_ok(b, at) and positive(baselines.get(s))}
    for theme in theme_map:
        peers = [s for s in cohort if theme in pool[s]["themes"]]
        control = [s for s in cohort if s not in peers]
        if len(peers) < 2 or len(control) < 2:
            continue
        pct = lambda s: cohort[s][4]["close"]/cohort[s][0]["open"]-1
        if (sum(pct(s)>0 for s in peers)*3 < len(peers)*2
                or median(map(pct, peers)) <= max(0, median(map(pct, control)))
                or median((cohort[s][2]["volume"]+cohort[s][3]["volume"])/(2*baselines[s]) for s in peers) < 1.2):
            continue
        sums = lambda ids, slots: sum(cohort[s][i]["trade_value"] for s in ids for i in slots)
        early = sums(peers, (0,1))/sums(cohort, (0,1))
        recent = sums(peers, (2,3))/sums(cohort, (2,3))
        if recent >= early*1.15:
            return dict(theme=theme, peers=sorted(peers), controls=len(control),
                        initial_share=round(early,4), recent_share=round(recent,4))
    return {}


# The request scheduler and final evaluation must use the same volume policy.
PATH_VOLUME = {"fundamental": 1.8, "rotation": 1.8, "rebound": 2.5, "demand": 2.5}
PILOT_VOLUME = {"rotation": ("sector_rotation", 1.2), "rebound": ("bottom_reversal", 1.1)}


def path_volume(path, ratio, pilot_enabled):
    from volume_alert_pilot import in_band
    original = PATH_VOLUME[path]
    trial = PILOT_VOLUME.get(path)
    pilot = bool(pilot_enabled and trial and ratio is not None and ratio < original
                 and in_band(trial[0], ratio))
    return trial[1] if pilot else original, pilot


def book_request_candidates(symbols, pool, companies, tapes, baselines, instruments,
                            venue, previous, *, volume_pilot=False, limit=4):
    """Qualified *requests*, not buys. Reserve one slot for an otherwise blocked pilot."""
    from exit_policy import classify_asset
    from volume_alert_pilot import verified_stock
    ranked, pilots, audit = [], [], {}
    for code in symbols:
        row, company = pool.get(code), companies.get(code)
        tape, base = tapes.get(code, {}), baselines.get(code)
        if not row or not company:
            audit[code] = "company_or_setup_not_available"
            continue
        if not tape_ok(tape, require_cash=False) or not positive(base):
            audit[code] = "tape_or_volume_reference_missing"
            continue
        ratio = (tape[2]["volume"] + tape[3]["volume"]) / (2 * base)
        pilot = volume_pilot and verified_stock(venue, classify_asset(instruments[code])[0],
                                                company, previous)
        values = company.get("price_indicators") or {}
        setup = values.get("swing_base") or values.get("prebreak_watch") or row.get("setup") or {}
        possible = ["fundamental"] if row.get("catalyst") else []
        if setup.get("kind") == "compression":
            possible += ["rotation", "demand"]
        if (row.get("rebound") or values.get("swing_reclaim_watch")
                or (values.get("prebreak_watch") or {}).get("kind") == "rebound"
                or (positive(values.get("price")) and positive(values.get("ma20"))
                    and values["price"] < values["ma20"])):
            possible.append("rebound")
        # Retain the old >=1.8 request coverage even if setup changed during refresh.
        paths = [path for path in possible if ratio >= path_volume(path, ratio, pilot)[0]]
        pilot_only = ratio < 1.8 and bool(paths)
        if ratio < 1.8 and not pilot_only:
            audit[code] = "below_applicable_request_volume"
            continue
        rank = (not row.get("catalyst"), -ratio, code)
        ranked.append(rank)
        if pilot_only:
            pilots.append(rank)
        audit[code] = "request_budget_wait"
    ranked.sort()
    selected = ranked[:limit]
    if pilots and limit > 0 and not any(r in pilots for r in selected):
        selected = sorted([*selected[:limit-1], min(pilots)])
    codes = [r[-1] for r in selected]
    for code in codes:
        audit[code] = "requested"
    return codes, audit


def assess(symbol, instrument, company, levels, tape, book, baseline, at, previous,
           venue, *, supported, peer=None, max_spread=.5, max_age=10, volume_pilot=False):
    """Return independent diagnostics plus a ready plan only after all gates pass."""
    from catalyst_track import confirmed_catalyst, entry_gate
    from strategy_router import route_strategies, allows
    from exit_policy import classify_asset
    v = company.get("price_indicators") or {}
    setup = v.get("swing_base") or v.get("prebreak_watch") or {}
    recovery = v.get("swing_reclaim_watch") or {}
    result = {"paths": {}, "peer": peer or {}}
    flags = result["gates"] = {
        "session": in_session(venue, at),
        "daily": v.get("data_date") == previous and v.get("market_lag_sessions") == 0
                 and v.get("history_continuity_ok") is not False
                 and v.get("benchmark_continuity_ok") is not False,
        "liquidity": classify_asset(instrument)[0] == "stock" and
                    liquid(instrument,v),
        "risk": supported and company.get("filing_status") == "checked" and not company.get("nonchart_risk")
                and not v.get("breakdown") and not v.get("overheated"),
        "complete_trades": tape_ok(tape, at, require_cash=False),
        "volume_reference": positive(baseline),
    }
    route = route_strategies(dict(instrument, indicators=v,
                 strategy_market_context=company.get("strategy_market_context") or {},
                 nonchart_risk=company.get("nonchart_risk")), at)
    flags["market"] = route["market_regime"] not in {"stress", "unknown"}
    result["market_route"] = {key: route[key] for key in ("market_regime", "reasons", "caveats", "inputs")}
    qtime = stamp((book or {}).get("event_time"))
    ask, bid = ((book or {}).get(k) for k in ("ask","bid"))
    spread = (ask-bid) if positive(ask) and positive(bid) else None
    flags["book"] = (spread is not None and spread > 0 and
                    200*spread/(ask+bid) <= max_spread and qtime is not None
                    and timedelta(0) <= at-qtime <= timedelta(seconds=max_age)
                    and book.get("venue") == venue and book.get("normal") is True
                    and positive(book.get("ask_size")) and positive(book.get("bid_size")))
    ratio = (tape[2]["volume"]+tape[3]["volume"])/(2*baseline) if flags["complete_trades"] and flags["volume_reference"] else None
    result["same_slot_volume"] = ratio
    result["optional"] = {"trade_value": tape_ok(tape, at),
                         "issuer_material": "not_required_for_rotation_or_rebound",
                         "consensus": "not_required_without_consensus_claim"}
    event = confirmed_catalyst(company, at, "KR") or {}
    seen = stamp(event.get("observed_at"))
    fundamental = (event.get("kind") in {"earnings_surprise","confirmed_contract"} and
                   event.get("eligible") is True and seen is not None and
                   at-timedelta(hours=72) <= seen <= at)
    compressed = setup.get("kind") == "compression" and positive(v.get("relative_strength"))
    # Without a reassuring headline, independently confirmed relative strength plus a
    # stabilized daily base and unusually strong execution tape may establish a trend.
    standalone = (compressed and ratio is not None and ratio >= 2.5 and
                  route["market_regime"]=="risk_on" and
                  (number(v.get("relative_strength")) or 0)>=.03 and v.get("obv_rising") is True)
    rationale = {
        "fundamental": event.get("summary") or "확인된 기업 실적·계약",
        "rotation": f"{(peer or {}).get('theme','업종')} 독립 동종주 동반 강세·거래대금 비중 확대",
        "rebound": "일봉 회복·저점 지지와 동시간 거래 증가",
        "demand": "일봉 압축·지수 대비 강세와 동시간 거래 증가",
    }
    reversal = (v.get("prebreak_watch") or {}).get("kind") == "rebound" or bool(recovery) or (
        all(positive(v.get(k)) for k in ("price","ma20","low")) and
        v["price"] < v["ma20"] and v["low"] < v["price"] and v.get("obv_rising") is True
        and (number(v.get("relative_strength")) or 0) > 0)
    lens = {"fundamental": (fundamental, "earnings_catalyst" if event.get("kind")=="earnings_surprise" else "event_catalyst"),
            "rotation": (bool(peer) and compressed, "trend"),
            "rebound": (reversal, "bottom_rebound"), "demand": (standalone,"trend")}
    if volume_pilot:
        from volume_alert_pilot import verified_stock
        volume_pilot = verified_stock(venue, classify_asset(instrument)[0], company, previous)
    for path, (eligible, strategy) in lens.items():
        original = PATH_VOLUME[path]
        minimum, pilot = path_volume(path, ratio, volume_pilot)
        checks = {"setup": eligible, "market_route": allows(route,strategy),
                  "volume": ratio is not None and ratio >= minimum}
        result["paths"][path] = checks
        if not all(flags.values()) or not all(checks.values()):
            continue
        last = tape[4]["close"]
        support = min(tape[3]["low"],tape[4]["low"])
        anchor = v["price"]
        major = setup.get("pivot") if positive(setup.get("pivot")) else None
        highs = sorted(x for x in levels if positive(x) and x > max(ask, last))
        ceiling = major if major else (highs[0] if highs else None)
        checks["price"] = (
            positive(ceiling) and max(ask, last, tape[4]["high"]) < ceiling
            and support < bid <= ask <= last * 1.005 and bid >= max(anchor,tape[0]["open"])
            and tape[4]["close"] > tape[3]["close"] and not above_gain_cap(ask,anchor)
            and (path != "rebound" or
                 min(tape[0]["low"],tape[1]["low"]) < support and
                 (not positive(v.get("low")) or min(b["low"] for b in tape.values()) >= v["low"])))
        if path=="fundamental":
            checks["price"] = checks["price"] and entry_gate(bid,tape[0]["open"],ratio)["allowed"]
        if not checks["price"]:
            continue
        target = floor_order_price(min(ceiling, ask*1.07))
        stop = round_trigger(max(ask*.97, support*.998))
        score = net_reward_risk(ask,stop-spread,target-spread,COST_RATE)
        checks["reward"] = stop < support and score is not None and score >= 2.
        if not checks["reward"]:
            continue
        unit = ask-stop+spread+ask*COST_RATE
        shares = min(int(RISK_BUDGET_KRW//unit),int(NOTIONAL_LIMIT_KRW//(ask*(1+COST_RATE))),
                     int(book["ask_size"]),int(book["bid_size"]))
        checks["size"] = shares > 0
        if shares:
            checks["plan"] = dict(evidence=path, entry=ask, exit_stop=stop, target=target,
                                  volume_ratio=ratio, actual_reward_risk=score, shares=shares,
                                  book_at=book["event_time"], route=strategy, rationale=rationale[path])
            if pilot:
                checks["plan"]["volume_alert_experiment"] = dict(route=path, floor=minimum, baseline_floor=original)
    return result


def sampled_themes(pool, tapes, baselines, at, venue):
    """Today's observed KIS cohort only; not a whole market/sector claim."""
    by = {}
    whole = {s:b for s,b in tapes.items() if s in pool and tape_ok(b,at)}
    for s, b in whole.items():
        for t in pool[s]["themes"]:
            by.setdefault(t,{})[s]=b
    rows=[]
    futures=[]
    for t, names in by.items():
        if len(names)<2:
            continue
        returns=[(b[4]["close"]/pool[s]["price"]-1)*100 for s,b in names.items()]
        up=sum(r>0 for r in returns)
        if median(returns)>0 and up>len(names)/2:
            rows.append(dict(name=t, return_pct=median(returns),up=up,total=len(names),
                             turnover=sum(sum(k["trade_value"] for k in b.values()) for b in names.values())))
        for s in names:
            read=rotation(s,pool,tapes,baselines,at)
            if read.get("theme")==t:
                futures.append(dict(name=t,peers=len(read["peers"]),**{
                    "change": (read["recent_share"]/read["initial_share"]-1)*100
                    if read["initial_share"]>0 else 0}))
                break
    rows.sort(key=lambda r:(-r["turnover"],r["name"]))
    futures.sort(key=lambda r:(-r["change"],r["name"]))
    return dict(market="KR",venue=venue,intraday=True,data_date=at.astimezone(KST).date().isoformat(),
                checked_at=at.isoformat(), sample_size=len(whole),rows=rows,futures=futures)
