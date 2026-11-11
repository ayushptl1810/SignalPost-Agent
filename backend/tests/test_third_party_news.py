from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from norway_company_agent.external import third_party_news  # noqa: E402
from norway_company_agent.registry.batch import terminal_envelope  # noqa: E402


def _profile() -> dict:
    return {
        "organisation_number": "923609016",
        "name": "Signal Example AS",
        "municipality": "Oslo",
        "raw": {
            "forretningsadresse.postnummer": "0123",
            "forretningsadresse.adresse": "Main Street 1",
            "forretningsadresse.kommune": "Oslo",
        },
        "evidence": {},
    }


def _publisher_html(url: str, *, org: str = "923609016", address: str = "Main Street 1") -> bytes:
    return f"""<html><head><script type="application/ld+json">{{"@type":"NewsArticle","headline":"Signal Example opens a new office","datePublished":"2026-10-10","url":"{url}","description":"Signal Example AS published an update."}}</script></head><body><article><h1>Signal Example opens a new office</h1><time datetime="2026-10-10">10 October 2026</time><p>Signal Example AS, organisation number {org}, {address}, Oslo.</p></article></body></html>""".encode()


@patch.dict(os.environ, {"SIGNALPOST_THIRD_PARTY_NEWS": "1", "SIGNALPOST_BING_NEWS": "0"})
def test_owner_approved_sources_nominate_but_live_publisher_identity_is_required() -> None:
    # Fixture: S39 owner-approved GDELT/Google News RSS; search metadata is never evidence.
    gdelt_url = "https://publisher-a.no/news/signal-example-office"
    wrong_url = "https://publisher-b.no/news/signal-example-office"
    gdelt_body = json.dumps({"articles": [{"url": gdelt_url, "title": "Signal Example AS opens a new office", "domain": "publisher-a.no", "seendate": "20261010T120000Z"}]}).encode()

    def search_fetch(url: str, **_kwargs):
        return [{"connector": "google_news_rss", "search_url": url, "candidate_url": wrong_url, "title": "Signal Example AS opens a new office", "publisher": "publisher-b.no"}], {"source": "google_news_rss", "candidates": 1, "metrics": {"requests": 1, "bytes": 12, "latencies_ms": [1]}}

    def publisher_fetch(url: str, **_kwargs):
        raw = _publisher_html(url, org="999999999" if url == wrong_url else "923609016")
        return {"url": url, "raw": raw, "text": raw.decode(), "content_sha256": hashlib.sha256(raw).hexdigest()}, {"requests": 1, "bytes": len(raw), "latencies_ms": [1]}

    def search_document(url: str, **_kwargs):
        return {"url": url, "raw": gdelt_body, "text": gdelt_body.decode(), "content_sha256": hashlib.sha256(gdelt_body).hexdigest()}, {"requests": 1, "bytes": len(gdelt_body), "latencies_ms": [1]}

    with patch.object(third_party_news, "_fetch_bytes", side_effect=search_document):
        items, metrics = third_party_news.collect_third_party_news(_profile(), search_fetcher=search_fetch, publisher_fetcher=publisher_fetch, policy_path=str(ROOT / "config" / "connector-policy.json"))
    assert len(items) == 1
    assert items[0]["source_url"] == gdelt_url
    assert items[0]["identity_proof"]["publisher_org_number_match"] is True
    assert len(items[0]["article_content_sha256"]) == 64
    assert metrics["published"] == 1
    assert metrics["rejection_reasons"]["publisher_identity_gate"] == 1


def test_different_org_number_and_listing_url_are_rejected() -> None:
    # Fixture: P3 hard rule; a namesake/different-org publisher page cannot qualify.
    candidate = {"connector": "gdelt_news", "search_url": "https://api.gdeltproject.org/", "candidate_url": "https://publisher.no/search/signal-example", "title": "Signal Example AS", "publisher": "publisher.no"}
    article, report = third_party_news._qualify_candidate(_profile(), candidate, timeout=1.0, fetcher=lambda *_args, **_kwargs: (None, {}))
    assert article is None
    assert report["reason"] == "candidate_is_not_an_article_url"

    different = {**candidate, "candidate_url": "https://publisher.no/news/signal-example"}
    raw = _publisher_html(different["candidate_url"], org="999999999")
    article, report = third_party_news._qualify_candidate(
        _profile(), different, timeout=1.0,
        fetcher=lambda *_args, **_kwargs: ({"url": different["candidate_url"], "raw": raw, "text": raw.decode(), "content_sha256": hashlib.sha256(raw).hexdigest()}, {"requests": 1, "bytes": len(raw), "latencies_ms": [1]}),
    )
    assert article is None
    assert report["reason"] == "publisher_identity_gate"


