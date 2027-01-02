"""Keep multi-company Telegram reports within the message length limit.

Telegram refuses a message longer than 4096 characters, so a long report is sent in
parts. The split has to keep a company's own lines together: cutting inside a name's
block left a part starting with "  20일 평균 거래대금 …" under no company at all
(2026-11-25 08:50 preopen message, whose second part opened mid-entry). Blocks are the
blank-line separated groups the reports already build, so the split happens between
them, and only a block longer than the whole limit is broken line by line.
"""


import re


# Match rendered instrument headings, not names mentioned in prose. Leave
# ticker, strategy and price details unstyled. Ticker-only watch rows use the
# second alternative.
_INSTRUMENT_HEADING = re.compile(
    r"^• (?:📌 \[오늘 계획·신호\] )?(?P<name>[^\n]+?) "
    r"\((?:[A-Z0-9]{6}(?:\.K[SQ])?|[A-Z][A-Z0-9.-]{0,11})\)(?=$| *[·:])"
)
_TICKER_HEADING = re.compile(r"^• (?P<name>[0-9A-Z]{6}|[A-Z][A-Z0-9.-]{0,11})$")
_ROTATION_NAMES = re.compile(r" · 거래량 동반: (?P<names>.+?)(?: / .+ 둔화)?$")
_BUY_NAMES = re.compile(r"^📌 오늘 매수 계획·신호 \d+종목 · (?P<names>.+)$")


def _utf16_units(value):
    return len(value.encode("utf-16-le")) // 2


def telegram_stock_payload(chat_id, text):
    """Bold stock names with Telegram-native entities, without parsing report text as markup.

    Run after splitting so offsets are local to the actual sent part. Telegram
    measures them in UTF-16 units (emoji before a name may take two).
    """
    entities = []
    offset = 0
    for raw in text.splitlines(keepends=True):
        line = raw.rstrip("\r\n")
        spans = []
        rotation = _ROTATION_NAMES.search(line) if line.startswith("• ") else None
        if not rotation:
            heading = _INSTRUMENT_HEADING.match(line) or _TICKER_HEADING.match(line)
            if heading:
                spans.append(heading.span("name"))
        summary = _BUY_NAMES.match(line)
        names = rotation or summary
        if names:
            group = names["names"]
            separator = ", " if rotation else " · "
            start = names.start("names")
            for name in group.split(separator):
                if name.strip() and name != "종목명 미기록" and not re.fullmatch(r"외 \d+종목", name):
                    spans.append((start, start + len(name)))
                start += len(name) + len(separator)
        for first, last in spans:
            entities.append({"type": "bold", "offset": offset + _utf16_units(line[:first]),
                             "length": _utf16_units(line[first:last])})
        offset += _utf16_units(raw)
    payload = {"chat_id": chat_id, "text": text}
    if entities:
        payload["entities"] = entities
    return payload


def rest_note(total, shown, label="건"):
    """'외 2건' — 잘린 목록이 조용히 사라지지 않게 알린다.

    2026-11-26 07:50 발송본은 `confirmed[:5]`로 상위 5건만 싣고 6번째(SK텔레콤)를
    아무 말 없이 버렸다. 화면에 없는 종목을 화면에 있는 것처럼 읽게 두지 않는다.
    """
    try:
        missing = int(total or 0) - int(shown or 0)
    except (TypeError, ValueError):
        return ""
    return f"외 {missing}{label}" if missing > 0 else ""


def _blocks(text):
    block = []
    for line in text.splitlines(keepends=True):
        if line.strip():
            block.append(line)
            continue
        if block:
            yield "".join(block)
            block = []
        yield line
    if block:
        yield "".join(block)


def split_telegram_text(text, limit=3800):
    chunks = []
    current = ""
    for block in _blocks(text):
        if len(block) > limit:
            # A single oversized block is broken on its own line boundaries.
            if current.strip():
                chunks.append(current.rstrip())
                current = ""
            for line in block.splitlines(keepends=True):
                while len(line) > limit:
                    chunks.append(line[:limit])
                    line = line[limit:]
                if len(current) + len(line) > limit:
                    chunks.append(current.rstrip())
                    current = ""
                current += line
            continue
        if len(current) + len(block) > limit:
            chunks.append(current.rstrip())
            current = ""
        current += block
    if current.strip():
        chunks.append(current.rstrip())
    return chunks


