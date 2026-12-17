"""Read-only paired study of the base daily selector; not a buy or backtest."""
from economic_graph import select_analysis_candidates


def compare(pool, market, event_symbols, *, pinned):
    def run(**kwargs):
        audit = {}
        # The selector annotates top-level row fields and appends discovery tracks.
        # Copy both, so a shadow run cannot mark production rows as shortlisted.
        rows = [dict(row, **({"discovery_tracks": list(row["discovery_tracks"])}
                            if isinstance(row.get("discovery_tracks"), list) else {}))
                for row in pool]
        selected = select_analysis_candidates(rows, market, event_symbols, pinned=pinned, audit=audit, **kwargs)
        return audit, {row["symbol"]: row.get("selection_reason") or "rank_or_event" for row in selected}

    base, base_rows = run()
    wide, wide_rows = run(limit=72, entry_slots=18)
    return {
        "scope": "base_daily_shortlist_before_issuer_theme_and_after_close_merges",
        "research_only": True,
        "additional_provider_requests": 0,
        "profitability_evaluated": False,
        "baseline": base,
        "widened": wide,
        "retained": len(base_rows.keys() & wide_rows.keys()),
        "added_candidates": {s: wide_rows[s] for s in wide_rows if s not in base_rows},
        "displaced_candidates": {s: base_rows[s] for s in base_rows if s not in wide_rows},
    }


def replay(report):
    """Rebuild the base selector inputs from a full saved report with no linked events."""
    from research_asset import is_fund, promoted_fund_symbols

    if report.get("full_market_scan") is not True or (report.get("event_discovery") or {}).get("linked_symbols") != []:
        raise ValueError("Replay needs a full scan with recorded empty economic event links; "
                         "use the in-scan shadow for runs with linked events.")
    markets = report.get("candidate_funnel") or {}
    source = report["results"]
    # Ignore output annotations added during live analysis and quote/fund enrichment.
    rows = [{k: v for k, v in row.items() if k not in
             {"selection_reason", "discovery_tracks", "company_analysis"}} for row in source]
    promoted = promoted_fund_symbols([row for row in rows if is_fund(row)])
    out = {}
    for market in ("KR", "US"):
        audit = markets.get(market) or {}
        expected = audit.get("expected_session")
        recorded_pool = audit.get("entry_research_pool")
        if not expected or type(recorded_pool) is not int:
            raise ValueError(f"{market}: archived session or research pool unverified")
        pinned = set(promoted.get(market, ()))
        pool = [row for row in rows if row.get("market") == market
                and (not is_fund(row) or row["symbol"] in pinned)
                and (row.get("indicators") or {}).get("data_date") == expected
                and not row.get("screen_context_unverified")]
        if len(pool) != recorded_pool:
            raise ValueError(f"{market}: reconstructed research pool differs from the recorded pool")
        out[market] = dict(compare(pool, market, (), pinned=pinned),
                           expected_session=expected,
                           logged_deep_analysis_count=audit.get("selected_for_company_analysis"))
    return out


if __name__ == "__main__":
    from argparse import ArgumentParser
    import json
    from pathlib import Path

    parser = ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path, help="Saved full scanner latest.json")
    args = parser.parse_args()
    try:
        print(json.dumps(replay(json.loads(args.report.read_text(encoding="utf-8-sig"))),
                         ensure_ascii=False, indent=2, allow_nan=False))
    except (ValueError, OSError, KeyError) as exc:
        parser.error(str(exc))