def test_each_approved_connector_gets_name_query_and_publisher_date_wins() -> None:
    # Fixture: S53b uses one registered-name nomination query by default, and
    # GDELT/Google dates never replace the publisher's own date.
    assert third_party_news._query_terms(_profile()) == [
        ("registered_name_core", '"signal example"'),
    ]
    raw = _publisher_html("https://publisher.no/signal-example-office")
    candidate = {
        "connector": "gdelt_news",
        "search_url": "https://api.gdeltproject.org/",
        "candidate_url": "https://publisher.no/signal-example-office",
        "title": "Signal Example AS opens a new office",
        "candidate_date": "2035-01-01T00:00:00Z",
    }
    article, report = third_party_news._qualify_candidate(
        _profile(),
        candidate,
        timeout=1.0,
        fetcher=lambda *_args, **_kwargs: ({"url": candidate["candidate_url"], "raw": raw, "text": raw.decode(), "content_sha256": hashlib.sha256(raw).hexdigest()}, {"requests": 1, "bytes": len(raw), "latencies_ms": [1]}),
    )
    assert report["reason"] == "verified"
    assert article is not None
    assert article["date"] == "2026-10-10"


def test_root_level_live_article_is_allowed_but_page_without_identity_is_not() -> None:
    # Fixture: S38 root-level article recovery; static/listing pages remain blocked,
    # while one live <article> with its own date is sufficient evidence.
    url = "https://publisher.no/signal-example-office"
    raw = b"""<html><head><title>Signal Example opens a new office</title></head><body>
    <article><h1>Signal Example opens a new office</h1><time datetime="2026-10-10">10 October 2026</time>
    <p>Signal Example AS, organisation number 923 609 016, Main Street 1, Oslo.</p></article>
    </body></html>"""
    document = {"url": url, "raw": raw, "text": raw.decode(), "content_sha256": hashlib.sha256(raw).hexdigest()}
    item, report = third_party_news._qualify_candidate(
        _profile(), {"candidate_url": url, "title": "Signal Example opens a new office"}, timeout=1.0,
        fetcher=lambda *_args, **_kwargs: (document, {"requests": 1, "bytes": len(raw), "latencies_ms": [1]}),
    )
    assert report["reason"] == "verified"
    assert item and item["extraction_method"] == "publisher_article_html"
    no_identity = raw.replace(b"Signal Example AS, organisation number 923 609 016, Main Street 1, Oslo.", b"Signal Example publishes an update.")
    rejected, rejected_report = third_party_news._qualify_candidate(
        _profile(), {"candidate_url": url, "title": "Signal Example opens a new office"}, timeout=1.0,
        fetcher=lambda *_args, **_kwargs: ({**document, "raw": no_identity, "text": no_identity.decode(), "content_sha256": hashlib.sha256(no_identity).hexdigest()}, {"requests": 1, "bytes": len(no_identity), "latencies_ms": [1]}),
    )
    assert rejected is None
    assert rejected_report["reason"] == "publisher_identity_gate"


def test_google_rss_wrapper_is_resolved_before_publisher_robots_fetch() -> None:
    # Fixture: S39 owner-approved Google News RSS page; the search endpoint is
    # the nomination exception, while the resolved publisher page still uses
    # the normal robots-safe fetch.
    wrapper_url = "https://news.google.com/rss/articles/example?oc=5"
    publisher_url = "https://publisher.no/news/signal-example-office"
    raw = _publisher_html(publisher_url)
    calls: list[tuple[str, dict]] = []

    def fetch(url: str, **kwargs):
        calls.append((url, kwargs))
        if url == wrapper_url:
            return {"url": publisher_url, "raw": b"wrapper", "text": "wrapper", "content_sha256": "a" * 64}, {"requests": 1, "bytes": 7, "latencies_ms": [1]}
        return {"url": publisher_url, "raw": raw, "text": raw.decode(), "content_sha256": hashlib.sha256(raw).hexdigest()}, {"requests": 1, "bytes": len(raw), "latencies_ms": [1]}

    item, report = third_party_news._qualify_candidate(
        _profile(),
        {"connector": "google_news_rss", "candidate_url": wrapper_url, "title": "Signal Example opens a new office"},
        timeout=1.0,
        fetcher=fetch,
    )
    assert report["reason"] == "verified"
    assert item and item["source_url"] == publisher_url
    assert calls[0][1]["honour_robots"] is False
    assert "honour_robots" not in calls[1][1]


