"""Keep multi-company Telegram reports within the message length limit.

Telegram refuses a message longer than 4096 characters, so a long report is sent in
parts. The split has to keep a company's own lines together: cutting inside a name's
block left a part starting with "  20일 평균 거래대금 …" under no company at all
(2026-11-25 08:50 preopen message, whose second part opened mid-entry). Blocks are the
blank-line separated groups the reports already build, so the split happens between
them, and only a block longer than the whole limit is broken line by line.
"""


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
