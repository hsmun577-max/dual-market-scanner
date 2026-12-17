"""Bounded EDGAR metadata fallback; a filing timestamp is not a positive signal."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock
from datetime import datetime, timezone
import re
from time import monotonic, sleep
from urllib.parse import urlsplit

import requests

from after_close_watch import eligible, exact_time
from candidate_selection import average_turnover
from sec_financials import COMPANY_TICKERS_URL, user_agent

SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
LIMIT = 12
DISPLAY_LIMIT = 4
REVIEW_FORMS = frozenset({"8-K", "8-K/A", "6-K", "6-K/A", "10-Q", "10-K", "20-F"})
ADVERSE_ITEMS = frozenset({"1.03", "2.04", "3.01", "4.02"})
SEC_PATH = re.compile(r"/Archives/edgar/data/(\d{1,10})/\d{18}/[\w.-]+")
ACCESSION = re.compile(r"\d{10}-\d{2}-\d{6}")
DOCUMENT = re.compile(r"[\w-]+(?:\.[\w-]+)+", re.ASCII)


def key(ticker):
    return str(ticker or "").strip().upper().replace(".", "-")


def source_cik(row):
    """A prior link is a hint only; later verify the issuer/ticker in EDGAR itself."""
    company = row.get("company_analysis") or {}
    found = set()
    for item in company.get("filings") or ():
        if str(item.get("source") or "").upper() not in {"SEC", "SEC EDGAR"}:
            continue
        try:
            url = urlsplit(item.get("url") or "")
            match = SEC_PATH.fullmatch(url.path)
            if (url.scheme == "https" and url.netloc in {"www.sec.gov", "sec.gov"}
                    and match and int(match[1]) > 0):
                found.add(int(match[1]))
        except ValueError:
            continue
    return next(iter(found)) if len(found) == 1 else None


def directory(doc):
    index = {}
    for row in doc.values():
        if not isinstance(row, dict):
            continue
        ticker = key(row.get("ticker"))
        cik = row.get("cik_str")
        if ticker and type(cik) is int and 0 < cik < 10**10:
            index[ticker] = cik if ticker not in index or index[ticker] == cik else None
    if not index:
        raise ValueError("Empty ticker directory")
    return index


def filing_reviews(doc, row, cik, close, observed, target, *, cutoff=None):
    tickers = doc.get("tickers")
    if (not isinstance(tickers, list) or key(row["symbol"]) not in {key(t) for t in tickers}
            or str(doc.get("cik", "")).lstrip("0") != str(cik)):
        raise ValueError("EDGAR issuer identity does not match symbol")
    recent = doc["filings"]["recent"]
    cols = [recent[k] for k in ("form", "acceptanceDateTime", "accessionNumber", "primaryDocument", "items")]
    if any(not isinstance(c, list) for c in cols) or len({len(c) for c in cols}) != 1:
        raise ValueError("Misaligned EDGAR filing arrays")
    found = {}
    for form, raw_time, accession, filename, items in zip(*cols, strict=True):
        if (form not in REVIEW_FORMS or not isinstance(accession, str) or not ACCESSION.fullmatch(accession)
                or not isinstance(filename, str) or not DOCUMENT.fullmatch(filename)):
            continue
        stamp = exact_time(raw_time)
        if stamp is None or not close < stamp <= min(observed, cutoff or observed):
            continue
        codes = sorted({c.strip() for c in str(items or "").split(",") if re.fullmatch(r"\d\.\d{2}", c.strip())})
        found.setdefault(accession, {
            "symbol": row["symbol"], "name": row.get("name") or row["symbol"],
            "market": "US", "form": form, "items": codes,
            "accepted_at": stamp.isoformat(), "observed_at": observed.isoformat(),
            "target_session": target, "adverse_item": bool(ADVERSE_ITEMS.intersection(codes)),
            "status": "official_filing_review", "buy_eligible": False,
            "url": f"https://www.sec.gov/Archives/edgar/data/{cik}/{accession.replace('-', '')}/{filename}",
        })
    return list(found.values())


def collect(rows, previous, close, cutoff, target, *, session=requests, budget=11., clock=monotonic,
            wait=sleep, utcnow=lambda: datetime.now(timezone.utc)):
    """Check only a dynamic turnover-ranked sample; never infer full coverage."""
    audit = Counter()
    eligible_rows = sorted((r for r in rows if r.get("market") == "US" and eligible(r, "US", previous)),
                           key=lambda row: (-average_turnover(row["indicators"]), row["symbol"]))
    unique = {}
    for row in eligible_rows:
        unique.setdefault(row["symbol"], row)
    ranked = list(unique.values())[:LIMIT]
    audit.update(eligible=len(eligible_rows), planned=len(ranked))
    by_symbol, mapping, found = {}, {}, []
    deadline = clock() + budget
    last_request = -1e6
    stopped = Event()
    gate = Lock()

    def request(url):
        nonlocal last_request
        with gate:
            gap = max(0., .55 - (clock() - last_request))
            if stopped.is_set() or deadline - clock() <= gap + .25:
                return None, "access_stopped" if stopped.is_set() else "budget_exhausted"
            if gap:
                wait(gap)
            if stopped.is_set():
                return None, "access_stopped"
            last_request = clock()
            timeout = min(2.75, deadline - last_request)
        try:
            out = session.get(url, headers={"User-Agent": user_agent()}, allow_redirects=False,
                              timeout=timeout)
            if out.status_code in {403, 429}:
                stopped.set()
            if out.status_code != 200:
                return None, f"http_{out.status_code}"
            return out.json(), "ok"
        except requests.Timeout:
            return None, "timeout"
        except (TypeError, ValueError):
            return None, "invalid_json"
        except requests.RequestException:
            return None, "transport_error"

    hints = {r["symbol"]: source_cik(r) for r in ranked}
    directory_status = "not_needed"

    def check(job):
        row, cik = job
        doc, status = request(SUBMISSIONS_URL.format(cik=cik))
        records = []
        if status == "ok":
            try:
                records = filing_reviews(doc, row, cik, close, utcnow(), target, cutoff=cutoff)
            except (AttributeError, KeyError, TypeError, ValueError):
                status = "invalid_or_mismatched_submission"
        return row["symbol"], status, records

    def run(jobs):
        if not jobs:
            return
        # Check one at a time first; a denied endpoint must not fan out.
        results = [check(jobs[0])]
        if len(jobs) > 1:
            with ThreadPoolExecutor(max_workers=3) as workers:
                results.extend(workers.map(check, jobs[1:]))
        for symbol, status, records in results:
            by_symbol[symbol] = status
            if status == "ok":
                audit["checked"] += 1
                found.extend(records)

    # Verified prior URLs can survive the directory outage. The original
    # ticker is still rechecked against the official submission response.
    run([(r, hints[r["symbol"]]) for r in ranked if hints[r["symbol"]]])
    unknown = [r for r in ranked if hints[r["symbol"]] is None]
    if unknown:
        doc, directory_status = request(COMPANY_TICKERS_URL)
        if directory_status == "ok":
            try:
                mapping = directory(doc)
            except (TypeError, ValueError, AttributeError):
                directory_status = "invalid_directory"
        jobs = []
        for row in unknown:
            if (cik := mapping.get(key(row["symbol"]))) is not None:
                jobs.append((row, cik))
            else:
                by_symbol[row["symbol"]] = "cik_unverified"
        run(jobs)
    ordered = sorted(found, key=lambda r: (exact_time(r["accepted_at"]), r["symbol"]), reverse=True)
    return {"scope": "bounded_dynamic_turnover_sample", "complete_market_coverage": False,
            "eligible": audit["eligible"], "planned": audit["planned"], "checked": audit["checked"],
            "directory_status": directory_status, "counts": dict(Counter(by_symbol.values())),
            "filings_found": len(found), "records": ordered[:DISPLAY_LIMIT]}


def lines(report, market=None):
    rows = (report.get("sec_overnight_watch") or {}).get("records") or ()
    if not rows or market not in {None, "US"}:
        return []
    return ["미국 장후 SEC 공시 · 재료 방향 미판정 (매수 아님)", *(
        f"• {r['name']} ({r['symbol']}) · {r['form']} · " +
        ("위험 항목 포함" if r["adverse_item"] else "공시 내용 확인 대상") for r in rows)]
