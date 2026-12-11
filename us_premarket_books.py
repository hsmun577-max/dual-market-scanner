"""Point-in-time KIS US premarket order-book verification, with bounded retries."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests

from rest_fallback import US_EXCHANGES, fresh_quote

QUOTE_AGE = 10
SUPPORTED = frozenset({"US-early", "US-late"})


def event_time(book):
    try:
        return datetime.fromisoformat(book["event_time"])
    except (KeyError, ValueError, TypeError):
        return None


def verified(book, code, at, max_age=QUOTE_AGE):
    if not fresh_quote(book, at, max_age):
        return False
    try:
        venue = book.get("exchange") or code[1:4]
        return venue in US_EXCHANGES and venue == code[1:4] and 0 < book["bid"] <= book["ask"]
    except (TypeError, KeyError, IndexError):
        return False


def latest(stream, fallback, code, at):
    books = [b for b in (stream, fallback) if verified(b, code, at)]
    return max(books, key=event_time, default=None)


async def recover(symbols, deadline, read, stream, fallback, diag, eligible, now, *,
                  pause=asyncio.sleep, workers=2, interval=.8):
    """Keep up to two requests outstanding; rotate to unseen symbols before retrying."""
    ranks = {code: i for i, code in enumerate(dict.fromkeys(symbols))}
    pending = set()
    async def worker():
        while (at := now()) < deadline:
            targets = [code for code in ranks if code not in pending and eligible(code)
                       and not verified(stream.get(code),code,at,4)
                       and not verified(fallback.get(code),code,deadline)]
            targets = [code for code in targets if diag.get(code,{}).get("attempts",0) < 3]
            if not targets:
                await pause(min(interval,max(0,(deadline-at).total_seconds())))
                continue
            code = min(targets,key=lambda c:(diag.get(c,{}).get("attempts",0),ranks[c]))
            state = diag.setdefault(code,{"attempts":0})
            state["attempts"] += 1
            pending.add(code)
            try:
                q = await read(code)
                checked = now()
                if checked >= deadline:
                    state["last_result"] = "received_after_cutoff"
                elif verified(q,code,checked):
                    fallback[code] = latest(fallback.get(code),q,code,checked)
                    state["last_result"] = "fresh"
                else:
                    state["last_result"] = "stale_or_untimed_or_empty"
            except (requests.RequestException, ValueError, RuntimeError, TypeError, KeyError, OSError):
                state["last_result"] = "provider_unavailable"
            finally:
                pending.discard(code)
            at = now()
            if at < deadline:
                await pause(min(interval,(deadline-at).total_seconds()))
    await asyncio.gather(*(worker() for _ in range(workers)))


def live_probe():
    """Counts only; never export quote prices, raw payloads, credentials, or orders."""
    import json
    from pathlib import Path
    from live_quote import session_state
    from rest_fallback import _client, overseas_quote
    ny = ZoneInfo("America/New_York")
    now = datetime.now(ny)
    result = {"checked_at":now.isoformat(),"status":"outside_premarket","checked":0,"fresh":0}
    if session_state("US",now) == "preopen" and now.hour >= 4:
        try:
            client = _client()
        except (requests.RequestException,RuntimeError,ValueError,TypeError,KeyError,OSError):
            result["status"]="provider_unavailable"
        else:
            result["status"]="checked"
            for code in ("DNASQQQ","DNYSRBLX","DAMSSPY"):
                result["checked"] += 1
                try:
                    q=overseas_quote(client,code[4:],code[1:4])
                    result["fresh"] += int(verified(q,code,datetime.now(ny)))
                except (requests.RequestException,RuntimeError,ValueError,TypeError,KeyError,OSError):
                    continue
    Path("us-premarket-book-check.json").write_text(json.dumps(result)+"\n",encoding="utf-8")
    print("US_PREMARKET_BOOK_CHECK="+json.dumps(result),flush=True)


if __name__ == "__main__":
    live_probe()
