"""Recovery for delayed Korean benchmarks without using a partial/future session."""
from datetime import date
from math import isfinite

import pandas as pd
import requests

SYMBOLS = {"^KS11": "KOSPI", "^KQ11": "KOSDAQ"}


def naver_closes(symbol, through, *, request=requests.get):
    columns = ["Open", "High", "Low", "Close", "Volume"]
    fields = ("openPrice", "highPrice", "lowPrice", "closePrice")
    try:
        response = request(
            f"https://m.stock.naver.com/api/index/{SYMBOLS[symbol]}/price",
            params={"pageSize": 60, "page": 1}, timeout=(3, 5))
        response.raise_for_status()
        payload = response.json()
        rows = {}
        for bar in payload:
            try:
                day = date.fromisoformat(bar["localTradedAt"])
                values = [float(str(bar[key]).replace(",", "")) for key in fields]
                if day <= through and all(isfinite(v) and v > 0 for v in values):
                    rows[pd.Timestamp(day)] = [*values, 0]
            except (KeyError, TypeError, ValueError):
                continue
        return pd.DataFrame.from_dict(rows, orient="index", columns=columns).sort_index()
    except (requests.RequestException, KeyError, TypeError, ValueError):
        return pd.DataFrame(columns=columns)


def recover(primary, symbol, through):
    """Use the independently published series only if it truly fills a newer close."""
    if symbol not in SYMBOLS:
        return primary, "yahoo"
    primary = primary if primary is not None else pd.DataFrame()
    dates = pd.DatetimeIndex(primary.get("Close", pd.Series(dtype=float)).dropna().index).date
    latest = max((day for day in dates if day <= through), default=None)
    if latest == through:
        return primary, "yahoo"
    recovery = naver_closes(symbol, through)
    if len(recovery) < 20 or (latest and recovery.index[-1].date() <= latest):
        return primary, "yahoo"
    if primary.empty:
        return recovery, "naver"
    # Use one source per date, so a benchmark can recover a missed session without
    # losing the older primary-source history used for MA/relative return.
    older = primary.copy()
    older.index = pd.DatetimeIndex(pd.DatetimeIndex(older.index).date)
    recovery = pd.concat([older, recovery]).sort_index(kind="stable")
    return recovery.loc[~recovery.index.duplicated(keep="last")], "naver"
