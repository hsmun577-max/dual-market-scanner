from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import requests

import us_market_watch as watch

AT = datetime(2026, 12, 8, 9, 2, tzinfo=timezone.utc)


def raw(symbol, **overrides):
    return dict(symb=symbol, last='57.50', rate='+2.5%', tvol='10,000', pbid='57.45',
                pask='57.50', tamt='575,000', e_ordyn='Y', **overrides)


def row(symbol, venue, source='volume_surge'):
    return watch.parsed_row(raw(symbol), venue, source)


def response(rows, continuation=''):
    return SimpleNamespace(raise_for_status=lambda: None, headers={'tr_cont': continuation},
                           json=lambda: {'rt_cd': '0', 'output2': rows})


def test_nyse_roblox_ranks_and_is_subscribed_with_correct_venue():
    rows = [row('RBLX', 'NYS'), row('AAQ', 'NAS'), row('XYY', 'AMS')]
    ranked = watch.screen(rows)
    codes = watch.subscriptions(ranked, ["DNYSNOTRANKED"])
    assert len(codes) == 3
    assert 'DNYSRBLX' in codes and 'DNASRBLX' not in codes
    assert 'DAMSXYY' in codes and 'DNASAAQ' in codes


def test_screen_targets_200_unique_not_200_subscriptions_and_preserves_venues():
    ranks = [row(f'A{i}', 'NAS') for i in range(205)]
    ranks.extend([row('RBLX', 'NYS'), row('XYZ', 'AMS'), row('RBLX', 'NYS', 'gainers')])
    picked = watch.screen(ranks)
    assert len(picked) == len({r.symbol for r in picked}) == 200
    assert {'NAS', 'NYS', 'AMS'} == {r.venue for r in picked}
    assert len(watch.subscriptions(picked)) == 18
    assert not watch.screen([row('ABC', 'NAS'), row('ABC', 'NYS')])


def test_rank_session_reports_partial_coverage_and_does_not_fabricate_200(monkeypatch):
    api = Mock()
    api.post.return_value = SimpleNamespace(raise_for_status=lambda: None,
                                            json=lambda: {'access_token': 'sample'})
    calls = []

    def get(url, headers, params, **kw):
        venue = params['EXCD']
        calls.append((venue, url.rsplit('/', 1)[-1], headers['tr_cont']))
        if venue == 'AMS':
            raise requests.Timeout()
        if venue == 'NYS' and headers['tr_cont'] == 'N':
            return response([raw('SLB')])
        return response([raw('RBLX' if venue == 'NYS' else 'MSFT')],
                        'M' if venue == 'NYS' and url.endswith('volume-surge') else '')

    api.get.side_effect = get
    monkeypatch.setattr(watch, 'sleep', lambda x: None)
    rows, result = watch.fetch('key', 'secret', AT, request_session=api)
    assert result['target'] == 200 and result['scanned'] == 3
    assert result['venues']['NYS']['selected'] == 2
    assert result['venues']['AMS']['pages'] == 0
    assert result['venues']['AMS']['gaps'] == 3
    assert ('NYS', 'volume-surge', 'N') in calls
    assert 'DNYSRBLX' in [r.code for r in rows]


def test_stale_or_absent_rank_quote_never_supplied_as_entry():
    values = raw('RBLX')
    values.update(last='nan')
    assert watch.parsed_row(values, 'NYS', 'volume_surge') is None
    values = raw('RBLX') | {'pbid': '', 'pask': ''}
    observations = watch.screen([watch.parsed_row(values, 'NYS', 'volume_surge')])
    assert len(observations) == 1 and observations[0].spread_pct is None
    # Ranking only emits identifiers: market, price freshness and execution gates remain separate.
    assert watch.subscriptions(observations) == ['DNYSRBLX']


def test_inverse_etfs_compete_and_retain_verified_routes_without_fixed_watch():
    from dataclasses import replace
    from us_market_watch import Rank, subscriptions, STREAM_SYMBOLS
    def ranked(ticker, venue):
        return Rank(ticker, venue, ticker, 25, 4, 1_000_000, 40_000, .1, "volume_surge")
    rows = [ranked("SOXS", "NAS"), ranked("SPXS", "AMS"), ranked("RBLX", "NYS"),
            *(ranked(f"T{i}", "NAS") for i in range(40))]
    chosen = subscriptions(rows, ["DNASSPXS", "DAMSUNKNOWN"])
    assert "DNYSRBLX" in chosen and "DAMSSOXS" in chosen and "DAMSSPXS" in chosen
    assert "DNASSOXS" not in chosen and "DNASSQQQ" not in chosen and "DAMSUNKNOWN" not in chosen
    assert len(chosen) == len({code[4:] for code in chosen}) == STREAM_SYMBOLS == 18
    assert subscriptions([], ["DNASAAPL"]) == []
    assert subscriptions([replace(rows[0], gain=-2)], ["DAMSSOXS"]) == []


def test_liquid_winners_rotate_between_runs_even_when_an_old_favorite_is_flat():
    from dataclasses import replace
    first = [row("AAPL","NAS"), row("RBLX","NYS")]
    assert "DNASAAPL" in watch.subscriptions(first)
    second = [replace(first[0], gain=0), row("CHWY","NYS"), row("TSLA","NAS")]
    assert set(watch.subscriptions(second)) == {"DNYSCHWY", "DNASTSLA"}


def test_ranking_paginates_past_100_within_the_existing_request_budget(monkeypatch):
    api = Mock()
    api.post.return_value = SimpleNamespace(raise_for_status=lambda: None,
                                            json=lambda: {'access_token': 'sample'})
    calls = []
    pages = {}

    def get(url, headers, params, **kw):
        key = (params['EXCD'], url.rsplit('/', 1)[-1])
        start = pages.setdefault(key, 30 * len(pages))
        continuation = headers['tr_cont'] == 'N'
        calls.append(continuation)
        offset = start + (15 if continuation else 0)
        return response([raw(f'Z{i:03d}') for i in range(offset, offset + 15)],
                        '' if continuation else 'M')

    api.get.side_effect = get
    monkeypatch.setattr(watch, 'sleep', lambda _: None)
    rows, result = watch.fetch('key', 'secret', AT, request_session=api)
    assert calls[:9] == [False] * 9
    assert 9 < len(calls) <= 18
    assert result['target'] == result['scanned'] == len({r.symbol for r in rows}) == 200
    assert {r.venue for r in rows} == set(watch.EXCHANGES)
    assert len(watch.subscriptions(rows)) == 18
    event = rows[149]
    assert event.code in watch.subscriptions(rows, [event.code])