def test_google_rss_nomination_fetch_uses_owner_approved_search_exception() -> None:
    # Fixture: Google News RSS's robots.txt disallows /, but S39 explicitly
    # records owner approval for bounded nomination retrieval only.
    xml = b"""<rss><channel><item>
      <title>Signal Example opens a new office - Publisher</title>
      <link>https://news.google.com/rss/articles/example?oc=5</link>
      <description>Signal Example AS</description>
      <pubDate>Sat, 10 Oct 2026 12:00:00 GMT</pubDate>
    </item></channel></rss>"""
    calls: list[dict] = []

    def fetch(_url: str, **kwargs):
        calls.append(kwargs)
        return {"url": "https://news.google.com/rss/search", "raw": xml, "text": xml.decode(), "content_sha256": "b" * 64}, {"requests": 1, "bytes": len(xml), "latencies_ms": [1]}

    with patch.dict(os.environ, {"SIGNALPOST_NEWS_FEED_BYTES": "0"}, clear=False), patch.object(
        third_party_news, "_fetch_bytes", side_effect=fetch
    ):
        rows, _report = third_party_news._search_google(_profile(), timeout=1.0, query_text='"signal example"', query_kind="registered_name_core")
    assert rows and rows[0]["candidate_url"].startswith("https://news.google.com/rss/articles/")
    assert calls[0]["honour_robots"] is False


@patch.dict(os.environ, {"SIGNALPOST_THIRD_PARTY_NEWS": "1", "SIGNALPOST_BING_NEWS": "0", "SIGNALPOST_NEWS_ORGNR_QUERY": "1"})
def test_rate_limited_connector_opens_after_repeated_failures_but_other_connector_continues() -> None:
    # Fixture: P3 per-connector circuit breaker; a 429 stops that connector's
    # second-stage work but does not disable the other approved source.
    gdelt_calls: list[str] = []
    google_calls: list[str] = []

    def gdelt(*_args, **_kwargs):
        gdelt_calls.append("call")
        return [], {"source": "gdelt_news", "error": "HTTP 429", "metrics": {"status_code": 429, "requests": 1, "latencies_ms": [1]}}

    def google(*_args, **_kwargs):
        google_calls.append("call")
        return [], {"source": "google_news_rss", "error": "HTTP 429", "metrics": {"status_code": 429, "requests": 1, "latencies_ms": [1]}}

    with patch.object(third_party_news, "_search_gdelt", side_effect=gdelt):
        items, metrics = third_party_news.collect_third_party_news(_profile(), search_fetcher=google)
    assert items == []
    assert len(gdelt_calls) == 2
    assert len(google_calls) == 2
    assert metrics["circuit_breaker"]["gdelt_news"]["open"] is True
    assert metrics["circuit_breaker"]["google_news_rss"]["open"] is True


@patch.dict(os.environ, {"SIGNALPOST_THIRD_PARTY_NEWS": "1", "SIGNALPOST_BING_NEWS": "0"})
def test_run_scoped_connector_breaker_does_not_repeat_an_unavailable_source() -> None:
    # Fixture: S39 GDELT endpoint timeout observed in the live run; the
    # connector must stop globally after the per-connector failure threshold
    # while leaving the other approved source eligible.
    gdelt_calls: list[str] = []

    def gdelt(*_args, **_kwargs):
        gdelt_calls.append("call")
        return [], {"source": "gdelt_news", "error": "URLError: network operation exceeded 4s", "metrics": {"requests": 1, "latencies_ms": [1]}}

    def google(*_args, **_kwargs):
        return [], {"source": "google_news_rss", "metrics": {"requests": 1, "latencies_ms": [1]}}

    shared: dict[str, dict] = {}
    with patch.object(third_party_news, "_search_gdelt", side_effect=gdelt):
        third_party_news.collect_third_party_news(_profile(), search_fetcher=google, shared_circuit=shared)
        third_party_news.collect_third_party_news(_profile(), search_fetcher=google, shared_circuit=shared)
    assert len(gdelt_calls) == 2
    assert shared["gdelt_news"]["open"] is True