def market_reference_lines(regime, snapshots, market=None):
    """Restore market context without making it an input to the delivery decision."""
    import asset_regime
    from theme_sectors import format_theme_block, format_early_theme_lines

    try:
        asset_lines = [line.split(' · 이슈:', 1)[0] for line in asset_regime.header_lines(regime)]
    except (AttributeError, KeyError, TypeError, ValueError):
        asset_lines = []
    lines = ["자산분석", *(asset_lines or ["자산 시세 미확인"])]
    themes = [snap for snap in (snapshots or []) if isinstance(snap, dict)
              and (market is None or snap.get("market") in (None, market))]
    for snap in themes:
        if snap.get("mode") == "premarket":
            from us_premarket_context import lines as premarket_lines
            lines.extend(["", *premarket_lines(snap)])
            continue
        # Keep the original turnover-weighted ranking and timestamp. The full news
        # text and dynamic clusters remain in the analysis, not in the brief alert.
        try:
            compact = {**snap, "dynamic_clusters": [],
                       "rows": [{k: v for k, v in row.items() if k != "issue"}
                                for row in (snap.get("rows") or [])[:3]]}
            block = format_theme_block(compact, market or snap.get("market"), limit=3)
            early = format_early_theme_lines(snap, compact["rows"])
        except (AttributeError, KeyError, TypeError, ValueError):
            lines.extend(["", "강세테마 · 시세 미확인", "상승 조짐 · 확인 자료 부족"])
            continue
        if block:
            if compact["rows"]:
                # The heading is descriptive, not a claim that all leaders rose.
                block[0] = block[0].replace("세부 테마", "강세테마", 1)
            else:
                block[0] = "강세테마 · 시세 미확인"
            lines.extend(["", *block, "", *early])
            continue
        lines.extend(["", "강세테마 · 집계할 테마 없음", *early])
    if not themes:
        lines.extend(["", "강세테마 · 시세 미확인", "상승 조짐 · 확인 자료 부족"])
    from theme_rotation import lines as rotation_lines
    for snap in themes:
        part=rotation_lines(snap.get("theme_rotation") or {})
        if part:
            lines.extend(["", *part])
    return lines


def recent_theme_snapshot(snapshot, decision_at):
    """Keep the regular-session banner tied to a fresh, already observed snapshot."""
    from datetime import datetime, timedelta

    try:
        observed = datetime.fromisoformat(snapshot["checked_at"])
        return timedelta(0) <= decision_at - observed <= timedelta(minutes=30)
    except (KeyError, TypeError, ValueError):
        return False


def majority_rising(row):
    total, up = row.get("total"), row.get("up")
    return type(total) is int and type(up) is int and total >= 2 and total / 2 < up <= total


