from __future__ import annotations

import hashlib
import html
import os
import sys
from pathlib import Path
from urllib.parse import quote
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from norway_company_agent.external import third_party_news  # noqa: E402


def _profile() -> dict:
    return {
        "organisation_number": "923609016",
        "name": "Signal Example AS",
        "legal_form": "AS",
        "municipality": "Oslo",
        "raw": {
            "registreringsdatoEnhetsregisteret": "2020-01-01",
            "forretningsadresse.kommune": "Oslo",
            "forretningsadresse.poststed": "Oslo",
        },
        "evidence": {},
    }


def _bing_link(publisher_url: str) -> str:
    return "https://www.bing.com/news/apiclick.aspx?ref=fixture&url=" + quote(publisher_url, safe="")


def _rss(*, title: str = "Signal Example AS wins a contract", link: str | None = None, date: str = "Sat, 10 Oct 2026 12:00:00 GMT", description: str = "Org.nr 923 609 016") -> bytes:
    publisher = "https://publisher.no/news/signal-contract"
    return f"""<rss><channel><item>
      <title>{html.escape(title)}</title>
      <link>{html.escape(link or _bing_link(publisher))}</link>
      <description>{html.escape(description)}</description>
      <source url="https://publisher.no/news">Publisher Norge</source>
      <pubDate>{date}</pubDate>
    </item></channel></rss>""".encode()


def _document(raw: bytes) -> dict:
    return {
        "url": "https://www.bing.com/news/search?q=%22signal+example%22&format=rss",
        "raw": raw,
        "text": raw.decode(),
        "content_sha256": hashlib.sha256(raw).hexdigest(),
    }


def test_s53_n2_decodes_bing_apiclick_to_direct_publisher_url() -> None:
    publisher_url = "https://publisher.no/news/signal-contract?story=1"
    link = _bing_link(publisher_url)
    assert third_party_news._bing_publisher_url(link) == publisher_url


def test_s53_n2_parses_feed_bytes_without_fetching_publisher() -> None:
    raw = _rss()
    calls: list[str] = []

    def fetch(url: str, **_kwargs):
        calls.append(url)
        return _document(raw), {"requests": 1, "bytes": len(raw), "latencies_ms": [1]}

    with patch.object(third_party_news, "_fetch_bytes", side_effect=fetch), patch.object(third_party_news.safe_web, "assert_public_url") as public_url:
        items, report = third_party_news._search_bing_feed_bytes(_profile(), timeout=1.0)

    assert len(items) == 1
    assert report["source"] == "bing_news_rss"
    assert calls == [third_party_news.BING_NEWS_ENDPOINT + '?q=%22signal+example%22&format=rss']
    assert items[0]["feed_bytes"] is True
    assert items[0]["url"] == "https://publisher.no/news/signal-contract"
    assert items[0]["feed_link"].startswith("https://www.bing.com/news/apiclick.aspx")
    assert items[0]["source_url"] == third_party_news.BING_NEWS_ENDPOINT + '?q=%22signal+example%22&format=rss'
    assert items[0]["content_sha256"] == hashlib.sha256(raw).hexdigest()
    assert items[0]["quote"]["exact"] in raw.decode()
    assert items[0]["quote_pub_date"]["exact"] in raw.decode()
    public_url.assert_called_once_with("https://publisher.no/news/signal-contract")


def test_s53_n2_applies_n1_gate_to_bing_items() -> None:
    raw = _rss(title="Helleseth & Hovland AS wins a contract", description="Helleseth & Hovland AS")
    profile = {**_profile(), "name": "HELLESETH HOLDING AS", "organisation_number": "998000003", "municipality": "Bergen"}
    profile["raw"] = {**profile["raw"], "forretningsadresse.kommune": "Bergen", "forretningsadresse.poststed": "Bergen"}
    with patch.object(third_party_news.safe_web, "assert_public_url"), patch.object(
        third_party_news,
        "_fetch_bytes",
        return_value=(_document(raw), {"requests": 1, "bytes": len(raw), "latencies_ms": [1]}),
    ):
        items, report = third_party_news._search_bing_feed_bytes(profile, timeout=1.0)
    assert items == []
    assert report["rejection_reasons"]["feed_identity_gate"] == 1


