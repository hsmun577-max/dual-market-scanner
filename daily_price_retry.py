"""Bounded missing/stale day-bar retry using the provider's secondary chart host."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd
import requests

ROOT = "https://query2.finance.yahoo.com/v8/finance/chart"
MAX_RETRY = 120
ZONE = {"KR": "Asia/Seoul", "US": "America/New_York"}


def load(symbol, market, *, request=requests.get):
    try:
        response = request(f"{ROOT}/{symbol}", params={"range": "1y", "interval": "1d", "includePrePost": "false"},
                           headers={"User-Agent": "Mozilla/5.0"}, timeout=(3, 5))
        response.raise_for_status()
        row = response.json()["chart"]["result"][0]
        if row["meta"]["symbol"] != symbol or row["meta"]["dataGranularity"] != "1d":
            return None
        stamp = [datetime.fromtimestamp(value, ZoneInfo(ZONE[market])).date() for value in row["timestamp"]]
        indicators = row["indicators"]
        frame = pd.DataFrame({k.title(): v for k, v in indicators["quote"][0].items()},
                             index=pd.DatetimeIndex(stamp), dtype=float)
        scale = pd.Series(indicators["adjclose"][0]["adjclose"], index=frame.index, dtype=float) / frame["Close"]
        for name in ("Open", "High", "Low", "Close"):
            frame[name] = frame[name] * scale
        return frame
    except (requests.RequestException, AttributeError, KeyError, IndexError, TypeError, ValueError, OverflowError):
        return None


def choose(stale, failed, day, *, limit=MAX_RETRY, prior=None):
    """Give both failure kinds chances, and rotate large groups between trading dates."""
    def rotate(items):
        pool = sorted(set(items))
        if not pool:
            return []
        offset = (day.toordinal() * 127) % len(pool)
        return pool[offset:] + pool[:offset]

    targets = set(stale) | set(failed)
    priority = sorted(targets & (prior or {}).keys(), key=lambda s: (-prior[s], s))[:limit // 2]
    remaining = limit - len(priority)
    old, empty = rotate(set(stale) - set(priority)), rotate(set(failed) - set(priority))
    reserve = min(len(empty), remaining // 2)
    take_old = min(len(old), remaining - reserve)
    return priority + old[:take_old] + empty[:remaining - take_old]


def batch(symbols, market):
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda symbol: load(symbol, market), symbols))
    return {symbol: frame for symbol, frame in zip(symbols, results) if frame is not None}
