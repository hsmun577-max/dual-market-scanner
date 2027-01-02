"""Bounded US overflow observation on the existing production socket.

Existing two-feed entry/exit collectors remain untouched. Two spare trade-only
subscriptions can rotate after acknowledged removal; independent REST books are
requested only for actually observed trades. Partial histories are NOT buy inputs.
"""
from datetime import datetime, timedelta
import asyncio
import json

from kis_feed_probe import FEEDS, subscription
from live_quote import NY, session_state
from us_market_watch import LIMIT, screen
from us_premarket_books import verified

TRADE = next(k for k,v in FEEDS["US"].items() if v == "trade")
MAX_FEEDS = 38  # Two of the 40 official-sample slots remain unused.
MAX_OVERFLOW = 2
INTERVAL = timedelta(minutes=5)
MAX_AGE = timedelta(seconds=60)
ACK_TIMEOUT = timedelta(seconds=12)


def phase(at):
    state = session_state("US",at)
    return "premarket" if state == "preopen" and at.astimezone(NY).hour >= 4 else state


def choose(rows, previous, core, seen, limit=MAX_OVERFLOW):
    """Prefer rising demand since the previous same-phase snapshot, then fresh names.

    Never trade from the rank snapshot. Coverage/order changes can create new ranks
    without new demand, so new names are labeled separately, not acceleration.
    """
    old = {r.code:r for r in previous}
    core = {s[4:] for s in core}
    eligible = [r for r in screen(rows) if r.symbol not in core and r.gain > 0
                and r.amount >= 100_000 and r.spread_pct is not None and 0 <= r.spread_pct <= .5]
    def priority(r):
        p = old.get(r.code)
        stronger = bool(p and r.gain > p.gain and r.volume > p.volume and r.amount > p.amount)
        return (r.code in seen, not stronger, r.code in old,
                -(r.amount-p.amount if stronger else 0), -r.amount, r.code)
    return [r.code for r in sorted(eligible,key=priority)[:limit]]