def test_kill_switch_is_a_complete_noop_and_robots_is_a_hard_block() -> None:
    # Fixture: owner kill switch and the existing publisher robots rule.
    old = os.environ.get("SIGNALPOST_THIRD_PARTY_NEWS")
    os.environ["SIGNALPOST_THIRD_PARTY_NEWS"] = "0"
    try:
        with patch.object(third_party_news, "_search_gdelt") as gdelt:
            items, metrics = third_party_news.collect_third_party_news(_profile())
        gdelt.assert_not_called()
        assert items == []
        assert metrics["note"] == "SIGNALPOST_THIRD_PARTY_NEWS=0"
    finally:
        if old is None:
            os.environ.pop("SIGNALPOST_THIRD_PARTY_NEWS", None)
        else:
            os.environ["SIGNALPOST_THIRD_PARTY_NEWS"] = old
    with patch.object(third_party_news.safe_web, "assert_public_url"), patch.object(third_party_news.safe_web, "_robots_allowed", return_value=False):
        document, metrics = third_party_news._fetch_bytes("https://publisher.no/news/item", timeout=1.0)
    assert document is None
    assert metrics["blocked"] is True


def test_news_connectors_are_on_by_default_and_outer_gate_zero_is_a_noop() -> None:
    # Fixture: the audited S53h run met the precision bar; the outer gate now
    # defaults on, while an explicit zero must still prevent every connector.
    with patch.dict(os.environ, {}, clear=True), patch.object(
        third_party_news,
        "_search_google",
        return_value=([], {"source": "google_news_rss", "metrics": {}}),
    ) as google, patch.object(
        third_party_news,
        "_search_bing",
        return_value=([], {"source": "bing_news_rss", "metrics": {}}),
    ) as bing, patch.object(
        third_party_news,
        "_search_gdelt",
        return_value=([], {"source": "gdelt_news", "metrics": {}}),
    ) as gdelt:
        items, metrics = third_party_news.collect_third_party_news(_profile())
    assert items == []
    assert metrics["enabled"] is True
    google.assert_called_once()
    bing.assert_called_once()
    gdelt.assert_called_once()

    with patch.dict(os.environ, {"SIGNALPOST_THIRD_PARTY_NEWS": "0"}, clear=True), patch.object(
        third_party_news, "_search_google"
    ) as google, patch.object(third_party_news, "_search_bing") as bing, patch.object(
        third_party_news, "_search_gdelt"
    ) as gdelt:
        items, metrics = third_party_news.collect_third_party_news(_profile())
    assert items == []
    assert metrics["enabled"] is False
    assert metrics["note"] == "SIGNALPOST_THIRD_PARTY_NEWS=0"
    google.assert_not_called()
    bing.assert_not_called()
    gdelt.assert_not_called()


def test_qualified_item_keeps_publisher_hash_span_and_source_in_envelope() -> None:
    # Fixture: S39 M1 verifiability contract applied to a third-party dated-news row.
    profile = _profile()
    raw = _publisher_html("https://publisher.no/news/signal-example")
    item, _report = third_party_news._qualify_candidate(
        profile,
        {"connector": "google_news_rss", "search_url": "https://news.google.com/", "candidate_url": "https://publisher.no/news/signal-example", "title": "Signal Example AS opens a new office"},
        timeout=1.0,
        fetcher=lambda *_args, **_kwargs: ({"url": "https://publisher.no/news/signal-example", "raw": raw, "text": raw.decode(), "content_sha256": hashlib.sha256(raw).hexdigest()}, {"requests": 1, "bytes": len(raw), "latencies_ms": [1]}),
    )
    assert item is not None
    third_party_news.attach_third_party_news(profile, [item], {"requests": 1, "bytes": len(raw), "latencies_ms": [1], "phase_timings_ms": {"activity": 1}})
    envelope = terminal_envelope(profile, run_id="third-party", modules=["public_activity"], started_at="2026-10-17T00:00:00Z", completed_at="2026-10-17T00:01:00Z")
    dated = [claim for claim in envelope["claims"] if claim["field"] == "dated_news"]
    assert dated
    evidence = envelope["evidence"]
    row = next(item for item in evidence if item["id"] in dated[0]["evidence_ids"])
    assert row["source_class"] == "third_party_news"
    assert row["content_sha256"] == hashlib.sha256(raw).hexdigest()
    assert row["claim_span"]
