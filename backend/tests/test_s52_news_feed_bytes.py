from __future__ import annotations

import hashlib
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
        "legal_form": "AS",
        "municipality": "Oslo",
        "raw": {
            "registreringsdatoEnhetsregisteret": "2020-01-01",
            "forretningsadresse.kommune": "Oslo",
        },
        "evidence": {},
    }


def _rss(*, title: str = "Signal Example wins a Nordic contract", description: str = "Org.nr 923 609 016", outlet: str = "https://publisher.no/news", published: str = "Sat, 10 Oct 2026 12:00:00 GMT") -> bytes:
    return f"""<rss><channel><item>
      <title>{title}</title>
      <link>https://publisher.no/articles/signal-contract</link>
      <description>{description}</description>
      <source url="{outlet}">Publisher Norge</source>
      <pubDate>{published}</pubDate>
    </item></channel></rss>""".encode()


def _document(raw: bytes) -> dict:
    return {
        "url": "https://news.google.com/rss/search?q=%22signal+example%22",
        "raw": raw,
        "text": raw.decode(),
        "content_sha256": hashlib.sha256(raw).hexdigest(),
    }


def test_feed_bytes_org_number_publishes_with_real_rss_evidence() -> None:
    raw = _rss()

    with patch.object(
        third_party_news,
        "_fetch_bytes",
        return_value=(_document(raw), {"requests": 1, "bytes": len(raw), "latencies_ms": [1]}),
    ):
        items, report = third_party_news._search_google_feed_bytes(
            _profile(), timeout=1.0, query_text='"signal example"', query_kind="registered_name_core"
        )

    assert report["source"] == "google_news_rss"
    assert len(items) == 1
    item = items[0]
    assert item["feed_bytes"] is True
    assert item["source_url"].startswith(third_party_news.GOOGLE_NEWS_ENDPOINT + "?")
    assert item["url"] == "https://publisher.no/articles/signal-contract"
    assert item["publisher"] == "Publisher Norge"
    assert item["publisher_url"] == "https://publisher.no/news"
    assert item["value"] == "Signal Example wins a Nordic contract (2026-10-10T12:00:00Z)"
    assert item["content_sha256"] == hashlib.sha256(raw).hexdigest()
    assert len(item["content_sha256"]) == 64
    assert item["quote"]["exact"] in raw.decode()
    assert item["quote_pub_date"]["exact"] in raw.decode()
    assert item["feed_quotes"]["title"]["exact"] == item["quote"]["exact"]
    assert item["feed_quotes"]["pubDate"]["exact"] == item["quote_pub_date"]["exact"]


def test_feed_bytes_integration_keeps_rss_url_hash_and_quotes_in_dated_news() -> None:
    raw = _rss()

    def fetch(url: str, **_kwargs):
        return _document(raw), {"requests": 1, "bytes": len(raw), "latencies_ms": [1], "url": url}

    with patch.dict(os.environ, {"SIGNALPOST_THIRD_PARTY_NEWS": "1", "SIGNALPOST_NEWS_FEED_BYTES": "1", "SIGNALPOST_BING_NEWS": "0"}), patch.object(third_party_news, "_fetch_bytes", side_effect=fetch), patch.object(third_party_news, "_search_gdelt", return_value=([], {"source": "gdelt_news", "candidates": 0, "metrics": {}})):
        profile = _profile()
        items, metrics = third_party_news.collect_third_party_news(
            profile,
            timeout=1.0,
            total_budget_seconds=2.0,
            policy_path=str(ROOT / "config" / "connector-policy.json"),
        )

    assert len(items) == 1
    assert metrics["source_yield"]["google_news_rss"]["published"] == 1
    third_party_news.attach_third_party_news(profile, items, metrics)
    envelope = terminal_envelope(
        profile,
        run_id="s52-feed",
        modules=["public_activity"],
        started_at="2026-11-06T00:00:00Z",
        completed_at="2099-01-01T00:00:00Z",
    )
    dated = [claim for claim in envelope["claims"] if claim["field"] == "dated_news"]
    assert dated
    row = next(item for item in envelope["evidence"] if item["id"] in dated[0]["evidence_ids"])
    assert row["source_url"].startswith(third_party_news.GOOGLE_NEWS_ENDPOINT + "?")
    assert row["content_sha256"] == hashlib.sha256(raw).hexdigest()
    assert row["quote"]["exact"] in raw.decode()
    assert row["quote_fields"]["pubDate"]["exact"] in raw.decode()


