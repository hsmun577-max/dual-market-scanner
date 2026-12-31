"""Reproducible DAY-bar proxy; not an intraday/evidence/production-strategy backtest.

Input JSON maps ticker to sorted rows [YYYYMMDD, open, high, low, close, volume].
Include KOSPI and KOSDAQ benchmark keys. Today's partial bar must never be included.
"""
import argparse
from collections import defaultdict
import json
from statistics import mean

from prebreak_watch import daily_structure, net_reward_risk
from surge_continuation import above_gain_cap

CUT = "20260701"


def trade(rows, i, support, cap, cost):
    day = rows[i:i+3]
    if len(day) != 3:
        return None
    entry = day[0][1]
    # Model a predeclared next-open price bound; no favorable gap-down fill below support.
    if not support < entry <= cap:
        return None
    stop = max(support, entry*.97)
    # Give both arms the same take-profit rule and three-session horizon.
    target = entry * 1.06
    for _, opening, high, low, close, _ in day:
        if opening <= stop:
            return opening/entry-1-cost, True
        if opening >= target:
            return target/entry-1-cost, False
        if low <= stop:  # worst-case when both limits traded; no intrabar assumptions
            return stop/entry-1-cost, True
        if high >= target:
            return target/entry-1-cost, False
    return day[-1][4]/entry-1-cost, False


def replay(dataset, cost):
    arms = defaultdict(list)
    population = defaultdict(int)
    pre_reclaims = defaultdict(int)
    pre_reward_pass = defaultdict(int)
    n = 0
    for ticker, rows in dataset.items():
        if not ticker.endswith((".KS", ".KQ")) or len(rows) < 120:
            continue
        market = "KOSPI" if ticker.endswith(".KS") else "KOSDAQ"
        idx = {r[0]: r[4] for r in dataset.get(market,())}
        if not idx:
            continue
        n += 1
        next_setup = 21
        for i in range(21, len(rows)-8):
            if i < next_setup:
                continue
            setup_day = rows[i-1][0]
            if setup_day < "20250101":
                continue
            setup = daily_structure([r[1:] for r in rows[i-20:i]])
            if setup is None:
                continue
            prior = rows[i-21:i-1]
            # 40억: the study-period KR floor (2026-11); kept so the replayed population
            # stays reproducible after the live floor moved to 37억/37eok (2026-12-31).
            if mean(r[4]*r[5] for r in prior) < 4_000_000_000:
                continue
            if rows[i-1][4] <= 1_000 or not idx.get(setup_day) or not idx.get(prior[0][0]):
                continue
            if rows[i-1][4]/prior[0][4] <= idx[setup_day]/idx[prior[0][0]]:
                continue
            pivot, local, support = (setup[k] for k in ("pivot","local_trigger","support"))
            split = "later" if setup_day >= CUT else "earlier"
            population[split] += 1
            next_setup = i+8
            used = set()
            previous = rows[i-1][4]
            for j in range(i, i+4):
                _, opening, high, low, close, volume = rows[j]
                if low <= support:
                    break
                volume_ref = mean(r[5] for r in rows[j-20:j])
                if volume_ref <= 0:
                    continue
                if high >= pivot:
                    if close >= pivot and volume/volume_ref >= 1.8 and not above_gain_cap(close, previous):
                        # Gap at next open is allowed only within a 0.6% price band.
                        result = trade(rows, j+1, support, close*1.006, cost)
                        if result is not None and rows[j+1][1] >= pivot:
                            arms[(split,"breakout")].append(result)
                    break
                if ("pre" not in used and volume/volume_ref >= 1.8 and local < close < pivot
                        and not above_gain_cap(close, previous)):
                    used.add("pre")
                    pre_reclaims[split] += 1
                    entry = rows[j+1][1]
                    rr = net_reward_risk(entry, max(support,entry*.97), pivot, cost)
                    if rr is not None and rr >= 2 and local <= entry < pivot:
                        pre_reward_pass[split] += 1
                        result = trade(rows, j+1, support, close*1.006, cost)
                        if result is not None:
                            arms[(split,"pre")].append(result)
                previous = close
    return dict(symbols=n, setups=dict(population),
                daily_reclaims={k: pre_reclaims[k] for k in population},
                next_open_reward_pass={k: pre_reward_pass[k] for k in population}, outcomes={split:{
        arm: report(arms[(split,arm)]) for arm in ("pre","breakout")} for split in ("earlier","later")})


def report(results):
    n = len(results)
    return dict(n=n, mean_net_pct=round(100*mean(x for x,_ in results),3) if n else None,
                stopped=sum(stopped for _,stopped in results),
                wins=sum(x>0 for x,_ in results))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset")
    args = parser.parse_args()
    with open(args.dataset, encoding="utf-8") as f:
        data = json.load(f)
    print(json.dumps({str(cost): replay(data,cost) for cost in (.003,.006)}, indent=2))
