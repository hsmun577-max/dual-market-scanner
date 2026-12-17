from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Barrier
from unittest.mock import Mock

import pytest
import requests
import kis_intraday as k
import sec_financials as sec


def test_concurrent_recovery_uses_one_public_directory_request():
    gate = Barrier(12)
    client = sec.TickerDirectory()
    read = Mock(return_value={str(i):dict(ticker=f"SYM{i}",cik_str=i+1) for i in range(12)})

    def recover(i):
        gate.wait(timeout=3)
        return client.lookup(f"SYM{i}", read)
    with ThreadPoolExecutor(max_workers=12) as pool:
        assert list(pool.map(recover,range(12))) == list(range(1,13))
    read.assert_called_once()
    assert client.lookup("UNRELATED",read) is None
    read.assert_called_once()


def test_shared_429_respects_cooldown_and_does_not_invent_cik():
    cache = sec.TickerDirectory()
    response = requests.Response()
    response.status_code = 429
    response.headers["Retry-After"] = "90"
    read = Mock(side_effect=[requests.HTTPError(response=response),{"0":{"ticker":"YES","cik_str":1}}])
    with pytest.raises(requests.HTTPError):
        cache.lookup("YES",read,clock=lambda: 10.)
    with pytest.raises(RuntimeError,match="HTTP 429"):
        cache.lookup("YES",read,clock=lambda: 99.)
    read.assert_called_once()
    assert cache.lookup("YES",read,clock=lambda: 100.) == 1


def test_verified_edgar_identity_skips_bulk_directory_and_rejects_wrong_companyfacts(monkeypatch):
    at = datetime(2026,12,17,14,20,tzinfo=timezone.utc)
    snapshot = {"filings":[{"source":"SEC EDGAR", "url":"https://www.sec.gov/Archives/edgar/data/45012/000004501226000074/report.htm"}]}
    get_cik = Mock(side_effect=AssertionError("directory called"))
    facts = Mock(return_value={"cik":45012})
    result = {"quarter":"2026-09","operating_margin_pct":5}
    monkeypatch.setattr(sec,"fetch_companyfacts",facts)
    monkeypatch.setattr(sec,"cik_for_ticker",get_cik)
    monkeypatch.setattr(sec,"financials",lambda *_:result)
    assert k.apply_sec_financial_recovery(snapshot,"HAL",at)
    facts.assert_called_once_with(45012)
    get_cik.assert_not_called()


def test_public_companyfacts_rejects_mismatched_issuer(monkeypatch):
    monkeypatch.setattr(sec,"_get",lambda *_:{"cik":12})
    with pytest.raises(ValueError,match="issuer mismatch"):
        sec.fetch_companyfacts(13)


def test_facts_throttle_blocks_new_calls_to_same_provider(monkeypatch):
    monkeypatch.setattr(sec, "_HOST_COOLDOWNS", {})
    monkeypatch.setattr(sec, "_NEXT_REQUEST", 0.)
    client = Mock()
    response = requests.Response()
    response.status_code = 429
    client.get.return_value = response
    with pytest.raises(requests.HTTPError):
        sec.fetch_companyfacts(1, client)
    with pytest.raises(RuntimeError, match="provider cooldown"):
        sec.fetch_companyfacts(2, client)
    client.get.assert_called_once()
