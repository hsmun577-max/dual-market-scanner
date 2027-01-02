"""Check three completed five-minute bars and notify Telegram."""

import argparse
import asyncio
import json
import math
import os
import re
from html import unescape
from time import sleep
from threading import Thread, Lock
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal, ROUND_DOWN
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
import yfinance as yf
from websockets.exceptions import WebSocketException

import asset_regime
from kis_feed_probe import FEEDS, FEED_URL, KST, connect, parse_records, request_approval, subscription
# One DART corporate-code download per run and day (see dart_company_codes).
_DART_CODE_CACHE = {}
from json_utils import dump, dumps
from signal_context import context_status
from company_forecast import build_company_forecast
from entry_policy import reward_check, score_floor
from delivery_policy import delivery_status
from event_impact_analysis import article_text, world_events, analyze_events, company_news_events
from candidate_selection import (INVERSE_BENCHMARKS, instrument_rejection_reason, is_inverse,
                                 market_headwind_reason, meets_price_floor, rank_market_candidates)
from theme_sectors import sector_section, theme_membership, theme_sector_snapshot
from telegram_text import ordered_report, rest_note, split_telegram_text, telegram_stock_payload
from market_labels import badge, title as market_title
from exit_policy import DEFAULT_EXIT_POLICY, classify_asset, exit_policy_for
from plan_rule import block_rule, shared_parts
import today_buy
import theme_watch
import us_market_watch
import us_premarket_volume
import surge_continuation
import issuer_surge_watch
import ignition_watch
import impulse_watch
import swing_reclaim
import swing_entry
import catalyst_volume_watch
import bearish_relative_watch
import recovery_entry
import prebreak_watch
import trigger_watch
from candidate_selection import liquidity_rejection_reason
from issuer_catalyst_discovery import FILING_SOURCE, opening_filing_watch

OBSERVATION_STATUSES = {
    FILING_SOURCE: "official_filing_observation_only",
    issuer_surge_watch.SOURCE: "issuer_surge_observation_only",
    ignition_watch.SOURCE: "early_momentum_observation_only",
    trigger_watch.LEAD_SOURCE: "early_trigger_observation_only",
    "supply_lead_quiet": "supply_lead_quiet_observation_only",
}
OBSERVATION_ONLY_SOURCES = frozenset(OBSERVATION_STATUSES)
# Today's news names are ordinary candidates: the standard entry gates, not the theme lane's.
NEWS_LEAD_SOURCE = "news_lead"
from tradable_signal import floor_order_price, support_stop_reason
from provider_retry import call as provider_call, isolate_yfinance_cache, transient
from scanner import (KR_SYMBOL_NAMES, MARKET_INDEX_SYMBOLS, US_SYMBOL_NAMES,
                     attach_inverse_regime, calculate_indicators, classify_signal, clean_prices,
                     completed_daily_prices, index_symbol_for, last_completed_session,
                     sector_flow_snapshot, yf_download)


