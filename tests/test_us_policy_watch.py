from datetime import datetime, timezone
from us_market_watch import Rank, subscriptions
from us_policy_watch import parse_events, candidates, fetch_events

SINCE = datetime.fromisoformat("2026-12-30T21:00:00+00:00")
AT = datetime.fromisoformat("2026-12-31T09:02:00+00:00")
DATE = "2026-12-30"
URL = "https://www.whitehouse.gov/presidential-actions/example/"

def rss(title="Adjusting imports of copper into the United States",
        when="Thu, 31 Dec 2026 02:39:01 +0000", url=URL, body=None):
    body = body if body is not None else "Tariffs on refined copper imports. " * 20
    return f"""<rss xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel><item>
    <title>{title}</title><link>{url}</link><pubDate>{when}</pubDate>
    <content:encoded><![CDATA[<p>{body}</p>]]></content:encoded></item></channel></rss>""".encode()

def rank(symbol, spread=.1):
    return Rank(symbol, "NYS", symbol, 15, 1, 500000, 30000, spread, "gainers")

def issuer(symbol, category="Copper", when="2026-12-29T21:00:00+00:00"):
    return dict(source_symbol=symbol, industry=category, business_description="Mineral producer",
                profile_available_at=when)

def daily(symbol, amount=90_000_000):
    return dict(market="US", symbol=symbol, name=symbol,
                data_checked_at=DATE+"T21:01:00+00:00",
                indicators=dict(data_date=DATE, price=15, average_turnover_20d=amount))

def report(rows):
    return dict(generated_at=DATE+"T21:05:00+00:00",
                price_freshness={"US":{"expected_session":DATE}}, results=rows)

def test_official_rss_checks_time_title_body_and_host():
    assert parse_events(rss(), SINCE, AT)[0]["products"] == ["copper"]
    assert not parse_events(rss(when="Thu, 31 Dec 2026 10:39:01 +0000"), SINCE, AT)
    assert not parse_events(rss(url="https://example.com/presidential-actions/"), SINCE, AT)
    assert not parse_events(rss(body="copper " * 100), SINCE, AT)
    assert not parse_events(rss(title="remarks on copper"), SINCE, AT)

def test_policy_handoff_preserves_capacity_and_does_not_treat_headline_as_buy():
    rows = [rank("EXPOSED", 1.28), rank("FUTURE"), rank("LOW"), rank("UNRELATED")] + [
        Rank(f"X{i}", "NAS", f"X{i}", 20, 3, 3_000_000, 100000, .1, "volume_surge") for i in range(25)]
    profiles = {"EXPOSED":issuer("EXPOSED"), "FUTURE":issuer("FUTURE",when="2027-01-01T00:00:00+00:00"),
                "LOW":issuer("LOW"), "UNRELATED":issuer("UNRELATED","Software")}
    previous = report([daily("EXPOSED"), daily("FUTURE"), daily("LOW",6_999_999),daily("UNRELATED")])
    picks = candidates(rows, profiles, previous, parse_events(rss(),SINCE,AT), DATE,SINCE,AT)
    assert [p["symbol"] for p in picks] == ["EXPOSED"]
    assert picks[0]["status"] == "industry_exposure_observation_not_buy"
    assert picks[0]["rank_spread_pct"] == 1.28
    assert len(subscriptions(rows,[p["code"] for p in picks])) == 18
    assert "DNYSEXPOSED" in subscriptions(rows,[p["code"] for p in picks])
    assert not candidates(rows, profiles, dict(previous,generated_at="2027-01-01T00:00:00+00:00"),
                          parse_events(rss(),SINCE,AT),DATE,SINCE,AT)

def test_network_failure_not_a_scanner_failure():
    import requests
    def failed(*args, **kwargs):
        raise requests.Timeout()
    assert fetch_events(SINCE, AT, get=failed) == ([], "source_unavailable")