def test_s53_n2_switch_is_default_off_and_isolated() -> None:
    assert third_party_news.bing_news_enabled({}) is False
    old = os.environ.pop("SIGNALPOST_BING_NEWS", None)
    try:
        with patch.object(third_party_news, "_search_bing") as bing, patch.object(third_party_news, "_search_google", return_value=([], {"source": "google_news_rss", "metrics": {}})), patch.object(third_party_news, "_search_gdelt", return_value=([], {"source": "gdelt_news", "metrics": {}})):
            with patch.dict(os.environ, {"SIGNALPOST_THIRD_PARTY_NEWS": "1"}, clear=False):
                third_party_news.collect_third_party_news(_profile())
        bing.assert_not_called()
    finally:
        if old is not None:
            os.environ["SIGNALPOST_BING_NEWS"] = old


def test_s53_n2_deduplicates_google_bing_and_own_site_by_title_and_date() -> None:
    profile = _profile()
    profile["evidence"]["public_activity"] = {
        "status": "available",
        "source_url": "https://example.no/news",
        "retrieved_at": "2026-10-11T00:00:00Z",
        "value": {"items": [{"title": "Existing story", "published_at": "2026-10-10T12:00:00Z", "url": "https://example.no/news/existing"}]},
    }
    duplicate_google = {"connector": "google_news_rss", "feed_bytes": True, "candidate_url": "https://publisher-a.no/story", "url": "https://publisher-a.no/story", "title": "Same story", "description": "Org.nr 923 609 016", "published_at": "2026-10-10T12:00:00Z", "date": "2026-10-10T12:00:00Z", "source_url": "https://news.google.com/rss/search", "content_sha256": "a" * 64, "quote": {"exact": "Same story"}}
    duplicate_bing = {"connector": "bing_news_rss", "feed_bytes": True, "candidate_url": "https://publisher-b.no/story", "url": "https://publisher-b.no/story", "title": "Same story", "description": "Org.nr 923 609 016", "published_at": "2026-10-10T12:00:00Z", "date": "2026-10-10T12:00:00Z", "source_url": "https://www.bing.com/news/search", "content_sha256": "b" * 64, "quote": {"exact": "Same story"}}
    own_duplicate = {"connector": "bing_news_rss", "feed_bytes": True, "candidate_url": "https://publisher-c.no/existing", "url": "https://publisher-c.no/existing", "title": "Existing story", "description": "Org.nr 923 609 016", "published_at": "2026-10-10T12:00:00Z", "date": "2026-10-10T12:00:00Z", "source_url": "https://www.bing.com/news/search", "content_sha256": "c" * 64, "quote": {"exact": "Existing story"}}

    def google(*_args, **_kwargs):
        return [duplicate_google], {"source": "google_news_rss", "metrics": {}}

    with patch.dict(os.environ, {"SIGNALPOST_THIRD_PARTY_NEWS": "1", "SIGNALPOST_BING_NEWS": "1"}), patch.object(third_party_news, "_search_bing", return_value=([duplicate_bing, own_duplicate], {"source": "bing_news_rss", "metrics": {}})), patch.object(third_party_news, "_search_gdelt", return_value=([], {"source": "gdelt_news", "metrics": {}})):
        items, metrics = third_party_news.collect_third_party_news(
            profile,
            search_fetcher=google,
            policy_path=str(ROOT / "config" / "connector-policy.json"),
        )
    assert len(items) == 1
    assert items[0]["title"] == "Same story"
    assert metrics["rejection_reasons"]["duplicate_title_date"] == 2

    third_party_news.attach_third_party_news(profile, items, metrics)
    items = profile["evidence"]["public_activity"]["value"]["items"]
    assert len(items) == 2
    assert {item["title"] for item in items} == {"Existing story", "Same story"}


@pytest.mark.parametrize("source", ["bing_news_rss"])
def test_s53_n2_bing_circuit_breaker_stops_after_two_failures(source: str) -> None:
    calls: list[str] = []

    def bing(*_args, **_kwargs):
        calls.append(source)
        return [], {"source": source, "error": "HTTP 429", "metrics": {"status_code": 429, "requests": 1, "latencies_ms": [1]}}

    with patch.dict(os.environ, {"SIGNALPOST_THIRD_PARTY_NEWS": "1", "SIGNALPOST_BING_NEWS": "1", "SIGNALPOST_NEWS_ORGNR_QUERY": "1"}), patch.object(third_party_news, "_search_bing", side_effect=bing), patch.object(third_party_news, "_search_google", return_value=([], {"source": "google_news_rss", "metrics": {}})), patch.object(third_party_news, "_search_gdelt", return_value=([], {"source": "gdelt_news", "metrics": {}})):
        items, metrics = third_party_news.collect_third_party_news(_profile())
    assert items == []
    assert len(calls) == 2
    assert metrics["circuit_breaker"][source]["open"] is True