def ordered_report(regime, snapshots, market, *, decision, observation=(), positions=(), session=None, at=None,
                   previous_session=None, concise_gaps=False, theme_window=None, venue=None, discovery=None):
    """One fixed summary order. Past-close data never appears as today's strength.

    메시지 맨 첫 줄은 시장 배지다(🇰🇷 국장 / 🇺🇸 미국장, 거래소를 알면 뒤에 붙인다).
    종목 코드만으로는 국장·미국장이 구분되지 않아, 어느 시장의 알림인지 첫 줄에서
    보이게 한다(2026-12-31).

    `discovery`는 발굴 전용 TOP 10(읽기 전용, 매수 신호 아님)이다. 주어질 때만 맨 뒤에
    `⑦ 상승 후보 TOP 10 · 발굴 (매수 신호 아님)` 섹션을 붙이고 ④ 매수 신호와 섞지 않는다.
    """
    from market_labels import header as market_header
    from theme_sectors import format_theme_block, format_early_theme_lines
    from theme_rotation import lines as rotation_lines
    from datetime import datetime
    from zoneinfo import ZoneInfo
    if session is None and at is not None:
        session = at.astimezone(ZoneInfo("America/New_York" if market=="US" else "Asia/Seoul")).date().isoformat()
    snapshots = [s for s in (snapshots or ()) if isinstance(s,dict)
                 and s.get("market") in (None,market)]
    references = market_reference_lines(regime, [], market)[1:]
    references = [line for line in references if line and not line.startswith(("강세테마","상승 조짐"))]
    if concise_gaps:
        references = [line for line in references if line != "자산 시세 미확인"]
    market_notes = [line for line in references if "시장 분위기" in line]
    asset = [line for line in references if line not in market_notes][:2]
    current, future, previous, premarket = [], [], [], []
    seen = set()
    for s in snapshots:
        try:
            is_nxt = market == "KR" and str(s.get("venue") or "").upper() == "NXT"
            is_premarket = is_nxt or s.get("mode") == "premarket"
            if theme_window == "regular" and (is_premarket or not s.get("intraday")
                                               or s.get("data_date") != session
                                               or not recent_theme_snapshot(s, at)):
                # A premarket or prior-close snapshot must never fill the live-strength section.
                # Dated rotation research, if present, is handled independently below.
                forecast = s.get("theme_rotation") or {}
                if forecast:
                    future.extend(rotation_lines(forecast))
                continue
            if s.get("mode")=="premarket":
                from us_premarket_context import lines as premarket_lines
                prepared = premarket_lines(s)
                observed = datetime.fromisoformat(s["checked_at"]).astimezone(ZoneInfo("America/New_York"))
                if observed.date().isoformat()==session:
                    premarket.extend(prepared[1:-1])
                    if prepared[0] not in market_notes:
                        market_notes.append(prepared[0])
            else:
                compact=dict(s, dynamic_clusters=[], rows=[{k:v for k,v in r.items() if k not in {"issue","leaders"}}
                             for r in s.get("rows",()) if r.get("name") and (r.get("return_pct") or 0)>0
                             and (theme_window != "regular" or majority_rising(r))][:3])
                if not is_nxt and theme_window != "premarket" and (session is None or s.get("data_date")==session):
                    value=s.get("benchmark_return_pct")
                    if (isinstance(value,(int,float)) and not isinstance(value,bool)
                            and s.get("data_date")==session and s.get("benchmark_aligned",True)
                            and s.get("intraday") and session):
                        name="미국 지수" if market=="US" else "국내 지수"
                        market_notes.append(f"{name} {value:+.2f}% · 당일 기준")
                    block = format_theme_block(compact,market,limit=3)
                    if block and s.get("sample_size") and s.get("venue"):
                        block[0] = (f"{s.get('venue')} {s.get('checked_at','')[11:16]} · "
                                   f"KIS 감시 표본 {s['sample_size']}종목, 시장 전체 아님")
                    if compact["rows"]:
                        current.extend(block)
                    seen.update(r["name"] for r in compact["rows"])
                if is_nxt and session and s.get("data_date") == session and s.get("intraday"):
                    observed = datetime.fromisoformat(s["checked_at"]).astimezone(ZoneInfo("Asia/Seoul"))
                    if observed.date().isoformat() == session and observed.hour == 8 and observed.minute < 50:
                        block = format_theme_block(compact, market, limit=3)
                        if compact["rows"] and block and s.get("sample_size"):
                            premarket.extend([f"NXT {observed:%H:%M} · KIS 감시 표본 "
                                              f"{s['sample_size']}종목, 시장 전체 아님", *block[1:]])
                if ((theme_window != "premarket" or market == "US") and previous_session and s.get("data_date") == previous_session
                        and s.get("data_date") != session and s.get("mode") == "previous"):
                    ranked = sorted((r for r in s.get("rows", ()) if r.get("name")
                                     and (r.get("return_pct") or 0) > 0),
                                    key=lambda r: -r["return_pct"])[:3]
                    if ranked and not previous:
                        previous = [f"직전 정규장 참고 · {previous_session}",
                                    *(f"• {r['name']} {r['return_pct']:+.2f}%" for r in ranked)]
                early = format_early_theme_lines(s,compact["rows"])
                if len(early)>1:
                    for line in early[1:]:
                        if not any(line.removeprefix("• ").startswith(name+" ") for name in seen):
                            future.append(line if s.get("data_date")==session else
                                          f"{line} · {s.get('data_date') or '기준일 미확인'} 자료")
            if s.get("data_date")==session:
                scope = "NXT 장전 " if is_nxt else ""
                future.extend(f"• {r['name']} · {scope}감시 표본 내 거래대금 비중 {r['change']:+.0f}% · 동종 {r['peers']}종목 확인"
                              for r in s.get("futures",()) if r.get("name") not in seen)
            # Prefer today's qualified evidence; previous-session views keep their date.
            forecast=s.get("theme_rotation") or {}
            if forecast:
                distinct = dict(forecast, rows=[r for r in forecast.get("rows",()) if r.get("next_theme") not in seen],
                                standalone_watch=[r for r in forecast.get("standalone_watch",())
                                                  if r.get("name") not in seen])
                future.extend(rotation_lines(distinct))
        except (AttributeError,KeyError,TypeError,ValueError):
            continue
    def clean(lines, *, dedupe=True):
        valid = [x for x in lines if isinstance(x, str) and x.strip()]
        return list(dict.fromkeys(valid)) if dedupe else valid
    discovery_block = []
    if discovery:
        from discovery_rank import format_section, shown_codes
        # ④·⑤·⑥에 실제로 표시되는 줄의 종목 코드를 모아 ⑦에서 반복하지 않는다.
        shown = shown_codes([*(decision or ()), *(observation or ()), *(positions or ())])
        discovery_block = clean(format_section(discovery, shown=shown))

    def block_text(head, lines, fallback):
        cleaned = clean(lines, dedupe=lines is not positions) or ([fallback] if fallback else [])
        if not cleaned:
            return None
        return "\n".join(cleaned) if head is None else "\n".join([head, *cleaned])

    if concise_gaps:
        sections = (
            ("① 자산 흐름·유리한 방향", [*(["투자에 유리한 자산", *asset] if asset else []),
                                         *(["시황 분석", *market_notes] if market_notes else [])], ""),
            (("② 오늘 강세 테마" if current else "② 직전 정규장 강세 테마"), current or previous, ""),
            ("② 프리장 강세테마", premarket, ""),
            ("③ 차기 강세 테마 예측", future, ""),
            ("④ 매수 신호", decision, ""),
            ("⑤ 관찰 대상", observation, ""),
            ("⑥ 보유/매도 종목 · 스캐너 추적", positions, ""),
            *([(None, discovery_block, "")] if discovery_block else []),
        )
        # Two symbols can legitimately share an identical price/date detail line.
        alerts = [line for line in positions if isinstance(line, str) and line.startswith("🚨")]
        if alerts:
            # A registered holding at its stop must not wait at the bottom of a long message.
            sections = (("🚨 보유 종목 매도 검토", alerts, ""), *sections)
        parts = [block_text(label, lines, fallback) for label, lines, fallback in sections]
        body = "\n\n".join(part for part in parts if part)
        head = "\n".join(market_header(market, venue))
        return f"{head}\n\n{body}" if body else head
    parts = [block_text(head_text, lines, fallback) for head_text, lines, fallback in (
        ("① 자산 흐름·유리한 방향",["투자에 유리한 자산",*(asset or ["자산 시세 미확인"]),
          "시황 분석",*(market_notes or ["시황 자료 미확인"])],"자산 시세 미확인"),
        *([("② 오늘 강세 테마",current,"당일 기준 강세 자료 미확인")] if current or (
            not premarket and theme_window != "premarket") else []),
        *([("② 프리장 강세테마",premarket,"")] if premarket else []),
        ("③ 차기 강세 테마 예측",future,"추가 후보를 확인할 근거 부족"),
        ("④ 매수 신호",decision,"확정 신호 없음"),
        ("⑤ 관찰 대상",observation,"표시할 관찰 대상 없음"),
        ("⑥ 보유/매도 종목 · 스캐너 추적",positions,"저장된 추적 상태 미확인 · 실제 체결 아님"),
        *([(None, discovery_block, "")] if discovery_block else []),
    )]
    body = "\n\n".join(part for part in parts if part)
    return f"{chr(10).join(market_header(market, venue))}\n\n{body}"