class Rotation:
    def __init__(self, core, opening_rows, opens, *, fetch, book, clock, window):
        self.core = tuple(core)
        self.capacity = max(0,min(MAX_OVERFLOW,MAX_FEEDS-2*len(set(core))))
        self.previous = opening_rows
        self.fetch, self.book, self.clock = fetch, book, clock
        self.window = window
        self.next_rank = opens + timedelta(minutes=2)
        self.current = {}
        self.desired = []
        self.seen = set()
        self.rank_task = self.book_task = None
        self.frozen = False
        self.rounds = []
        self.history = []
        self._phase = phase(opens)
        self.date = opens.astimezone(NY).date()

    def valid_phase(self, now):
        return (self._phase in {"premarket","open"} and phase(now)==self._phase
                and now.astimezone(NY).date()==self.date)

    def freeze(self, reason):
        self.frozen = True
        self.history.append({"at":self.clock().isoformat(),"status":reason})

    async def send(self, socket, approval, code, action, now):
        msg = subscription(approval,TRADE,code)
        msg["header"]["tr_type"] = "1" if action=="subscribe" else "2"
        # Reserve even the unacknowledged request; do not reuse a slot on timeout.
        if action=="subscribe":
            record = dict(code=code, requested_at=now.isoformat(), status="subscribe_pending",
                          trade_frames=0, book_status="not_requested")
            self.current[code] = record
            self.history.append(record)
        else:
            record = self.current[code]
            record.update(status="unsubscribe_pending")
        record["ack_deadline"] = (now+ACK_TIMEOUT).isoformat()
        await socket.send(json.dumps(msg))

    def ack(self, status, now):
        header, body = status.get("header") or {}, status.get("body") or {}
        code = header.get("tr_key")
        if header.get("tr_id") != TRADE or code not in self.current:
            return False
        record = self.current[code]
        msg = str(body.get("msg1","")).upper()
        if record["status"]=="subscribe_pending" and body.get("rt_cd")=="0" and msg.startswith("SUB"):
            record.update(status="active",ack_at=now.isoformat())
            self.seen.add(code)
        elif record["status"]=="unsubscribe_pending" and body.get("rt_cd")=="0" and msg.startswith("UNSUB"):
            record.update(status="removed",removed_at=now.isoformat())
            del self.current[code]
        else:
            self.freeze("ambiguous_or_refused_rotation_ack")
        return True

    def observe(self, item, now):
        code = item.get("symbol")
        # Bare ticker is accepted only when matched unambiguously to the subscribed lane.
        if code not in self.current and isinstance(code,str) and not code.startswith(("DNAS","DNYS","DAMS")):
            matches = [x for x in [*self.core,*self.current] if x[4:]==code]
            code = matches[0] if len(matches)==1 else code
        record = self.current.get(code)
        if record is None:
            return False
        try:
            event = datetime.fromisoformat(item["event_time"])
            ack = datetime.fromisoformat(record["ack_at"])
            if (record["status"]=="active" and item["kind"]=="trade"
                    and ack <= event <= now and now-event<=timedelta(seconds=10)
                    and self.valid_phase(now)):
                record["trade_frames"] += 1
                record["last_trade_at"] = event.isoformat()
        except (ValueError,TypeError,KeyError):
            pass
        return True

    async def tick(self, socket, approval, now, *, allow):
        if self.frozen or not self.capacity or not self.valid_phase(now):
            return
        for rec in self.current.values():
            if rec["status"] in {"subscribe_pending","unsubscribe_pending"} and now>=datetime.fromisoformat(rec["ack_deadline"]):
                self.freeze("rotation_ack_timeout")
                return
        if self.rank_task is not None and self.rank_task.done():
            try:
                rows, audit = self.rank_task.result()
                completed = datetime.fromisoformat(audit["completed_at"])
                if not (allow and self.valid_phase(completed) and timedelta(0)<=now-completed<=MAX_AGE):
                    raise ValueError("late rank")
                if audit.get("status") == "rate_limited":
                    self.freeze("optional_rank_rate_limited")
                    self.rank_task = None
                    return
                self.desired = choose(rows,self.previous,self.core,self.seen,self.capacity)
                # A partial provider result must not evict a valid observed stream.
                if not rows or any(not audit.get("venues",{}).get(v,{}).get("pages")
                                   for v in ("NAS","NYS","AMS")):
                    self.desired = list(self.current)
                else:
                    self.previous = rows
                self.rounds.append(dict(at=completed.isoformat(),ranked=len(rows),target=LIMIT,
                                        desired=list(self.desired),ranked_codes=[r.code for r in rows],
                                        venues=audit.get("venues",{})))
            except Exception as exc:
                self.rounds.append(dict(at=now.isoformat(),status=type(exc).__name__))
            self.rank_task = None
        if self.book_task is not None and self.book_task.done():
            code, task = self.book_task.result() if not self.book_task.cancelled() else (None,None)
            self.book_task = None
            if code in self.current and self.current[code]["status"]=="active":
                book, checked = task
                record = self.current[code]
                record["book_status"] = ("fresh_book_observed" if self.valid_phase(checked) and verified(book,code,checked)
                                      and (book or {}).get("exchange")==code[1:4] else "book_not_verified")
                record["book_checked_at"] = checked.isoformat()
                if record["book_status"]=="fresh_book_observed":
                    record["spread_within_half_percent"] = (book["ask"]-book["bid"])/book["ask"]<=.005
        if not allow:
            return
        # No concurrent mutation while any acknowledgement is outstanding.
        if not any(r["status"]!="active" for r in self.current.values()):
            for code in list(self.current):
                if code not in self.desired:
                    await self.send(socket,approval,code,"unsubscribe",now)
                    return
            for code in self.desired:
                if code not in self.current and len(self.current)<self.capacity:
                    await self.send(socket,approval,code,"subscribe",now)
                    return
        if now>=self.next_rank and self.rank_task is None and self.book_task is None:
            self.next_rank = now+INTERVAL
            self.rank_task = asyncio.create_task(asyncio.to_thread(self.fetch,now))
        if self.rank_task is None and self.book_task is None:
            for code, record in self.current.items():
                if record["status"]=="active" and record["book_status"]=="not_requested" and record.get("last_trade_at"):
                    last = datetime.fromisoformat(record["last_trade_at"])
                    if timedelta(0)<=now-last<=timedelta(seconds=10):
                        record["book_status"]="requested"
                        async def read(c):
                            try:
                                q = await asyncio.to_thread(self.book,c)
                            except Exception:
                                q = None
                            return c,(q,self.clock())
                        self.book_task = asyncio.create_task(read(code))
                        break

    def finish(self):
        for task in (self.rank_task,self.book_task):
            if task is not None and not task.done():
                task.cancel()
        return dict(window=self.window, observation_only=True, primary_symbols=len(self.core),
                    max_combined_feeds=2*len(set(self.core))+self.capacity,
                    overflow_capacity=self.capacity, rounds=self.rounds, observations=self.history,
                    actual_trade_symbols=sorted({r["code"] for r in self.history if r.get("trade_frames")}),
                    verified_book_symbols=sorted({r["code"] for r in self.history if r.get("book_status")=="fresh_book_observed"}),
                    frozen=self.frozen)
