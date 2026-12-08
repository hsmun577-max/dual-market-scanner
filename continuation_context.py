"""Parallel evidence for a continuation review, separate from model probabilities."""
from datetime import date, datetime, timedelta
import math
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")
NY = ZoneInfo("America/New_York")


def _stamp(value):
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _day(value):
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _observed(value, at, lifetime):
    observed = _stamp(value)
    return bool(observed and observed.utcoffset() is not None and at - lifetime <= observed <= at)


def _num(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None


def localized_day(value, market):
    return value.astimezone(NY if market == "US" else KST).date()


def theme_for_symbol(market, symbol, at):
    from thematic_evidence import from_cache
    from theme_sectors import theme_sector_snapshot

    links = from_cache(at) if market == "KR" else ()
    return theme_sector_snapshot(market, at, with_news=False, business_links=links, focus_symbol=symbol)


def collect_context(row, at, reference_day, *, regime=None, snapshots=(), consensus=None):
    """Validate observation timestamps, keeping provenance and unknowns visible."""
    if at.utcoffset() is None:
        raise ValueError("Analysis timestamp must be timezone-aware")
    market, symbol = row["market"], row["symbol"]
    company = row.get("company_analysis") or {}
    today = localized_day(at, market)
    reference_day = _day(reference_day)
    regime = regime or {}
    mood = regime.get("sentiment") or {}
    summary = str(mood.get("summary") or "").split(" · 이슈:", 1)[0]
    macro = ({"summary": summary, "observed_at": regime["observed_at"]}
             if summary and mood.get("evidence") and _observed(regime.get("observed_at"), at, timedelta(minutes=40))
             else None)
    consensus = consensus or {}
    recommendation_as_of = _day(consensus.get("as_of"))
    target = _num(consensus.get("target_price"))
    street = (dict(consensus) if target is not None and target > 0 and consensus.get("status") == "measured"
              and consensus.get("source") and recommendation_as_of and
              today - timedelta(days=90) <= recommendation_as_of <= today and
              _observed(consensus.get("observed_at"), at, timedelta(hours=36)) else None)
    current = [s for s in snapshots if s and s.get("market") == market
               and _observed(s.get("checked_at"), at, timedelta(hours=36))
               and _day(s.get("data_date")) == reference_day]
    peer_snapshot = next((s for s in current if s.get("peer_excluded_symbol") == symbol), {})
    snapshot = peer_snapshot or next(iter(current), {})
    peers = [r for r in (peer_snapshot.get("peer_rows") or ())
             if symbol not in (r.get("symbols") or ()) and _day(r.get("data_date")) == reference_day
             and 0 < (_num(r.get("total")) or 0) <= (_num(r.get("declared")) or 0)
             and _num(r.get("return_pct")) is not None]
    theme = max(peers, key=lambda r: (r["total"] >= 2 and r["total"] * 2 >= r["declared"],
                                       r["total"] / r["declared"], r["total"]), default=None)
    if theme:
        theme = {**theme, "intraday": bool(peer_snapshot.get("intraday")),
                 "source": peer_snapshot.get("source"), "checked_at": peer_snapshot.get("checked_at"),
                 "sample_sufficient": theme["total"] >= 2 and theme["total"] * 2 >= theme["declared"]}
    benchmark = _num(snapshot.get("benchmark_return_pct"))
    index = ({"return_pct": benchmark, "symbol": snapshot.get("benchmark"), "date": snapshot.get("benchmark_date")}
             if benchmark is not None and snapshot.get("benchmark_aligned")
             and _day(snapshot.get("benchmark_date")) == reference_day else None)
    news = [n for n in (company.get("news") or ()) if n.get("headline") and n.get("source")
            and _observed(n.get("available_at"), at, timedelta(days=3))]
    news.sort(key=lambda n: _stamp(n["available_at"]), reverse=True)
    filings = []
    filing_clock_unknown = False
    if company.get("filing_status") == "checked":
        for f in (company.get("filings") or ()):
            if not f.get("source") or not (f.get("form") or f.get("headline")):
                continue
            known = f.get("accepted_at") or f.get("available_at")
            day = _day(f.get("filing_date"))
            if known and _observed(known, at, timedelta(days=7)):
                filings.append((_stamp(known).astimezone(KST if market == "KR" else NY).date(), f))
            elif not known and day and today - timedelta(days=7) <= day < today:
                # A date-only record on the signal day is not usable in a point-in-time replay.
                filings.append((day, f))
            elif not known and day == today:
                filing_clock_unknown = True
    filings.sort(key=lambda p: p[0], reverse=True)
    return {"at": at.isoformat(), "market": market, "symbol": symbol, "market_mood": macro,
            "benchmark": index, "analyst_outlook": street, "theme": theme,
            "news": news[0] if news else None, "news_status": company.get("news_status"),
            "filing": filings[0][1] if filings else None, "filing_status": company.get("filing_status"), "filing_clock_unknown": filing_clock_unknown,
            "purpose": "context_only", "used_for_model_probability": False, "actionable": False}


def korean_lines(context, excerpt):
    lines = []
    macro = context.get("market_mood") or {}
    index = context.get("benchmark") or {}
    mood = macro.get("summary") or "심리·금리·달러 지표 미확인"
    if index:
        name = {"^KS11": "코스피", "SPY": "미국 대형주", "^GSPC": "S&P 500"}.get(index["symbol"], "비교지수")
        mood = f"{name} {index['return_pct']:+.1f}% ({index['date'][5:]}) · " + mood
    lines.append("시황: " + mood)
    analyst = context.get("analyst_outlook")
    if analyst:
        price = (f"{analyst['target_price']:,.0f}원" if context["market"] == "KR"
                 else f"${analyst['target_price']:,.2f}")
        lines.append(f"전문가: 평균 목표 {price} ({analyst['as_of'][:10]} 기준, 익일 전망 아님)")
    else:
        lines.append("전문가: 날짜가 확인된 목표가 자료 없음")
    theme = context.get("theme")
    if theme:
        coverage = f"시세 {int(theme['total'])}/{int(theme['declared'])}종목 확인"
        if not theme["sample_sufficient"]:
            lines.append(f"테마: {theme['name']} 동반 흐름 미확인 ({coverage}, 표본 부족)")
        else:
            reported = "장중" if theme["intraday"] else "종가"
            up = _num(theme.get("up"))
            breadth = f"상승 {int(up)}/{int(theme['total'])}종목 · " if up is not None else ""
            lines.append(f"테마: {theme['name']} 다른 종목 평균 {theme['return_pct']:+.1f}%"
                         f" · {breadth}{coverage} ({theme['data_date'][5:]} {reported})")
    else:
        lines.append("테마: 같은 거래일의 다른 종목 흐름 미확인")
    news, filing = context.get("news"), context.get("filing")
    if news:
        title = excerpt(news["headline"]) or "최근 기사 확인 (원문 참고)"
        day = localized_day(_stamp(news["available_at"]), context["market"])
        lines.append(f"뉴스: {title} ({day:%m/%d})")
    else:
        lines.append("뉴스: " + ("최근 기사 없음" if context.get("news_status") == "no_recent_articles" else "미확인"))
    if filing:
        title = excerpt(filing.get("headline") or filing.get("form")) or f"{filing['source']} 공시 확인"
        lines.append("공시: " + title)
    elif context.get("filing_clock_unknown"):
        lines.append("공시: 당일 공시 발표 시각 미확인")
    else:
        lines.append("공시: " + ("최근 확인된 신규 공시 없음" if context.get("filing_status") == "checked" else "자료 미확인"))
    return lines