# Common shares from the current watchlist. NXT subscription acceptance is checked per session.
SYMBOLS = tuple(symbol.split(".")[0] for symbol in list(KR_SYMBOL_NAMES)[:9])
# 마지막으로 읽은 KIS 장중 거래대금 순위(시장별). 테마 스냅샷의 동적 이슈 클러스터에
# 바스켓 밖 종목으로 넘긴다. 조회 실패면 비어 있고, 그때는 클러스터가 나오지 않는다.
INTRADAY_RANK_QUOTES = {}
OPEN_TIMES = {"NXT": time(8), "KRX": time(9), "US-early": time(4), "US-late": time(8, 20), "US-open": time(9, 30)}
# GitHub Actions 크론은 정시에 뜨지 않는다. 국내 장 수집(daily)은 2026-12-02 08:17, 12-03 09:26,
# 12-04 09:14처럼 개장 뒤 15~26분에 시작해 종전 허용(+14분)을 넘겨 사흘 연속 실패했고, 그날
# 신호를 통째로 잃었다. 늦게라도 그날 5분봉 수집을 시작하도록 국내 장은 35분까지 받아들이고,
# 늦은 시작은 다음 5분 경계(+40분)로 미뤄 완전한 봉부터 모은다. 미국 장은 장전 창이 따로 있어
# 종전 허용을 그대로 둔다.
LATE_START_GRACE_MINUTES = 35
MAX_COLLECTION_DELAY_MINUTES = 40
US_LATE_START_GRACE_MINUTES = 14
BAR_SECONDS = 300
DECISION_MINUTES = 25
OPENING_SLOTS = frozenset(range(DECISION_MINUTES // 5))
# Reopening the feed keeps the bars already collected, so a short disconnect is cheap.
RECONNECT_BACKOFF_SECONDS = (2, 5, 10, 20)
MAX_QUOTE_AGE = 10
MAX_SPREAD_PCT = 0.5
MIN_VOLUME_RATIO = 1.5
STANDARD_BREAKOUT_VOLUME_RATIO = 2.0
CATALYST_BREAKOUT_VOLUME_RATIO = 1.6
# Korean and US openings front-load volume. Measured on eight KRX large caps
# (2026-10~11, five-minute bars) the third opening bar traded at a median 0.50 of the
# first two bars' average, so a rule that asks the third bar to beat that average by
# 1.5x was satisfied on 0.8% of sessions. The signal bar is therefore judged against
# what the symbol usually trades in that same slot; when that history is too thin the
# measured opening share below is the reference instead.
OPENING_VOLUME_REFERENCE_SHARE = 0.5
VOLUME_BASELINE_SESSIONS = 5
MIN_VOLUME_BASELINE_SESSIONS = 3
MAX_BREAKOUT_EXTENSION = 0.005
# A local index bar up to this many calendar days behind the previous session is still
# the latest completed observation (weekends and a late ^KS11/^KQ11 publication).
MARKET_INDEX_MAX_LAG_DAYS = 5
# How old an intraday decision may be when its alert is sent, and the signals already
# delivered by this process.
INTRADAY_DECISION_GRACE = timedelta(minutes=10)
# A debt-to-equity ratio outside this band comes from a unit or statement-scope error.
MAX_PLAUSIBLE_DEBT_TO_EQUITY = 10.0
# The last day the checked BLS/Fed release list covers; past it, say the context is missing.
CHECKED_RELEASE_CALENDAR_THROUGH = "2026-12-30"
SENT_INTRADAY = set()


def intraday_delivery_status(market, now, decision_at, key=None):
    """Gate a decision-time alert: real session, fresh decision, no repeat.

    The preopen window in delivery_policy (ten minutes before an opening ±2 minutes)
    describes when a plan may go out. The intraday decision follows the opening window,
    so applying the preopen gate would suppress every intraday alert. This gate checks
    what actually matters for a decision: the exchange trades that day, the decision was
    not made in the future or long ago, and the same signal is not sent twice.
    """
    if now.utcoffset() is None or decision_at.utcoffset() is None:
        return False, "time_without_zone"
    overseas = str(market).startswith("US")
    zone = ZoneInfo("America/New_York") if overseas else KST
    local_decision, local_now = decision_at.astimezone(zone), now.astimezone(zone)
    if local_decision.date() != local_now.date():
        return False, "decision_from_another_session"
    import exchange_calendars
    calendar = exchange_calendars.get_calendar("XNYS" if overseas else "XKRX")
    if not calendar.is_session(local_decision.date().isoformat()):
        return False, "closed_session"
    age = now - decision_at
    if age < timedelta(0):
        return False, "before_decision"
    if age > INTRADAY_DECISION_GRACE:
        return False, "decision_expired"
    if key is not None and key in SENT_INTRADAY:
        return False, "duplicate_signal"
    return True, "within_intraday_decision_window"


def collection_window(market, scheduled, intraday_leaders=False):
    """(earliest, latest) accepted start around the scheduled collection window."""
    if market.startswith("US-"):
        lead, late = 230, US_LATE_START_GRACE_MINUTES
    else:
        lead, late = (170 if intraday_leaders else 100), LATE_START_GRACE_MINUTES
    return scheduled - timedelta(minutes=lead), scheduled + timedelta(minutes=late)



def record_us_open_status(state, at, scheduled, *, collection_at=None, window="US-open", **extra):
    """Audit the opening clock, without prices or broker credentials."""
    result = dict(status=state, checked_at=at.isoformat(), scheduled_open=scheduled.isoformat(),
                  session=scheduled.date().isoformat(), **extra)
    if collection_at is not None:
        result.update(collection_start=collection_at.isoformat(),
                      window='opening' if collection_at == scheduled else 'shifted',
                      decision_at=(collection_at+timedelta(minutes=DECISION_MINUTES)).isoformat())
    dump(Path(f"{window}-scan-status.json"), result)
    print(window.upper().replace("-", "_") + "_STATUS=" + json.dumps(result, ensure_ascii=False), flush=True)
    return result


def collection_open(scheduled, ready_at, late_minutes=MAX_COLLECTION_DELAY_MINUTES):
    """Keep the scheduled window or use the next complete five-minute boundary."""
    for minutes in range(0, late_minutes + 1, 5):
        start = scheduled + timedelta(minutes=minutes)
        if ready_at + timedelta(minutes=1) <= start:
            return start
    raise RuntimeError(f"개장 후 {late_minutes}분 이내에 완전한 5분봉 수집을 시작하지 못했습니다")


def requested_krx_window(now, session_open, session_close, *, market="KRX"):
    """Start a new regular-session decision window; never replay a missed opening."""
    if not session_open <= now < session_close:
        raise ValueError(f"{market} 정규장이 열려 있지 않습니다")
    opens = now.replace(minute=now.minute//5*5, second=0, microsecond=0) + timedelta(minutes=5)
    # Allow preparation to shift the first complete bar, but not beyond the session.
    if opens + timedelta(minutes=MAX_COLLECTION_DELAY_MINUTES + DECISION_MINUTES + 2) >= session_close:
        raise ValueError("정규장 마감 전 새 수집 창을 확보하지 못했습니다")
    return opens


def wait_for_connection_window(opens):
    connection_at = opens - timedelta(minutes=3)
    delay = (connection_at - datetime.now(opens.tzinfo)).total_seconds()
    if delay > 0:
        print(f"KIS 연결 예정: {connection_at.isoformat()}", flush=True)
        sleep(delay)
    if datetime.now(opens.tzinfo) >= opens:
        raise RuntimeError("시세 수집 시작 시각을 지나 첫 봉을 확보할 수 없습니다")


def breakout_v2(bars, quote, close_time, volume_baseline=None):
    """Volume confirmation and a capped entry above the broken resistance."""
    metrics = candidate_metrics(bars, quote, close_time, volume_baseline)
    if metrics is None or metrics[0] < 2.0:
        return None
    resistance = max(bars[0]["high"], bars[1]["high"])
    limit = resistance * (1 + MAX_BREAKOUT_EXTENSION)
    if not resistance < quote["ask"] <= limit or metrics[2] > limit:
        return None
    return limit


def protective_stop(bars, entry_limit, bid, overseas, stop_pct=0.02):
    """Place the stop below the completed breakout candle's low.

    ``stop_pct`` is the instrument's own fixed stop (a fund is stopped at −2%, a single
    stock at −3%): a support level further down than that is not a tighter stop, it is a
    different position, so it is refused.
    """
    support = Decimal(str(bars[2]["low"]))
    step = Decimal("0.01" if overseas else "1")
    stop = (support * Decimal("0.999")).quantize(step, rounding=ROUND_DOWN)
    if not Decimal(str(entry_limit)) * Decimal(str(1 - stop_pct)) <= stop < Decimal(str(bid)):
        return None
    return float(stop)


MARKET_INDICES = {
    "KR": ("^KS11", "^KQ11"),
    "US": ("^GSPC", "^IXIC", "^RUT"),
}
GLOBAL_MARKET_TICKERS = ("^STOXX50E", "^N225", "000001.SS", "^HSI",
                         "KRW=X", "DX-Y.NYB", "^TNX", "^VIX", "CL=F")
RISK_HEADLINE = re.compile(
    r"\b(tariffs?|export controls?|sanctions?|invasion|airstrikes?|"
    r"trading halt|recall|bankruptcy|guidance cut)\b|관세|수출\s*규제|제재|공습|거래정지|리콜|실적\s*하향",
    re.IGNORECASE,
)


def price_projection(bars, entry_limit, prior_highs, overseas):
    """Project the opening range and account for nearby prior-session highs."""
    if any("low" not in bars[slot] for slot in (0, 1)):
        return None
    ceiling = max(bars[slot]["high"] for slot in (0, 1))
    floor = min(bars[slot]["low"] for slot in (0, 1))
    if ceiling <= floor:
        return None
    projected = ceiling + (ceiling - floor)
    overhead = min((high for high in prior_highs if high > ceiling), default=None)
    decimals = 2 if overseas else 0
    if overhead is not None and overhead <= projected:
        reason = f"최근 20거래일 고점 {overhead:,.{decimals}f}에서 저항 예상"
    else:
        reason = f"돌파 기준 {ceiling:,.{decimals}f} + 직전 가격 범위 {ceiling - floor:,.{decimals}f}"
    target = min(projected, overhead) if overhead is not None else projected
    step = Decimal("0.01" if overseas else "1")
    target = float(Decimal(str(target)).quantize(step, rounding=ROUND_DOWN))
    return (target, reason) if target > entry_limit else None


def prior_resistance(symbols, previous_session, overseas):
    tickers = [symbol[4:] for symbol in symbols] if overseas else [
        symbol + (".KQ" if symbol + ".KQ" in KR_SYMBOL_NAMES else ".KS") for symbol in symbols
    ]
    try:
        prices = yf_download(tickers, period="3mo", auto_adjust=False, group_by="ticker",
                             multi_level_index=True, progress=False, threads=4, timeout=8)
        if prices is None:
            return {}
        levels = {}
        for symbol, ticker in zip(symbols, tickers, strict=False):
            if ticker in prices.columns.get_level_values(0):
                highs = prices[ticker]["High"].dropna()
                highs = highs.loc[highs.index.date <= previous_session].tail(20)
                if len(highs) == 20 and highs.index[-1].date() == previous_session:
                    levels[symbol] = [float(value) for value in highs]
        return levels
    except (KeyError, ValueError, OSError) as exc:
        print(f"Historical resistance unavailable ({type(exc).__name__})")
        return {}


def volume_history(symbols, overseas):
    """Five-minute bars of the watched symbols, fetched before the collection window."""
    if not symbols:
        return None
    tickers = [symbol[4:] for symbol in symbols] if overseas else [
        symbol + (".KQ" if symbol + ".KQ" in KR_SYMBOL_NAMES else ".KS") for symbol in symbols
    ]
    try:
        return yf_download(tickers, period="1mo", interval="5m", prepost=overseas,
                           auto_adjust=False, group_by="ticker", multi_level_index=True,
                           progress=False, threads=4, timeout=8)
    except (KeyError, ValueError, OSError) as exc:
        print(f"Same-slot volume history unavailable ({type(exc).__name__})")
        return None


def volume_baselines(prices, symbols, overseas, opens, sessions=VOLUME_BASELINE_SESSIONS):
    """Average volume the symbol traded in the signal's clock slot on prior sessions.

    Opening bars cannot be compared with each other at a Korean open, so the third bar
    is compared with its own history at the same time of day. A symbol (or a session
    timing, such as the NXT premarket) without enough history is left out, and the
    caller can use an opening-share reference for diagnostics, not a buy.
    """
    if prices is None or not symbols or opens.tzinfo is None:
        return {}
    tickers = [symbol[4:] for symbol in symbols] if overseas else [
        symbol + (".KQ" if symbol + ".KQ" in KR_SYMBOL_NAMES else ".KS") for symbol in symbols
    ]
    slot = opens + timedelta(minutes=2 * 5)
    baselines = {}
    for symbol, ticker in zip(symbols, tickers, strict=False):
        try:
            if ticker not in prices.columns.get_level_values(0):
                continue
            volumes = prices[ticker]["Volume"].dropna()
            if volumes.index.tz is None:
                continue
            volumes.index = volumes.index.tz_convert(opens.tzinfo)
        except (KeyError, TypeError, ValueError):
            continue
        samples = []
        for day, group in volumes.groupby(volumes.index.date):
            if day >= opens.date():
                continue
            match = group[(group.index.hour == slot.hour) & (group.index.minute == slot.minute)]
            if len(match) and float(match.iloc[0]) > 0:
                samples.append(float(match.iloc[0]))
        samples = samples[-sessions:]
        if len(samples) >= MIN_VOLUME_BASELINE_SESSIONS:
            baselines[symbol] = sum(samples) / len(samples)
    print(f"Same-slot volume baseline: {len(baselines)}/{len(symbols)} symbols")
    return baselines


def start_nxt_volume_history(symbols, opens, destination, *, venue="NXT", swing=False):
    """Load matched NXT bars without delaying the live subscription window."""
    def load():
        from exchange_calendars import get_calendar
        from execution_quotes import historical_nxt_slot_volume, historical_kr_slot_volume
        from industry_flow import Client
        try:
            client = Client()
            calendar = get_calendar('XKRX')
            dates = []
            session = opens.date().isoformat()
            for _ in range(MIN_VOLUME_BASELINE_SESSIONS):
                session = calendar.previous_session(session)
                dates.append(session.date())
        except (ValueError, RuntimeError, requests.RequestException) as exc:
            print(f"{venue} 동시간 거래량 자료 미확인 ({type(exc).__name__})", flush=True)
            return
        slot = (opens + timedelta(minutes=10)).time()
        for symbol in symbols:
            volumes = []
            for day in dates:
                try:
                    sample = datetime.combine(day,slot,tzinfo=opens.tzinfo)
                    if swing:
                        total=historical_kr_slot_volume(client,symbol,sample,venue=venue,minutes=10)
                        volume=total/2 if total is not None else None
                    elif venue == "KRX":
                        volume=historical_kr_slot_volume(client,symbol,sample,venue=venue,minutes=5)
                    else:
                        volume=historical_nxt_slot_volume(client,symbol,sample)
                except (ValueError, RuntimeError, requests.RequestException):
                    break
                if volume is None:
                    break
                volumes.append(volume)
            if len(volumes) == MIN_VOLUME_BASELINE_SESSIONS:
                destination[symbol] = sum(volumes) / len(volumes)
        print(f"{venue} 동시간 거래량 기준 확인: {len(destination)}/{len(symbols)}", flush=True)

    worker = Thread(target=load, name="nxt-same-slot-volume", daemon=True)
    worker.start()
    return worker


def market_evidence(market, previous_session, available_at):
    """Require broad local confirmation and record global market conditions.

    A local index bar is often one session behind the previous close at the hour of
    the run (^KS11/^KQ11 publish late). Judging only an exact previous-session match
    abandoned the whole market verdict and demoted every intraday run to
    observation-only, so the most recent completed bar is used when it is no older
    than MARKET_INDEX_MAX_LAG_DAYS.
    """
    local = MARKET_INDICES["US" if market.startswith("US-") else "KR"]
    tickers = (*MARKET_INDICES["KR"], *MARKET_INDICES["US"], *GLOBAL_MARKET_TICKERS)
    try:
        data = yf_download(list(tickers), period="3mo", auto_adjust=False,
                           group_by="ticker", threads=4, progress=False, timeout=8)
        if data is None and market.startswith("US-"):
            print(f"{market} market context unavailable (provider)")
            return []
        columns = data.columns.get_level_values(0) if data is not None else ()
        supportive = []
        snapshot = {}
        lagged = {}
        per_index = {}
        for ticker in tickers:
            frame = data[ticker] if ticker in columns else None
            if ticker in local and ticker in MARKET_INDICES["KR"]:
                from kr_index_prices import recover
                frame, _ = recover(frame, ticker, previous_session)
            if frame is None or frame.empty:
                continue
            closes = frame["Close"].dropna()
            closes = closes.loc[closes.index.date <= previous_session]
            if len(closes) < 2:
                continue
            day = closes.index[-1].date()
            snapshot[ticker] = {"date": day.isoformat(), "close": float(closes.iloc[-1]),
                                "change_pct": float((closes.iloc[-1] / closes.iloc[-2] - 1) * 100)}
            if ticker not in local or len(closes) < 20:
                continue
            lag = (previous_session - day).days
            if not 0 <= lag <= MARKET_INDEX_MAX_LAG_DAYS:
                continue
            if lag:
                lagged[ticker] = lag
            above = bool(closes.iloc[-1] > closes.iloc[-20:].mean())
            per_index[ticker] = {"above_ma20": above, "index_ma20": float(closes.iloc[-20:].mean()),
                                 "index_date": day.isoformat(), "lag_sessions": lag}
            supportive.append(above)
    except Exception as exc:
        print(f"{market} market context unavailable ({type(exc).__name__})")
        return []
    print(f"{market} market snapshot {json.dumps(snapshot)}")
    if lagged:
        detail = ", ".join(f"{key} {value}일" for key, value in lagged.items())
        print(f"{market} market context used the last completed local index bar ({detail})")
    if len(supportive) != len(local):
        print(f"{market} market context unavailable: incomplete local index coverage")
        return []
    # At least two of three US indices, and both Korean indices, must agree.
    state = "supportive" if sum(supportive) > len(local) / 2 else "neutral"
    return [{"kind": "market", "market": market, "symbol": "*",
             "available_at": available_at.isoformat(), "assessment": state,
             "snapshot": snapshot, "indices": per_index}]


# 종목 뉴스 수집 창은 촉매 판정 창(`catalyst_track`, 72시간)보다 좁으면 안 된다. 24시간으로
# 두면 이틀 전 공시 기사가 배열에 아예 없어서 `confirmed_news`가 볼 기회를 얻지 못한다.
COMPANY_NEWS_WINDOW_HOURS = 72


def recent_company_news(articles, now):
    records = {}
    for item in articles:
        article = item.get("content") or {}
        title = " ".join((article.get("title") or "").split())
        try:
            published = datetime.fromisoformat(str(article.get("pubDate") or "").replace("Z", "+00:00"))
        except ValueError:
            continue
        if not title or published.utcoffset() is None or not now - timedelta(hours=COMPANY_NEWS_WINDOW_HOURS) <= published < now:
            continue
        link = (article.get("canonicalUrl") or {}).get("url")
        provider = (article.get("provider") or {}).get("displayName") or "Yahoo Finance"
        records.setdefault(title.casefold(), {"headline": title, "available_at": published.isoformat(),
                                              "source": provider, "url": link})
    return sorted(records.values(), key=lambda item: datetime.fromisoformat(item["available_at"]), reverse=True)


def korean_company_news(symbol, now):
    """Use dated Korean headlines when Yahoo has no domestic coverage."""
    from email.utils import parsedate_to_datetime
    from xml.etree import ElementTree

    name = KR_SYMBOL_NAMES.get(symbol + ".KS") or KR_SYMBOL_NAMES.get(symbol + ".KQ")
    if not name or name == symbol:
        return []
    from issuer_news import issuer_news_result
    from event_impact_analysis import issuer_name_in_text,issuer_title_subject
    direct = issuer_news_result(symbol,name,now)
    if direct['status']=='checked':return direct['articles']
    response = requests.get("https://news.google.com/rss/search", params={
        "q": f'"{name}" (실적 OR 수주 OR 공시 OR 매출 OR 투자 OR 규제 OR 공연 OR 문화교류 OR 한한령) when:3d',
        "hl": "ko", "gl": "KR", "ceid": "KR:ko",
    }, timeout=8)
    response.raise_for_status()
    articles = []
    for item in ElementTree.fromstring(response.content).findall("./channel/item"):
        title = item.findtext("title", "").strip()
        try:
            published = parsedate_to_datetime(item.findtext("pubDate", ""))
        except (ValueError, TypeError):
            continue
        if not issuer_name_in_text(issuer_title_subject(title),name) or published.utcoffset() is None or not now - timedelta(hours=COMPANY_NEWS_WINDOW_HOURS) <= published < now:
            continue
        if not re.search(r"실적|수주|공시|매출|영업|공급|계약|배당|증자|자사주|인수|합병|파산|회생|거래정지|상장폐지|규제|제재|관세|수출|가이던스|공연|문화교류|한한령|contract|earnings", title, re.IGNORECASE):
            continue
        articles.append({"headline": title, "available_at": published.isoformat(),
                         "source": item.findtext("source", "Google News"),
                         "url": item.findtext("link", "")})
    return sorted({item["headline"]: item for item in articles}.values(),
                  key=lambda item: item["available_at"], reverse=True)


def dart_receipt_date(receipt):
    """DART 접수번호(`YYYYMMDD` + 일련번호)의 앞 8자리를 공시일로 복원한다.

    주기보고서는 400일 창으로 따로 받아 오면서 접수일을 버리고 있었다. 그래서 재무제표(YoY)는
    정확한데 그 공시 시점만은 증거로 쓸 수 없었고, 테스(+192.5%)처럼 가장 강한 실적 재료가
    "공시 날짜 없음"으로 탈락했다. 접수번호는 그 날짜를 그대로 담고 있다.
    """
    digits = str(receipt or "")[:8]
    if not re.fullmatch(r"\d{8}", digits):
        return None
    year, month, day = int(digits[:4]), int(digits[4:6]), int(digits[6:])
    if not (1990 <= year <= 2100 and 1 <= month <= 12 and 1 <= day <= 31):
        return None
    return f"{digits[:4]}-{digits[4:6]}-{digits[6:]}"


def dart_financial_reports(api_key, corp_code, now):
    """Find periodic reports independently of the recent event disclosure window."""
    response = requests.get("https://opendart.fss.or.kr/api/list.json", params={
        "crtfc_key": api_key, "corp_code": corp_code, "pblntf_ty": "A",
        "bgn_de": (now - timedelta(days=400)).strftime("%Y%m%d"),
        "end_de": now.strftime("%Y%m%d"), "page_count": 100,
    }, timeout=8)
    response.raise_for_status()
    body = response.json()
    if body.get("status") not in {"000", "013"}:
        raise ValueError("DART financial report index unavailable")
    reports = []
    for row in body.get("list", []):
        receipt = row.get("rcept_no", "")
        if not re.fullmatch(r"\d{14}", receipt):
            continue
        filing = {"form": row.get("report_nm", ""),
                  "url": "https://dart.fss.or.kr/dsaf001/main.do?rcpNo=" + receipt,
                  "source": "DART"}
        # The receipt date is the disclosure date; it is what the catalyst track dates the
        # quarterly result by, so it is kept on every report rather than only used for the
        # statement download.
        filing_date = dart_receipt_date(receipt)
        if filing_date:
            filing["filing_date"] = filing_date
        reports.append(filing)
    return reports


def trailing_eps(statement, today):
    """Sum the last four reported quarterly EPS figures, if the statement carries them.

    Yahoo rate-limits the quote summary that normally supplies trailing EPS, while the same
    statement download usually succeeds. Four reported quarters give a trailing multiple
    without estimating anything.
    """
    key = next((key for key in ("DilutedEPS", "Diluted EPS", "BasicEPS", "Basic EPS")
                if key in statement.index), None)
    if key is None:
        return None
    values = []
    for column in sorted((col for col in statement.columns if col.date() < today), reverse=True)[:4]:
        try:
            value = float(statement.loc[key, column])
        except (TypeError, ValueError):
            return None
        values.append(value if math.isfinite(value) else None)
    if len(values) < 4 or any(value is None for value in values):
        return None
    total = sum(values)
    return total if total > 0 else None


def company_financials(statement, today):
    revenue_key = next((key for key in ("TotalRevenue", "Total Revenue") if key in statement.index), None)
    income_key = next((key for key in ("OperatingIncome", "Operating Income") if key in statement.index), None)
    if revenue_key is None or income_key is None:
        return {}
    quarters = sorted((col for col in statement.columns if col.date() < today), reverse=True)
    for quarter in quarters:
        sales, income = (float(statement.loc[key, quarter]) for key in (revenue_key, income_key))
        if not math.isfinite(sales) or sales <= 0 or not math.isfinite(income):
            continue
        result = {"quarter": quarter.date().isoformat(), "operating_margin_pct": 100 * income / sales,
                  "revenue_amount": sales, "operating_income_amount": income}
        prior = next((col for col in quarters if 350 <= (quarter - col).days <= 380), None)
        if prior is not None:
            prior_sales = float(statement.loc[revenue_key, prior])
            if math.isfinite(prior_sales) and prior_sales > 0:
                result["revenue_yoy_pct"] = 100 * (sales / prior_sales - 1)
                prior_income = float(statement.loc[income_key, prior])
                if math.isfinite(prior_income):
                    result["operating_margin_yoy_pp"] = 100 * (income / sales - prior_income / prior_sales)
                    # The same prior-year quarter gives the operating-profit change a
                    # confirmed catalyst track can read; a loss turning positive is a
                    # turnaround, not a percentage of a negative base.
                    result["operating_income_prior_amount"] = prior_income
                    if prior_income > 0:
                        result["operating_income_yoy_pct"] = 100 * (income / prior_income - 1)
                    elif income > 0:
                        result["operating_income_turnaround"] = True
        eps = trailing_eps(statement, today)
        if eps is not None:
            result["trailing_eps"] = eps
            result["eps_source"] = "reported quarterly EPS, four quarters"
        return result
    return {}


SEC_EVENT_ITEMS = {
    "1.03": "파산 또는 법정관리",
    "2.04": "채무 조기상환 또는 채무불이행 관련 공시",
    "3.01": "상장 기준 미충족 또는 상장폐지 관련 공시",
    "4.02": "기존 재무제표 신뢰 불가 공시",
}


def sec_submission_context(recent, cik, now):
    filings, risks, periodic = [], [], []
    periods = recent.get("reportDate") or ()
    for i, (form, accepted, accession, document, items) in enumerate(zip(
        *(recent[key] for key in ("form", "acceptanceDateTime", "accessionNumber", "primaryDocument", "items")),
        strict=False,
    )):
        try:
            stamp = datetime.fromisoformat(accepted.replace("Z", "+00:00"))
        except (AttributeError, ValueError):
            continue
        if (stamp.utcoffset() is None or not now - timedelta(days=185) <= stamp < now
                or form not in {"8-K", "8-K/A", "10-Q", "10-K", "6-K", "20-F"}):
            continue
        if not (isinstance(accession, str) and re.fullmatch(r"[0-9]{10}-[0-9]{2}-[0-9]{6}", accession)
                and isinstance(document, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", document)):
            continue
        url = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}/{document}"
        item_codes = [code.strip() for code in str(items or "").split(",")]
        listing = {"form": form, "accepted_at": stamp.isoformat(), "url": url, "items": item_codes,
                   "source": "SEC EDGAR"}
        if form in {"10-Q", "10-K", "20-F"} and i < len(periods):
            try:
                end = datetime.fromisoformat(periods[i]).date()
            except (ValueError, TypeError):
                pass
            else:
                if end <= stamp.astimezone(ZoneInfo("America/New_York")).date():
                    listing["report_period"] = end.isoformat()
                    periodic.append(listing)
        if now - stamp <= timedelta(days=30):
            filings.append(listing)
        if form in {"8-K", "8-K/A"} and now - stamp <= timedelta(hours=24):
            risks.extend({**listing, "available_at": stamp.isoformat(), "headline": SEC_EVENT_ITEMS[code]}
                         for code in item_codes if code in SEC_EVENT_ITEMS)
    filings.sort(key=lambda filing: datetime.fromisoformat(filing["accepted_at"]), reverse=True)
    selected = filings[:3]
    if periodic:
        latest = max(periodic, key=lambda row: (row["report_period"], row["accepted_at"]))
        if latest not in selected:
            selected.append(latest)
    return selected, risks


def sec_user_agent():
    """SEC rejects a User-Agent without a contact address with HTTP 403."""
    from sec_financials import user_agent
    return user_agent()


def sec_index_cik(url):
    from urllib.parse import urlparse

    try:
        link = urlparse(url)
        if (link.scheme != "https" or link.hostname not in {"www.sec.gov", "sec.gov"}
                or link.username or link.password or link.port not in (None, 443)):
            return None
    except (ValueError, TypeError):
        return None
    direct = re.match(r"^/Archives/edgar/data/([0-9]{1,10})/", link.path, re.I)
    if direct:
        return int(direct[1])
    legacy = re.fullmatch(r"/cgi-bin/browse-edgar", link.path)
    if legacy:
        from urllib.parse import parse_qs
        query = parse_qs(link.query)
        found = query.get("CIK") or query.get("cik") or []
        if len(found) == 1 and re.fullmatch(r"[0-9]{1,10}", found[0]):
            return int(found[0])
    return None


def us_company_filings(ticker, now):
    # Use the issuer ID in a trusted SEC link, not an arbitrary URL suffix.
    index = provider_call(ticker.get_sec_filings) or []
    ciks = {cik for item in index if (cik := sec_index_cik(str(item.get("edgarUrl") or "")))}
    if len(ciks) == 1:
        cik = ciks.pop()
        try:
            response = provider_call(
                requests.get,
                f"https://data.sec.gov/submissions/CIK{cik:010d}.json",
                headers={"User-Agent": sec_user_agent()},
                timeout=5,
            )
            response.raise_for_status()
            document = response.json()
            ticker_symbol = str(ticker.ticker).upper()
            if int(document["cik"]) != cik or ticker_symbol not in (document.get("tickers") or ()):
                raise ValueError("SEC submission issuer mismatch")
            return sec_submission_context(document["filings"]["recent"], cik, now)
        except (requests.RequestException, KeyError, TypeError, ValueError) as exc:
            print(f"SEC submission lookup unavailable ({type(exc).__name__})")
    # Date-only index entries are informational and cannot block an intraday decision.
    fallback = []
    for item in index:
        day = str(item.get("date") or "")
        if (now - timedelta(days=30)).date().isoformat() <= day < now.date().isoformat():
            if item.get("type") in {"8-K", "8-K/A", "10-Q", "10-K", "6-K", "20-F"} and item.get("edgarUrl"):
                fallback.append({"form": item["type"], "filing_date": day,
                                 "url": item["edgarUrl"], "source": "Yahoo Finance SEC index"})
    return sorted(fallback, key=lambda item: item["filing_date"], reverse=True)[:3], []


DART_RISK_TITLE = re.compile(r"회생절차개시신청|파산신청|횡령[ㆍ·및 ]*배임|상장폐지결정|감사의견거절|채무불이행")
# 공시 목록 조회 창. 14일로 두면 45일 안에 낸 분기보고서가 창 밖으로 나가 존재 자체가 보이지
# 않았다. 분기 주기(약 90일)를 덮도록 60일로 넓힌다.
DART_DISCLOSURE_WINDOW_DAYS = 60
# 목록 상한. 3건이면 IR·지분 공시가 자리를 다 차지해 주기보고서가 밀려난다.
DART_MAX_FILINGS = 12
# 주기보고서(분기·반기·사업). 이 공시의 날짜가 실적 재료의 신선도를 결정한다.
DART_PERIODIC_REPORT_TITLE = re.compile(r"분기보고서|반기보고서|사업보고서|증권신고서")


def dart_company_codes(api_key):
    from io import BytesIO
    from xml.etree import ElementTree
    from zipfile import BadZipFile, ZipFile

    # The corporate-code file is a few megabytes and changes once a day. A report reads it
    # more than once (the selected candidates, then the 10억~37억 quality tier), so it is
    # kept for the day instead of downloaded again — the same issuer must not get two
    # different corporate codes inside one run.
    cached = _DART_CODE_CACHE.get(api_key)
    if cached and cached[0] == datetime.now(KST).date().isoformat():
        return cached[1]
    response = requests.get("https://opendart.fss.or.kr/api/corpCode.xml",
                            params={"crtfc_key": api_key}, timeout=10)
    response.raise_for_status()
    try:
        with ZipFile(BytesIO(response.content)) as archive:
            root = ElementTree.fromstring(archive.read("CORPCODE.xml"))
    except (BadZipFile, KeyError, ElementTree.ParseError) as exc:
        raise ValueError("DART corporate code file unavailable") from exc
    codes = {row.findtext("stock_code", "").strip(): row.findtext("corp_code", "")
             for row in root.findall("list") if row.findtext("stock_code", "").strip()}
    _DART_CODE_CACHE[api_key] = (datetime.now(KST).date().isoformat(), codes)
    return codes


class DartTableParser:
    """Read disclosure table cells even when the source has unmatched XML tags."""

    def rows(self, document):
        from html.parser import HTMLParser

        class Parser(HTMLParser):
            def __init__(self):
                super().__init__()
                self.rows = []
                self.row = None
                self.cell = None

            def handle_starttag(self, tag, attrs):
                if tag == "tr":
                    self.row = []
                    self.cell = None
                elif tag in {"td", "th", "tu"} and self.row is not None:
                    self.cell = []
                    self.row.append(self.cell)

            def handle_endtag(self, tag):
                if tag in {"td", "th", "tu"}:
                    self.cell = None
                elif tag == "tr" and self.row is not None:
                    self.rows.append(["".join(cell).strip() for cell in self.row])
                    self.row = self.cell = None

            def handle_data(self, data):
                if self.cell is not None:
                    self.cell.append(data)

        try:
            decoded = document.decode("utf-8-sig")
        except UnicodeDecodeError:
            decoded = document.decode("cp949", errors="replace")
        parser = Parser()
        parser.feed(decoded)
        parser.close()
        return parser.rows


def supply_contract_metrics(document):
    metrics = {}
    for cells in DartTableParser().rows(document):
        for label, value in zip(cells, cells[1:], strict=False):
            label = re.sub(r"\s+", "", label)
            value = value.replace(",", "").strip()
            if label.endswith("계약금액(원)") and re.fullmatch(r"[0-9]+", value):
                metrics["amount_krw"] = int(value)
            if label.endswith("매출액대비(%)"):
                value = value.removesuffix("%").strip()
                if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
                    metrics["revenue_ratio_pct"] = float(value)
    return metrics


def dart_document(api_key, receipt):
    from io import BytesIO
    from xml.etree import ElementTree
    from zipfile import BadZipFile, ZipFile

    response = requests.get("https://opendart.fss.or.kr/api/document.xml",
                            params={"crtfc_key": api_key, "rcept_no": receipt}, timeout=6)
    response.raise_for_status()
    try:
        with ZipFile(BytesIO(response.content)) as archive:
            document = next((item for item in archive.infolist()
                             if item.filename.rsplit("/", 1)[-1] == f"{receipt}.xml"
                             and item.file_size <= 4_000_000), None)
            return archive.read(document) if document else b""
    except (BadZipFile, ElementTree.ParseError):
        return b""


def dart_contract_details(api_key, receipt):
    return supply_contract_metrics(dart_document(api_key, receipt))


CLINICAL_PRIMARY_FAILURE = re.compile(
    r"(?:1차|일차|primary).{0,35}(?:평가\s*변수|평가\s*지표|endpoints?)"
    r".{0,75}(?:미충족|미달성|미도달|실패|충족하지\s*못|달성하지\s*못|도달하지\s*못)",
    re.IGNORECASE,
)


def dart_clinical_failure(document):
    # Restrict the conclusion to the report's results table, not legal boilerplate,
    # future plans, historical studies or safety-only commentary.
    for cells in DartTableParser().rows(document):
        if not cells or not re.search(r"시험\s*결과|임상시험\s*결과|주요\s*결과|결과\s*요약", cells[0]):
            continue
        text = " ".join(" ".join(cells[1:]).split())
        if CLINICAL_PRIMARY_FAILURE.search(text):
            return True
    return False


def dart_contract_candidates(api_key, ranked, now):
    """Promote up to two same-day contract issuers with confirmed trading activity."""
    if not ranked:
        return []
    day = now.strftime("%Y%m%d")
    candidates = []
    receipts = set()
    attempts = 0
    for page in range(1, 4):
        response = requests.get(
            "https://opendart.fss.or.kr/api/list.json",
            params={"crtfc_key": api_key, "bgn_de": day, "end_de": day, "pblntf_ty": "I",
                    "page_no": page, "page_count": 100},
            timeout=6,
        )
        response.raise_for_status()
        body = response.json()
        if body.get("status") == "013":
            break
        if body.get("status") != "000":
            raise ValueError("DART daily exchange disclosure query failed")
        for item in body.get("list", []):
            code = item.get("stock_code", "").strip()
            title = item.get("report_nm", "")
            receipt = item.get("rcept_no", "")
            if (code not in ranked or code in candidates or item.get("rcept_dt") != day
                    or not re.fullmatch(r"\d{14}", receipt) or receipt in receipts
                    or "단일판매" not in title or "공급계약" not in title
                    or any(word in title for word in ("정정", "해지", "취소"))):
                continue
            receipts.add(receipt)
            attempts += 1
            details = dart_contract_details(api_key, receipt)
            if details.get("amount_krw", 0) > 0 and details.get("revenue_ratio_pct", 0) >= 5:
                candidates.append(code)
                print(f"DART contract watch {code} receipt={receipt} ratio={details['revenue_ratio_pct']:g}%")
            if len(candidates) == 2 or attempts == 3:
                return candidates
        if page >= int(body.get("total_page") or 0):
            break
    return candidates


def merge_periodic_filings(existing, reports):
    """Keep the periodic reports, with their receipt dates, beside the recent disclosures.

    The statements arrive from a 400-day query of their own, so the same quarter's filing
    can be missing from the 60-day event list; without it a reported jump has no date and
    the catalyst track cannot read it. A periodic report is kept whatever the event list
    already holds, and the result stays newest-first.
    """
    merged = [dict(filing) for filing in existing or [] if isinstance(filing, dict)]
    seen = {str(filing.get("url")) for filing in merged}
    for filing in reports or []:
        if not isinstance(filing, dict) or not filing.get("filing_date"):
            continue
        url = str(filing.get("url") or "")
        if not url or url in seen:
            continue
        seen.add(url)
        merged.append(dict(filing))
    merged.sort(key=lambda filing: str(filing.get("filing_date") or ""), reverse=True)
    return merged


def dart_disclosures(api_key, corp_code, now):
    response = requests.get(
        "https://opendart.fss.or.kr/api/list.json",
        params={"crtfc_key": api_key, "corp_code": corp_code,
                "bgn_de": (now - timedelta(days=DART_DISCLOSURE_WINDOW_DAYS)).strftime("%Y%m%d"),
                "end_de": now.strftime("%Y%m%d"), "page_count": "100"},
        timeout=6,
    )
    response.raise_for_status()
    body = response.json()
    if body.get("status") == "013":
        return [], []
    if body.get("status") != "000":
        raise ValueError("DART disclosure query failed")
    filings, risks = [], []
    today = now.strftime("%Y%m%d")
    for row in body.get("list", []):
        day, receipt, title = (row.get(k, "") for k in ("rcept_dt", "rcept_no", "report_nm"))
        if not re.fullmatch(r"\d{8}", day) or day > today or not re.fullmatch(r"\d{14}", receipt) or not title:
            continue
        filing = {"filing_date": f"{day[:4]}-{day[4:6]}-{day[6:]}", "form": title,
                  "url": f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={receipt}", "source": "DART"}
        filings.append(filing)
        if day == today and DART_RISK_TITLE.search(title):
            risks.append({**filing, "available_at": now.isoformat(), "headline": title})
    filings.sort(key=lambda record: record["filing_date"], reverse=True)
    # IR·지분·수주 공시가 앞자리를 다 채우면 분기보고서가 목록에서 밀려나 실적 공시 날짜가
    # 영구히 사라졌다(2026-11-24 테스). 상한은 넓히고, 주기보고서는 상한과 무관하게 유지한다.
    shown = filings[:DART_MAX_FILINGS]
    for filing in filings:
        if filing not in shown and DART_PERIODIC_REPORT_TITLE.search(filing["form"]):
            shown.append(filing)
    shown.sort(key=lambda record: record["filing_date"], reverse=True)
    # Explicit adverse endpoint results are risks even when the neutral title only
    # says "trial results". Never infer success from a title or an unavailable body.
    live_list = abs(now-datetime.now(now.tzinfo)) <= timedelta(minutes=10) if now.utcoffset() else False
    clinical = [f for f in filings
                if (f["filing_date"] != now.date().isoformat() or live_list)
                and re.search(r"임상\s*시험.{0,5}결과|임상.{0,12}(?:탑라인|톱라인)", f["form"])
                and datetime.fromisoformat(f["filing_date"]).date() >= now.date()-timedelta(days=7)]
    for filing in clinical[:2]:
        try:
            if dart_clinical_failure(dart_document(api_key,filing["url"].rsplit("=",1)[-1])):
                risks.append({**filing,"available_at":now.isoformat(),
                              "headline":"임상 1차 유효성 평가 목표 미충족"})
        except (requests.RequestException, ValueError) as exc:
            print(f"DART clinical outcome unavailable ({type(exc).__name__})")
    for filing in shown:
        if "단일판매" in filing["form"] and "공급계약" in filing["form"]:
            try:
                filing["contract"] = dart_contract_details(api_key, filing["url"].rsplit("=", 1)[-1])
            except requests.RequestException as exc:
                print(f"DART contract document unavailable ({type(exc).__name__})")
            break
    return shown, risks


# 분기·반기보고서의 기간 표기: '분기보고서 (2026.09)', '[기재정정]반기보고서 (2026.06)'.
PERIODIC_STATEMENT = re.compile(r"(분기보고서|반기보고서).*\((\d{4})\.(03|06|09)\)")
# 손익계산서의 매출(수익) 계정. 업종마다 이름이 다르고 표준계정코드를 쓰지 않은 기업이 많아
# 코드와 이름을 함께 본다. `ifrs_GrossProfit`은 일부 기업이 '영업수익'으로 쓰지만 제조업에서는
# 매출총이익이라 코드로는 읽지 않는다(이름 '영업수익'으로만 걸린다).
REVENUE_ACCOUNT_IDS = ("ifrs-full_Revenue", "ifrs_Revenue", "dart_OperatingRevenue",
                       "ifrs-full_RevenueFromContractsWithCustomers")
REVENUE_ACCOUNT_NAMES = ("매출액", "수익(매출액)", "매출", "영업수익")
OPERATING_INCOME_ACCOUNT_IDS = ("dart_OperatingIncomeLoss", "ifrs-full_OperatingIncomeLoss",
                                "ifrs_OperatingIncomeLoss")
OPERATING_INCOME_ACCOUNT_NAMES = ("영업이익", "영업이익(손실)")
# DART의 전체재무제표(`fnlttSinglAcntAll`)는 공식 문서상 **금융업 제외**다. 증권·은행·보험은
# 어느 계정명으로도 이 API에서 나오지 않으므로, 그 사실을 스냅샷에 남겨 점수 계산이 "자료 없음"을
# 업종 탓으로 읽고 종목을 통째로 버리지 않게 한다(2026-11-30: NH투자증권·삼성증권).
FINANCIAL_INDUSTRIES = frozenset({"증권", "은행", "보험", "보험업", "금융업", "기타금융업",
                                  "금융지주", "창업투자", "여신금융", "자산운용", "신탁업", "카드"})
FINANCIAL_ISSUER_NAME = re.compile(r"증권|은행|보험|금융지주|카드|캐피탈|자산운용|저축은행|금융투자")


def is_financial_issuer(company):
    """증권·은행·보험처럼 DART 재무제표 API가 다루지 않는 업종인가."""
    company = company or {}
    industry = str(company.get("domestic_industry_name") or company.get("industry") or "").strip()
    if industry in FINANCIAL_INDUSTRIES or str(company.get("sector") or "") == "Financial Services":
        return True
    name = str(company.get("company_name") or company.get("name") or "")
    return bool(FINANCIAL_ISSUER_NAME.search(name))


def latest_periodic_statement(filings):
    """``(보고서, (연도, 월))`` — 가장 최근 *기간*의 분기·반기보고서.

    공시 목록은 접수일 내림차순이라 기재정정된 반기보고서(2026-11-19)가 새 분기보고서
    (2026-11-16)보다 앞에 온다. 목록 순서대로 첫 일치를 쓰면 3분기 실적 대신 2분기를 읽는다
    (2026-11-30 점검의 삼성증권·NH투자증권이 이 자리에 있었다). 기간이 같으면 접수일이
    늦은 쪽(정정본)을 쓴다.
    """
    best = None
    for filing in filings or []:
        match = PERIODIC_STATEMENT.search(str((filing or {}).get("form") or ""))
        if not match:
            continue
        key = (match.group(2), match.group(3), str(filing.get("filing_date") or ""))
        if best is None or key > best[0]:
            best = (key, filing)
    return (best[1], best[0][:2]) if best else (None, None)


def dart_quarterly_financials(api_key, corp_code, filings, yfinance_revenue=None):
    """Read the income statement with an explicit period basis and scale guards.

    DART returns both the single quarter (``thstrm_amount``/``frmtrm_q_amount``) and the
    cumulative year-to-date figure (``thstrm_add_amount``/``frmtrm_add_amount``), and
    issuers do not always fill them consistently. Mixing the two produced a +126.9%
    revenue YoY for a company whose revenue grew ~10%, which saturated the growth
    component. The basis is therefore detected, recorded and cross-checked here.
    """
    codes = {"03": "11013", "06": "11012", "09": "11014"}
    report, period = latest_periodic_statement(filings)
    if report is None:
        return {}
    year, month = period
    response = requests.get("https://opendart.fss.or.kr/api/fnlttSinglAcntAll.json",
                            params={"crtfc_key": api_key, "corp_code": corp_code, "bsns_year": year,
                                    "reprt_code": codes[month], "fs_div": "CFS"}, timeout=6)
    response.raise_for_status()
    body = response.json()
    if body.get("status") not in {"000", "013"}:
        raise ValueError("DART quarterly financial query failed")
    financial_scope = "연결"
    if body.get("status") == "013" or not body.get("list"):
        response = requests.get("https://opendart.fss.or.kr/api/fnlttSinglAcntAll.json",
                                params={"crtfc_key": api_key, "corp_code": corp_code, "bsns_year": year,
                                        "reprt_code": codes[month], "fs_div": "OFS"}, timeout=6)
        response.raise_for_status()
        body = response.json()
        financial_scope = "별도"
        if body.get("status") not in {"000", "013"}:
            raise ValueError("DART separate financial query failed")
    receipt = report["url"].rsplit("=", 1)[-1]
    # 손익계산서 첫 줄은 업종마다 다른 이름을 쓴다: 제조업 '매출액'(ifrs-full_Revenue),
    # 증권·서비스업 '영업수익'(dart_OperatingRevenue·표준계정코드 미사용·ifrs_Revenue).
    # 표준계정코드를 쓰지 않은 기업이 많아 코드와 이름을 함께 본다.
    statement_rows = [row for row in body.get("list", [])
                      if row.get("sj_div") in {"IS", "CIS"}]
    same_receipt = [row for row in statement_rows if row.get("rcept_no") == receipt]
    # 기재정정본과 원본은 접수번호가 다르다. 이 응답은 한 기간을 물은 것이므로, 접수번호가
    # 목록에 없으면 그 기간의 행으로 읽고 그 사실을 basis에 남긴다(다른 기간과 섞이지 않는다).
    receipt_match = "exact" if same_receipt else ("period" if statement_rows else "missing")
    scope_rows = same_receipt or statement_rows

    def statement_account(ids, names):
        for code in ids:
            found = next((row for row in scope_rows if row.get("account_id") == code), None)
            if found:
                return found
        normal = lambda text: re.sub(r"[^0-9a-z가-힣]", "", str(text or "").lower())
        wanted = {normal(name) for name in names}
        return next((row for row in scope_rows if normal(row.get("account_nm")) in wanted), None)

    revenue = statement_account(REVENUE_ACCOUNT_IDS, REVENUE_ACCOUNT_NAMES)
    income = statement_account(OPERATING_INCOME_ACCOUNT_IDS, OPERATING_INCOME_ACCOUNT_NAMES)
    if not revenue or not income:
        return {}

    def amount(row, key):
        try:
            value = float(str(row.get(key, "")).replace(",", ""))
            return value if math.isfinite(value) else None
        except ValueError:
            return None

    sales = amount(revenue, "thstrm_amount")
    operating = amount(income, "thstrm_amount")
    if sales is None or sales <= 0 or operating is None:
        return {}
    cumulative_sales = amount(revenue, "thstrm_add_amount")
    cumulative_prior_sales = amount(revenue, "frmtrm_add_amount")
    cumulative_prior_operating = amount(income, "frmtrm_add_amount")
    prior_sales = amount(revenue, "frmtrm_q_amount")
    prior_operating = amount(income, "frmtrm_q_amount")
    # A quarter figure must be roughly the cumulative figure divided by the number of
    # reported quarters. When it is not, thstrm_amount is really the cumulative amount
    # and the quarter basis cannot be trusted.
    expected_quarters = {"03": 1, "06": 2, "09": 3}[month]
    quarter_basis = True
    if (cumulative_sales is not None and cumulative_sales > 0 and sales > 0
            and cumulative_sales / sales < expected_quarters * 0.6):
        quarter_basis = False
    snapshot = {"quarter": f"{year}-{month}",
                "financial_source": f"DART {financial_scope}", "financial_filing_url": report["url"],
                "financial_basis": {"revenue": "cumulative" if not quarter_basis else "three_month",
                                    "cash_flow": "year_to_date",
                                    "scope": financial_scope,
                                    "expected_quarters": expected_quarters,
                                    "receipt_match": receipt_match,
                                    "statement_accounts": {
                                        "revenue": revenue.get("account_nm") or revenue.get("account_id"),
                                        "operating_income": income.get("account_nm") or income.get("account_id")}},
                "revenue_amount": sales,
                "revenue_three_month_amount": sales if quarter_basis else None,
                "revenue_cumulative_amount": cumulative_sales,
                "operating_income_amount": operating}
    if quarter_basis:
        snapshot["operating_margin_pct"] = 100 * operating / sales
        if prior_sales is not None and prior_sales > 0:
            snapshot["revenue_yoy_pct"] = 100 * (sales / prior_sales - 1)
            if prior_operating is not None:
                snapshot["operating_margin_yoy_pp"] = 100 * (operating / sales - prior_operating / prior_sales)
        if prior_operating is not None:
            # ``frmtrm_q_amount`` is the same quarter a year earlier, so this is the
            # figure a confirmed earnings-surprise track may read. A loss that turned
            # positive is recorded as a turnaround instead of a negative-base ratio.
            snapshot["operating_income_prior_amount"] = prior_operating
            if prior_operating > 0:
                snapshot["operating_income_yoy_pct"] = 100 * (operating / prior_operating - 1)
            elif operating > 0:
                snapshot["operating_income_turnaround"] = True
    elif cumulative_prior_sales is not None and cumulative_prior_sales > 0:
        # Quarter figures cannot be separated here; score the year-to-date margin and
        # its growth, which are internally consistent, and say so.
        snapshot["operating_margin_pct"] = 100 * operating / sales
        snapshot["revenue_yoy_pct"] = 100 * (sales / cumulative_prior_sales - 1)
        if cumulative_prior_operating is not None:
            snapshot["operating_margin_yoy_pp"] = 100 * (
                operating / sales - cumulative_prior_operating / cumulative_prior_sales)
            # Same cumulative basis, so it is kept apart from the quarterly figure.
            snapshot["operating_income_prior_amount"] = cumulative_prior_operating
            if cumulative_prior_operating > 0:
                snapshot["operating_income_ytd_yoy_pct"] = 100 * (operating / cumulative_prior_operating - 1)
    revenue_three_month = snapshot["revenue_three_month_amount"]
    if revenue_three_month is not None and yfinance_revenue:
        try:
            ratio = float(revenue_three_month) / float(yfinance_revenue)
        except (TypeError, ValueError, ZeroDivisionError):
            ratio = None
        if ratio is not None and not 1 / 1.5 <= ratio <= 1.5:
            # Two independent providers disagree by more than half: keep the amounts for
            # the log but do not score growth from them.
            snapshot["revenue_scale_check"] = "mismatch_with_yfinance"
            snapshot["revenue_scale_ratio"] = round(ratio, 4)
            snapshot.pop("revenue_yoy_pct", None)
            snapshot.pop("operating_margin_yoy_pp", None)
        elif ratio is not None:
            snapshot["revenue_scale_check"] = "consistent_with_yfinance"
    def financial_account(ids,names,kind):
        for code in ids:
            matched=next((row for row in body.get('list',[]) if row.get('rcept_no')==receipt
                and row.get('sj_div')==kind and row.get('account_id')==code),None)
            if matched:return matched
        return next((row for row in body.get('list',[]) if row.get('rcept_no')==receipt
            and row.get('sj_div')==kind and re.sub(r'\s+','',row.get('account_nm','')) in names),None)
    cfo = financial_account(('ifrs-full_CashFlowsFromUsedInOperatingActivities','ifrs_CashFlowsFromUsedInOperatingActivities'),
        {'영업활동현금흐름','영업활동으로인한현금흐름'},'CF')
    if cfo:
        cash = amount(cfo,"thstrm_amount")
        ytd_income = amount(income,"thstrm_add_amount") if month!="03" else operating
        if cash is not None and ytd_income is not None and ytd_income>0:
            snapshot["operating_cash_conversion"] = cash/ytd_income
            snapshot["cashflow_period"] = f"{year} year-to-date through {month}"
        ytd_sales=amount(revenue,'thstrm_add_amount') if month!='03' else sales
        if cash is not None and ytd_sales is not None and ytd_sales>0:
            snapshot['operating_cash_flow_margin_pct']=100*cash/ytd_sales
            snapshot['cashflow_period']=f'{year} year-to-date through {month}'
    liabilities = financial_account(('ifrs-full_Liabilities','ifrs_Liabilities'),{'부채총계'},'BS')
    equity = financial_account(('ifrs-full_Equity','ifrs_Equity'),{'자본총계'},'BS')
    if liabilities and equity:
        total_liabilities, total_equity = amount(liabilities,"thstrm_amount"), amount(equity,"thstrm_amount")
        snapshot["total_liabilities_amount"] = total_liabilities
        snapshot["total_equity_amount"] = total_equity
        if total_liabilities is not None and total_equity is not None and total_equity>0:
            ratio = total_liabilities/total_equity
            snapshot["leverage_raw_ratio"] = round(ratio,4)
            # A listed issuer outside 0.02..10 is a unit or scope error, not leverage.
            if 0.02 <= ratio <= MAX_PLAUSIBLE_DEBT_TO_EQUITY:
                snapshot["liabilities_to_equity"] = ratio
                snapshot["leverage_status"] = "within_range"
            else:
                snapshot["leverage_status"] = "rejected_out_of_range"
    return snapshot


def sec_company_financials(ticker_symbol, now, price=None, *, verified_cik=None):
    """US fundamentals from SEC XBRL when the Yahoo statement is unavailable.

    Yahoo answers 404 or a rate limit for valid tickers often enough that the whole US
    side of a scan lost its income statement. The SEC company facts carry the same
    reported quarter, so the fallback reads them instead of leaving every US issuer
    unscored. Only reported values are returned.
    """
    from sec_financials import cik_for_ticker, fetch_companyfacts, financials
    try:
        cik = verified_cik or provider_call(cik_for_ticker, ticker_symbol, attempts=2, backoff=(3,))
        if cik is None:
            return {}
        document = provider_call(fetch_companyfacts, cik, attempts=2, backoff=(3,))
        # The official company-facts feed supplies filing dates, not times.
        # Same-day facts are not usable before exact availability is known.
        cutoff = now.astimezone(ZoneInfo("America/New_York")).date() - timedelta(days=1)
        return financials(document, cutoff, price)
    except Exception as exc:
        print(f"US {ticker_symbol} SEC company facts unavailable ({type(exc).__name__})")
        return {}


def quarter_is_current(snapshot, today):
    try:
        quarter = datetime.fromisoformat(str(snapshot.get("quarter") or "")[:7] + "-01").date()
    except ValueError:
        return False
    # Same age bound as the forecast; do not mark failed reads current.
    return 0 <= (today - quarter).days <= 200


def apply_sec_financial_recovery(snapshot, ticker_symbol, now):
    from company_forecast import financial_period_missing

    current = quarter_is_current(snapshot, now.date())
    if current and not financial_period_missing(snapshot, explicit_only=True):
        return False
    ids = {cik for filing in snapshot.get("filings") or ()
           if filing.get("source") == "SEC EDGAR" and (cik := sec_index_cik(str(filing.get("url") or "")))}
    # SEC EDGAR is attached by us_company_filings only after exact issuer/ticker
    # verification of the submissions response. Yahoo date-only rows cannot seed this.
    identity = {"verified_cik": next(iter(ids))} if len(ids) == 1 else {}
    fallback = sec_company_financials(ticker_symbol, now, **identity)
    if not quarter_is_current(fallback, now.date()):
        if fallback:
            snapshot["sec_recovery_status"] = "only_older_quarter_found"
        return False
    if financial_period_missing({**fallback, "filings": snapshot.get("filings") or []}, explicit_only=True):
        snapshot["sec_recovery_status"] = "latest_report_not_in_companyfacts"
        return False
    for key in ("revenue_yoy_pct", "operating_margin_yoy_pp", "operating_income_prior_amount",
                "operating_income_yoy_pct", "operating_income_turnaround", "trailing_eps", "eps_source"):
        snapshot.pop(key, None)
    snapshot.update(fallback)
    snapshot["sec_recovery_status"] = "matched_report_period"
    return True


def observed_info(ticker, attempts=2):
    """Issuer profile and multiples, retried when the answer is empty or throttled.

    Yahoo answers an empty quote summary (or a 404 "no fundamentals data" for a valid
    ticker) while it is throttling; one retry with a pause recovers most of those, and an
    empty dict must not become "this issuer has no multiples".
    """
    def throttled(exc):
        return transient(exc) or "404" in str(exc)

    info = {}
    for _attempt in range(attempts):
        info = provider_call(ticker.get_info, attempts=2, backoff=(3, 6), retry_on=throttled) or {}
        if info:
            return info
    return info


def company_quality_metrics(ticker, snapshot, now):
    """Read operating cash, leverage and earnings expectations with dated statements."""
    result = {}
    try:
        info = observed_info(ticker)
        result["profile_fetch_status"] = "observed" if info else "empty"
        for source, target in (("trailingPE","trailing_pe"),("forwardPE","forward_pe"),
                               ("forwardEps","forward_eps"),("trailingEps","trailing_eps"),
                               ("priceToBook","price_to_book")):
            value = info.get(source)
            if isinstance(value,(int,float)) and math.isfinite(value):
                result[target] = float(value)
                if target in ('trailing_pe','forward_pe','price_to_book'):
                    # Per-field source so a KIS trailing PE cannot be compared with this one.
                    result[target+'_source'] = 'Yahoo Finance observed multiples'
        for source, target, scale in (("heldPercentInstitutions", "institutional_holding_pct", 100),):
            value = info.get(source)
            if isinstance(value, (int, float)) and math.isfinite(value):
                result[target] = float(value) * scale
                result[target + '_source'] = 'Yahoo Finance issuer profile'
                result[target + '_observed_at'] = datetime.now(now.tzinfo).isoformat()
        for source, target in (("targetMeanPrice", "target_mean_price"),
                               ("recommendationMean", "recommendation_mean"),
                               ("numberOfAnalystOpinions", "analyst_count")):
            value = info.get(source)
            if isinstance(value, (int, float)) and math.isfinite(value):
                result[target] = float(value)
        if any(key in result for key in ('target_mean_price', 'institutional_holding_pct')):
            result['issuer_consensus_source'] = 'Yahoo Finance issuer profile'
        for source,target in (("sector","sector"),("industry","industry"),
                              ("quoteType","quote_type"),("financialCurrency","financial_currency"),
                              ("longBusinessSummary","business_description"),("longName","company_name"),
                              ("exchange","exchange")):
            if info.get(source):
                result[target] = info[source]
        if info.get("country"):
            result["country"] = info["country"]
        if info:
            result["profile_available_at"] = datetime.now(now.tzinfo).isoformat()
            result["profile_source"] = "Yahoo Finance issuer profile"
    except Exception as exc:
        result["profile_error"] = type(exc).__name__
        result["profile_fetch_status"] = "error"
    if result.get("quote_type") == "ETF":
        return result

    def value(frame, keys, column):
        key = next((key for key in keys if key in frame.index), None)
        if key is None:
            return None
        number = float(frame.loc[key,column])
        return number if math.isfinite(number) else None

    quarter = snapshot.get("quarter","")[:7]
    try:
        flow = provider_call(ticker.get_cash_flow, freq="quarterly")
        column = next((column for column in sorted(flow.columns, reverse=True)
                       if column.date() < now.date() and str(column.date())[:7] == quarter), None)
        if column is not None:
            cash = value(flow,("OperatingCashFlow","Operating Cash Flow"),column)
            free = value(flow,("FreeCashFlow","Free Cash Flow"),column)
            revenue, income = snapshot.get("revenue_amount"), snapshot.get("operating_income_amount")
            if free is not None and revenue is not None and revenue>0:
                result["free_cash_flow_margin_pct"] = 100*free/revenue
            if cash is not None and income is not None and income>0:
                result["operating_cash_conversion"] = cash/income
            result["cashflow_quarter"] = str(column.date())
    except Exception as exc:
        result["cashflow_error"] = type(exc).__name__
    if result.get("sector") in {"Financial Services","Real Estate"}:
        result["leverage_comparison"] = "industry_specific_model_required"
        return result
    try:
        balance = provider_call(ticker.get_balance_sheet, freq="quarterly")
        columns = sorted((column for column in balance.columns if column.date()<now.date()), reverse=True)
        if columns:
            column = columns[0]
            debt = value(balance,("TotalDebt","Total Debt"),column)
            cash = value(balance,("CashCashEquivalentsAndShortTermInvestments",
                                  "Cash Cash Equivalents And Short Term Investments",
                                  "CashAndCashEquivalents","Cash And Cash Equivalents"),column)
            equity = value(balance,("StockholdersEquity","Stockholders Equity",
                                    "CommonStockEquity","Common Stock Equity"),column)
            if debt is not None and cash is not None and equity is not None and equity>0:
                result["net_debt_to_equity"] = (debt-cash)/equity
            result["balance_sheet_quarter"] = str(column.date())
    except Exception as exc:
        result["balance_sheet_error"] = type(exc).__name__
    return result


def apply_derived_valuation(snapshot, now):
    """Price over reported four-quarter EPS when the quote summary has no multiple.

    This is an observed trailing multiple from filed earnings, not an estimate, and it is
    only used when the provider gave no multiple of its own.
    """
    if (snapshot.get("trailing_pe") is None and snapshot.get("trailing_eps")
            and snapshot.get("price_indicators", {}).get("price")):
        close = snapshot["price_indicators"]["price"]
        snapshot["trailing_pe"] = close / snapshot["trailing_eps"]
        snapshot["trailing_pe_source"] = "reported four-quarter EPS with the last close"
        snapshot["valuation_source"] = "reported four-quarter EPS with the last close"
        snapshot["valuation_observed_at"] = datetime.now(now.tzinfo).isoformat()
    return snapshot


def restore_business_profile(snapshot, cached, now):
    """Reuse observed issuer metadata without refreshing its evidence timestamp."""
    from economic_graph import profile
    if not profile(cached, now)['usable']:
        return snapshot
    if snapshot.get('business_description'):
        return snapshot
    for key in ('business_description','sector','industry','country','company_name',
                'profile_available_at','profile_source','business_relationships'):
        if cached.get(key) is not None:
            snapshot[key] = cached[key]
    snapshot['business_profile_reused'] = True
    return snapshot


def download_company_history(tickers, market, retries=2):
    """Batch history download that re-requests the symbols a batch silently dropped.

    A locked cache or one timed-out connection inside a multi-ticker download returns the
    other symbols and only logs the failure (``['LNTH']: OperationalError('database is
    locked')``), which then looked like an issuer with no price history. Each missing
    symbol is asked for on its own before that conclusion is recorded.
    """
    tickers = list(dict.fromkeys(tickers))
    frames = {}
    batch = yf_download(tickers, period="6mo", auto_adjust=False, group_by="ticker",
                        progress=False, threads=4, timeout=8, multi_level_index=True)
    if batch is not None:
        for ticker in tickers:
            if ticker in batch.columns.get_level_values(0):
                frames[ticker] = batch[ticker]
    missing = [ticker for ticker in tickers if ticker not in frames]
    for ticker in missing[:12]:
        single = yf_download(ticker, period="6mo", auto_adjust=False, progress=False,
                             threads=False, timeout=15)
        if single is None or single.empty:
            continue
        if hasattr(single.columns, "get_level_values"):
            single.columns = single.columns.get_level_values(0)
        frames[ticker] = single
    if not frames:
        print(f"{market} company price history unavailable")
        return None
    if missing:
        recovered = [ticker for ticker in missing if ticker in frames]
        print(f"{market} company price history retried {len(missing)}: recovered {len(recovered)}"
              + (f" missing {', '.join(t for t in missing if t not in frames)}"
                 if any(t not in frames for t in missing) else ""))
    return frames


def company_context(market, symbols, now):
    from concurrent.futures import ThreadPoolExecutor
    from economic_graph import load_profiles
    cached_profiles = load_profiles()
    from valuation_data import domestic_valuations, apply_peer_valuations
    domestic_values = {} if market.startswith('US-') else domestic_valuations(symbols)

    overseas = market.startswith("US-")
    # 세계 정책 이벤트 스냅샷은 종목과 무관하고 한 번 만들면 5분간 재사용된다. 회사 자료를
    # 읽는 동안 먼저 받아 두어, 종목 질문 하나가 이 네트워크 호출을 마칠 때까지 기다리지
    # 않게 한다(2026-12-01 종목 답장 지연: 로컬 계측에서 22초).
    event_pool = ThreadPoolExecutor(max_workers=1)
    events_future = event_pool.submit(world_events, now)
    dart_key = "" if overseas else os.getenv("DART_API_KEY", "").strip()
    corp_codes = {}
    if dart_key:
        try:
            corp_codes = dart_company_codes(dart_key)
        except (requests.RequestException, ValueError) as exc:
            print(f"{market} DART issuer map unavailable ({type(exc).__name__})")
    elif not overseas:
        print(f"{market} DART_API_KEY missing; domestic disclosures unavailable")

    history_prices = None
    # 국내는 코스피·코스닥을 모두 받아 종목이 상장된 시장의 지수로 점수를 매긴다.
    benchmark_symbols = MARKET_INDEX_SYMBOLS["US" if overseas else "KR"]
    mapped_tickers = {symbol: (symbol[4:] if overseas else symbol + (
        ".KQ" if symbol + ".KQ" in KR_SYMBOL_NAMES else ".KS")) for symbol in symbols}
    isolate_yfinance_cache()
    inverse_benchmarks = {INVERSE_BENCHMARKS[ticker] for ticker in mapped_tickers.values()
                          if ticker in INVERSE_BENCHMARKS}
    history_prices = download_company_history(
        [*mapped_tickers.values(), *benchmark_symbols, *sorted(inverse_benchmarks)], market)
    market_code = 'US' if overseas else 'KR'
    cutoff = last_completed_session(market_code, now)

    def fetch(symbol):
        suffix = ".KQ" if symbol + ".KQ" in KR_SYMBOL_NAMES else ".KS"
        ticker = yf.Ticker(symbol[4:] if overseas else symbol + suffix)
        snapshot, risks = {"filing_status": "unavailable" if overseas else (
            "missing_dart_key" if not dart_key else "issuer_mapping_unavailable")}, []
        from news_provider import collect_news
        snapshot.update(collect_news(ticker, now, recent_company_news,
            None if overseas else lambda: korean_company_news(symbol, now)))
        risks.extend({**item, "kind": "event", "market": market, "symbol": symbol,
                      "assessment": "risk"} for item in snapshot["news"]
                     if RISK_HEADLINE.search(item["headline"]))
        try:
            frame = provider_call(ticker.get_income_stmt, freq="quarterly")
            snapshot.update(company_financials(frame, now.date()))
        except Exception as exc:
            print(f"{market} {symbol} financials unavailable ({type(exc).__name__})")
        try:
            dates = sorted(str(day)[:10] for day in (provider_call(lambda: ticker.calendar) or {}).get("Earnings Date", []))
            snapshot["earnings_dates"] = dates
            if now.date().isoformat() in dates:
                risks.append({"kind": "event", "market": market, "symbol": symbol,
                              "available_at": now.isoformat(), "assessment": "risk",
                              "source": "Yahoo Finance earnings calendar",
                              "headline": "당일 실적 발표 예정"})
        except Exception as exc:
            print(f"{market} {symbol} earnings calendar unavailable ({type(exc).__name__})")
        if overseas:
            try:
                snapshot["filings"], filing_risks = us_company_filings(ticker, now)
                snapshot["filing_status"] = "checked"
                risks.extend({**record, "kind": "event", "market": market, "symbol": symbol,
                              "assessment": "risk"} for record in filing_risks)
            except Exception as exc:
                print(f"{market} {symbol} filing index unavailable ({type(exc).__name__})")
            if apply_sec_financial_recovery(snapshot, mapped_tickers[symbol], now):
                print(f"{market} {symbol} financials read from SEC XBRL")

        elif corp_codes.get(symbol):
            try:
                snapshot["filings"], filing_risks = provider_call(
                    dart_disclosures,dart_key,corp_codes[symbol],now,attempts=2,backoff=(1,))
                snapshot["filing_status"] = "checked"
                risks.extend({**record, "kind": "event", "market": market, "symbol": symbol,
                              "assessment": "risk"} for record in filing_risks)
            except (requests.RequestException, ValueError, TypeError) as exc:
                snapshot["filing_status"] = "unavailable"
                print(f"{market} {symbol} DART unavailable ({type(exc).__name__})")
            try:
                reports = dart_financial_reports(dart_key, corp_codes[symbol], now)
                dart_financials = dart_quarterly_financials(
                    dart_key, corp_codes[symbol], reports,
                    yfinance_revenue=snapshot.get("revenue_amount"))
                if dart_financials:
                    snapshot.pop("revenue_yoy_pct", None)
                    snapshot.pop("operating_margin_yoy_pp", None)
                    snapshot.update(dart_financials)
                elif is_financial_issuer(snapshot):
                    # DART의 전체재무제표 API는 금융업을 제공하지 않는다(문서 명시). 계정명
                    # 문제가 아니라 제공 범위 문제이므로, 점수 계산이 이 결측을 '업종 탓'으로
                    # 읽고 종목을 버리지 않도록 사유를 남긴다.
                    snapshot["financial_statement_scope"] = "provider_excludes_financial_industry"
                # 주기보고서를 공시 목록에 합쳐, 재무제표가 말하는 그 공시 시점을 실적 재료의
                # 날짜로 쓸 수 있게 한다. 목록은 접수번호에서 복원한 공시일을 갖는다.
                snapshot["filings"] = merge_periodic_filings(
                    snapshot.get("filings") or [], reports)
            except (requests.RequestException, ValueError, TypeError) as exc:
                print(f"{market} {symbol} DART financials unavailable ({type(exc).__name__})")
        snapshot["market"] = "US" if overseas else "KR"
        snapshot.update(company_quality_metrics(ticker, snapshot, now))
        snapshot["source_symbol"] = mapped_tickers[symbol]
        restore_business_profile(snapshot, cached_profiles.get(mapped_tickers[symbol], {}),
                                 datetime.now(now.tzinfo))
        snapshot.update(domestic_values.get(symbol, {}))
        apply_derived_valuation(snapshot, now)
        official_name = (US_SYMBOL_NAMES.get(symbol[4:]) if overseas else
                         KR_SYMBOL_NAMES.get(mapped_tickers[symbol]))
        if official_name:
            snapshot["entity_aliases"] = list(dict.fromkeys([*snapshot.get("entity_aliases", []), official_name]))
        company_events = company_news_events(snapshot,article_text)
        snapshot["event_analysis"] = analyze_events(snapshot, [*global_events, *company_events],
                                                     datetime.now(now.tzinfo), global_coverage)
        if history_prices is not None:
            try:
                data = history_prices[mapped_tickers[symbol]]
                benchmark = history_prices[index_symbol_for(mapped_tickers[symbol], market_code)]
                data = clean_prices(completed_daily_prices(data, market_code, through=cutoff))
                benchmark = clean_prices(completed_daily_prices(benchmark, market_code, through=cutoff))
                indicators = calculate_indicators(data, benchmark)
                underlying = history_prices.get(INVERSE_BENCHMARKS.get(mapped_tickers[symbol]))
                if underlying is not None:
                    underlying = completed_daily_prices(underlying, market_code, through=cutoff)
                attach_inverse_regime(indicators, mapped_tickers[symbol], underlying)
                snapshot["price_indicators"] = indicators
                from catalyst_policy import completed_bar_available_at
                snapshot['price_history']=[dict(date=day.date().isoformat(),close=float(bar['Close']),
                    available_at=completed_bar_available_at(day.date(),'US' if overseas else 'KR'))
                    for day,bar in data.tail(35).iterrows()]
            except (KeyError, ValueError, TypeError) as exc:
                snapshot["price_history_error"] = type(exc).__name__
        snapshot["available_at"] = datetime.now(now.tzinfo).isoformat()
        snapshot["checked_at"] = now.isoformat()
        snapshot["financial_status"] = "ok" if "operating_margin_pct" in snapshot else "unavailable"
        return symbol, snapshot, risks

    from analysis_batch import collect_company_results
    global_events, global_coverage = events_future.result()
    event_pool.shutdown(wait=False, cancel_futures=True)
    results = collect_company_results(fetch, symbols)
    snapshots = {symbol: snapshot for symbol, snapshot, _ in results}
    if overseas:
        apply_peer_valuations(snapshots, datetime.now(now.tzinfo))
    else:
        from valuation_data import expand_domestic_peer_valuations
        expand_domestic_peer_valuations(snapshots,cached_profiles,datetime.now(now.tzinfo))
    from economic_graph import save_profiles
    save_profiles(snapshots)
    for symbol, snapshot, risks in results:
        print(f"{market} {symbol} company context {json.dumps(snapshot, ensure_ascii=False)}", flush=True)
        for risk in risks:
            print(f"{market} {symbol} risk evidence {json.dumps(risk, ensure_ascii=False)}", flush=True)
    return snapshots, [risk for _, _, risks in results for risk in risks]


def domestic_research(market, symbols, now):
    url = "https://securities.miraeasset.com/bbs/board/message/list.do?categoryId=1800"
    # Only what the listing actually showed: a hard-coded record would inject evidence.
    verified = set()
    try:
        response = requests.get(url, timeout=8)
        response.raise_for_status()
        for row in re.findall(r"<tr\b[^>]*>(.*?)</tr>", response.text, re.I | re.S):
            cells = " ".join(unescape(re.sub(r"<[^>]+>", " ", row)).split())
            match = re.search(r"(\d{4}-\d{2}-\d{2}).*?\((\d{6})\s*/\s*([^()]+)\)", cells)
            if match:
                verified.add(match.groups())
        if len(verified) == 1:
            print(f"{market} domestic research listing returned no parseable rows")
    except requests.RequestException as exc:
        print(f"{market} domestic research listing unavailable ({type(exc).__name__})")
    evidence = []
    for day, symbol, grade in sorted(verified):
        stamp = datetime.fromisoformat(day).replace(tzinfo=KST) + timedelta(days=1)
        if symbol in symbols and now - timedelta(days=7) <= stamp < now:
            evidence.append({"kind": "research", "market": market, "symbol": symbol,
                             "available_at": stamp.isoformat(), "source": url,
                             "assessment": "supportive" if grade.strip() == "매수" else "neutral"})
    print(f"{market} recent domestic brokerage records: {len(evidence)}")
    return evidence


def research_evidence(market, symbols, now):
    if not market.startswith("US-"):
        return domestic_research(market, symbols, now)
    evidence = []
    for symbol in symbols:
        ticker = symbol[4:]
        try:
            grades = yf.Ticker(ticker).get_upgrades_downgrades().sort_index(ascending=False)
            for published, grade in grades.head(20).iterrows():
                stamp = published.to_pydatetime()
                # Yahoo's grade timestamps are UTC when the index has no timezone.
                stamp = stamp if stamp.tzinfo else stamp.replace(tzinfo=ZoneInfo("UTC"))
                if not now - timedelta(days=7) <= stamp < now:
                    continue
                opinion = str(grade.get("ToGrade", "")).strip().casefold()
                if not opinion or opinion == "nan":
                    continue
                strong = {"buy", "strong buy", "outperform", "overweight", "market outperform"}
                evidence.append({"kind": "research", "market": market, "symbol": symbol,
                                 "available_at": stamp.isoformat(),
                                 "assessment": "supportive" if opinion in strong else "neutral"})
        except Exception as exc:
            print(f"{ticker} research context unavailable ({type(exc).__name__})")
    print(f"{market} recent brokerage rating records: {len(evidence)}")
    return evidence


def scheduled_event_evidence(market, now, decision_at):
    """Screen the holding window and preceding 30 minutes against BLS releases."""
    url = "https://www.bls.gov/schedule/news_release/bls.ics"
    # Verified BLS November/December lists and Fed FOMC calendar.
    fallback = (
        "2026-11-13T08:30", "2026-11-17T08:30",
        "2026-11-18T14:00", "2026-11-20T10:00", "2026-12-01T10:00",
        "2026-12-02T10:00", "2026-12-04T08:30", "2026-12-08T08:30",
        "2026-12-09T14:00", "2026-12-10T08:30", "2026-12-15T08:30",
        "2026-12-16T10:00", "2026-12-17T08:30", "2026-12-18T10:00",
        "2026-12-30T10:00",
    )
    eastern = ZoneInfo("America/New_York")
    try:
        response = requests.get(url, timeout=8)
        response.raise_for_status()
        body = re.sub(r"\r?\n[ \t]", "", response.text)
        starts = []
        for event in body.split("BEGIN:VEVENT")[1:]:
            match = re.search(r"(?m)^DTSTART(?:;TZID=America/New_York)?:([0-9]{8}T[0-9]{6})(Z?)\r?$", event)
            if not match:
                raise ValueError("Unexpected BLS calendar timestamp")
            zone = ZoneInfo("UTC") if match[2] else eastern
            starts.append(datetime.strptime(match[1], "%Y%m%dT%H%M%S").replace(tzinfo=zone))
        if not starts or not min(starts) < decision_at < max(starts):
            raise ValueError("BLS calendar does not cover decision")
    except (requests.RequestException, ValueError) as exc:
        day = decision_at.astimezone(eastern).date().isoformat()
        if not "2026-11-14" <= day <= CHECKED_RELEASE_CALENDAR_THROUGH:
            # Past the checked list the release calendar cannot be asserted; say so
            # instead of implying a quiet day.
            print(f"{market} scheduled-event context unavailable ({type(exc).__name__}): "
                  f"{day} is outside the checked release calendar "
                  f"(through {CHECKED_RELEASE_CALENDAR_THROUGH}); event evidence missing",
                  flush=True)
            return []
        print(f"{market} using checked BLS/Fed calendar through 2026-12-30")
        starts = [datetime.fromisoformat(day).replace(tzinfo=eastern) for day in fallback]
    fed = [datetime.fromisoformat(day).replace(tzinfo=eastern)
           for day in ("2026-11-18T14:00", "2026-12-09T14:00")]
    starts.extend(fed)
    risk = any(decision_at - timedelta(minutes=30) <= at <= decision_at + timedelta(minutes=31)
               for at in starts)
    state = "risk" if risk else "clear"
    print(f"{market} scheduled BLS events: {state}")
    return [{"kind": "event", "market": market, "symbol": "*",
             "available_at": now.isoformat(), "assessment": state}]


def has_premarket_liquidity(rows, end):
    """Require trades in all three completed five-minute periods."""
    first = end - timedelta(minutes=15)
    buckets = set()
    seen = set()
    traded_value = 0.0
    for row in rows:
        try:
            stamp = datetime.strptime(row["xymd"] + row["xhms"], "%Y%m%d%H%M%S").replace(tzinfo=end.tzinfo)
            volume = int(row["evol"])
            price = float(row["last"])
        except (KeyError, TypeError, ValueError):
            continue
        if first <= stamp < end and stamp not in seen and volume > 0 and 5 <= price < float("inf"):
            seen.add(stamp)
            traded_value += price * volume
            buckets.add(int((stamp - first).total_seconds()) // 300)
    return len(buckets) == 3 and traded_value >= 100_000


# 동적 이슈 클러스터는 종목 묶음이다. KIS 거래대금 순위에는 ETF·ETN이 섞여 오므로
# 브랜드명으로 걸러 낸다(``instrument_rejection_reason``은 복잡상품만 본다).
FUND_NAME = re.compile(
    r"KODEX|TIGER|ARIRANG|KBSTAR|HANARO|KOSEF|TIMEFOLIO|KOACT|\bSOL\b|\bACE\b|\bPLUS\b|"
    r"\bRISE\b|ETF|ETN|레버리지|인버스", re.I)


def turnover_quote_rows(rows, market, limit=12):
    """KIS 장중 거래대금 순위 → 동적 이슈 클러스터 입력(고정 테마 바스켓 밖 종목만).

    2026-11-26 지시(바스켓 밖에서 거래대금이 몰며 같이 움직이는 종목을 잡아라)의 데이터원.
    바스켓에 이미 있는 종목은 테마 지표로 들어가므로 여기서 빼고, ETF·ETN은 이름 규칙으로
    거른다. 이 값은 테마 순위에 끼지 않고 동적 클러스터에만 쓰인다.
    """
    basket = {part for symbol in theme_membership('KR') for part in (symbol, symbol.split('.')[0])}
    today = datetime.now(KST).date().isoformat()
    quotes = []
    for row in rows or []:
        symbol = str(row.get('mksc_shrn_iscd') or '')
        if not re.fullmatch(r'[0-9A-Z]{6}', symbol) or symbol in basket:
            continue
        name = str(row.get('hts_kor_isnm') or symbol)
        if instrument_rejection_reason(symbol, name) is not None or FUND_NAME.search(name):
            continue
        try:
            turnover = float(row.get('acml_tr_pbmn') or 0)
            move = float(row.get('prdy_ctrt') or 0)
        except (TypeError, ValueError):
            continue
        if turnover <= 0 or not math.isfinite(turnover) or not math.isfinite(move):
            continue
        quotes.append(dict(symbol=symbol, name=name, return_pct=round(move, 2),
                           turnover=turnover, turnover_ratio=None, data_date=today,
                           intraday=True, outside_basket=True))
    quotes.sort(key=lambda quote: (-quote['turnover'], quote['symbol']))
    return quotes[:limit]


def turnover_quotes(market):
    return list(INTRADAY_RANK_QUOTES.get(market, []))


def known_kr_listings():
    """Resolve the listing venue before adding new local subscription symbols."""
    listings = {ticker[:6]: ticker for ticker in KR_SYMBOL_NAMES if ticker.endswith(('.KS', '.KQ'))}
    try:
        report = json.loads(Path('opening-scan/latest.json').read_text(encoding='utf-8'))
        listings.update({row['symbol'][:6]: row['symbol'] for row in report['results']
                         if row.get('market') == 'KR'
                         and re.fullmatch(r'[0-9]{6}\.(?:KS|KQ)', row.get('symbol') or '')})
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return listings


def domestic_leader_listing(leaders, previous_session, path=Path("opening-scan/latest.json")):
    """Restore venue by code before the history/company lookups use the suffix."""
    selected = {}
    try:
        with path.open(encoding="utf-8") as source:
            report = json.load(source)
    except (OSError, ValueError, TypeError):
        return selected
    if not isinstance(report,dict):
        return selected
    for row in report.get("results", ()):
        symbol = row.get("symbol") or ""
        if (row.get("market") == "KR" and re.fullmatch(r"[0-9A-Z]{6}\.K[QS]",symbol)
                and symbol[:6] in leaders and (row.get("indicators") or {}).get("data_date") == previous_session):
            selected[symbol[:6]] = symbol
    return selected


def korean_intraday_leaders(market, app_key, app_secret, watch=None, audit=None):
    base = "https://openapi.koreainvestment.com:9443"
    auth = requests.post(base + "/oauth2/tokenP", timeout=8, json={
        "grant_type": "client_credentials", "appkey": app_key, "appsecret": app_secret,
    })
    auth.raise_for_status()
    response = requests.get(
        base + "/uapi/domestic-stock/v1/quotations/volume-rank",
        headers={"authorization": "Bearer " + auth.json()["access_token"], "appkey": app_key,
                 "appsecret": app_secret, "tr_id": "FHPST01710000", "custtype": "P"},
        params={"FID_COND_MRKT_DIV_CODE": {"KRX": "J", "NXT": "NX"}[market],
                "FID_COND_SCR_DIV_CODE": "20171", "FID_INPUT_ISCD": "0000",
                "FID_DIV_CLS_CODE": "1", "FID_BLNG_CLS_CODE": "3",
                "FID_TRGT_CLS_CODE": "111111111", "FID_TRGT_EXLS_CLS_CODE": "0000000000",
                "FID_INPUT_PRICE_1": "", "FID_INPUT_PRICE_2": "",
                "FID_VOL_CNT": "", "FID_INPUT_DATE_1": ""},
        timeout=8,
    )
    response.raise_for_status()
    body = response.json()
    if body.get("rt_cd") != "0" or not isinstance(body.get("output"), list):
        raise RuntimeError("KIS 장중 거래대금 순위 응답 오류")
    ranked = select_intraday_leaders(body["output"], limit=30, outcomes=audit)
    INTRADAY_RANK_QUOTES[market] = turnover_quote_rows(body["output"], market)
    if watch is not None:
        watch.update(theme_watch.rank_watch(body["output"], fund_name=FUND_NAME))
        watch.update(theme_watch.rank_continuation_watch(
            body["output"], fund_name=FUND_NAME, listings=known_kr_listings(), exclude=watch))
    dart_key = os.getenv("DART_API_KEY", "").strip()
    catalysts = []
    if dart_key:
        try:
            catalysts = dart_contract_candidates(dart_key, ranked, datetime.now(KST))
            print(f"{market} 당일 공급계약 우선 감시: {', '.join(catalysts) or '없음'}")
        except (requests.RequestException, ValueError, TypeError) as exc:
            print(f"{market} DART 계약 후보 조회 실패 ({type(exc).__name__})")
    selected = split_leader_slots(catalysts, ranked, len(SYMBOLS))
    if audit is not None:
        for code in ranked:
            audit[code] = "leader_selected" if code in selected else "leader_slot_limit"
    return {symbol: ranked[symbol] for symbol in selected}


# Funds (KODEX 200, inverse and the like) top the turnover ranking on most days and used
# to take five of the nine leader slots. They keep up to this many; stocks fill the rest,
# and a fund still takes a slot that no ranked stock is left to fill.
LEADER_FUND_SLOTS = 2


def split_leader_slots(catalysts, ranked, total, fund_slots=LEADER_FUND_SLOTS):
    """Same-day contract catalysts first, then stocks in rank order, funds capped."""
    ordered = list(dict.fromkeys([*catalysts, *ranked]))
    fund = {code for code in ordered if FUND_NAME.search(str(ranked.get(code) or ""))}
    stocks = [code for code in ordered if code not in fund]
    funds = [code for code in ordered if code in fund]
    picked = stocks[:max(0, total - min(fund_slots, len(funds)))]
    picked += funds[:total - len(picked)]
    return [code for code in ordered if code in set(picked)]


def select_intraday_leaders(rows, limit=None, outcomes=None):
    limit = len(SYMBOLS) if limit is None else limit
    leaders = {}
    for row in rows:
        symbol = str(row.get("mksc_shrn_iscd") or "")
        if not re.fullmatch(r"[0-9A-Z]{6}", symbol):
            continue
        name = str(row.get("hts_kor_isnm") or symbol)
        try:
            turnover = int(row.get("acml_tr_pbmn") or 0)
            gain = float(row.get("prdy_ctrt") or 0)
        except (ValueError, TypeError):
            reason = "invalid_ranking_fields"
        else:
            if turnover < 1_000_000_000:
                reason = "below_live_rank_turnover"
            elif not 0 < gain <= theme_watch.LEADER_GAIN_CAP:
                reason = "outside_live_rank_gain"
            elif instrument_rejection_reason(symbol, name) is not None:
                reason = "instrument_excluded"
            elif symbol in leaders or len(leaders) < limit:
                leaders.setdefault(symbol, name)
                reason = "eligible"
            else:
                reason = "rank_limit"
        if outcomes is not None and symbol not in leaders:
            outcomes.setdefault(symbol, reason)
        elif outcomes is not None:
            outcomes[symbol] = "eligible"
        if outcomes is None and len(leaders) >= limit:
            break
    return leaders


def daily_candidates(previous_session, overseas=False, watch=None, issuer_at=None):
    if overseas:  # All US entry windows now use the broker's current multi-venue rank.
        return []
    report = Path("opening-scan/latest.json")
    if not overseas and report.is_file():
        try:
            source = json.loads(report.read_text(encoding="utf-8"))
            results = source["results"]
            if watch is not None:
                watch.update(theme_watch.opening_watch(source, previous_session.isoformat()))
            # 리스크 공시(최근 5세션 유증·CB·횡령·소송·최대주주변경 등)로 매수 후보에서
            # 배제된 종목은 장중 감시에도 올리지 않는다(2026-11-27 비차트 근거 안전장치).
            # 스캔이 남긴 `nonchart_risk`를 그대로 읽는다.
            risky = [item for item in results if item.get("nonchart_risk")]
            if risky:
                print(f"리스크 공시로 장중 감시 제외 {len(risky)}종목")
            fresh = [item for item in results if item["market"] == "KR"
                     and item["symbol"].endswith((".KS", ".KQ"))
                     and item["indicators"]["data_date"] == previous_session.isoformat()
                     and not item.get("nonchart_risk")
                     # Only the funds the scan kept as candidates (the most traded eight per
                     # market) may be watched intraday; a fund screened at fund level only is
                     # never an entry candidate.
                     and item.get("analysis_kind") != "fund_screen_only"]
            if fresh:
                from economic_graph import select_analysis_candidates
                event_symbols = [item["symbol"] for item in fresh
                    if any(link.get("direction",0)>0 for link in item.get("company_analysis",{}).get(
                        "event_analysis",{}).get("economic_graph",{}).get("links",[]))
                    or item.get("company_analysis",{}).get("event_analysis",{}).get(
                        "economic_graph",{}).get("expectation_links")]
                candidates = select_analysis_candidates(fresh,"KR",event_symbols,limit=len(SYMBOLS))
                issuer_watch = [item for item in fresh if item.get("issuer_catalyst_watch")][:2]
                candidates = list({item["symbol"]: item for item in [*issuer_watch, *candidates]}.values())
                if watch is not None and issuer_at is not None:
                    regular_codes = {item['symbol'].split('.')[0] for item in candidates}
                    for code, item in issuer_surge_watch.opening_symbols(
                            source, previous_session.isoformat(), issuer_at).items():
                        if code not in regular_codes:
                            watch.setdefault(code, item)
                    for code, item in opening_filing_watch(
                            [row for row in fresh if row['symbol'].split('.')[0] not in regular_codes
                             and row['symbol'].split('.')[0] not in watch], issuer_at).items():
                        watch[code] = item
                for item in candidates:
                    KR_SYMBOL_NAMES[item["symbol"]] = item.get("name") or item["symbol"]
                    KR_SYMBOL_NAMES[f"{item['symbol'].split('.')[0]}.KS"] = KR_SYMBOL_NAMES[item["symbol"]]
                print(f"국내 직전 거래일 스캔에서 장중 감시 종목 {len(candidates)}개 선정")
                return [item["symbol"].split(".")[0] for item in candidates]
        except (OSError, ValueError, KeyError, TypeError) as exc:
            print(f"직전 거래일 스캔 사용 실패 ({type(exc).__name__})")
    if not overseas:
        print("직전 거래일 전 종목 스캔 자료 없음: 기존 감시 목록 사용")
    tickers = [f"{symbol}.KS" for symbol in SYMBOLS]
    market = "US" if overseas else "KR"
    # 국내는 코스피·코스닥 지수를 모두 받아 종목이 상장된 시장의 지수로 판정한다. 코스피 하나로
    # 코스닥 종목을 재면 그 종목이 속하지 않은 시장의 국면이 붙는다(2026-11-26 전수점검).
    benchmark_symbols = MARKET_INDEX_SYMBOLS[market]
    prices = yf_download(
        list(dict.fromkeys([*tickers, *benchmark_symbols])), period="1y", interval="1d",
        auto_adjust=True, group_by="ticker", progress=False, threads=6, timeout=15,
    )
    if prices is None:
        print("시장 비교 자료 미확보: 일봉 후보 선정 보류")
        return []
    benchmarks = {}
    for name in benchmark_symbols:
        try:
            benchmarks[name] = clean_prices(prices[name].loc[prices[name].index.date <= previous_session])
        except (KeyError, ValueError):
            continue
    if not benchmarks:
        print("시장 비교 자료 미확보: 일봉 후보 선정 보류")
        return []
    candidates = []
    for ticker in tickers:
        try:
            history = prices[ticker]
            history = clean_prices(history.loc[history.index.date <= previous_session])
            if history.index[-1].date() != previous_session:
                continue
            benchmark = benchmarks.get(index_symbol_for(ticker, market))
            if benchmark is None:
                print(f"{index_symbol_for(ticker, market)} 지수 미확보: 국면 미확인으로 후보에서 제외 {ticker}")
                continue
            indicators = calculate_indicators(history, benchmark)
            signal = classify_signal(indicators)
            if signal["stage"] in {"장전 관찰 후보", "장중 조건부 진입 후보"}:
                candidates.append({"market": market, "symbol": ticker,
                                   "name": (US_SYMBOL_NAMES if overseas else KR_SYMBOL_NAMES).get(ticker, ticker),
                                   "indicators": indicators, "signal": signal})
        except (KeyError, ValueError):
            print(f"일봉 자료 제외: {ticker}")
    selected = rank_market_candidates(candidates, market, limit=len(SYMBOLS))
    return [f"DNAS{item['symbol']}" if overseas else item["symbol"].split(".")[0] for item in selected]

def update_bar(bars, slot, event_time, price, size):
    bar = bars.get(slot)
    if bar is None:
        # The slot's first trade is the opening price the catalyst gate compares against.
        bars[slot] = {"open": price, "high": price, "low": price, "close": price,
                      "last": event_time, "volume": size, "trade_value": price * size}
        return
    bar["high"] = max(bar["high"], price)
    bar["low"] = min(bar["low"], price)
    bar["volume"] += size
    bar["trade_value"] += price * size
    if event_time >= bar["last"]:
        bar["close"], bar["last"] = price, event_time


def valid_volume_baseline(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value > 0)


def volume_reference(bars, volume_baseline=None):
    """Reference volume for the third bar and the basis it came from."""
    average = (bars[0]["volume"] + bars[1]["volume"]) / 2
    if valid_volume_baseline(volume_baseline):
        return float(volume_baseline), "same_slot_prior_sessions"
    return average * OPENING_VOLUME_REFERENCE_SHARE, "opening_share_fallback"


def entry_gate_audit(bars,quote,at,baseline,context, *, volume_floor=STANDARD_BREAKOUT_VOLUME_RATIO):
    """Independent input/trigger checks. None means untested, never a failed strategy."""
    bars_ready=(set(bars)==OPENING_SLOTS and all(b.get("trade_value") and b.get("volume",0)>0
                                                 for b in bars.values()))
    stamp=swing_entry.stamp((quote or {}).get("event_time"))
    ratio=bars[2]["volume"]/baseline if bars_ready and valid_volume_baseline(baseline) else None
    return dict(complete_bars=bool(bars_ready),same_slot_baseline=valid_volume_baseline(baseline),
                opening_resistance=max(bars[0]["high"],bars[1]["high"]) if bars_ready else None,
                quote_age_ok=stamp is not None and timedelta(0)<=at-stamp<=timedelta(seconds=MAX_QUOTE_AGE),
                spread_ok=(0<quote["bid"]<=quote["ask"] and quote["spread_pct"]<=MAX_SPREAD_PCT) if quote else None,
                slot_3_break=bars[2]["close"]>max(bars[0]["high"],bars[1]["high"]) if bars_ready else None,
                same_slot_volume=round(ratio,3) if ratio is not None else None,
                slot_3_volume_2x=ratio>=STANDARD_BREAKOUT_VOLUME_RATIO if ratio is not None else None,
                slot_3_volume_floor=volume_floor,
                slot_3_volume_passed=ratio>=volume_floor if ratio is not None else None,context=context)


def evaluate_breakout(bars, quote, close_time, volume_baseline=None, *, min_volume_ratio=MIN_VOLUME_RATIO):
    if set(bars) != {0, 1, 2}:
        return "missing_bars", None
    if quote is None:
        return "missing_quote", None
    age = (close_time - datetime.fromisoformat(quote["event_time"])).total_seconds()
    if not 0 <= age <= MAX_QUOTE_AGE:
        return "stale_quote", None
    if quote["spread_pct"] > MAX_SPREAD_PCT:
        return "wide_spread", None
    reference, _basis = volume_reference(bars, volume_baseline)
    if reference <= 0 or bars[2]["volume"] / reference < min_volume_ratio:
        return "low_volume", None
    if bars[2]["close"] <= max(bars[0]["high"], bars[1]["high"]):
        return "no_price_breakout", None
    return "base_breakout", (bars[2]["volume"] / reference, quote["spread_pct"], bars[2]["close"])


def candidate_metrics(bars, quote, close_time, volume_baseline=None):
    return evaluate_breakout(bars, quote, close_time, volume_baseline)[1]


def evaluate_first_pullback(bars, quote, at, volume_baseline=None, *, overseas=False, fund=False,
                            volume_floor=STANDARD_BREAKOUT_VOLUME_RATIO):
    """Require a VWAP recovery, then the first completed retest and a confirming close."""
    if set(bars) != OPENING_SLOTS:
        return "missing_pullback_bars", None, None
    if quote is None:
        return "missing_quote", None, None
    age = (at - datetime.fromisoformat(quote["event_time"])).total_seconds()
    if not 0 <= age <= MAX_QUOTE_AGE:
        return "stale_quote", None, None
    if not 0 < quote["bid"] <= quote["ask"] or quote["spread_pct"] > MAX_SPREAD_PCT:
        return "wide_spread", None, None
    if any(not bar.get("trade_value") or bar["volume"] <= 0 for bar in bars.values()):
        return "vwap_unverified", None, None

    vwap = []
    trade_value = volume = 0
    for slot in sorted(bars):
        trade_value += bars[slot]["trade_value"]
        volume += bars[slot]["volume"]
        vwap.append(trade_value / volume)

    prior, breakout, pullback, confirmation = (bars[slot] for slot in range(1, 5))
    resistance = max(bars[0]["high"], prior["high"])
    reference, _ = volume_reference(bars, volume_baseline)
    ratio = breakout["volume"] / reference if reference > 0 else 0
    if ratio < volume_floor or breakout["close"] <= resistance:
        return "no_confirmed_breakout", None, None
    if prior["close"] > vwap[1] or breakout["close"] <= vwap[2]:
        return "vwap_not_recovered", None, None

    support = max(resistance, vwap[3])
    if not (support <= pullback["low"] <= support * (1 + MAX_BREAKOUT_EXTENSION)
            and pullback["volume"] < breakout["volume"]):
        return "first_pullback_not_supported", None, None
    raw_limit = Decimal(str(max(resistance, vwap[4]))) * (1 + Decimal(str(MAX_BREAKOUT_EXTENSION)))
    limit = floor_order_price(raw_limit, overseas=overseas, fund=fund)
    if not (confirmation["low"] >= support and confirmation["close"] > pullback["close"]
            and confirmation["close"] >= vwap[4]
            and max(resistance, vwap[4]) <= quote["bid"] <= quote["ask"] <= limit):
        return "pullback_entry_not_confirmed", None, None
    return "first_pullback_confirmed", (ratio, quote["spread_pct"], confirmation["close"]), limit


def evaluate_resistance_hold(bars, quote, at, volume_baseline=None, *, overseas=False, fund=False,
                             volume_floor=STANDARD_BREAKOUT_VOLUME_RATIO):
    """A separate volume-confirmed resistance break that does not require a pullback.

    The move must still hold the broken level and be tradable without chasing.
    Require a complete stream; do not infer market structure from a missing tape.
    """
    if set(bars) != OPENING_SLOTS or any(not bar.get("trade_value") for bar in bars.values()):
        return "breakout_data_unverified", None, None
    status, metrics = evaluate_breakout({i: bars[i] for i in range(3)}, quote, at, volume_baseline,
                                        min_volume_ratio=min(MIN_VOLUME_RATIO, volume_floor))
    if metrics is None:
        return status, None, None
    if metrics[0] < volume_floor:
        return "no_confirmed_breakout", None, None
    resistance = max(bars[0]["high"], bars[1]["high"])
    limit = floor_order_price(Decimal(str(resistance)) * (1 + Decimal(str(MAX_BREAKOUT_EXTENSION))),
                              overseas=overseas, fund=fund)
    if not (resistance < quote["bid"] <= quote["ask"] <= limit
            and all(bar["low"] >= resistance and resistance < bar["close"] <= limit
                    for bar in (bars[3], bars[4]))
            and bars[2]["close"] <= limit):
        return "breakout_hold_not_confirmed", None, None
    return "resistance_hold_confirmed", (metrics[0], metrics[1], bars[4]["close"]), limit


def intraday_instrument(symbol, overseas, company):
    ticker = symbol[4:] if overseas else symbol
    names = US_SYMBOL_NAMES if overseas else KR_SYMBOL_NAMES
    name = (names.get(ticker) if overseas else
            names.get(ticker + ".KS") or names.get(ticker + ".KQ")) or ticker
    return dict(symbol=symbol, name=name, company_analysis=company)


def intraday_asset_class(symbol, overseas, company=None):
    return classify_asset(intraday_instrument(symbol, overseas, company))[0]


# Read once per US run in main(); None (unread) never pauses anything.
US_MOOD = None
US_PAUSE_MOODS = {"하락", "변동성 큼"}


def evaluate_candidate(bars, quote, closes, window, symbol, evidence, overseas, observation_only=False, prior_highs=(), company=None, sectors=(), volume_baseline=None,
                       require_pullback=False, allow_resistance_hold=False, theme_observation=False,
                       continuation_watch=False, enforce_gain_cap=False, impulse_setup=None, rotation_allowed=True,
                       volume_alert_pilot=False, phase_volume_reference=None, technical_only_shadow=False):
    ticker = symbol[4:] if overseas else symbol
    instrument = intraday_instrument(symbol, overseas, company)
    name = instrument["name"]
    reason = instrument_rejection_reason(symbol, name)
    if reason:
        return reason, None
    market_code = "US" if overseas else "KR"
    if ((overseas or require_pullback) and quote is not None
            and not meets_price_floor(ticker, market_code, quote.get("ask", 0))):
        return "low_price", None
    company = company if company is not None else {}
    limit = None
    trigger = "vwap_first_pullback" if require_pullback else "breakout_v2"
    company.pop("volume_alert_experiment", None)
    company.pop("intraday_entry_rule", None)
    company.pop("continuation", None)
    company.pop("catalyst_entry_gate", None)
    company.pop("catalyst_track", None)
    catalyst = {}
    volume_floor = STANDARD_BREAKOUT_VOLUME_RATIO
    if not observation_only and not technical_only_shadow:
        from catalyst_track import confirmed_catalyst, entry_gate
        catalyst = confirmed_catalyst(company, closes, market_code) if company else {}
        if (require_pullback and evidence is not None and catalyst.get("eligible") is True
                and classify_asset(instrument)[0] == "stock" and valid_volume_baseline(volume_baseline)
                and not (theme_observation or continuation_watch or impulse_setup)):
            volume_floor = CATALYST_BREAKOUT_VOLUME_RATIO
    pilot = None
    if (volume_alert_pilot and not technical_only_shadow and not observation_only and require_pullback and evidence
            and not (theme_observation or continuation_watch or impulse_setup)
            and set(bars) == OPENING_SLOTS and valid_volume_baseline(volume_baseline)):
        from volume_alert_pilot import decision as trial_decision
        volume = bars[2].get("volume")
        trial_ratio = volume / volume_baseline if valid_volume_baseline(volume) else None
        pilot = trial_decision(enabled=True, window=window, kind=classify_asset(instrument)[0],
                               company=company, session=last_completed_session(market_code, closes).isoformat(),
                               ratio=trial_ratio, original=volume_floor, catalyst=catalyst.get("eligible") is True)
        if pilot:
            volume_floor = pilot["floor"]
    company["intraday_volume_floor"] = volume_floor
    if require_pullback:
        status, metrics, limit = evaluate_first_pullback(
            bars, quote, closes, volume_baseline,
            overseas=overseas, fund=classify_asset(instrument)[0] == 'fund', volume_floor=volume_floor)
        if pilot and metrics is not None:
            from phase_volume import matches, ratios
            phases = ratios(bars, phase_volume_reference)
            if matches(phases):
                pilot.update(phases=phases)
            else:
                status, metrics, limit = "experimental_pullback_volume_unconfirmed", None, None
        if metrics is None and allow_resistance_hold:
            alternative, alt_metrics, alt_limit = evaluate_resistance_hold(
                bars, quote, closes, volume_baseline, overseas=overseas,
                fund=classify_asset(instrument)[0] == 'fund', volume_floor=volume_floor)
            if alt_metrics is not None:
                trigger, status, metrics, limit = "resistance_hold", alternative, alt_metrics, alt_limit
        if metrics is None:
            return status, None
    else:
        status, metrics = evaluate_breakout(bars, quote, closes, volume_baseline)
    if not observation_only and metrics is not None and not valid_volume_baseline(volume_baseline):
        return "historical_volume_unverified", None
    if not observation_only:
        if catalyst.get("eligible"):
            # A confirmed catalyst is not an entry: it must be held above the session's open
            # on expanding same-time volume, or the market is selling the news.
            reference = None
            if {0, 1, 2}.issubset(bars):
                reference, _basis = volume_reference(bars, volume_baseline)
            tone = entry_gate((quote or {}).get("ask") or (quote or {}).get("price"),
                              (bars.get(0) or {}).get("open"),
                              bars[2]["volume"] / reference if reference and reference > 0 else None)
            company["catalyst_entry_gate"] = dict(tone, technical_route=trigger if metrics is not None else None)
            company["catalyst_track"] = catalyst
            if not tone["allowed"]:
                return tone["reason"], None
    if metrics is None:
        return status, None
    if observation_only or evidence is None:
        status = context_status(evidence or [], window, symbol, closes)
        return status if status != "supported" else "observation_only", (symbol, *metrics, None, None, None)
    if not require_pullback:
        limit = breakout_v2(bars, quote, closes, volume_baseline)
    if limit is None:
        return "strict_breakout_failed", None
    indicators = company.get('price_indicators') or {}
    over_cap = False
    previous = None
    if not overseas and (enforce_gain_cap or continuation_watch):
        previous = last_completed_session(market_code, closes).isoformat()
        if (not valid_volume_baseline(indicators.get('price')) or indicators.get('data_date') != previous):
            return "continuation_reference_unverified", None
        over_cap = surge_continuation.above_gain_cap(max(limit, quote['ask']), indicators['price'])
    continuation = over_cap or continuation_watch
    if continuation and volume_floor < STANDARD_BREAKOUT_VOLUME_RATIO and metrics[0] < STANDARD_BREAKOUT_VOLUME_RATIO:
        return "continuation_volume_unconfirmed", None
    if continuation and (not require_pullback or classify_asset(instrument)[0] != 'stock'):
        return "continuation_observation_only", None
    if impulse_setup:
        if (overseas or not require_pullback or classify_asset(instrument)[0] != 'stock'
                or indicators.get('data_date') != previous
                or company.get('filing_status') != 'checked'
                or company.get('nonchart_risk') or indicators.get('breakdown')):
            return "impulse_evidence_unverified", None
        if liquidity_rejection_reason(dict(instrument, indicators=indicators), "KR"):
            return "impulse_liquidity", None
        if metrics[0] < 2:
            return "impulse_volume_unconfirmed", None
        reference = impulse_setup.get('reference_close')
        anchor = impulse_setup.get('trigger')
        if (not valid_volume_baseline(reference) or not valid_volume_baseline(anchor)
                or abs(reference / indicators['price'] - 1) > .005):
            return "impulse_evidence_unverified", None
        # Use the impulse/pause high for this setup. Above the gain cap the independent
        # 20-day high and fresh overnight catalyst checks still apply below.
        if not continuation:
            cap = floor_order_price(Decimal(str(anchor)) *
                                    (1 + Decimal(str(MAX_BREAKOUT_EXTENSION))), overseas=False)
            if (bars[2]['close'] <= anchor
                    or min(bars[3]['low'], bars[4]['low'], quote['bid']) < anchor
                    or quote['ask'] > cap):
                return "impulse_retest_unconfirmed", None
            limit = min(limit, cap)
    if theme_observation or continuation:
        # This lane is observation by default. Require a fresh, independently confirmed
        # setup around a prior high, not just strength relative to the last close.
        if (not require_pullback or indicators.get('data_date') != last_completed_session(market_code, closes).isoformat()
                or company.get('filing_status') != 'checked'):
            return "theme_entry_evidence_unverified", None
        clean_highs = [value for value in prior_highs if valid_volume_baseline(value)]
        if not clean_highs:
            return "theme_prior_high_unverified", None
        prior_high = max(clean_highs)
        cap = floor_order_price(Decimal(str(prior_high)) *
                                (1 + Decimal(str(MAX_BREAKOUT_EXTENSION))), overseas=overseas)
        if (bars[2]['close'] <= prior_high
                or min(bars[3]['low'], bars[4]['low'], quote['bid']) < prior_high
                or quote['ask'] > cap):
            return "theme_prior_high_not_held", None
        limit = min(limit, cap)
    inverse = is_inverse(ticker if overseas else ticker + '.KS', name)
    if inverse:
        indicators = company.get("price_indicators", {})
        if indicators.get("data_date") != last_completed_session(market_code, closes).isoformat():
            return "inverse_underlying_unverified", None
        status = market_headwind_reason(indicators, {"symbol": ticker, "asset_type": "inverse_etf"})
        if status:
            return status, None
    status = context_status(evidence, window, symbol, closes, inverse_market_verified=inverse)
    if status != "supported":
        return status, None
    continuation_evidence = None
    if continuation:
        reason, continuation_evidence = surge_continuation.assess(
            company, instrument, bars, quote, metrics[0], closes, previous, catalyst)
        if reason:
            return reason, None
    applicable = [row for row in evidence if row.get("symbol") in (symbol, "*")
                  and row.get("market") in (window, "*")]
    forecast = build_company_forecast(company, company.get("price_indicators", {}),
                                      limit, closes, applicable, sectors,
                                      **({"theme_rotation": company["theme_rotation"],
                                          "live_volume_ratio": metrics[0]} if rotation_allowed and company.get("theme_rotation") else {}))
    company["forecast"] = forecast
    # Apply the same market/asset permission layer used by swing plans. Intraday
    # VWAP confirmation remains an execution trigger, not a replacement for context.
    from strategy_router import route_strategies, allows
    # Only the verified retest removes the prior-day overheat flag for this setup.
    # Keep the original observations and all market, breakdown and event protections.
    routing_indicators = dict(indicators, overheated=False) if theme_observation or continuation or impulse_setup else indicators
    routing_row = dict(instrument, indicators=routing_indicators,
                       strategy_market_context=company.get('strategy_market_context') or {},
                       nonchart_risk=company.get('nonchart_risk'))
    if inverse:
        routing_row['asset_type'] = 'inverse_etf'
    routing = route_strategies(routing_row, closes)
    company['strategy_context'] = routing
    selected = ('earnings_catalyst' if (company.get('catalyst_track') or {}).get('eligible')
                else 'bottom_rebound' if (impulse_setup or {}).get('source')
                in {swing_reclaim.SOURCE, impulse_watch.RECOVERY_SOURCE} else 'trend')
    if forecast["composite_score"] is None:
        return "composite_assessment_incomplete", None
    required = score_floor(instrument, selected)
    if forecast["composite_score"] < required or forecast["base_price"] <= limit:
        return "composite_outlook_not_positive", None
    reward = reward_check(instrument, limit, forecast["base_price"],
                          limit * (quote["bid"] / quote["ask"]))
    forecast["entry_requirements"] = dict(min_score=required, **reward)
    if not reward["allowed"]:
        return "insufficient_expected_reward", None
    if not allows(routing, selected):
        return 'strategy_market_mismatch', None
    # US 하락 or VIX 25+: no strategy beat buying any stock in 6 years of daily bars, so new
    # US buy alerts pause (market_mood). Inverse funds keep their own direction check.
    if overseas and not inverse and US_MOOD in US_PAUSE_MOODS:
        return 'us_market_mood_pause', None
    # The fixed stop is the instrument's own: −2% on a listed fund, −3% on a single stock.
    stop_pct = exit_policy_for(instrument).stop_pct
    stop = limit * (1 - stop_pct)
    if quote["bid"] <= stop:
        return "entry_below_fixed_stop", None
    if require_pullback:
        support = (max(bars[0]["high"], bars[1]["high"])
                   if trigger == 'resistance_hold' else bars[3]["low"])
        reason = support_stop_reason(quote["bid"], stop, support)
        if reason:
            return reason, None
    company["intraday_entry_rule"] = trigger
    if pilot:
        company["volume_alert_experiment"] = pilot
    if continuation_evidence:
        company["continuation"] = continuation_evidence
    label = {"resistance_hold": "초반 고점 돌파 후 지지",
             "vwap_first_pullback": "거래량 가중평균가 회복·첫 눌림 지지"}.get(trigger, "종합평가")
    if impulse_setup:
        label = {impulse_watch.RECOVERY_SOURCE: "급락 뒤 회복·고점 돌파 지지",
                 swing_reclaim.SOURCE: "거래량 동반 반등·저항 돌파 지지"}.get(
                     impulse_setup.get("source"), "첫 급등 뒤 재돌파·지지")
    projection = (forecast["base_price"], label)
    return "buy_signal", (symbol, *metrics, limit, stop, projection)


def late_subscription(rt_cd, received, opens, bars):
    """Whether a subscription ack leaves the symbol unusable for the opening decision.

    An ack that arrives after the open means the opening bars were missed — unless they
    were already collected before a reconnect, in which case the symbol is still valid.
    """
    return rt_cd != "0" or (received >= opens and not {0, 1, 2}.issubset(bars))


def required_context_ready(evidence, window, decision_at):
    """Only dated evidence actually available at the decision unlocks the scanner."""
    from signal_context import WINDOWS
    present = set()
    for row in evidence or ():
        kind = row.get("kind")
        if kind not in {"market","event"} or row.get("market") not in (window,"*"):
            continue
        try:
            issued = datetime.fromisoformat(row.get("available_at"))
        except (ValueError, TypeError):
            continue
        if issued.utcoffset() is not None and decision_at-WINDOWS[kind] <= issued < decision_at:
            present.add(kind)
    return present == {"market","event"}


async def collect(approval, market, symbols, opens, on_signal, samples_path, evidence=None,
                  observation_only=False, resistance=None, refresh_context=None, companies=None,
                  sector_snapshot=None, followup_minutes=30, volume_baseline=None,
                  reconnect_attempts=4, on_exit=None, decision_diagnostics=False, theme_observations=None,
                  trigger_reference=None, prebreak_hours=None, early_recoveries=None,
                  swing_pool=None, swing_alerts=False, swing_volume=None, retry_nxt=False, require_session_context=False,
                  catalyst_volume=None, bearish_pool=None, volume_alert_pilot=False, phase_history=None,
                  us_rotation=None):
    """Collect the opening bars, publish the decision once, then watch the sell rule.

    A dropped feed no longer ends the run. The session is re-opened with the bars already
    collected. US gaps are re-read from KIS; VWAP requires complete trade values,
    never inferred notional. Exit checks use bars after the signal.
    """
    resistance = resistance or {}
    theme_observations = theme_observations or {}
    early_recoveries = early_recoveries or {}
    closes = opens + timedelta(minutes=DECISION_MINUTES)
    feeds = FEEDS[market]
    pending = {(tr_id, symbol) for tr_id in feeds for symbol in symbols}
    rejected = set()
    bars = {symbol: {} for symbol in symbols}
    quotes = {}
    followup = {symbol: [] for symbol in symbols}
    after_bars = {symbol: {} for symbol in symbols}
    flags = {"evaluated": False, "published": None, "task": None,
             "refresh_task": None, "next_refresh": opens + timedelta(minutes=5),
             "deadline": closes, "source": None, "us_input_task": None}
    incomplete_tape = set()

    rest_quote_recovery = {}
    bearish_indices = {}
    us_rest_checks = {}
    us_rest_client = None
    premarket_book_checks = {}
    from us_premarket_books import SUPPORTED as US_PREMARKET, latest as latest_us_book, verified as verified_us_book
    us_premarket = samples_path.stem in US_PREMARKET and market == "US"
    swing_books = {}
    nxt_retry_task = None
    alerted = set()
    if retry_nxt and market=="NXT":
        from nxt_resubscribe import History, RecoveredTape
        nxt_history = History()
        recovered_tape = RecoveredTape()
    swing_volume = swing_volume if swing_volume is not None else (volume_baseline or {})

    def decide(rejected_set, source, decision_at=None):
        decision_at = decision_at or closes
        restricted = observation_only or (require_session_context and
                     not required_context_ready(evidence, samples_path.stem, decision_at))
        if market == "US":
            for code in symbols:
                if code in rejected_set:
                    continue
                quote = latest_us_book(quotes.get(code),rest_quote_recovery.get(code),code,decision_at)
                if quote is not None:
                    quotes[code] = quote
                elif (quotes.get(code) or {}).get("exchange",code[1:4]) != code[1:4]:
                    quotes.pop(code,None)
        candidates = []
        decisions = {}
        composite_scores = {}
        technical_conflict_shadow = {}
        for symbol in symbols:
            if symbol in rejected_set:
                decisions[symbol] = "subscription_failed"
                continue
            observation_status = OBSERVATION_STATUSES.get(theme_observations.get(symbol, {}).get("source"))
            if observation_status:
                decisions[symbol] = observation_status
                continue
            if (theme_observations.get(symbol) or {}).get("source") in {prebreak_watch.ENTRY_SOURCE, recovery_entry.SOURCE,
                                                                        "swing_research_only"}:
                decisions[symbol] = "prebreak_check_only"
                continue
            observed_bars = bars[symbol]
            if symbol in incomplete_tape:
                observed_bars = {slot: {**bar, "trade_value": None}
                                 for slot, bar in observed_bars.items()}
            rotation_allowed = True
            if samples_path.stem in {"US-early","US-late"}:
                from theme_rotation import confirm_us_premarket
                rotation_allowed = confirm_us_premarket(
                    ((companies or {}).get(symbol) or {}).get("theme_rotation"),
                    (sector_snapshot or {}).get("themes"), symbol[4:], decision_at)
            evaluation_args = (
                observed_bars, quotes.get(symbol), decision_at, samples_path.stem, symbol,
                evidence, market == "US", restricted, resistance.get(symbol, ()),
            )
            evaluation_options = dict(
                company=(companies or {}).get(symbol),
                sectors=(sector_snapshot or {}).get("rows", []),
                volume_baseline=(volume_baseline or {}).get(symbol), require_pullback=True,
                allow_resistance_hold=True, theme_observation=symbol in theme_observations
                                  and theme_observations[symbol].get("source") not in
                                  impulse_watch.RETEST_SOURCES | {NEWS_LEAD_SOURCE},
                impulse_setup=(theme_observations[symbol] if
                               theme_observations.get(symbol, {}).get("source") in impulse_watch.RETEST_SOURCES
                               else None),
                continuation_watch=theme_observations.get(symbol, {}).get("source")
                                   in {"rank_continuation", "intraday_theme"},
                enforce_gain_cap=True,
                **({"volume_alert_pilot": True, "phase_volume_reference": (phase_history or {}).get(symbol)}
                   if volume_alert_pilot and source == "stream" else {}),
                **({"rotation_allowed": False} if not rotation_allowed else {}),
            )
            status, candidate = evaluate_candidate(*evaluation_args, **evaluation_options)
            company = evaluation_options["company"] or {}
            gate = company.get("catalyst_entry_gate") or {}
            if (source == "stream" and not restricted and not gate.get("allowed")
                    and gate.get("technical_route") in {"vwap_first_pullback", "resistance_hold"}
                    and gate.get("reason") == status
                    and not any(evaluation_options[k] for k in
                                ("continuation_watch", "theme_observation", "impulse_setup"))):
                # The alternate route uses the ordinary volume floor and all shared quote,
                # event, stop and reward gates. Its candidate is never published or persisted
                # as a position; only the comparison outcome reaches the audit.
                from copy import deepcopy
                shadow = dict(evaluation_options, company=deepcopy(company),
                              technical_only_shadow=True, volume_alert_pilot=False)
                try:
                    alternate, _ = evaluate_candidate(*evaluation_args, **shadow)
                except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
                    alternate = "shadow_error"
                technical_conflict_shadow[symbol] = dict(
                    baseline=status, alternate=alternate, live=False, alternate_volume_floor=STANDARD_BREAKOUT_VOLUME_RATIO)
            decisions[symbol] = status
            composite_scores[symbol] = (companies or {}).get(symbol, {}).get("forecast", {}).get("composite_score")
            if candidate is not None:
                candidates.append(candidate)
        coverage = {"entry_gates": {
            code: entry_gate_audit(bars[code] if code not in rejected_set and code not in incomplete_tape else {},
                 quotes.get(code),decision_at,(volume_baseline or {}).get(code),
                 context_status(evidence or [],samples_path.stem,code,decision_at),
                 volume_floor=((companies or {}).get(code) or {}).get("intraday_volume_floor",
                                                                    STANDARD_BREAKOUT_VOLUME_RATIO))
            for code in symbols
        }}
        if source=="stream" and samples_path.stem in {"KRX","US-open"}:
            # Diagnostics only; failure must not affect the existing decision or send.
            try:
                from alternative_live_evidence import feed_observations
                observation=feed_observations(
                    window=samples_path.stem,market=market,opens=opens,at=decision_at,symbols=symbols,
                    bars=bars,quotes=quotes,gates=coverage["entry_gates"],rejected=rejected_set,
                    incomplete=incomplete_tape,companies=companies or {},max_quote_age=MAX_QUOTE_AGE)
                if observation is not None:
                    coverage["alternative_feed_observation"]=observation
            except (ValueError,TypeError,KeyError,AttributeError,OverflowError):
                print("Alternative feed diagnostics unavailable",flush=True)
        catalyst_conflicts = {}
        for code, status in decisions.items():
            gate = ((companies or {}).get(code) or {}).get("catalyst_entry_gate") or {}
            route = gate.get("technical_route")
            if not gate.get("allowed") and route and status == gate.get("reason"):
                catalyst_conflicts[code] = dict(technical_route=route, blocked_by=status)
        if catalyst_conflicts:
            coverage["catalyst_route_conflicts"] = catalyst_conflicts
        if technical_conflict_shadow:
            coverage["technical_conflict_shadow"] = technical_conflict_shadow
        used_rotation = {code: data for code in decisions
            if (data := ((companies or {}).get(code, {}).get("forecast") or {}).get("evidence", {}).get("theme_rotation"))}
        if used_rotation:
            coverage["theme_rotation_decisions"] = used_rotation
        timing = {code: data for code in decisions
            if (data := ((companies or {}).get(code, {}).get("forecast") or {}).get("evidence", {}).get("market_timing"))}
        if timing:
            coverage["market_timing"] = timing
        live_observations = {}
        if market == "KRX" and source == "stream":
            from kr_watch_handoff import quiet_lead_recheck
            quiet_checks = {}
            for code in symbols:
                if theme_observations.get(code, {}).get("source") != "supply_lead_quiet":
                    continue
                gate = coverage["entry_gates"][code]
                check = quiet_lead_recheck(gate, subscribed=code not in rejected_set)
                quiet_checks[code] = check
                if check == "observed":
                    live_observations[code] = dict(
                        name=intraday_instrument(code,False,(companies or {}).get(code))["name"],
                        tags=["전일 거래대금 미달·외인/기관 선행 수급 (관찰만)",
                              f"동시간 거래량 {gate['same_slot_volume']:.2f}배"])
            if quiet_checks:
                coverage["supply_lead_recheck"] = quiet_checks
            for code, (name, prior) in (trigger_reference or {}).items():
                if code in rejected_set or code in incomplete_tape or set(bars[code]) != OPENING_SLOTS:
                    continue
                tags = trigger_watch.live_tags(bars[code], prior, (volume_baseline or {}).get(code))
                if tags:
                    live_observations.setdefault(code, dict(name=name, tags=[]))["tags"].extend(tags)
            if live_observations:
                coverage['trigger_observations'] = live_observations
        if market == "KRX" and source == "stream" and (prebreak_hours is not None or early_recoveries):
            from catalyst_track import confirmed_catalyst
            shadow, early_shadow, alternatives = {}, {}, []
            previous = last_completed_session("KR", decision_at).isoformat()
            # Try the existing hour setup first, then the opening recovery if it fails.
            studies = [(code,hour,False) for code,hour in (prebreak_hours or {}).copy().items()]
            studies.extend((code,None,True) for code in early_recoveries)
            for code, hour, early in studies:
                if code in rejected_set or code in incomplete_tape or code not in decisions:
                    continue
                company = (companies or {}).get(code) or {}
                v = company.get("price_indicators") or {}
                setup = early_recoveries.get(code) if early else v.get(prebreak_watch.SOURCE)
                if early and any(a[0] == code for a in alternatives):
                    continue
                if (not setup or v.get("data_date") != previous
                        or classify_asset(intraday_instrument(code, False, company))[0] != "stock"
                        or liquidity_rejection_reason(dict(
                            intraday_instrument(code, False, company), indicators=v), "KR")):
                    continue
                catalyst = confirmed_catalyst(company, decision_at, "KR") or {}
                try:
                    fresh = datetime.fromisoformat(catalyst.get("observed_at", ""))
                    fresh = decision_at - timedelta(hours=24) <= fresh < decision_at
                except (TypeError, ValueError):
                    fresh = False
                if early:
                    if (setup.get("session") != previous or not prebreak_watch.positive(v.get("price"))
                            or abs(setup["reference_close"]/v["price"]-1)>.005
                            or restricted or v.get("market_lag_sessions") != 0
                            or company.get("filing_status") != "checked"
                            or v.get("breakdown") or v.get("overheated") or company.get("nonchart_risk")
                            or context_status(evidence or [],samples_path.stem,code,decision_at)!="supported"):
                        reason, plan = "context_unverified", None
                    else:
                        reason, plan = recovery_entry.assess(setup,bars[code],quotes.get(code),
                            decision_at,(volume_baseline or {}).get(code),spread_limit=MAX_SPREAD_PCT,
                            quote_age_limit=MAX_QUOTE_AGE)
                else:
                    reason, plan = prebreak_watch.assess(
                        setup, hour, quotes.get(code), decision_at, v.get("price"),
                        relative_ok=v.get("market_lag_sessions") == 0 and
                            prebreak_watch.positive(v.get("relative_strength")),
                        context_ok=(not restricted and company.get("filing_status") == "checked"
                                    and not (v.get("overheated") or v.get("breakdown") or company.get("nonchart_risk"))
                                    and context_status(evidence or [], samples_path.stem, code, decision_at) == "supported"),
                        catalyst=catalyst.get("eligible") is True and fresh,
                        technical_ok=(v.get("market_lag_sessions") == 0
                                      and v.get("market_above_ma20") is True
                                      and (v.get("relative_strength") or 0) >= .03),
                        spread_limit=MAX_SPREAD_PCT,
                        quote_age_limit=MAX_QUOTE_AGE)
                    if reason == "context_unverified" and company.get("filing_status") != "checked":
                        reason = "filing_feed_unverified"
                details = early_shadow if early else shadow
                details[code] = dict(status=reason, plan=plan, setup_source=recovery_entry.SOURCE if early else prebreak_watch.SOURCE,
                                    news_status=company.get("news_status"),
                                    filing_status=company.get("filing_status"),
                                    confirmed_positive_event=bool(catalyst.get("eligible") and fresh))
                if plan is None or decisions[code] not in {
                    "no_confirmed_breakout", "no_price_breakout", "low_volume",
                    "vwap_not_recovered", "first_pullback_not_supported", "pullback_entry_not_confirmed",
                    "prebreak_check_only",
                }:
                    continue
                from strategy_router import route_strategies
                instrument = intraday_instrument(code, False, company)
                route = route_strategies(dict(instrument, indicators=v,
                    strategy_market_context=company.get("strategy_market_context") or {},
                    nonchart_risk=company.get("nonchart_risk")), decision_at)
                if route["market_regime"] != "risk_on":
                    details[code]["status"] = "prebreak_market_block"
                    continue
                applicable = [r for r in evidence if r.get("symbol") in (code,"*")
                              and r.get("market") in (samples_path.stem,"*")]
                forecast = build_company_forecast(company,v,plan["entry"],decision_at,
                    applicable,(sector_snapshot or {}).get("rows",[]),
                    **({"theme_rotation": company["theme_rotation"], "live_volume_ratio": plan["volume_ratio"]}
                       if company.get("theme_rotation") else {}))
                score = forecast.get("composite_score")
                strategy = ("earnings_catalyst" if catalyst.get("kind") == "earnings_surprise"
                            else "bottom_rebound" if early else "trend")
                if score is None or score < score_floor(instrument,strategy):
                    details[code]["status"] = "prebreak_company_score_block"
                    continue
                sized = prebreak_watch.starter_plan(plan,quotes.get(code),bars[code],forecast.get("base_price"),
                                                  **({"stop_slots": (3,4)} if early else {}))
                if sized is None:
                    details[code]["status"] = "prebreak_size_or_reward_block"
                    continue
                model = v.get("early_surge") or {}
                ranking = model.get("rank_score") if model.get("high") else None
                alternatives.append((code,sized,forecast,ranking,model))
            if alternatives and len(candidates) < 5:
                code, plan, forecast, _, model = max(alternatives,
                    key=lambda r:(r[3] is not None,r[3] or 0,r[1]["actual_reward_risk"],r[0]))
                company = companies[code]
                company.update(prebreak_starter=plan, forecast=forecast, intraday_entry_rule="prebreak_starter")
                result = early_shadow if plan.get("evidence") == recovery_entry.SOURCE else shadow
                result[code].update(status="prebreak_starter",plan=plan, model=model)
                candidates.append((code,plan["volume_ratio"],quotes[code]["spread_pct"],plan["entry"],
                                   plan["entry"],plan["exit_stop"],(plan["target"],"돌파 전 소액 매수")))
                composite_scores[code] = forecast["composite_score"]
                if (result := forecast.get("evidence", {}).get("theme_rotation")):
                    coverage.setdefault("theme_rotation_decisions", {})[code] = result
                if (result := forecast.get("evidence", {}).get("market_timing")):
                    coverage.setdefault("market_timing", {})[code] = result
                decisions[code] = "prebreak_starter"
            coverage["prebreak_shadow"] = shadow
            if early_shadow:
                coverage["early_recovery_shadow"] = early_shadow
        peer_context = {}
        if swing_pool and market in {"NXT","KRX"}:
            studies, alternatives = {}, []
            previous = last_completed_session("KR", decision_at).isoformat()
            pool = {k:v for k,v in swing_pool.items() if k not in rejected_set and k not in incomplete_tape}
            for code in symbols:
                if code not in pool or not (company := (companies or {}).get(code)):
                    continue
                status = context_status(evidence or [], samples_path.stem, code, decision_at)
                peers = swing_entry.rotation(code,pool,bars,swing_volume,decision_at)
                if peers:
                    peer_context[code] = peers
                result = swing_entry.assess(code,intraday_instrument(code,False,company),company,
                    resistance.get(code,()), bars[code] if source=="stream" else {}, swing_books.get(code),
                    swing_volume.get(code), decision_at,previous,market,
                    supported=not restricted and status=="supported",peer=peers,
                    max_spread=MAX_SPREAD_PCT,max_age=MAX_QUOTE_AGE,
                    volume_pilot=volume_alert_pilot and source=="stream" and swing_alerts)
                result.update(legacy=decisions[code], context=status)
                studies[code]=result
                if (any(r[0]==code and r[4] is not None for r in candidates) or
                        decisions[code] in OBSERVATION_STATUSES.values()):
                    continue
                for path, checks in result["paths"].items():
                    if not (plan := checks.get("plan")):
                        continue
                    applicable=[r for r in evidence or () if r.get("symbol") in (code,"*")
                                and r.get("market") in (samples_path.stem,"*")]
                    v=company.get("price_indicators") or {}
                    forecast=build_company_forecast(company,v,plan["entry"],decision_at,applicable,
                                      (sector_snapshot or {}).get("rows",[]))
                    score=forecast.get("composite_score")
                    instrument=intraday_instrument(code,False,company)
                    checks["company"]=(score is not None and score>=score_floor(instrument,plan["route"]))
                    checks["target_verified"]=bool((forecast.get("base_price") or 0)>=plan["target"])
                    if checks["company"] and checks["target_verified"]:
                        alternatives.append((code,plan,forecast))
            if source=="stream":
                sampled = swing_entry.sampled_themes(pool,bars,swing_volume,decision_at,market)
                if sampled["rows"]:
                    coverage["swing_live_themes"] = sampled
            coverage["swing_research"] = dict(mode="alerts" if swing_alerts else "shadow",
                eligible_daily=len(swing_pool), live_slots=len(symbols), checked=studies)
            if swing_alerts and len([r for r in candidates if r[4] is not None]) < 5 and alternatives:
                code,plan,forecast = max(alternatives,key=lambda r: (not r[1].get("volume_alert_experiment"),
                                                r[1]["actual_reward_risk"],r[2]["composite_score"],r[0]))
                company = companies[code]
                company.update(prebreak_starter=plan, forecast=forecast, intraday_entry_rule="swing_starter")
                if plan.get("volume_alert_experiment"):
                    company["volume_alert_experiment"] = plan["volume_alert_experiment"]
                candidates = [r for r in candidates if r[0]!=code]
                candidates.append((code, plan["volume_ratio"], swing_books[code]["spread_pct"], plan["entry"],
                                   plan["entry"],plan["exit_stop"],(plan["target"],swing_entry.LABELS[plan["evidence"]])))
                decisions[code]="prebreak_starter"
                composite_scores[code]=forecast["composite_score"]
                studies[code]["alert_path"]=plan["evidence"]
        if market in {"NXT","KRX"}:
            instruments = {}
            for code in symbols:
                company = (companies or {}).get(code)
                if company and intraday_asset_class(code,False,company) == "stock":
                    instruments[code] = {**company,"name":KR_SYMBOL_NAMES.get(code+".KS") or
                                                          KR_SYMBOL_NAMES.get(code+".KQ") or code}
            checks = catalyst_volume_watch.assess(instruments,
                {code:bars[code] for code in symbols if source=="stream" and
                    code not in rejected_set and code not in incomplete_tape},
                catalyst_volume or {},decision_at,start=opens,peer_context=peer_context)
            coverage["catalyst_volume_watch"] = checks
        if market=="KRX" and bearish_pool:
            coverage["bearish_relative_watch"] = bearish_relative_watch.assess(
                bearish_pool,{code:bars[code] for code in bearish_pool if source=="stream"
                              and code not in rejected_set and code not in incomplete_tape},
                quotes,catalyst_volume or {},bearish_indices,opens,decision_at,
                risk={code for code in bearish_pool if ((companies or {}).get(code) or {}).get("nonchart_risk")})
        if market == "US" and source == "stream":
            # Counts only: acceptance alone does not prove live prices were received.
            coverage["stream_coverage"] = {symbol: {
                "accepted": symbol not in rejected_set,
                "completed_trade_bars": sorted(set(bars[symbol]) & OPENING_SLOTS),
                "complete_tape": symbol not in incomplete_tape and set(bars[symbol]) == OPENING_SLOTS,
                "quote_seen": symbol in quotes,
                "quote_source": (quotes.get(symbol) or {}).get("source","stream") if symbol in quotes else None,
                "historical_volume": valid_volume_baseline((volume_baseline or {}).get(symbol)),
                "kis_rest_recheck": us_rest_checks.get(symbol,{}),
            } for symbol in symbols}
        if us_premarket:
            coverage["premarket_book_verification"] = {
                code: {**premarket_book_checks.get(code,{}),
                       "fresh":code not in rejected_set and verified_us_book(quotes.get(code),code,decision_at),
                       "age_seconds": (decision_at-datetime.fromisoformat(quotes[code]["event_time"])).total_seconds()
                                      if quotes.get(code,{}).get("event_time") else None,
                       "source": (quotes.get(code) or {}).get("source","stream") if code in quotes else None}
                for code in symbols}
        if volume_alert_pilot and source=="stream":
            from phase_volume import ratios
            from volume_alert_pilot import verified_stock, daily_observations
            prior = last_completed_session("US" if market=="US" else "KR", decision_at).isoformat()
            for code in decisions:
                company = (companies or {}).get(code) or {}
                if (code in rejected_set or code in incomplete_tape
                        or context_status(evidence or [], samples_path.stem, code, decision_at) != "supported"
                        or not verified_stock(samples_path.stem, intraday_asset_class(code, market=="US", company),
                                              company, prior)):
                    continue
                research = daily_observations(company)
                if research:
                    obs = live_observations.setdefault(code, dict(
                        name=intraday_instrument(code,market=="US",company)["name"], tags=[]))
                    obs["tags"].extend(f"실험 · {tag} (완료 일봉, 매수 아님)" for tag in research)
            coverage["volume_phase_observation"] = {
                code: ratios(bars[code], history) for code, history in dict(phase_history or {}).items()
                if code in bars and code not in rejected_set and code not in incomplete_tape
                and set(bars[code]) == OPENING_SLOTS
            }
            coverage["volume_alert_experiment"] = {
                code: item["volume_alert_experiment"] for code, item in (companies or {}).items()
                if code in decisions and item.get("volume_alert_experiment")
            }
            if live_observations:
                coverage["trigger_observations"] = live_observations
        counts = {status: sum(value == status for value in decisions.values())
                  for status in sorted(set(decisions.values()))}
        from zero_signal_audit import live as signal_audit, volume_sensitivity
        coverage["signal_funnel_audit"] = signal_audit(
            decisions, coverage["entry_gates"], conflicts=catalyst_conflicts, assigned=symbols)
        coverage["volume_gate_sensitivity"] = volume_sensitivity(coverage["entry_gates"])
        print(f"{samples_path.stem} 판정 집계 {json.dumps(counts)} ({source})", flush=True)
        for symbol, status in decisions.items():
            gate = coverage["entry_gates"].get(symbol) or {}
            volume = gate.get("same_slot_volume")
            extra = (f" 돌파 {gate.get('slot_3_break')} 거래량 {volume:.2f}배"
                     if isinstance(volume, (int, float)) else "")
            print(f"{samples_path.stem} {symbol} 판정 {status}{extra}", flush=True)
        dump(samples_path.with_name(f"{samples_path.stem}-decisions-replay.json"),
             {"signal_at": decision_at.isoformat(), "counts": counts, "symbols": decisions,
              "composite_scores": composite_scores, "source": source,
              "theme_observations": theme_observations, **coverage}, indent=2)
        return dict(candidates=candidates, decisions=decisions, counts=counts,
                    composite_scores=composite_scores, source=source, decision_at=decision_at,
                    trigger_observations=live_observations, entry_gates=coverage["entry_gates"],
                    swing_live_themes=coverage.get("swing_live_themes"),
                    catalyst_watch=coverage.get("catalyst_volume_watch"),
                    supply_lead_recheck=coverage.get("supply_lead_recheck", {}),
                    bearish_watch=coverage.get("bearish_relative_watch"))

    def start_nxt_recovery():
        nonlocal nxt_retry_task
        if not retry_nxt or market!="NXT" or nxt_retry_task is not None:
            return
        from nxt_resubscribe import retry_targets, retry
        from rest_fallback import _client, nxt_recovery_snapshot, fresh_quote
        at=datetime.now(KST)
        deadline=datetime.combine(at.date(),time(8,50),KST)
        if at>=deadline:
            return
        unresolved=retry_targets(symbols,bars,quotes,at,swing_volume,
                                 rejected|incomplete_tape,skipped=alerted)
        if not unresolved:
            return
        clients=[None]
        lock=asyncio.Lock()

        async def read(symbol,r_opens,r_closes):
            if clients[0] is None:
                async with lock:
                    if clients[0] is None:
                        clients[0]=await asyncio.to_thread(_client)
            sample = await asyncio.to_thread(
                nxt_recovery_snapshot,clients[0],symbol,r_opens,r_closes,nxt_history)
            if sample.get("status") == "verified":
                recovered_tape.remember((r_opens,r_closes),symbol,sample)
            return sample

        async def recovered(code,sample,when,r_opens,r_closes):
            if sample.get("status")!="verified":
                return sample.get("status","provider_not_confirmed")
            company=(companies or {}).get(code) or {}
            context=context_status(evidence or [],"NXT",code,when)
            if (not fresh_quote(sample.get("book"),when) or
                    not swing_entry.tape_ok(sample.get("bars") or {},when,require_cash=False)):
                return "wait_for_fresh_window"
            peer = recovered_tape.peers(
                (r_opens,r_closes),code,swing_pool or {},when,
                stream=({s:b for s,b in bars.items() if s not in rejected and s not in incomplete_tape},
                        swing_volume) if (r_opens,r_closes)==(opens,closes) else None)
            result=swing_entry.assess(code,intraday_instrument(code,False,company),company,
                  resistance.get(code,()),sample["bars"],sample["book"],sample["swing_baseline"],when,
                  last_completed_session("KR",when).isoformat(),"NXT",supported=not observation_only and context=="supported"
                      and (not require_session_context or required_context_ready(evidence,"NXT",when)),peer=peer,
                  max_spread=MAX_SPREAD_PCT,max_age=MAX_QUOTE_AGE)
            findings[code]=result
            if code in alerted or theme_observations.get(code,{}).get("source") in OBSERVATION_ONLY_SOURCES:
                return "verified"
            alternatives=[checks["plan"] for checks in result["paths"].values() if checks.get("plan")]
            if not alternatives:
                return "verified"
            plan=max(alternatives,key=lambda p:p["actual_reward_risk"])
            applicable=[r for r in evidence or () if r.get("symbol") in (code,"*")
                        and r.get("market") in ("NXT","*")]
            forecast=build_company_forecast(company,company.get("price_indicators") or {},
                     plan["entry"],when,applicable,(sector_snapshot or {}).get("rows",[]))
            score=forecast.get("composite_score")
            findings[code]["company_ok"]=bool(score is not None and score>=score_floor(
                                   intraday_instrument(code,False,company),plan["route"]))
            findings[code]["target_ok"]=(forecast.get("base_price") or 0)>=plan["target"]
            if not swing_alerts or not findings[code]["company_ok"] or not findings[code]["target_ok"]:
                return "verified"
            when_ready = datetime.now(KST)
            if when_ready >= deadline:
                return "session_closed"
            if not fresh_quote(sample["book"],when_ready):
                return "wait_for_fresh_window"
            company.update(prebreak_starter=plan,forecast=forecast,intraday_entry_rule="swing_starter")
            candidate=(code,plan["volume_ratio"],sample["book"]["spread_pct"],plan["entry"],
                       plan["entry"],plan["exit_stop"],(plan["target"],swing_entry.LABELS[plan["evidence"]]))
            payload=dict(decision_at=when,counts={"prebreak_starter":1},retry=True)
            alerted.add(code)
            if decision_diagnostics:
                await asyncio.to_thread(on_signal,[candidate],payload)
            else:
                await asyncio.to_thread(on_signal,[candidate])
            return "verified"

        findings={}
        async def run():
            state=await retry(unresolved,deadline,read,recovered,now=lambda:datetime.now(KST))
            dump(samples_path.with_name("NXT-recovery-replay.json"),dict(
                 mode="alerts" if swing_alerts else "shadow", date=at.date().isoformat(),
                 scheduled=len(unresolved), outcomes=state, reassessments=findings))
        nxt_retry_task=asyncio.create_task(run())

    def publish(rejected_set, source, decision_at=None):
        payload = decide(rejected_set, source, decision_at)
        ordered = sorted(payload["candidates"],
                         key=lambda row: (bool(((companies or {}).get(row[0]) or {}).get("volume_alert_experiment")),
                                          payload["decisions"].get(row[0]) == "prebreak_starter",
                                          -(payload["composite_scores"].get(row[0]) or 0), -row[1], row[0]))
        flags["published"] = payload
        flags["evaluated"] = True
        flags["source"] = source
        alerted.update(r[0] for r in ordered if r[4] is not None)
        start_nxt_recovery()
        if nxt_retry_task is not None and not ordered:
            # Send the factual opening status once; a later verified recovery can
            # still send a distinct fresh signal through the existing retry path.
            payload["recovery_pending"] = True
        args = (ordered, payload) if decision_diagnostics else (ordered,)
        return asyncio.create_task(asyncio.to_thread(on_signal, *args))

    async def recover_us_inputs():
        from us_kis_recovery import repair
        us_rest_checks.update(await repair(us_rest_client, symbols, bars, quotes,
            rest_quote_recovery, rejected, incomplete_tape, opens, closes, lambda:datetime.now(KST)))

    async def session():
        from scanner_launch import feed_is_silent
        pending.clear()
        pending.update((tr_id, symbol) for tr_id in feeds for symbol in symbols
                       if symbol not in rejected)
        async with connect(FEED_URL, open_timeout=15, close_timeout=3) as socket:
            for tr_id, symbol in sorted(pending):
                await socket.send(json.dumps(subscription(approval, tr_id, symbol)))
            connected_at = datetime.now(KST)
            last_market_frame = None
            async def consume(raw, received):
                nonlocal last_market_frame
                if raw.startswith("{"):
                    status = json.loads(raw)
                    header = status.get("header", {})
                    if header.get("tr_id") == "PINGPONG":
                        await socket.pong(raw.encode("utf-8"))
                        return
                    pair = (header.get("tr_id"), header.get("tr_key"))
                    if us_rotation is not None and us_rotation.ack(status, received):
                        return
                    if pair in pending:
                        pending.remove(pair)
                        if late_subscription(status.get("body", {}).get("rt_cd"), received,
                                             opens, bars[pair[1]]):
                            rejected.add(pair[1])
                    return
                for item in parse_records(raw, feeds, received):
                    if us_rotation is not None and us_rotation.observe(item, received):
                        continue
                    symbol = item["symbol"]
                    if market == "US" and not symbol.startswith(("DNAS", "DNYS", "DAMS")):
                        matches = [key for key in bars if key[4:] == symbol]
                        if len(matches) != 1:
                            continue
                        symbol = matches[0]
                    event_time = datetime.fromisoformat(item["event_time"])
                    if symbol not in bars or symbol in rejected or not opens <= event_time:
                        continue
                    if not -1 <= item["lag_seconds"] <= MAX_QUOTE_AGE:
                        if not flags["evaluated"] and item["kind"] == "trade" and event_time < closes and received < closes:
                            incomplete_tape.add(symbol)
                        continue
                    last_market_frame = received
                    if flags["evaluated"] or (market == "US" and received >= closes):
                        if not flags["evaluated"] and item["kind"] == "quote":
                            from us_kis_recovery import late_stream_book_ok
                            if (late_stream_book_ok(item, symbol, received, opens)
                                    and (symbol not in quotes or item["event_time"] >= quotes[symbol]["event_time"])):
                                quotes[symbol] = item
                        if item["kind"] == "quote" and event_time >= closes and received <= flags["deadline"]:
                            followup[symbol].append({"at": received.isoformat(), "bid": item["bid"], "ask": item["ask"]})
                        elif item["kind"] == "trade" and event_time >= closes and (received <= flags["deadline"] or not flags["evaluated"]):
                            slot = int((event_time - closes).total_seconds()) // BAR_SECONDS
                            update_bar(after_bars[symbol], slot, event_time, item["price"], item["size"])
                    elif received < closes and event_time < closes and item["kind"] == "trade":
                        slot = int((event_time - opens).total_seconds()) // BAR_SECONDS
                        update_bar(bars[symbol], slot, event_time, item["price"], item["size"])
                        if market=="KRX" and event_time == bars[symbol][slot]["last"]:
                            bars[symbol][slot]["kis_execution"] = item.get("kis_execution")
                    elif received < closes and event_time < closes and item["kind"] == "quote" and (
                        symbol not in quotes or item["event_time"] >= quotes[symbol]["event_time"]
                    ):
                        quotes[symbol] = item

            while True:
                received = datetime.now(KST)
                if not flags["evaluated"] and feed_is_silent(
                        received, opens, closes, connected_at, last_market_frame):
                    raise TimeoutError("KIS connection open but no fresh market frames")
                refresh_task = flags["refresh_task"]
                if refresh_task is not None and refresh_task.done():
                    try:
                        refreshed, events = refresh_task.result()
                        if not flags["evaluated"]:
                            if companies is not None:
                                companies.update(refreshed)
                            evidence.extend(events)
                            dump(Path("signal-context.json"), evidence)
                            print(f"{samples_path.stem} 기업·뉴스 갱신 완료 {received.isoformat()}", flush=True)
                        else:
                            print(f"{samples_path.stem} 판정 후 도착한 기업·뉴스 자료 제외", flush=True)
                    except Exception as exc:
                        print(f"{samples_path.stem} 기업·뉴스 갱신 실패 ({type(exc).__name__})", flush=True)
                    flags["refresh_task"] = None
                if (refresh_context is not None and not flags["evaluated"] and received < closes
                        and received >= flags["next_refresh"] and flags["refresh_task"] is None):
                    flags["refresh_task"] = asyncio.create_task(asyncio.to_thread(refresh_context))
                    flags["next_refresh"] = received + timedelta(minutes=5)
                if us_rotation is not None:
                    # Never compete with the quote/bar rescue around the primary decision.
                    # All original subscriptions, entry and exit state stay independent.
                    safe = (not pending and not rejected and received >= opens
                            and received < flags["deadline"]-timedelta(seconds=90)
                            and (received < closes-timedelta(minutes=2)
                                 or (flags["evaluated"] and received >= closes+timedelta(minutes=2))))
                    await us_rotation.tick(socket,approval,received,allow=safe)
                seconds_left = (flags["deadline"] - received).total_seconds()
                if seconds_left <= 0:
                    if flags["evaluated"]:
                        break
                    if flags["us_input_task"] is None:
                        rejected.update(symbol for _, symbol in pending)
                        print(f"{market} 구독 검증 {len(symbols) - len(rejected)}/{len(symbols)}")
                    if market == "US":
                        repair_task = flags["us_input_task"]
                        if repair_task is None:
                            repair_task = flags["us_input_task"] = asyncio.create_task(recover_us_inputs())
                        if not repair_task.done():
                            try:
                                raw = await asyncio.wait_for(socket.recv(decode=True), .15)
                            except TimeoutError:
                                continue
                            received = datetime.now(KST)
                            # Process quotes while REST is running; completed-window bars stay frozen.
                            await consume(raw, received)
                            continue
                        repair_task.result()
                    if len(rejected) == len(symbols) and market != "US":
                        start_nxt_recovery()
                        break
                    decision_at = datetime.now(KST) if us_rest_checks else closes
                    flags["task"] = publish(rejected, "stream", decision_at)
                    flags["deadline"] = closes + timedelta(minutes=followup_minutes, seconds=30)
                    continue
                try:
                    raw = await asyncio.wait_for(socket.recv(decode=True), min(seconds_left, 2 if us_rotation else 60))
                except TimeoutError:
                    continue
                await consume(raw, datetime.now(KST))

    async def rescue_us_books():
        # Prepare the existing KIS session before the verdict; repeated book reads
        # must not wait for chart completion.
        nonlocal us_rest_client
        from rest_fallback import overseas_quote, _client
        from us_premarket_books import recover
        await asyncio.sleep(max(0,(closes-datetime.now(KST)).total_seconds()-45))
        try:
            us_rest_client = await asyncio.to_thread(_client)
        except (RuntimeError, requests.RequestException, ValueError, OSError):
            for c in symbols:
                premarket_book_checks[c] = {"attempts":0,"last_result":"provider_unavailable"}
            return
        await asyncio.sleep(max(0,(closes-datetime.now(KST)).total_seconds()-26))
        async def read(code):
            return await asyncio.to_thread(overseas_quote,us_rest_client,code[4:],code[1:4])
        await recover(symbols,closes,read,quotes,rest_quote_recovery,premarket_book_checks,
                      lambda code: code not in rejected, lambda:datetime.now(KST))

    async def capture_swing_books():
        from execution_quotes import swing_book
        from rest_fallback import _client
        await asyncio.sleep(max(0, (closes-datetime.now(KST)).total_seconds()-35))
        try:
            client = await asyncio.to_thread(_client)
        except (RuntimeError, requests.RequestException, ValueError):
            return
        await asyncio.sleep(max(0, (closes-datetime.now(KST)).total_seconds()-8))
        ordered = sorted((code for code in symbols if code not in rejected and code not in incomplete_tape
                          and code in (companies or {}) and code in swing_pool
                          and swing_entry.tape_ok(bars[code],require_cash=False) and swing_entry.positive(swing_volume.get(code))
                          and (bars[code][2]["volume"]+bars[code][3]["volume"])/(2*swing_volume[code]) >= 1.8),
                         key=lambda code:(not swing_pool[code]["catalyst"],
                              -(bars[code][2]["volume"]+bars[code][3]["volume"])/(2*swing_volume[code]),code))
        async def fetch(code):
            try:
                book = await asyncio.to_thread(swing_book,client,code,market,datetime.now(KST))
            except (RuntimeError, requests.RequestException, ValueError, TypeError, KeyError):
                return
            if book and datetime.now(KST)<closes:
                swing_books[code]=book
        await asyncio.gather(*(fetch(code) for code in ordered[:4]))

    async def capture_bearish_indices():
        from rest_fallback import _client
        await asyncio.sleep(max(0,(closes-datetime.now(KST)).total_seconds()-60))
        try:
            client = await asyncio.to_thread(_client)
        except (RuntimeError,requests.RequestException,ValueError,OSError):
            return
        await asyncio.sleep(max(0,(closes-datetime.now(KST)).total_seconds()-9))
        async def get(code):
            try:
                result = await asyncio.to_thread(bearish_relative_watch.read_index,client,code,opens)
                if result and datetime.now(KST)<closes:
                    bearish_indices[code]=result
            except (RuntimeError,requests.RequestException,ValueError,TypeError,KeyError,OSError):
                return
        index_codes = {bearish_relative_watch.INDEX[row["symbol"][-3:]] for row in bearish_pool.values()
                       if row["symbol"][-3:] in bearish_relative_watch.INDEX}
        await asyncio.gather(*(get(code) for code in index_codes))

    bearish_task = asyncio.create_task(capture_bearish_indices()) if market=="KRX" and bearish_pool else None
    swing_task = (asyncio.create_task(capture_swing_books())
                  if swing_pool and swing_entry.in_session(market,closes) else None)
    if market == "US":
        recovery_task = asyncio.create_task(rescue_us_books())
    else:
        recovery_task = None
    attempts = 0
    while True:
        try:
            await session()
            break
        except (WebSocketException, OSError, TimeoutError, asyncio.IncompleteReadError, json.JSONDecodeError) as exc:
            attempts += 1
            if us_rotation is not None and not us_rotation.frozen:
                us_rotation.freeze("primary_socket_reconnected")
            if not flags["evaluated"] and datetime.now(KST) >= opens:
                incomplete_tape.update(symbols)
            if attempts > reconnect_attempts or datetime.now(KST) >= closes + timedelta(minutes=2):
                print(f"{market} 실시간 재연결 종료 ({type(exc).__name__})", flush=True)
                break
            print(f"{market} 실시간 연결 끊김 ({type(exc).__name__}) · 재연결 {attempts}/{reconnect_attempts}", flush=True)
            await asyncio.sleep(RECONNECT_BACKOFF_SECONDS[min(attempts - 1, len(RECONNECT_BACKOFF_SECONDS) - 1)])

    if us_rotation is not None:
        report = us_rotation.finish()
        samples_path.with_name(f"{samples_path.stem}-rotation-replay.json").write_text(
            json.dumps(report,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
        print("US_ROTATION="+json.dumps({k:v for k,v in report.items()
                                        if k not in {"rounds","observations"}},ensure_ascii=False),flush=True)
    if bearish_task is not None and not bearish_task.done():
        bearish_task.cancel()
    if swing_task is not None and not swing_task.done():
        swing_task.cancel()
    if not flags["evaluated"] and market == "US":
        await asyncio.sleep(max(0,(closes-datetime.now(KST)).total_seconds()))
        from us_kis_recovery import GRACE
        if datetime.now(KST) < closes+GRACE:
            if flags["us_input_task"] is None:
                rejected.update(symbol for _, symbol in pending)
                await recover_us_inputs()
            else:
                await flags["us_input_task"]
        else:
            if flags["us_input_task"] is not None:
                await flags["us_input_task"]
            rejected.update(symbols)
        flags["task"] = publish(rejected, "stream", datetime.now(KST) if us_rest_checks else closes)
    if not flags["evaluated"]:
        start_nxt_recovery()
        from rest_fallback import market_snapshot
        try:
            rest_bars, rest_quotes = await asyncio.to_thread(
                market_snapshot,"US" if market=="US" else market,symbols,opens,closes)
        except Exception as exc:
            rest_bars, rest_quotes = {}, {}
            print(f"{market} REST 5분봉 대체 수집 실패 ({type(exc).__name__})", flush=True)
        if rest_bars:
            for symbol, found in rest_bars.items():
                bars[symbol] = found
            quotes.update(rest_quotes)
            print(f"{market} REST 5분봉 {len(rest_bars)}종목 · 호가 {len(rest_quotes)}종목", flush=True)
            # The bars are the opening bars, but the quote is taken now: the decision time
            # used to age-check that quote is therefore now, not the planned close time.
            rejected.difference_update(rest_bars)
            flags["task"] = publish(rejected, "rest", datetime.now(KST))
        else:
            start_nxt_recovery()
            if nxt_retry_task is None:
                raise RuntimeError(f"{market} 실시간·REST 모두 시세를 받지 못해 판정할 수 없습니다")

    if recovery_task is not None and not recovery_task.done():
        recovery_task.cancel()
    with samples_path.open("w", encoding="utf-8") as output:
        for symbol in symbols:
            if symbol in rejected or set(bars[symbol]) != OPENING_SLOTS:
                continue
            quote = quotes.get(symbol)
            before = [{"at": quote["event_time"], "bid": quote["bid"], "ask": quote["ask"]}] if quote else []
            row = {
                "market": samples_path.stem,
                "symbol": symbol,
                "signal_at": flags["published"]["decision_at"].isoformat(),
                "bar_window_end": closes.isoformat(),
                "daily_eligible": True,
                "entry_rule": (companies or {}).get(symbol, {}).get("intraday_entry_rule")
                              or "vwap_first_pullback",
                "asset_class": intraday_asset_class(symbol, market == "US", (companies or {}).get(symbol)),
                "strategy_context": (companies or {}).get(symbol, {}).get('strategy_context'),
                "continuation": (companies or {}).get(symbol, {}).get("continuation"),
                "entry_decision": (flags["published"] or {}).get("decisions", {}).get(symbol),
                # The same clock-slot volume the live decision used, so a replay applies
                # the operating rule instead of its opening-share fallback.
                "volume_baseline": (volume_baseline or {}).get(symbol),
                "entry_volume_floor": (companies or {}).get(symbol, {}).get(
                    "intraday_volume_floor", STANDARD_BREAKOUT_VOLUME_RATIO),
                "prior_highs": resistance.get(symbol, []),
                "bars": [
                    {"start": (opens + timedelta(minutes=5 * slot)).isoformat(),
                     **{key: bar[key] for key in ("high", "low", "close", "volume")},
                     "trade_value": None if symbol in incomplete_tape else bar.get("trade_value")}
                    for slot, bar in sorted(bars[symbol].items())
                ],
                "quotes": before + followup[symbol],
                "post_bars": [
                    {"start": (closes + timedelta(minutes=5 * slot)).isoformat(),
                     **{key: bar[key] for key in ("high", "low", "close", "volume")}}
                    for slot, bar in sorted(after_bars[symbol].items())
                ],
            }
            output.write(dumps(row) + "\n")
    if flags["task"] is not None:
        await flags["task"]
    if nxt_retry_task is not None:
        await nxt_retry_task
    if flags["refresh_task"] is not None:
        try:
            await flags["refresh_task"]
        except Exception as exc:
            print(f"{samples_path.stem} 기업·뉴스 갱신 종료 ({type(exc).__name__})", flush=True)
    if on_exit is not None and flags["published"] and flags["published"]["candidates"]:
        decisions = exit_watch(flags["published"]["candidates"], bars, after_bars, closes,
                               observed_quotes=followup)
        if decisions:
            try:
                await asyncio.to_thread(on_exit, decisions)
            except Exception as exc:
                print(f"{samples_path.stem} 매도 규칙 점검 알림 실패 ({type(exc).__name__})", flush=True)


def exit_watch(candidates, bars, after_bars, closes, observed_quotes=None):
    """Apply the sell rule to the bars observed after each delivered signal.

    The entry is the signal's limit price, not a confirmed fill, and every alert built from
    this says so. The stop is the one the signal was made on, read back from the signal's
    own fixed stop (row[5]) so a fund keeps −2% and a single stock keeps −3%. Without
    post-signal bars, or without a pre-entry volume baseline, the rule keeps its fixed
    +6% branch and reports that the surge could not be confirmed.
    """
    from exit_policy import ExitPolicy, evaluate_series, starter_exit_policy
    decisions = []
    for row in candidates:
        if row[4] is None:
            continue
        symbol = row[0]
        observations = []
        for slot, bar in sorted((after_bars.get(symbol) or {}).items()):
            observations.append(dict(at=closes + timedelta(minutes=5 * (slot + 1)), price=bar["close"],
                                     open=bar.get('open'),
                                     volume=bar["volume"], high=bar["high"], low=bar["low"]))
        bar_mode = True
        if observed_quotes is not None:
            # Volume of a completed bar can inform a later quote; never an earlier one.
            bar_observations = observations
            observations = []
            for quote in observed_quotes.get(symbol) or []:
                at = datetime.fromisoformat(quote['at'])
                completed = [bar for bar in bar_observations if bar['at'] <= at]
                observations.append(dict(at=at, price=quote['bid'],
                                         volume=completed[-1]['volume'] if completed else None))
            bar_mode = False
        if not observations:
            if observed_quotes is not None:
                decisions.append(dict(symbol=symbol, entry=row[4],
                                      decision=dict(action="unknown", reason="missing_followup_quote")))
            continue
        opening = bars.get(symbol) or {}
        baseline = [opening[slot]["volume"] for slot in (0, 1) if slot in opening]
        policy = DEFAULT_EXIT_POLICY
        fixed_stop = row[5]
        if (isinstance(fixed_stop, (int, float)) and not isinstance(fixed_stop, bool)
                and isinstance(row[4], (int, float)) and not isinstance(row[4], bool)
                and 0 < fixed_stop < row[4]):
            ratio = round(1 - fixed_stop / row[4], 6)
            if 0 < ratio < 1:
                policy = ExitPolicy(stop_pct=ratio)
        if row[6] and row[6][1] == "돌파 전 소액 매수":
            policy = starter_exit_policy(row[4],row[5],row[6][0]) or policy
        decision = evaluate_series(row[4], observations, policy=policy, entry_at=closes,
                                   baseline_volume=(sum(baseline) / len(baseline)) if baseline else None,
                                   bar_mode=bar_mode)
        if decision is None:
            continue
        decisions.append(dict(symbol=symbol, entry=row[4], decision=decision, stop_pct=policy.stop_pct,
                              last_price=observations[-1]["price"],
                              return_pct=round((observations[-1]["price"] / row[4] - 1) * 100, 2),
                              volume_baseline=(sum(baseline) / len(baseline)) if baseline else None))
    return decisions


def format_exit_watch(market, decisions, closes, regime=None, *, brief=False):
    """One message that says what the sell rule says now, and that no fill was observed."""
    overseas = market.startswith("US-")
    if brief:
        return _brief_exit_alert(overseas, decisions, closes)
    regime_lines = asset_regime.header_lines(regime)
    lines = [
        market_title(market, f"매도 규칙 점검 · {closes:%m/%d %H:%M} {'ET' if overseas else 'KST'} 신호 기준", venue=market),
        "실제 체결은 확인되지 않았습니다. 신호가 기준가로 계산한 참고 판정입니다."]
    # 이 블록의 종목은 그 세션에 나간 매수 신호로 산 종목이다. 머리에 한 줄로 모아 보이고
    # 각 줄 앞에는 배지를 붙인다(2026-12-01 지시: "당일매수한종목은 메세지에 눈에잘띄게").
    today_entries = []
    body = []
    for row in decisions:
        symbol = row["symbol"]
        ticker = symbol[4:] if overseas else symbol
        name = US_SYMBOL_NAMES.get(ticker, ticker) if overseas else (
            KR_SYMBOL_NAMES.get(symbol + ".KS") or KR_SYMBOL_NAMES.get(symbol + ".KQ") or symbol)
        today_entries.append(dict(symbol=symbol, code=ticker, name=name))
        decision = row["decision"]

        def price_label(value, step=Decimal("0.01" if overseas else "1")):
            if value is None:
                return "-"
            number = Decimal(str(value)).quantize(step, rounding=ROUND_DOWN)
            return ("$" + f"{number:,.2f}") if overseas else f"{number:,.0f}원"
        if decision["action"] == "unknown":
            body.extend(["", f"• {name} ({ticker}) · 시세 미확인 · 매도 판정 보류"])
        elif decision["action"] == "exit":
            state = {"stop_loss": "손절", "take_profit": "기본 익절",
                     "surge_trailing_exit": "급등 후 거래량 급감·고점 하락 청산",
                     "trailing_floor_breached": "급등 보유 하한 이탈"}.get(decision["reason"], decision["reason"])
            exit_price = decision.get("exit_price")
            gain = (float(exit_price) / row["entry"] - 1) if exit_price is not None else None
            gain_label = f" · 가정 수익률 {gain:+.2%}" if gain is not None else ""
            body.extend(["", f"• {name} ({ticker}) · 매도 신호 · {state}",
                          f"  청산 기준 {price_label(exit_price)}{gain_label}",
                          f"  기준가 {price_label(row['entry'])} · 고점 {price_label(decision.get('peak'))}"])
        else:
            if decision["reason"] == "surge_hold":
                state = "단기 급등 확인 → +6%에서 팔지 않고 트레일링 보유"
            else:
                state = (f"기본 규칙 유지 (손절 −{row.get('stop_pct', DEFAULT_EXIT_POLICY.stop_pct):.0%}"
                         f" · 익절 +{DEFAULT_EXIT_POLICY.take_profit_pct:.0%})")
            extra = ""
            if decision["reason"] != "surge_hold" and decision.get("mode") == "fixed" and row.get("volume_baseline") is None:
                extra = " · 급등 판정에 필요한 기준 거래량 없음"
            body.extend(["", f"• {name} ({ticker}) · 보유 · {state}{extra}",
                          f"  현재 {price_label(row['last_price'])} · 신호가 대비 {row['return_pct']:+.2f}%",
                          f"  익절 {price_label(decision.get('target_price'))} · 손절 {price_label(decision.get('stop_price'))}"])
    summary = today_buy.summary_line(today_entries)
    context = ["", "시장 참고", *regime_lines] if regime_lines else []
    return today_buy.mark_text("\n".join(lines + ([summary] if summary else []) + body + context),
                               today_entries)

def _brief_exit_alert(overseas, decisions, closes):
    from exit_watch import EXIT_REASON_LABELS
    exited = [row for row in decisions if row["decision"]["action"] == "exit"]
    held = sum(row["decision"]["action"] == "hold" for row in decisions)
    unknown = [row for row in decisions if row["decision"]["action"] == "unknown"]
    heading = (f"🔴 매도 신호 {len(exited)}건" if exited else
               "🟡 매도 감시 · 판정 보류" if unknown else "🟡 매도 감시 · 신호 없음")
    lines = [f"{badge('US' if overseas else 'KR')} · {heading} · {closes.astimezone(KST):%m/%d %H:%M} 한국시간 신호 기준",
             "매수 신호의 기준가로 계산 · 실제 체결 미확인"]
    for row in [*exited, *unknown]:
        info = intraday_instrument(row["symbol"], overseas, None)
        ticker = row["symbol"][4:] if overseas else row["symbol"]
        decision = row["decision"]
        if decision["action"] == "unknown":
            lines.append(f"• {info['name']} ({ticker}) · 후속 호가 미확인 · 매도 판정 보류")
            continue
        reason = EXIT_REASON_LABELS.get(decision.get("reason"), "매도 조건 충족")
        price = decision.get("exit_price")
        gain = (float(price) / row["entry"] - 1) if price is not None else None
        price_label = (f"${price:,.2f}" if overseas else f"{price:,.0f}원") if price is not None else "미확인"
        gain_label = f" · 가정 수익률 {gain:+.2%}" if gain is not None else ""
        try:
            when = datetime.fromisoformat(decision["at"]).astimezone(KST)
            time_label = f" · {when:%H:%M} 한국시간"
        except (KeyError, TypeError, ValueError):
            time_label = ""
        lines.extend([f"• {info['name']} ({ticker}) · {reason}{time_label}",
                      f"  청산 기준 {price_label}{gain_label}"])
    if held:
        lines.append(f"보유 감시 {held}종목")
    return "\n".join(lines)


def confirmed_contract_events(companies, market, observed_at):
    return [
        {"kind": "event", "market": market, "symbol": symbol,
         "available_at": observed_at.isoformat(), "assessment": "positive", "source": "DART",
         "headline": filing["form"], "url": filing["url"]}
        for symbol, company in companies.items()
        for filing in company.get("filings", [])
        if filing.get("source") == "DART"
        and filing["filing_date"] == observed_at.date().isoformat()
        and not any(word in filing["form"] for word in ("정정", "해지", "취소"))
        and filing.get("contract", {}).get("amount_krw", 0) > 0
        and filing["contract"].get("revenue_ratio_pct", 0) >= 5
    ]


def research_label(evidence, market, symbol, decision_at):
    opinions = []
    for row in evidence:
        if row["kind"] != "research" or row["market"] not in (market, "*") or row["symbol"] != symbol:
            continue
        timestamp = datetime.fromisoformat(row["available_at"])
        if decision_at - timedelta(days=7) <= timestamp < decision_at:
            opinions.append((timestamp, row["assessment"]))
    if not opinions:
        return "최근 자료 미확보"
    latest = max(at for at, _ in opinions)
    supportive = all(grade == "supportive" for at, grade in opinions if at == latest)
    return ("우호" if supportive else "우호 의견 미확인") + f" · {latest.astimezone(KST):%m/%d}"


def format_notification(market, candidates, closes, companies=None, sectors=None, themes=None,
                        urgent=None, premarket=None, kr_premarket=None, regime=None):
    companies = companies or {}
    overseas = market.startswith("US-")
    # 매수 후보로 이미 나가는 종목은 긴급 참고 블록에 다시 넣지 않는다.
    candidate_codes = {str(row[0]).split('.')[0] for row in candidates}
    urgent = [item for item in (urgent or [])
              if str(item.get('symbol') or '').split('.')[0] not in candidate_codes]
    confirmed = [row for row in candidates if row[4] is not None
                 and companies.get(row[0], {}).get("forecast", {}).get("composite_score") is not None]
    timestamp = f"{closes:%m/%d %H:%M} ET" if overseas else f"{closes:%m/%d %H:%M} KST"
    assessed=sum(c.get("forecast", {}).get("composite_score") is not None
                 for c in companies.values())
    incomplete=len(companies)-assessed
    heading='🟢 매수 신호' if confirmed else '🟡 분석 상태' if incomplete and not assessed else '🟡 분석 결과'
    # 대분류 ETF 한 단어 대신 세부 테마 블록을 붙인다. 테마 자료가 없으면 기존 머리줄 그대로다.
    header = sector_section(sectors, themes, "US" if overseas else "KR")
    from premarket_signals import format_block as format_premarket_block
    premarket_lines = format_premarket_block(premarket)
    # 국내 핵심 대표주의 NXT 장전 움직임·촉매·간밤 미국 연동.
    from kr_premarket import format_block as format_kr_premarket_block
    kr_premarket_lines = format_kr_premarket_block(kr_premarket)
    # 시장 흐름은 매수 판정 아래 참고 블록에 모은다.
    # `regime`은 호출부가 한 번 조회해 넘긴다(테스트·발송 경로가 시세를 다시 받지 않는다).
    regime_lines = asset_regime.header_lines(regime)
    context_lines = (regime_lines + header + premarket_lines + kr_premarket_lines)
    lines = [market_title(market, f"{heading} · {timestamp}", venue=market)]
    if not confirmed:
        if assessed:
            lines.append(f"판정 완료 {assessed}종목 · 매수 조건 충족 없음")
            if incomplete:lines.append(f"자료 부족 {incomplete}종목 제외")
        else:
            lines.append("매수 판정 보류 · 분석자료 미확인" if incomplete else "매수 조건 충족 종목 없음")
    # 계획마다 같던 목표·손절은 블록 머리줄에서 한 번만 말한다(2026-11-30 지시:
    # "매수계획에 목표6 손절3이건 공통이니까 한번만 적어").
    plans = []
    for symbol, _ratio, _spread, _price, entry_limit, _stop, _projection in confirmed[:5]:
        ticker = symbol[4:] if overseas else symbol
        name = US_SYMBOL_NAMES.get(ticker, ticker) if overseas else (
            KR_SYMBOL_NAMES.get(symbol+".KS") or KR_SYMBOL_NAMES.get(symbol+".KQ") or symbol)
        forecast = companies[symbol]["forecast"]
        fund = intraday_asset_class(symbol, overseas, companies.get(symbol)) == 'fund'
        limit = floor_order_price(entry_limit, overseas=overseas, fund=fund)
        # 목표는 매도 규칙(+6% · 5거래일)이다. 예측 시나리오(bull)는 참고로만 붙는다
        # (장전 조건부 계획과 같은 기준 — 2026-11-26 전수점검 2항).
        policy = exit_policy_for(dict(symbol=symbol, name=name,
                                      company_analysis=companies.get(symbol)))
        plans.append(dict(ticker=ticker, name=name, forecast=forecast, limit=limit,
                          policy=policy, upside=forecast["bull_price"], fund=fund))
    plan_rule = block_rule([(item['policy'].take_profit_pct, item['policy'].stop_pct)
                            for item in plans])
    # 당일 매수 종목: 이 세션의 매수 신호는 그날 바로 사는 종목이다. 블록 머리에 한 줄로
    # 요약하고, 같은 종목이 다른 블록(긴급 이슈 등)에 또 나오면 줄 앞에 배지를 붙인다
    # (2026-12-01 지시: "당일매수한종목은 메세지에 눈에잘띄게").
    today_entries = today_buy.signals(plans)
    today_summary = today_buy.summary_line(today_entries)
    if today_summary:
        lines.append(today_summary)
    if plan_rule:
        lines.append(plan_rule.text())
    for item in plans:
        policy = item['policy']
        entry_label = "$" + f"{item['limit']:,.2f}" if overseas else f"{item['limit']:,.0f}원"
        upside = item['upside']
        scenario = (f" · 강세 참고 ${upside:,.2f}" if overseas else f" · 강세 참고 {upside:,.0f}원") \
            if isinstance(upside, (int, float)) and not isinstance(upside, bool) else ""
        rule_parts = shared_parts(plan_rule, policy.take_profit_pct, policy.stop_pct,
                                  f"목표 +{policy.take_profit_pct:.0%}",
                                  f"손절 −{policy.stop_pct:.0%}")
        lines.extend(["", f"• {item['name']} ({item['ticker']})"
                      + (" · ETF" if item['fund'] else '')
                      + f" · 종합 {item['forecast']['composite_score']:.1f}",
                      f"  매수 상한 {entry_label}" + "".join(f" · {part}" for part in rule_parts)
                      + scenario,
                      f"  {(closes+timedelta(seconds=30)):%H:%M:%S}까지 재확인"
                      + ("" if plan_rule else " · 5거래일 보유")])
    if len(confirmed) > 5:
        lines.append(f"   {rest_note(len(confirmed), 5)} (분석자료 참고)")
    if context_lines:
        lines.extend(["", "시장·테마 참고", *context_lines])
    if urgent:
        import urgent_issues
        block = urgent_issues.format_urgent_block(urgent)
        if block:
            lines.extend(["", *block])
    return today_buy.mark_text("\n".join(lines), today_entries)

NO_SIGNAL_REASONS = {
    "experimental_pullback_volume_unconfirmed": "눌림·재상승 개별 거래량 조건 미확인",
    "impulse_evidence_unverified": "재돌파용 시세·공시 미확인",
    "impulse_liquidity": "재돌파 거래대금 미달",
    "impulse_volume_unconfirmed": "재돌파 동시간대 거래량 미달",
    "impulse_retest_unconfirmed": "최근 급등 고점 돌파·지지 미확인",
    "continuation_reference_unverified": "전일 종가 미확인",
    "continuation_observation_only": f"{surge_continuation.GAIN_CAP}% 초과 · 관찰",
    "continuation_evidence_unverified": "익일 강세 판단 자료 미확인",
    "continuation_liquidity": "익일 예외 거래대금 미달",
    "continuation_previous_volume": "익일 예외 전일 거래량 미달",
    "continuation_volume_unconfirmed": "익일 예외 동시간대 거래량 미달",
    "continuation_catalyst_unverified": "익일 강세 재료 미확인",
    "continuation_demand_unconfirmed": "돌파 뒤 거래량·가격 지지 미확인",
    "theme_entry_evidence_unverified": "테마 관찰 · 종목 자료 미확인",
    "theme_prior_high_unverified": "테마 관찰 · 전고점 미확인",
    "theme_prior_high_not_held": "테마 관찰 · 전고점 지지/진입가 미충족",
    "historical_volume_unverified": "동시간 과거 거래량 자료 미확인",
    "no_confirmed_breakout": "고점 돌파·거래량 미충족",
    "no_price_breakout": "고점 돌파 미확인",
    "issuer_surge_observation_only": "새 호재·거래량 급증 관찰",
    "early_momentum_observation_only": "초기 상승 감시 · 매수 아님",
    "early_trigger_observation_only": "선행 조건 감시 · 매수 아님",
    "supply_lead_quiet_observation_only": "전일 거래대금 미달 · 선행 수급 관찰만",
    "vwap_not_recovered": "거래량 가중평균가 회복 미확인",
    "first_pullback_not_supported": "첫 눌림 지지 미확인",
    "pullback_entry_not_confirmed": "눌림 뒤 재상승 미확인",
    "subscription_failed": "실시간 시세 수신 실패",
    "missing_pullback_bars": "체결봉 확인 안 됨",
    "missing_quote": "호가 미확인",
    "stale_quote": "최신 호가 미확인",
    "vwap_unverified": "거래량 가중평균가 미확인",
    "strategy_market_mismatch": "시장 상황과 진입 전략 불일치",
    "us_market_mood_pause": "미국 시장 하락·변동성 큼으로 새 매수 쉼",
    "missing_market": "시장 자료 미확인",
    "missing_event": "일정·공시 자료 미확인",
    "event_risk": "주요 일정·공시 위험",
    "research_negative": "기업 관련 부정적 근거",
    "observation_only": "필수 자료 부족으로 관찰만 가능",
    "composite_assessment_incomplete": "기업 분석 자료 부족",
    "composite_outlook_not_positive": "종합 판정 기준 미달",
    "insufficient_expected_reward": "비용 반영 손익비 기준 미달",
}


def confirmed_intraday_rows(candidates, companies):
    return [row for row in candidates if row[4] is not None
            and (companies or {}).get(row[0], {}).get("forecast", {}).get("composite_score") is not None]


DATA_GAP_REASONS = frozenset({"subscription_failed", "missing_pullback_bars", "missing_quote", "stale_quote",
    "vwap_unverified", "missing_market", "missing_event",
    "composite_assessment_incomplete", "historical_volume_unverified", "observation_only",
    "theme_entry_evidence_unverified", "theme_prior_high_unverified",
    "continuation_reference_unverified", "continuation_evidence_unverified"})


def intraday_data_gap_lines(market, decisions, *, limit=8):
    """Summarize actual per-symbol holds without treating them as rejected buys."""
    overseas = market.startswith("US")
    grouped = {}
    held = set()
    omitted = 0
    for code, status in (decisions or {}).items():
        if status not in DATA_GAP_REASONS:
            continue
        if not isinstance(code, str) or not re.fullmatch(
                r"D(?:NAS|NYS|AMS)[A-Z][A-Z0-9]{0,9}" if overseas else r"[A-Z0-9]{6}", code):
            continue
        if len(held) >= limit:
            omitted += 1
            continue
        held.add(code)
        grouped.setdefault(status, []).append(code[4:] if overseas else code)
    lines = [f"• {', '.join(tickers)}: {NO_SIGNAL_REASONS[status]}"
             for status, tickers in grouped.items()]
    if omitted:
        lines.append(f"• 외 {omitted}종목")
    return lines, held


def brief_intraday_message(market, candidates, at, companies=None, counts=None, *, expired=False):
    companies = companies or {}
    overseas = market.startswith("US")
    # 매수 신호 머리줄: 시장 배지 + 거래소/세션(예: 🇰🇷 국장 · KRX 정규장, 🇺🇸 미국장 · 프리장).
    area_title = market_title(market, venue=market)
    zone = ZoneInfo("America/New_York") if overseas else KST
    label = f"{at.astimezone(zone):%m/%d %H:%M:%S}" + (" 뉴욕" if overseas else " 한국")
    ready = confirmed_intraday_rows(candidates, companies)
    if expired:
        return f"🟡 {area_title} · 매수 보류\n{label} 판정 · 유효시간 만료. 이 메시지로 매수하지 말고 새 신호를 기다리세요."
    if not ready:
        details = sorted((counts or {}).items(), key=lambda row: (-row[1], row[0]))
        only_data_gaps = bool(details) and all(status in DATA_GAP_REASONS for status, _ in details)
        line = ("필수 입력 검증 실패 · 매수 판정 보류" if only_data_gaps else
                "새로 발송할 매수 신호 없음" if (counts or {}).get("buy_signal") else
                "매수 조건 충족 없음" if details else "매수 판정 자료 없음")
        if overseas and any(status in {"subscription_failed","missing_pullback_bars","missing_quote",
                                      "stale_quote","vwap_unverified","historical_volume_unverified"}
                            for status, _ in details):
            line = ("실시간 시세 검증 실패 · 매수 판정 보류" if only_data_gaps else
                    "확정 매수 없음 · 일부 시세 확인 안 됨")
        lines = [f"🟡 {area_title} · {line}", label, "지금 매수할 확정 신호는 없어요. 관찰 종목은 추가 확인이 필요해요."]
        if details:
            gaps = sum(n for status, n in details if status in DATA_GAP_REASONS)
            if gaps:
                lines.append(f"재판정 대상 {gaps}종목 · 조건 미충족과 별도")
            lines.append(f"감시 {sum(n for _, n in details)}종목 · " + " · ".join(
                f"{NO_SIGNAL_REASONS.get(status, '기타 진입 조건 미충족')} {n}" for status, n in details[:2]))
        return "\n".join(lines)
    deadline = (at + timedelta(seconds=30)).astimezone(KST)
    lines = [f"🟢 {area_title} · 매수 신호 {len(ready)}종목", f"{label} 판정 · 체결 미확인",
             f"한국시간 {deadline:%m/%d %H:%M:%S}까지 · 새 매도호가가 진입 상한 이하면 지정가 검토",
             "상한 초과·호가 미확인·시간 만료 시 매수 보류. 지지선이나 손절가를 깨면 진입 금지"]
    shown = []
    for symbol, ratio, _spread, _price, entry, stop, scenario in ready[:5]:
        company = companies[symbol]
        ticker = symbol[4:] if overseas else symbol
        instrument = intraday_instrument(symbol, overseas, company)
        policy = exit_policy_for(instrument)
        price = lambda value: f"${value:,.2f}" if overseas else f"{value:,.0f}원"
        starter = company.get("prebreak_starter") or {}
        if starter:
            label = swing_entry.LABELS.get(starter.get("evidence"))
            label = (label + " 소액 매수" if label else "장초반 반등 소액 매수"
                     if starter.get("evidence") == recovery_entry.SOURCE else "돌파 전 소액 매수")
            lines.extend(["",f"• {instrument['name']} ({ticker}) · {label}",
                          f"  진입 상한 {price(entry)} · 최대 {starter['shares']}주",
                          f"  목표 {price(starter['target'])} · 손절 {price(stop)}",
                          f"  상한에 체결 시 주당 손절 거리 {price(entry-stop)} (비용 제외)",
                          f"  같은 시간대 거래량 {ratio:.1f}배 · 비용 반영 손익비 {starter['actual_reward_risk']:.1f}:1"])
            if experiment := company.get("volume_alert_experiment"):
                lines.append(f"  실험 매수 알림 (수익성 미검증) · 거래량 문턱 {experiment['floor']:g}배")
            if starter.get("rationale"):
                lines.append(f"  상승 근거: {starter['rationale']}")
            if starter.get("volume_minutes") == 55:
                lines.append("  거래량은 시초 5분 제외, 같은 55분끼리 비교")
            if starter.get("evidence") == "standalone_demand":
                lines.append("  새 호재 없이 수급·상대강도로 확인")
            if (company.get("price_indicators",{}).get("early_surge") or {}).get("high"):
                lines.append("  3거래일 내 +10% 가능성 상위군 · 모델 참고")
            shown.append({"ticker":ticker,"name":instrument["name"]})
            continue
        target = entry * (1 + policy.take_profit_pct)
        reason = ("초반 고점 돌파 후 지지" if company.get("intraday_entry_rule") == "resistance_hold"
                  else "거래량 가중평균가 회복·첫 눌림 지지")
        if (isinstance(scenario, (tuple, list)) and len(scenario) > 1
                and isinstance(scenario[1], str) and scenario[1]):
            reason = scenario[1]
        levels = f"  진입 상한 {price(entry)} · 목표 {price(target)}"
        if stop is not None:
            levels += f" · 손절 {price(stop)} (−{policy.stop_pct:.0%})"
        pilot = company.get("volume_alert_experiment")
        label = f"• {instrument['name']} ({ticker})"
        if pilot:
            label += " · 실험 매수 알림 (수익성 미검증)"
        volume_label = f"{ratio:.2f}" if pilot else f"{ratio:.1f}"
        lines.extend(["", label, levels, f"  {reason} · 거래량 {volume_label}배"])
        if pilot:
            lines.append(f"  실험 거래량 문턱 {pilot['floor']:g}배 (기존 {pilot['baseline_floor']:g}배) · 동시간대 비교")
            if phases := pilot.get("phases"):
                lines.append(f"  첫 눌림 {phases['pullback']:.2f}배 · 재상승 {phases['resumption']:.2f}배 · 각각 동시간대 비교")
        if stop is not None and 0 < stop < entry < target:
            risk = entry - stop
            lines.append(f"  상한에 체결 시 주당 손절 거리 {price(risk)} · 목표/손절 거리 {(target-entry)/risk:.1f}:1 (비용 제외)")
        if company.get("premarket_context"):
            from us_premarket_context import symbol_line
            context_line = symbol_line(company["premarket_context"])
            if context_line:
                lines.append(f"  프리장 상대 흐름: {context_line}")
        timing = (company.get("forecast") or {}).get("evidence",{}).get("market_timing") or {}
        if (timing.get("score_adjustment") or 0) > 0:
            reasons = []
            if timing.get("peer_flow")=="inflow" or timing.get("industry_flow")=="inflow":
                reasons.append("순매수 확인")
            if timing.get("earnings_revision")=="up":
                reasons.append("실적 전망 상향")
            elif timing.get("confirmed_business_catalyst"):
                reasons.append("실적·수주 확인")
            if reasons:
                lines.append("  시황·수급: " + " · ".join(reasons))
        overnight = company.get("continuation") or {}
        if overnight.get("next_session"):
            lines.append(f"  {surge_continuation.GAIN_CAP}% 초과 예외 · 다음 거래일 강세 지속 근거 확인 ({overnight['next_session'][5:]})")
        shown.append({"ticker": ticker, "name": instrument["name"]})
    if len(ready) > 5:
        lines.append(rest_note(len(ready), 5, "종목"))
    return today_buy.mark_text("\n".join(lines), today_buy.signals(shown))


WATCH_NEXT = {
    "no_confirmed_breakout": "일반 돌파형은 동시간 거래량 2배와 초반 고점 돌파 후 지지",
    "vwap_not_recovered": "거래량 가중평균가 회복 후 지지, 또는 돌파한 저항선 지지",
    "first_pullback_not_supported": "첫 눌림에서 지지 확인",
    "pullback_entry_not_confirmed": "지지 유지·재상승과 진입 상한 안의 호가 확인",
    "breakout_hold_not_confirmed": "돌파한 저항선 지지와 진입 상한 안의 호가 확인",
    "prebreak_check_only": "돌파 전 전략으로 지지·수급 회복, 최신 호가와 비용 반영 손익비 확인",
    "insufficient_expected_reward": "비용 포함 목표·손절 거리로 전략별 최소 손익비 충족",
    "theme_prior_high_not_held": "전고점 지지와 진입 상한 안의 호가 확인",
    "theme_prior_high_unverified": "직전 거래일까지의 전고점 확인 후 지지 확인",
    "missing_quote": "최신 매수·매도 호가부터 재확인",
    "stale_quote": "최신 매수·매도 호가부터 재확인",
    "wide_spread": "호가 간격 기준 충족 후 재판정",
    "subscription_failed": "실시간 체결·호가 수신 복구 후 재판정",
    "missing_pullback_bars": "필요한 거래 구간의 체결·거래대금 수신 후 재판정",
    "vwap_unverified": "실제 체결·거래대금으로 평균가 확인",
    "historical_volume_unverified": "같은 장·같은 시간의 과거 거래량 확보 후 재판정",
    "event_risk": "악재·일정 위험이 해소된 뒤 재판정",
    "buy_signal": "다음 판정에서 최신 호가·진입가 재확인",
    "prebreak_starter": "다음 판정에서 최신 호가·진입가 재확인",
}


# A stock watched only because it neither broke the opening high nor drew volume (same-slot
# volume at or below this ratio) is left off the watch list (user's request, 2026-12-29).
WEAK_NO_BREAKOUT_VOLUME = 0.8


def weak_no_breakout(status, audit):
    ratio = (audit or {}).get("same_slot_volume")
    return (status == "no_confirmed_breakout" and (audit or {}).get("slot_3_break") is False
            and ratio is not None and ratio <= WEAK_NO_BREAKOUT_VOLUME)


def named_watch_lines(market, decisions, audits, companies, catalysts, triggers, excluded, bearish=None):
    """Explain actual per-symbol outcomes; this renderer never promotes an observation."""
    overseas = market.startswith("US")
    catalysts, triggers, audits = catalysts or {}, triggers or {}, audits or {}
    watch = []
    bearish = bearish or {}
    for code in dict.fromkeys([*bearish, *catalysts, *triggers, *(decisions or {})]):
        if code in excluded:
            continue
        catalyst, trigger = catalysts.get(code) or {}, triggers.get(code) or {}
        status = (decisions or {}).get(code)
        audit = audits.get(code) or {}
        if not (catalyst or trigger or bearish.get(code)) and weak_no_breakout(status, audit):
            continue
        ticker = code[4:] if overseas else code
        bear = bearish.get(code) or {}
        name = (bear.get("name") or catalyst.get("name") or trigger.get("name")
                or intraday_instrument(code, overseas, (companies or {}).get(code))["name"])
        basis = ([f"{catalyst['why']} · 동시간 거래량 {catalyst['volume_ratio']:.2f}배"]
                 if "volume_ratio" in catalyst else list(trigger.get("tags") or []))
        reason = {
            "prebreak_check_only": "돌파 전 별도 평가에서 진입 미확정",
            "buy_signal": "이번 메시지에서 새 매수로 미발송",
            "prebreak_starter": "이번 메시지에서 새 매수로 미발송",
            "wide_spread": "호가 간격 기준 미충족",
            "breakout_hold_not_confirmed": "돌파 후 지지 또는 진입가 미충족",
        }.get(status, NO_SIGNAL_REASONS.get(status, "별도 매수 판정 미확인"))
        if status == "no_confirmed_breakout":
            checks = []
            if audit.get("slot_3_break") is False:
                checks.append("초반 고점 미돌파")
            ratio = audit.get("same_slot_volume")
            volume_floor = audit.get("slot_3_volume_floor", STANDARD_BREAKOUT_VOLUME_RATIO)
            if ratio is not None and audit.get("slot_3_volume_passed", audit.get("slot_3_volume_2x")) is False:
                checks.append(f"돌파 구간 거래량 {ratio:.2f}배(기준 {volume_floor:g}배)")
            if checks:
                reason = " · ".join(checks)
        next_check = WATCH_NEXT.get(status, "해당 전략의 진입·위험 기준을 충족하는지 재판정")
        if status == "no_confirmed_breakout" and audit.get("slot_3_volume_floor") == CATALYST_BREAKOUT_VOLUME_RATIO:
            next_check = "확인된 호재형은 동시간 거래량 1.6배와 초반 고점 돌파 후 지지"
        level = audit.get("opening_resistance")
        if status == "no_confirmed_breakout" and valid_volume_baseline(level):
            price = f"${level:,.2f}" if overseas else f"{level:,.0f}원"
            next_check = next_check.replace("초반 고점", f"초반 고점 {price}")
        if bear:
            # The observations share one line and need not repeat a volume number.
            if "volume_ratio" in catalyst:
                basis[0] = catalyst["why"]
            basis.insert(0,bearish_relative_watch.evidence(bear))
            next_check = (f"지지 {bear['support']:,.0f}원 유지 · 기준 고점 {bear['pivot']:,.0f}원 전 "
                          f"기존 진입·손익비 조건 재확인")
        label = f"{name} ({ticker})" if name != ticker else ticker
        watch.extend([f"• {label}", "  관찰 이유: " + " · ".join([*basis, reason]),
                      f"  매수 재판정: {next_check}"])
    return watch


def notify(market, candidates, closes, token, chat_id, companies=None, sectors=None,
           mode="intraday", themes=None, urgent=None, premarket=None, kr_premarket=None,
           regime=None, counts=None, us_discovery=None, trigger_observations=None, tracked=None, catalyst_watch=None, watch_decisions=None, watch_audit=None, bearish_watch=None, recovery_pending=False):
    """Send a decision alert under the gate that belongs to its own stage.

    ``mode='preopen'`` keeps the plan window (ten minutes before an opening ±2 minutes).
    The intraday decision lands 15 minutes after the opening, so it uses
    ``intraday_delivery_status``: a real session, a decision that is minutes old rather
    than hours, and no repeat of the same signal. A gate refusal is reported as
    ``suppressed_by_gate`` in the return value and in the log, so a silent skip can no
    longer look like "no candidate".
    """
    now = datetime.now(KST)
    key = (market, closes.isoformat(), tuple(sorted(row[0] for row in candidates)))
    gate = delivery_status if mode == "preopen" else intraday_delivery_status
    allowed, reason = (gate(market, now) if mode == "preopen"
                       else gate(market, now, closes, key))
    result = {"market": market, "mode": mode, "decision_at": closes.isoformat(),
              "checked_at": now.isoformat(), "candidates": len(candidates),
              "confirmed_buys": (len(confirmed_intraday_rows(candidates, companies)) if companies is not None
                                 else sum(1 for row in candidates if row[4] is not None)),
              "parts_sent": 0, "sent": False, "suppressed_by_gate": not allowed,
              "reason": reason, "catalyst_watch_count": len((catalyst_watch or {}).get("rows",{}))}
    if not allowed:
        print(f"Telegram suppressed_by_gate {market}: {reason}", flush=True)
        return result
    if companies is not None:
        count = sum(bool((companies.get(row[0]) or {}).get("volume_alert_experiment"))
                    for row in confirmed_intraday_rows(candidates, companies)[:5])
        if count:
            result["experimental_candidates_in_message"] = count
    if recovery_pending:
        result["recovery_pending"] = True
    expired = bool(result["confirmed_buys"] and now - closes > timedelta(seconds=30))
    result["actionable_buys"] = 0 if expired else result["confirmed_buys"]
    if expired:
        result["reason"] = "entry_quote_expired"
    asset_market = "US" if market.startswith("US") else "KR"

    def rendered(expired=False):
        decision = brief_intraday_message(market, candidates, closes, companies, counts, expired=expired)
        if recovery_pending:
            decision += "\n실시간 자료 재조회 중 · 재조회 결과는 아직 반영되지 않았어요."
        ready = {row[0] for row in confirmed_intraday_rows(candidates, companies or {})} if not expired else set()
        if watch_decisions is not None:
            gap_lines, summarized_holds = intraday_data_gap_lines(market, watch_decisions)
            if gap_lines:
                decision += "\n" + "\n".join([
                    "판정 보류 종목 · 매수 신호 아님", *gap_lines,
                ])
            catalyst_rows = (catalyst_watch or {}).get("rows") or {}
            bearish_rows = (bearish_watch or {}).get("rows") or {}
            # A named hold already shown above only belongs here if it has extra evidence.
            only_hold = summarized_holds.difference(catalyst_rows, trigger_observations or {}, bearish_rows)
            watch = named_watch_lines(market, watch_decisions, watch_audit, companies, catalyst_rows,
                                      trigger_observations, ready | only_hold, bearish_rows)
            if watch:
                watch.insert(0, "관찰 대상 · 매수 신호 아님")
        else:
            watch = catalyst_volume_watch.lines(catalyst_watch,ready)
            distinct = {code:item for code,item in (trigger_observations or {}).items()
                        if code not in (catalyst_watch or {}).get("rows",{})}
            if distinct:
                combined = trigger_watch.live_summary(decision,distinct,ready)
                decision, _, extra = combined.partition("\n\n🔎 종목 포착 · 이번 감시 구간 · 매수 아님")
                watch += extra.strip().splitlines()
        summary = ""
        if us_discovery is not None:
            venues = us_discovery.get("venues") or {}
            names = {"NAS": "나스닥", "NYS": "NYSE", "AMS": "AMEX"}
            summary = (f"\n1차 순위 스캔 {us_discovery['scanned']}/{us_discovery['target']}종목 · "
                       f"실시간 호가·체결 감시 {us_discovery['stream_assigned']}종목")
            if us_discovery.get("stream_status") == "ranking_unavailable":
                summary += "\n순위 조회 자료 없음 · 고정 종목으로 대체하지 않음"
            elif us_discovery.get("stream_status") == "no_qualified_movers":
                summary += "\n상승·거래대금 기준을 충족한 감시 종목 없음"
            missing = [names[venue] for venue, part in venues.items() if not part["pages"]]
            if missing:
                summary += "\n순위 자료 미확인: " + ", ".join(missing)
        return ordered_report(regime,[themes] if themes else [],asset_market,
                              decision=decision.splitlines(),observation=[*watch,*summary.splitlines()],
                              positions=tracked or (),at=closes,concise_gaps=True,
                              theme_window="premarket" if mode == "preopen" or market in {
                                  "NXT", "US-early", "US-late"} else "regular", venue=market)

    # Only repeat requests that are known not to have reached/been accepted
    # by Telegram. A read timeout or a broken response can occur *after* send.
    no_completed = bool(counts) and all(status in DATA_GAP_REASONS for status in counts)
    if (no_completed and not candidates and not tracked and not trigger_observations
            and not (catalyst_watch or {}).get("rows") and not (bearish_watch or {}).get("rows")):
        # Point-in-time error evidence is still recorded, but an unverified-only
        # summary must not be delivered as if it were the market result.
        result.update(suppressed_by_gate=True, reason="no_verified_decision")
        return result
    parts = split_telegram_text(rendered(expired))
    # Persist only accepted section identifiers; the body, positions and order
    # levels do not belong in the downloadable delivery audit.
    result["accepted_theme_sections"] = []
    index = 0
    while index < len(parts):
        retries = 0
        while True:
            current = datetime.now(KST)
            allowed, reason = (delivery_status(market, current) if mode == "preopen"
                               else intraday_delivery_status(market, current, closes))
            if not allowed:
                result.update(suppressed_by_gate=True, reason=reason)
                if result["parts_sent"]:
                    result["delivery_state"] = "partial"
                return result
            if result["actionable_buys"] and current - closes > timedelta(seconds=30):
                result.update(actionable_buys=0, reason="entry_quote_expired")
                if result["parts_sent"]:
                    result.update(suppressed_by_gate=True, delivery_state="partial")
                    return result
                parts = split_telegram_text(rendered(expired=True))

            retry_delay = None
            attempts = result.get("requests_attempted", 0) + 1
            result["requests_attempted"] = attempts
            try:
                response = requests.post(
                    f"https://api.telegram.org/bot{token}/sendMessage",
                    json=telegram_stock_payload(chat_id, parts[index]),
                    timeout=(3, 7), allow_redirects=False,
                )
                status = response.status_code
                if status != 200:
                    failure = f"telegram_http_{status}"
                    if status == 429:
                        try:
                            delay = response.json()["parameters"]["retry_after"]
                            if type(delay) is int and 1 <= delay <= 5:
                                retry_delay = delay
                        except (ValueError, TypeError, KeyError):
                            pass
                elif response.json().get("ok") is not True:
                    failure = "telegram_not_accepted"
                else:
                    break
            except requests.ConnectTimeout:
                failure = "telegram_connect_timeout"
                retry_delay = 1
            except requests.ReadTimeout:
                failure = "telegram_read_timeout"
            except requests.RequestException:
                failure = "telegram_transport_unconfirmed"
            except (ValueError, AttributeError):
                failure = "telegram_invalid_response"

            if retry_delay is not None and retries == 0:
                # One bounded retry. Recheck trading window and freshness above
                # before replaying this particular, not-yet-accepted part.
                retries += 1
                result["transport_retries"] = result.get("transport_retries", 0) + 1
                sleep(retry_delay)
                continue
            result.update(reason=failure, delivery_state="partial" if index else "not_confirmed")
            if mode == "intraday":
                dump(Path(f"{market}-delivery.json"), result)
            if failure == "telegram_not_accepted":
                raise RuntimeError("Telegram이 발송을 확인하지 않았습니다") from None
            detail = f"HTTP {status}" if failure.startswith("telegram_http_") else failure
            raise RuntimeError(f"Telegram 발송 실패 ({detail})") from None
        result["parts_sent"] += 1
        theme_headers = {
            "② 오늘 강세 테마": "regular",
            "② 프리장 강세테마": "premarket",
            "② 직전 정규장 강세 테마": "previous",
        }
        for line in parts[index].splitlines():
            if section := theme_headers.get(line):
                result["accepted_theme_sections"].append({
                    "section": section,
                    "part": result["parts_sent"],
                })
        index += 1
        print(f"Telegram sent: {market} intraday candidates (part {result['parts_sent']})")
    SENT_INTRADAY.add(key)
    result["sent"] = True
    return result


def notify_exit(market, decisions, closes, token, chat_id, regime=None):
    """Deliver the sell-rule check for the signals of this session.

    It is a separate message type from the buy alert: the buy gate refuses a repeated or
    stale decision, while this one reports what the rule says about the signals already
    sent, and it never claims a fill.
    """
    now = datetime.now(KST)
    result = {"market": market, "mode": "exit_watch", "decision_at": closes.isoformat(),
              "checked_at": now.isoformat(), "items": len(decisions), "parts_sent": 0,
              "sent": False, "suppressed_by_gate": False, "reason": None}
    if not token or not chat_id:
        result.update(suppressed_by_gate=True, reason="configuration_not_set")
        return result
    message = format_exit_watch(market, decisions, closes, regime=regime, brief=True)
    parts = split_telegram_text(message)
    for part in parts:
        try:
            response = requests.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json=telegram_stock_payload(chat_id, part),
                timeout=10, allow_redirects=False,
            )
            if response.status_code != 200:
                raise RuntimeError(f"Telegram returned HTTP {response.status_code}")
            body = response.json()
            if not isinstance(body, dict) or body.get("ok") is not True:
                raise RuntimeError("Telegram did not confirm delivery")
        except (requests.RequestException, ValueError):
            raise RuntimeError("Telegram request failed or returned invalid JSON") from None
    result.update(sent=bool(parts), parts_sent=len(parts))
    print(f"Telegram confirmed: {len(parts)} exit watch parts", flush=True)
    return result


def filter_us_updates(candidates, today, path):
    if not path.is_file():
        print("04:15 비교 결과 없음: 이번 후보를 첫 관찰로 처리합니다")
        return candidates
    try:
        early = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(early,dict) or early.get("actionable_sent") is not True:
            return candidates
        earlier = {row[0]: row for row in early["candidates"]
                   if isinstance(row,list) and len(row)>=5 and isinstance(row[0],str)
                   and row[4] is not None and valid_volume_baseline(row[1]) and valid_volume_baseline(row[3])}
    except (OSError, ValueError, KeyError, TypeError):
        print("04:15 비교 파일 사용 불가: 이번 후보를 첫 관찰로 처리합니다")
        return candidates
    if early.get("date") != today:
        print("04:15 비교 결과 거래일 불일치: 이번 후보를 첫 관찰로 처리합니다")
        return candidates
    return [
        row for row in candidates
        if row[0] not in earlier
        or (row[4] is not None and (len(earlier[row[0]]) < 5 or earlier[row[0]][4] is None))
        or (row[3] > earlier[row[0]][3] and row[1] >= earlier[row[0]][1])
    ]


def start_intraday_theme_request(market, opens, destination, *, focus=()):
    """Precompute the optional market block off the live signal's critical path."""
    regular = market in {"KRX", "US-open"}
    premarket = market in {"US-early", "US-late"}

    def sample():
        if regular or premarket:
            # Let the session produce observed bars. Leave time for collection
            # without blocking the live signal deadline.
            delay = (opens + timedelta(minutes=18 if premarket else 5)
                     - datetime.now(opens.tzinfo)).total_seconds()
            if delay > 0:
                sleep(delay)
        try:
            if premarket:
                import us_premarket_context
                destination["themes"] = us_premarket_context.snapshot(
                    datetime.now(opens.tzinfo), focus=tuple(code[4:] for code in focus),
                    venues={code[4:]: code[1:4] for code in focus})
                return
            business_links = ()
            if market in ('KRX', 'NXT'):
                try:
                    from thematic_evidence import valid
                    source = json.loads(Path("opening-scan/latest.json").read_text(encoding="utf-8"))
                    business_links = valid((source.get("business_theme_links") or {}).get("verified"),
                                           datetime.now(opens.tzinfo))
                except (OSError, ValueError, TypeError):
                    pass
            snapshot = theme_sector_snapshot(market, datetime.now(opens.tzinfo),
                                             mode="intraday" if regular else "previous",
                                             with_news=False, extra_quotes=turnover_quotes(market),
                                             **({"business_links": business_links} if business_links else {}))
            destination["themes"] = snapshot
        except Exception as exc:
            print(f"{market} 테마 참고자료 조회 실패 ({type(exc).__name__})", flush=True)

    worker = Thread(target=sample, name="market-theme-reference", daemon=True)
    worker.start()
    return worker


def main():
    isolate_yfinance_cache()
    import exchange_calendars

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("market", choices=OPEN_TIMES)
    parser.add_argument("--context", type=Path, help="JSON array of timestamped evidence records")
    parser.add_argument("--intraday-leaders", action="store_true")
    parser.add_argument("--requested-now", action="store_true", help="정규장 새 수집 창 (요청 시에만)")
    parser.add_argument("--afternoon", action="store_true", help="KRX refreshed 13:15 collection")
    parser.add_argument("--swing-research", choices=("shadow","alerts"), help="국내 스윙 별도 평가")
    parser.add_argument("--nxt-retry", action="store_true", help="NXT 장전 종료까지 누락 종목 재조회")
    args = parser.parse_args()
    evidence = json.loads(args.context.read_text(encoding="utf-8-sig")) if args.context else []
    market = args.market
    overseas = market.startswith("US-")
    local_zone = ZoneInfo("America/New_York") if overseas else KST
    now = datetime.now(local_zone)
    calendar = exchange_calendars.get_calendar("XNYS" if overseas else "XKRX")
    today = now.date().isoformat()
    if not calendar.is_session(today):
        print(f"{market} 휴장일")
        return
    regular_open = calendar.session_open(today).tz_convert(local_zone).time()
    usual_open = time(9, 30) if overseas else OPEN_TIMES["KRX"]
    late_by = timedelta(0)
    if regular_open != usual_open:
        late_by = (datetime.combine(now.date(), regular_open)
                   - datetime.combine(now.date(), usual_open))
        if market != "KRX" or late_by <= timedelta(0):
            print("개장 시각 변경 거래일은 장중 알림을 건너뜁니다")
            return
        # e.g. the first session of the year opens at 10:00: the KRX windows move with the open
        # (the 13:15 afternoon window stays), so the day still gets its intraday alerts.
        print(f"개장 시각 변경 거래일: {regular_open:%H:%M} 개장에 맞춰 "
              f"{int(late_by.total_seconds() // 60)}분 늦춰 수집합니다", flush=True)
    opens = datetime.combine(now.date(), OPEN_TIMES[market], local_zone) + late_by
    if overseas:
        global US_MOOD
        from market_mood import current as market_moods
        US_MOOD = market_moods(["US"], now.date()).get("US")
        print(f"US market mood: {US_MOOD or '확인 불가'}"
              + (" · 새 매수 알림 쉼" if US_MOOD in US_PAUSE_MOODS else ""), flush=True)
    if args.afternoon and not (market == "KRX" and args.intraday_leaders):
        parser.error("--afternoon requires KRX --intraday-leaders")
    if args.intraday_leaders:
        if market != "KRX":
            parser.error("--intraday-leaders requires KRX")
        opens = (datetime.combine(now.date(), time(13, 15), local_zone)
                 if args.afternoon else opens + timedelta(minutes=65))
    if args.requested_now:
        if market not in {"US-open", "KRX"}:
            parser.error("--requested-now requires KRX or US-open")
        try:
            opens = requested_krx_window(now, calendar.session_open(today).to_pydatetime(),
                                         calendar.session_close(today).to_pydatetime(),market=market)
        except ValueError as exc:
            raise SystemExit(str(exc)) from None
        print(f"요청 재스캔 첫 수집 목표: {opens.isoformat()}", flush=True)
    if opens + timedelta(minutes=DECISION_MINUTES + 20) >= calendar.session_close(today).to_pydatetime():
        print(f"{market} 데이터 창이 거래소 조기 마감과 겹쳐 건너뜁니다")
        return
    scheduled_open = opens
    earliest, latest = collection_window(market, opens, args.intraday_leaders)
    if not earliest <= now <= latest:
        if overseas:
            record_us_open_status('not_evaluated', now, scheduled_open,window=market,
                                  reason='late_start' if now > latest else 'early_start')
        raise SystemExit(f"수집 창을 놓쳤거나 너무 이릅니다. 현재 {now.isoformat()}, 목표 {opens.isoformat()}")

    keys = [os.getenv(name, "").strip() for name in (
        "KIS_APP_KEY", "KIS_APP_SECRET", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID",
    )]
    if not all(keys):
        if overseas:
            record_us_open_status('not_evaluated', now, scheduled_open,window=market, reason='configuration_unavailable')
        raise SystemExit("KIS 및 Telegram 비밀값 4개를 설정하세요")
    app_key, app_secret, token, chat_id = keys
    if overseas:
        record_us_open_status('preparing', now, scheduled_open,window=market)
    snapshot = Path("us-early-candidates.json")
    try:
        if overseas:
            context_at = scheduled_open - timedelta(minutes=25)
            delay = (context_at - datetime.now(local_zone)).total_seconds()
            if delay > 0:
                print(f"{market} 프리장 자료 수집 대기: {context_at.isoformat()}", flush=True)
                sleep(delay)
        previous_session = calendar.previous_session(today).date()
        theme_observations = {}
        us_discovery = None
        us_ranked = []
        leader_audit = {}
        if args.intraday_leaders:
            lookup_at = scheduled_open - timedelta(minutes=15)
            sleep(max(0, (lookup_at - datetime.now(local_zone)).total_seconds()))
            try:
                # A single connect timeout used to end the whole window (12/23, 12/24).
                leaders = provider_call(korean_intraday_leaders, market, app_key, app_secret,
                                        watch=theme_observations, audit=leader_audit,
                                        attempts=3, backoff=(5, 15))
            except (requests.RequestException, KeyError, ValueError, TypeError) as exc:
                raise RuntimeError(f"KIS 장중 순위 조회 실패 ({type(exc).__name__})") from None
            symbols = list(leaders)
            listings = domestic_leader_listing(leaders,previous_session.isoformat())
            for symbol, name in leaders.items():
                KR_SYMBOL_NAMES[listings.get(symbol, symbol + ".KS")] = name
            print(f"{market} 장중 거래대금 감시: {', '.join(symbols) or '후보 없음'}")
        elif overseas:
            # First ranks must be observed after premarket opens; before then they can
            # carry yesterday's tape. Leave regular-open research time after the ranking pass.
            rank_at = scheduled_open + timedelta(minutes=2 if market == "US-early" else -20)
            sleep(max(0, (rank_at - datetime.now(local_zone)).total_seconds()))
            us_ranked, us_discovery = us_market_watch.fetch(app_key, app_secret, datetime.now(local_zone))
            for row in us_ranked:
                US_SYMBOL_NAMES.setdefault(row.symbol, row.name)
        else:
            symbols = daily_candidates(previous_session, watch=theme_observations,
                                       issuer_at=datetime.now(local_zone) if market == 'KRX' else None)
        economic_symbols = event_watch_symbols(market,datetime.now(local_zone))
        for item in theme_observations.values():
            KR_SYMBOL_NAMES[item['symbol']] = item['name']
        # Keep all existing ranked and observation subscriptions ahead of the additional
        # official-filing lane. A name already chosen by another lane keeps that role.
        filing_observations = {code: item for code, item in theme_observations.items()
                               if item.get('source') == FILING_SOURCE}
        theme_observations = {code: item for code, item in theme_observations.items()
                              if code not in filing_observations}
        if overseas:
            import us_policy_watch
            policy_picks, policy_audit = us_policy_watch.observe(
                us_ranked, previous_session.isoformat(),
                calendar.session_close(previous_session).to_pydatetime(),
                datetime.now(local_zone))
            symbols = us_market_watch.subscriptions(
                us_ranked, [*economic_symbols, *(p["code"] for p in policy_picks)])
            policy_audit["assigned"] = [p["symbol"] for p in policy_picks if p["code"] in symbols]
            us_discovery["official_policy_watch"] = policy_audit
            us_discovery['stream_assigned'] = len(symbols)
            us_discovery['stream_ids'] = symbols
            us_discovery['stream_selection'] = 'dynamic_no_fixed_symbols'
            if not symbols:
                us_discovery['stream_status'] = 'no_qualified_movers' if us_ranked else 'ranking_unavailable'
            dump(Path(f"{market}-discovery.json"), us_discovery)
            record_us_open_status("ranked", datetime.now(local_zone), scheduled_open,window=market,
                                  ranked=len(us_ranked),subscribed=len(symbols))
            print("US_DISCOVERY=" + json.dumps({key:value for key,value in us_discovery.items()
                                               if key != "rows"}, ensure_ascii=False), flush=True)
        else:
            symbols = theme_watch.add_watch_symbols([*economic_symbols, *symbols], theme_observations)
        for code, item in filing_observations.items():
            if code not in symbols and len(symbols) < 18:
                symbols.append(code)
                theme_observations[code] = item
        opening_strength = {}
        if market == "KRX" and not args.intraday_leaders:
            try:
                from kr_opening_context import SAMPLE_AT, collect as collect_nxt, slots as nxt_slots
                source = json.loads(Path("opening-scan/latest.json").read_text(encoding="utf-8-sig"))
                sample_at = datetime.combine(now.date(), SAMPLE_AT, KST)
                if datetime.now(KST) < sample_at:
                    sleep(max(0, (sample_at - datetime.now(KST)).total_seconds()))
                # Leave the existing company analysis and socket setup enough time.
                if datetime.now(KST) <= scheduled_open - timedelta(minutes=20):
                    context_at = datetime.now(KST)
                    context = collect_nxt(source, previous_session.isoformat(), context_at)
                    protected = set(economic_symbols) | set(theme_observations)
                    replaceable = [code for code in reversed(symbols) if code not in protected][:2]
                    selected = [code for code in symbols if code not in replaceable]
                    opening_strength = nxt_slots(context, previous_session.isoformat(), datetime.now(KST), selected)
                    for code, item in list(opening_strength.items()):
                        if code not in symbols:
                            if len(symbols) >= 18:
                                victim = next((s for s in replaceable if s in symbols and
                                               s not in opening_strength), None)
                                if victim is None:
                                    del opening_strength[code]
                                    continue
                                symbols.remove(victim)
                            symbols.append(code)
                        KR_SYMBOL_NAMES[item['symbol']] = item['name']
                    print("KRX_NXT_OPENING_CONTEXT=" + json.dumps(dict(
                        sampled=context.get('sampled'), covered=context.get('covered'),
                        overnight_index=context.get('overnight_index'),
                        eligible=[item['symbol'] for item in context.get('items', [])],
                        added=list(opening_strength)), ensure_ascii=False), flush=True)
            except Exception as exc:
                print("KRX NXT 동반 강세 조회 실패 (" + type(exc).__name__ + ")", flush=True)
        if market == "KRX" and len(symbols) < 18:
            impulse_candidates = impulse_watch.from_file(
                Path("opening-scan/latest.json"), previous_session.isoformat(), symbols)
            for code, item in impulse_candidates.items():
                if len(symbols) >= 18:
                    break
                symbols.append(code)
                theme_observations[code] = item
                KR_SYMBOL_NAMES[item['symbol']] = item['name']
            active = [code for code in impulse_candidates if code in symbols]
            print(f"KRX 첫 급등 뒤 재돌파 감시: {', '.join(active) or '없음'}", flush=True)
        if market == "KRX" and len(symbols) < 18:
            recovery_candidates = impulse_watch.from_file(
                Path("opening-scan/latest.json"), previous_session.isoformat(), symbols,
                source=impulse_watch.RECOVERY_SOURCE)
            for code, item in recovery_candidates.items():
                symbols.append(code)
                theme_observations[code] = item
                KR_SYMBOL_NAMES[item['symbol']] = item['name']
            print(f"KRX 급락 뒤 회복 감시: {', '.join(recovery_candidates) or '없음'}", flush=True)
        if market == "KRX" and len(symbols) < 18:
            reclaim_candidates = swing_reclaim.from_file(
                Path("opening-scan/latest.json"), previous_session.isoformat(), symbols)
            active = []
            for code, item in reclaim_candidates.items():
                if len(symbols) >= 18:
                    break
                symbols.append(code)
                theme_observations[code] = item
                KR_SYMBOL_NAMES[item['symbol']] = item['name']
                active.append(code)
            print(f"KRX 거래량 동반 반등 감시: {', '.join(active) or '없음'}", flush=True)
        if market == "KRX" and len(symbols) < 18:
            ignition_candidates = ignition_watch.from_file(
                Path("opening-scan/latest.json"), previous_session.isoformat(), symbols)
            active = []
            for code, item in ignition_candidates.items():
                if len(symbols) >= 18:
                    break
                symbols.append(code)
                theme_observations[code] = item
                KR_SYMBOL_NAMES[item['symbol']] = item['name']
                active.append(code)
            print(f"KRX 초기 상승 감시: {', '.join(active) or '없음'}", flush=True)
        if market == "KRX" and len(symbols) < 18:
            lead_items = trigger_watch.opening_leads(
                Path("opening-scan/latest.json"), previous_session.isoformat(),
                datetime.now(KST).date(), symbols)
            active = []
            for code, item in lead_items.items():
                if len(symbols) >= 18:
                    break
                symbols.append(code)
                theme_observations[code] = item
                KR_SYMBOL_NAMES[item["symbol"]] = item["name"]
                active.append(code)
            print(f"KRX 선행 조건 감시: {', '.join(active) or '없음'}", flush=True)
        if market == "KRX" and args.intraday_leaders and not args.afternoon:
            spare = prebreak_watch.spare_candidates(Path("opening-scan/latest.json"),
                previous_session.isoformat(), set(symbols), min(2,18-len(symbols)))
            for code, item in spare.items():
                symbols.append(code)
                theme_observations[code] = item
                KR_SYMBOL_NAMES[item["symbol"]] = item["name"]
        early_recoveries = {}
        if market == "KRX" and not args.afternoon:
            early_recoveries = recovery_entry.select(
                Path("opening-scan/latest.json"), previous_session.isoformat(), symbols,
                live_rank=turnover_quotes("KRX") if args.intraday_leaders else (),
                current_session=today)
            for code, setup in early_recoveries.items():
                if code not in symbols:
                    symbols.append(code)
                    theme_observations[code] = setup
                    KR_SYMBOL_NAMES[setup["symbol"]] = setup["name"]
            print("KRX 장초반 반등 별도 판정: " + (", ".join(early_recoveries) or "없음"), flush=True)
        swing_pool = {}
        if args.swing_research and market in {"KRX","NXT"}:
            swing_pool = swing_entry.universe(Path("opening-scan/latest.json"),
                                             previous_session.isoformat(),datetime.now(local_zone))
            added_swing = swing_entry.additions(swing_pool,symbols)
            symbols.extend(added_swing)
            if not added_swing and len(symbols) >= 18:
                symbols, added_swing = swing_entry.reserve_candidates(
                    swing_pool, symbols,
                    protected=set(opening_strength) | set(economic_symbols) |
                              {s for s in theme_observations
                               if theme_observations[s].get("source") not in OBSERVATION_ONLY_SOURCES})
            for code in added_swing:
                row=swing_pool[code]
                KR_SYMBOL_NAMES[row["symbol"]]=row["name"]
                KR_SYMBOL_NAMES[code+".KS"]=row["name"]
                # Discovery alone does not enable the legacy breakout lane for a fresh symbol.
                theme_observations[code] = {"source": "swing_research_only"}
            print(f"{market} 스윙 별도 평가 {len(swing_pool)}종목 검토 · 감시 {len(symbols)}종목", flush=True)
        recheck = {}
        if market == "KRX":
            from kr_watch_handoff import add_local_backup, allocate, fetch, fetch_progress, prioritize
            if not args.intraday_leaders and not args.requested_now and os.getenv("GH_TOKEN"):
                # Let the 08:50 report finish without waiting into the collection window.
                ready = scheduled_open - timedelta(minutes=9)
                sleep(max(0, (ready - datetime.now(local_zone)).total_seconds()))
            at = datetime.now(local_zone)
            previous = previous_session.isoformat()
            # If network preparation missed the optional handoff budget, the already
            # restored local daily scan is still usable. Never start a late remote fetch.
            remote_available = at <= scheduled_open - timedelta(minutes=2)
            handoff_status, handoff = (fetch(today, previous, at) if remote_available
                                       else ("collection_preparation_deadline", []))
            try:
                base = json.loads(Path("opening-scan/latest.json").read_text(encoding="utf-8-sig"))
                handoff, backup = add_local_backup(handoff, base, today, previous, at)
                if backup and handoff_status != "preopen_handoff_loaded":
                    handoff_status = "local_daily_handoff_loaded"
            except (OSError, AttributeError, TypeError, ValueError, KeyError):
                pass
            progress = (fetch_progress(today, at) if remote_available and args.intraday_leaders and handoff else None)
            symbols, recheck = allocate(symbols, prioritize(handoff, progress), protected=set(economic_symbols) |
                                        set(opening_strength) | {code for code, item in theme_observations.items()
                                                                 if item.get("source") != "swing_research_only"},
                                        wave=0 if progress is not None else (2 if args.afternoon else int(args.intraday_leaders)))
            for code, item in recheck.items():
                if item["status"] != "not_assigned":
                    KR_SYMBOL_NAMES[item["symbol"]] = item["name"]
                # Only newly reserved quiet-day names are observation-only;
                # don't disable a name independently selected by an existing route.
                if item["status"] == "reserved_for_recheck" and item["source"] == "supply_lead_quiet":
                    theme_observations[code] = {"source": "supply_lead_quiet"}
            dump(Path("KRX-watch-recheck.json"), dict(session=today, scheduled_at=scheduled_open.isoformat(),
                                                     source_status=handoff_status, watch=recheck))
        if market == "KRX":
            # Today's 특징주·policy·report headlines, read just before the tape opens
            # (08:5x, 09:50, 13:00) so pre-open reports and morning policy news are seen.
            # The same entry gates apply; this only adds the name to the watched tape.
            try:
                import news_lead_watch
                scan = json.loads(Path("opening-scan/latest.json").read_text(encoding="utf-8-sig"))
                news_leads = news_lead_watch.discover(scan, previous_session.isoformat(),
                                                      datetime.now(KST), exclude=set(symbols))
                protected = (set(economic_symbols) | set(theme_observations) | set(opening_strength)
                             | {code for code, item in recheck.items() if item.get("status") != "not_assigned"})
                for code, item in news_leads.items():
                    if len(symbols) >= 18:
                        victim = next((s for s in reversed(symbols) if s not in protected), None)
                        if victim is None:
                            break
                        symbols.remove(victim)
                    symbols.append(code)
                    theme_observations[code] = item
                    protected.add(code)
                    KR_SYMBOL_NAMES[item["symbol"]] = item["name"]
                print(news_lead_watch.log_line(market, news_leads), flush=True)
            except Exception as exc:
                print(f"{market} 당일 뉴스·리포트 후보 조회 실패 ({type(exc).__name__})", flush=True)
        bearish_pool = {}
        if market=="KRX":
            reference = swing_pool or swing_entry.universe(Path("opening-scan/latest.json"),
                                           previous_session.isoformat(),datetime.now(local_zone))
            bearish_pool = {code:reference[code] for code in symbols if code in reference}
        if theme_observations:
            issuer_codes = [code for code, item in theme_observations.items()
                            if item.get('source') == issuer_surge_watch.SOURCE]
            filing_codes = [code for code, item in theme_observations.items() if item.get('source') == FILING_SOURCE]
            theme_codes = [code for code in theme_observations if theme_observations[code].get("source") not in
                           (impulse_watch.RETEST_SOURCES | OBSERVATION_ONLY_SOURCES | {NEWS_LEAD_SOURCE})]
            if filing_codes:
                print(f"{market} 주요 공시 관찰(매수 아님): {', '.join(filing_codes)}", flush=True)
            if theme_codes:
                print(f"{market} 주도테마 관찰(매수 아님): {', '.join(theme_codes)}", flush=True)
            if issuer_codes:
                print(f"{market} 새 호재·거래량 급증 관찰(매수 아님): {', '.join(issuer_codes)}", flush=True)
        if args.intraday_leaders:
            # Ranked response only, not the whole exchange or proof of receipt.
            dump(Path(f"{market}-leader-discovery-replay.json"), dict(
                checked_at=datetime.now(local_zone).isoformat(),
                market=market, scope="kis_volume_rank_response",
                rank_outcomes=leader_audit,
                assigned_symbols=[code for code in symbols if re.fullmatch(r"[0-9A-Z]{6}", code)],
            ), indent=2)
        if symbols:
            opens = collection_open(opens, datetime.now(local_zone))
        # Observe the extra symbols on the same tape without adding costly entry research.
        entry_symbols = [code for code in symbols if
                         theme_observations.get(code, {}).get('source') not in OBSERVATION_ONLY_SOURCES]
        companies = {}
        from theme_rotation import load_context
        sector_snapshot = {"rows": sector_flow_snapshot("US" if overseas else "KR", datetime.now(local_zone))}
        rotation = load_context(Path("opening-scan/latest.json"), "US" if overseas else "KR",
                                previous_session.isoformat())
        if rotation.get("status")=="checked":
            sector_snapshot["rotation"] = rotation
        sector_snapshot["rows"].extend(rotation.get("official_industry") or [])

        def attach_rotation(code, company):
            # Exact listing or venue mapping only; do not guess Korean suffix.
            source = company.get("source_symbol") or (code[4:] if overseas else "")
            context = (rotation.get("by_symbol") or {}).get(source)
            if context:
                company["theme_rotation"] = context
            prior = (rotation.get("issuer_research") or {}).get(source) or {}
            if prior.get("issuer_flow"):
                company["timing_issuer_flow"] = prior["issuer_flow"]
            if prior.get("eps_revision"):
                company["eps_revision"] = prior["eps_revision"]
        if entry_symbols:
            observed_market = market_evidence(market, previous_session, datetime.now(local_zone))
            evidence.extend(observed_market)
            evidence.extend(research_evidence(market, entry_symbols, datetime.now(local_zone)))
            companies, company_risks = company_context(market, entry_symbols, datetime.now(local_zone))
            routing_macro = asset_regime.cached_block(datetime.now(local_zone))
            sector_snapshot["regime"] = routing_macro
            for code, company in companies.items():
                company['strategy_market_context'] = routing_macro
                if code in opening_strength:
                    company['kr_opening_context'] = opening_strength[code]
                attach_rotation(code,company)
            evidence.extend(company_risks)
            evidence.extend(confirmed_contract_events(companies, market, datetime.now(local_zone)))
            evidence.extend(scheduled_event_evidence(
                market, datetime.now(local_zone), opens + timedelta(minutes=DECISION_MINUTES)))
            if args.context or evidence:
                dump(Path("signal-context.json"), evidence)
        available_kinds = {row["kind"] for row in evidence if row["market"] in (market, "*")}
        missing_kinds = {"market", "event"} - available_kinds
        if missing_kinds:
            print(f"{market} missing context: {', '.join(sorted(missing_kinds))}; recheck context at decision")
        tracking_snapshot = []
        if os.getenv("GH_TOKEN"):
            def fetch_tracking():
                from telegram_holdings import compact_report_rows
                when=datetime.now(local_zone)
                tracking_snapshot.extend(compact_report_rows("US" if overseas else "KR",when))
            Thread(target=fetch_tracking,daemon=True,name="telegram-tracking-summary").start()
        watched_entries = set()
        watch_save_lock = Lock()
        recovery_deliveries = []

        def publish(candidates, diagnostics=None):
            diagnostics = diagnostics or {}
            decision_at = diagnostics.get("decision_at") or opens + timedelta(minutes=DECISION_MINUTES)
            if market == "KRX" and recheck:
                decided = diagnostics.get("decisions") or {}
                dump(Path("KRX-watch-recheck.json"), dict(
                    session=today, scheduled_at=scheduled_open.isoformat(), decision_at=decision_at.isoformat(),
                    source_status=handoff_status, watch={
                        code: dict(item, outcome=(diagnostics.get("supply_lead_recheck") or {}).get(
                            code, decided.get(code, "not_evaluated")))
                        for code, item in recheck.items()}))
            if market == "US-late":
                candidates = filter_us_updates(candidates, today, snapshot)
            # Reference news/quotes must never delay the live signal. Full reasons and company
            # context remain in decision artifacts; this message is deliberately kept short.
            live_observations = diagnostics.get('trigger_observations') or {}
            catalyst_watch = diagnostics.get('catalyst_watch')
            themes = sector_snapshot.get("themes") or {}
            if diagnostics.get("swing_live_themes") and (market in {"NXT", "KRX"} or not themes.get("intraday")):
                themes=diagnostics["swing_live_themes"]
            if rotation.get("status")=="checked":
                themes = dict(themes, market="US" if overseas else "KR",theme_rotation=rotation)
            if market in {"US-early", "US-late"}:
                for code, company in companies.items():
                    reading = (themes.get("symbols") or {}).get(code[4:])
                    if reading:
                        company["premarket_context"] = reading
            if diagnostics and (candidates or live_observations or catalyst_volume_watch.lines(catalyst_watch)
                                or diagnostics.get("decisions") or not args.intraday_leaders or args.requested_now):
                if market=="NXT" and not swing_entry.in_session("NXT",decision_at):
                    candidates=[]
                delivery = notify(market, candidates, decision_at, token, chat_id, companies,
                                  counts=diagnostics.get("counts"), themes=themes or None,
                                  regime=sector_snapshot.get("regime"), tracked=tracking_snapshot,
                                  catalyst_watch=catalyst_watch,watch_decisions=diagnostics.get("decisions"),
                                  watch_audit=diagnostics.get("entry_gates"),
                                  bearish_watch=diagnostics.get("bearish_watch"),
                                  recovery_pending=diagnostics.get("recovery_pending", False),
                                  **({"us_discovery": us_discovery} if us_discovery else {}),
                                  **({"trigger_observations": live_observations} if live_observations else {}))
            else:
                delivery = {"market": market, "decision_at": decision_at.isoformat(), "sent": False,
                            "reason": "no_watch_symbols" if not symbols else "no_new_candidate"}
                print(f"{market} 장중 알림 미전송: {delivery['reason']}", flush=True)
            if market == "US-early":
                sent = bool(delivery.get("sent") and delivery.get("actionable_buys"))
                rows = confirmed_intraday_rows(candidates, companies)[:5] if sent else []
                dump(snapshot, {"date": today, "actionable_sent": sent, "candidates": [list(row) for row in rows]})
            if rotation.get("status")=="checked":
                delivery["rotation_session"] = rotation["session"]
                delivery["rotation_checked_companies"] = sum(bool(c.get("theme_rotation")) for c in companies.values())
            if args.requested_now:
                delivery["collection_lane"] = "requested_fresh_regular_session"
            elif args.afternoon:
                delivery["collection_lane"] = "afternoon"
            if themes.get("mode") == "premarket":
                delivery["premarket_context"] = themes
            from zero_signal_audit import mail_status
            delivery["telegram_acceptance_status"] = mail_status(delivery)
            with watch_save_lock:
                if diagnostics.get("retry"):
                    recovery_deliveries.append(delivery)
                    dump(Path("NXT-recovery-deliveries-replay.json"),recovery_deliveries)
                else:
                    dump(Path(f"{market}-delivery.json"), delivery)
                if delivery.get("sent") and delivery.get("actionable_buys"):
                    from exit_watch import save_intraday_watch
                    confirmed = confirmed_intraday_rows(candidates, companies)[:5]
                    save_intraday_watch(market,decision_at,confirmed,companies,append=market=="NXT")
                    watched_entries.update(row[0] for row in confirmed)

        if symbols:
            resistance = prior_resistance(entry_symbols, previous_session, overseas)
            broker_us_volume = overseas
            history = (volume_history(entry_symbols, overseas)
                       if entry_symbols and market != "NXT" and not broker_us_volume else None)
            def refresh_companies():
                checked_at = datetime.now(local_zone)
                sector_snapshot["rows"] = [*sector_flow_snapshot("US" if overseas else "KR", checked_at),
                                           *(rotation.get("official_industry") or [])]
                refreshed, events = company_context(market, entry_symbols, checked_at) if entry_symbols else ({}, [])
                routing_macro = asset_regime.cached_block(checked_at)
                sector_snapshot["regime"] = routing_macro
                for code, company in refreshed.items():
                    company['strategy_market_context'] = routing_macro
                    attach_rotation(code,company)
                events.extend(confirmed_contract_events(refreshed, market, checked_at))
                return refreshed, events

            # 준비 단계가 몇 분 걸려도 첫 봉을 놓치지 않도록 기다리기 직전에 경계를 다시 잡는다.
            # (늦게 뜬 실행은 여기서 다음 5분 경계로 밀리고, 이른 실행은 종전과 같다.)
            opens = collection_open(scheduled_open, datetime.now(local_zone))
            wait_for_connection_window(opens)
            approval = request_approval(app_key, app_secret)
            opens = collection_open(scheduled_open, datetime.now(local_zone))
            if opens != scheduled_open:
                print(f"{market} 대체 수집 시작 {opens.isoformat()} · 알림 {opens + timedelta(minutes=DECISION_MINUTES):%H:%M}")
            def publish_exit(decisions):
                decisions = [row for row in decisions if row["symbol"] in watched_entries]
                if not decisions:
                    return
                delivery = notify_exit(market, decisions, opens + timedelta(minutes=DECISION_MINUTES),
                                       token, chat_id)
                dump(Path(f"{market}-exit-watch.json"), delivery)
                if delivery.get("sent"):
                    from exit_watch import mark_intraday_exits
                    with watch_save_lock:
                        mark_intraday_exits(market, decisions)
                else:
                    print("EXIT_WATCH=" + json.dumps(delivery, ensure_ascii=False), flush=True)

            start_intraday_theme_request(market, opens, sector_snapshot,
                                         focus=tuple(symbols) if overseas else ())
            baseline = {}
            if market == "NXT":
                start_nxt_volume_history(symbols, opens, baseline)
            elif broker_us_volume and entry_symbols:
                us_premarket_volume.start_history(
                    entry_symbols, opens, calendar, previous_session, baseline,
                    sessions=VOLUME_BASELINE_SESSIONS, minimum=MIN_VOLUME_BASELINE_SESSIONS,
                    **({"regular": True} if market == "US-open" else {}))
            else:
                baseline = volume_baselines(history, entry_symbols, overseas, opens) if entry_symbols else {}
            if market == "KRX":
                quiet_codes = [code for code in symbols
                               if theme_observations.get(code, {}).get("source") == "supply_lead_quiet"]
                if quiet_codes:
                    start_nxt_volume_history(quiet_codes, opens, baseline, venue="KRX")
            swing_volume = baseline
            catalyst_volume = {}
            if market in {"NXT","KRX"} and (entry_symbols or swing_pool or bearish_pool):
                # Reuse one KIS history fetch. Keep buy-path coverage/eligibility unchanged.
                watch_codes = list(dict.fromkeys([*(s for s in symbols if s in swing_pool), *entry_symbols, *bearish_pool]))
                start_nxt_volume_history(watch_codes,opens,catalyst_volume,venue=market,swing=True)
                if swing_pool:
                    swing_volume = catalyst_volume
            prebreak_hours = None
            if market == "KRX" and args.intraday_leaders and not args.afternoon:
                prebreak_hours = {}
                hour_at = datetime.now(local_zone)
                session_open = calendar.session_open(today).to_pydatetime().astimezone(local_zone)
                hour_tickers = {}
                for code in entry_symbols:
                    v = (companies.get(code) or {}).get("price_indicators") or {}
                    if not v.get(prebreak_watch.SOURCE):
                        continue
                    ticker = code + (".KQ" if code + ".KQ" in KR_SYMBOL_NAMES else ".KS")
                    hour_tickers[code] = ticker
                    try:
                        prebreak_hours[code] = prebreak_watch.completed_hour(
                            (history[ticker] if history is not None else None), session_open, hour_at)
                    except (KeyError, ValueError, TypeError, AttributeError):
                        prebreak_hours[code] = None
                if any(r is None for r in prebreak_hours.values()):
                    Thread(target=prebreak_watch.hour_recovery,
                           args=(lambda codes: volume_history(codes,False),hour_tickers,
                                 session_open,opens+timedelta(minutes=DECISION_MINUTES,seconds=-20),
                                 prebreak_hours),
                           kwargs={"now":lambda: datetime.now(local_zone),"wait":sleep},
                           daemon=True,name="prebreak-hour-recovery").start()
            if overseas:
                record_us_open_status('collector_started', datetime.now(local_zone), scheduled_open,
                                      window=market, collection_at=opens, subscribed=len(symbols))
            phase_history = {}
            pilot_enabled = os.getenv("SCANNER_VOLUME_ALERT_PILOT") == "true"
            if pilot_enabled:
                from phase_volume import start_history as start_phase_history
                from volume_alert_pilot import verified_stock
                phase_symbols = [code for code in entry_symbols
                                 if verified_stock(market, intraday_asset_class(code,overseas,companies.get(code)),
                                                   companies.get(code) or {}, previous_session.isoformat())]
                if phase_symbols:
                    start_phase_history(market, phase_symbols, opens, calendar, phase_history)
            us_rotation = None
            if overseas:
                from us_live_rotation import Rotation, phase
                from rest_fallback import _client, overseas_quote
                rotation_client = {}
                def rotation_rest_client():
                    if "client" not in rotation_client:
                        rotation_client["client"] = _client()
                    return rotation_client["client"]
                def refresh_us_rank(at):
                    return us_market_watch.fetch(app_key,app_secret,at,
                        access_headers=rotation_rest_client().headers)
                def rotation_book(code):
                    return overseas_quote(rotation_rest_client(),code[4:],code[1:4],timeout=2)
                # The initial US-open ranking is usually still premarket. Do not compare it
                # to regular-session turnover or imply an acceleration across those phases.
                rank_time = datetime.fromisoformat(us_discovery["completed_at"]) if us_discovery.get("completed_at") else None
                previous_ranks = us_ranked if rank_time and phase(rank_time)==phase(opens) else []
                us_rotation = Rotation(symbols,previous_ranks,opens,fetch=refresh_us_rank,
                    book=rotation_book,clock=lambda:datetime.now(local_zone),window=market)
            asyncio.run(collect(approval, "US" if overseas else market, symbols, opens, publish, Path(f"{market}.jsonl"), evidence, resistance=resistance, refresh_context=refresh_companies, companies=companies, sector_snapshot=sector_snapshot, volume_baseline=baseline, on_exit=publish_exit, decision_diagnostics=True, followup_minutes=0 if args.requested_now else 30, theme_observations=theme_observations,
                                prebreak_hours=prebreak_hours, early_recoveries=early_recoveries,
                                swing_pool=swing_pool, swing_alerts=args.swing_research=="alerts", swing_volume=swing_volume,
                                catalyst_volume=catalyst_volume, bearish_pool=bearish_pool, require_session_context=True,
                                volume_alert_pilot=pilot_enabled, phase_history=phase_history, us_rotation=us_rotation,
                                retry_nxt=args.nxt_retry, trigger_reference=(trigger_watch.reference_rows(
                                    Path("opening-scan/latest.json"), previous_session.isoformat(), symbols)
                                    if market == "KRX" else None)))
        else:
            print(f"{market} 감시 후보 없음")
            if overseas:
                record_us_open_status('not_evaluated', datetime.now(local_zone), scheduled_open,
                                          window=market, reason=(us_discovery or {}).get('stream_status', 'no_subscriptions'))
                publish([], {"decision_at": datetime.now(local_zone), "counts": {}})
            else:
                publish([])
    except RuntimeError as exc:
        raise SystemExit(str(exc)) from None
    except (OSError, ValueError, TimeoutError, WebSocketException) as exc:
        raise SystemExit(f"{market} 장중 실행 실패 ({type(exc).__name__})") from None




def event_watch_symbols(market, at, registry=None, events=None, limit=6, turnover=None):
    """Translate generic event candidates into supported feed identifiers."""
    from economic_graph import discover,load_profiles
    from event_impact_analysis import world_events
    registry=load_profiles() if registry is None else registry
    if events is None:
        events=world_events(at)[0]
        # Discovery runs after retrieval; do not exclude events first observed during it.
        at=datetime.now(at.tzinfo)
    selected=[]
    if turnover is None:
        turnover={}
        try:
            from candidate_selection import average_turnover
            report=json.loads(Path('opening-scan/latest.json').read_text(encoding='utf-8-sig'))
            for row in report['results']:
                turnover[row['symbol']]=average_turnover(row['indicators'])
        except (OSError,ValueError,KeyError,TypeError):
            pass
    prefixes={'NMS':'DNAS','NGM':'DNAS','NCM':'DNAS','NAS':'DNAS',
              'NYQ':'DNYS','NYS':'DNYS','ASE':'DAMS','AMS':'DAMS'}
    candidates=discover(registry,events,at,limit=None)
    candidates.sort(key=lambda key:(-turnover.get(registry[key].get('source_symbol') or key,0),key))
    for key in candidates:
        company=registry[key]
        symbol=company.get('source_symbol') or key
        if market.startswith('US-'):
            if symbol.endswith(('.KS','.KQ')): continue
            prefix=prefixes.get(company.get('exchange'))
            if prefix:
                US_SYMBOL_NAMES[symbol]=company.get('display_name') or company.get('company_name') or symbol
                selected.append(prefix+symbol)
        elif symbol.endswith(('.KS','.KQ')):
            KR_SYMBOL_NAMES[symbol]=company.get('company_name') or symbol
            selected.append(symbol.split('.')[0])
        if len(selected)>=limit: break
    return selected


if __name__ == "__main__":
    main()