def test_feed_bytes_withholds_namesake_without_legal_form_or_municipality() -> None:
    raw = _rss(title="Signal Example reports a result", description="A business update without registry details")
    with patch.object(
        third_party_news,
        "_fetch_bytes",
        return_value=(_document(raw), {"requests": 1, "bytes": len(raw), "latencies_ms": [1]}),
    ):
        items, _report = third_party_news._search_google_feed_bytes(_profile(), timeout=1.0)
    assert items == []


def test_feed_bytes_withholds_non_no_outlet() -> None:
    raw = _rss(outlet="https://publisher.example.com/news")
    with patch.object(
        third_party_news,
        "_fetch_bytes",
        return_value=(_document(raw), {"requests": 1, "bytes": len(raw), "latencies_ms": [1]}),
    ):
        items, _report = third_party_news._search_google_feed_bytes(_profile(), timeout=1.0)
    assert items == []


def test_feed_bytes_withholds_future_publication() -> None:
    raw = _rss(published="Sat, 10 Oct 2099 12:00:00 GMT")
    with patch.object(
        third_party_news,
        "_fetch_bytes",
        return_value=(_document(raw), {"requests": 1, "bytes": len(raw), "latencies_ms": [1]}),
    ):
        items, _report = third_party_news._search_google_feed_bytes(_profile(), timeout=1.0)
    assert items == []


def test_feed_bytes_caps_items_at_three() -> None:
    items = []
    for index in range(4):
        items.append(
            f"""<item><title>Signal Example update {index}</title>
            <link>https://publisher.no/articles/signal-{index}</link>
            <description>Org.nr 923 609 016</description>
            <source url="https://publisher.no/news">Publisher Norge</source>
            <pubDate>{10 + index} Oct 2026 12:00:00 GMT</pubDate></item>"""
        )
    raw = ("<rss><channel>" + "".join(items) + "</channel></rss>").encode()
    with patch.object(
        third_party_news,
        "_fetch_bytes",
        return_value=(_document(raw), {"requests": 1, "bytes": len(raw), "latencies_ms": [1]}),
    ):
        rows, _report = third_party_news._search_google_feed_bytes(_profile(), timeout=1.0)
    assert len(rows) == 3


def test_feed_bytes_switch_is_default_on_and_explicit_zero_is_a_kill_switch() -> None:
    assert third_party_news.news_feed_bytes_enabled({}) is True
    assert third_party_news.news_feed_bytes_enabled({"SIGNALPOST_NEWS_FEED_BYTES": "0"}) is False
    with patch.dict(os.environ, {"SIGNALPOST_NEWS_FEED_BYTES": "0"}, clear=True), patch.object(third_party_news, "_search_google_feed_bytes") as feed, patch.object(third_party_news, "_fetch_bytes", return_value=(None, {"error": "fixture"})):
        rows, _report = third_party_news._search_google(_profile(), timeout=1.0)
    feed.assert_not_called()
    assert rows == []


def test_s63_feed_quote_matches_mixed_amp_and_numeric_entities(monkeypatch) -> None:
    from norway_company_agent.external.third_party_news import _feed_quote

    raw = b"<item><title>Pilene peker nedover for Insbo Sirnes Farge &amp; Interi&#248;r AS i 2024-regnskapet</title></item>"
    title = "Pilene peker nedover for Insbo Sirnes Farge & Interiør AS i 2024-regnskapet"
    assert _feed_quote(title, raw)
    monkeypatch.setenv("SIGNALPOST_NEWS_QUOTE_MIXED_ENTITIES", "0")
    assert not _feed_quote(title, raw)
