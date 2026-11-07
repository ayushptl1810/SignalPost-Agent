from __future__ import annotations

import hashlib
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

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
            "forretningsadresse.poststed": "Oslo",
        },
        "evidence": {},
    }


def _rss(description: str = "<![CDATA[<p>Org.nr 923 609 016 <a href='https://publisher.no/news/signal-contract?story=1'>Read item</a></p>]]>") -> bytes:
    return f"""<rss><channel><item>
      <title>Signal Example AS wins a contract</title>
      <link>https://news.google.com/rss/articles/fixture-id</link>
      <description>{description}</description>
      <source url="https://publisher.no/news">Publisher Norge</source>
      <pubDate>Sat, 10 Oct 2026 12:00:00 GMT</pubDate>
    </item></channel></rss>""".encode()


def _document(raw: bytes) -> dict:
    return {
        "url": "https://news.google.com/rss/search?q=%22signal+example%22",
        "raw": raw,
        "text": raw.decode(),
        "content_sha256": hashlib.sha256(raw).hexdigest(),
    }


def _search(raw: bytes) -> list[dict]:
    with patch.object(
        third_party_news,
        "_fetch_bytes",
        return_value=(_document(raw), {"requests": 1, "bytes": len(raw), "latencies_ms": [1]}),
    ), patch.object(third_party_news.safe_web, "assert_public_url"):
        items, _report = third_party_news._search_google_feed_bytes(_profile(), timeout=1.0)
    return items


def test_s53_n3_extracts_direct_publisher_url_and_keeps_google_feed_link() -> None:
    items = _search(_rss())
    assert len(items) == 1
    item = items[0]
    assert item["url"] == "https://publisher.no/news/signal-contract?story=1"
    assert item["candidate_url"] == item["url"]
    assert item["feed_link"] == "https://news.google.com/rss/articles/fixture-id"
    assert item["source_url"].startswith(third_party_news.GOOGLE_NEWS_ENDPOINT + "?")


def test_s53_n3_direct_url_reaches_claim_details_without_fetching_publisher() -> None:
    profile = _profile()
    items = _search(_rss())
    third_party_news.attach_third_party_news(profile, items, {})
    envelope = terminal_envelope(
        profile,
        run_id="s53-n3-direct",
        modules=["public_activity"],
        started_at="2026-11-07T00:00:00Z",
        completed_at="2026-11-07T00:01:00Z",
    )
    claim = next(item for item in envelope["claims"] if item["field"] == "dated_news")
    assert claim["value_details"]["url"] == "https://publisher.no/news/signal-contract?story=1"
    assert claim["value_details"]["feed_link"] == "https://news.google.com/rss/articles/fixture-id"


def test_s53_n3_without_a_publisher_url_keeps_current_google_link() -> None:
    items = _search(_rss("Org.nr 923 609 016; no publisher URL here"))
    assert len(items) == 1
    assert items[0]["url"] == "https://news.google.com/rss/articles/fixture-id"
    assert "feed_link" not in items[0]


def test_s53_n3_does_not_decode_google_article_ids() -> None:
    items = _search(_rss("Org.nr 923 609 016 https://news.google.com/articles/decoded-looking-id"))
    assert len(items) == 1
    assert items[0]["url"] == "https://news.google.com/rss/articles/fixture-id"


def test_s53_n3_direct_url_switch_is_a_noop(monkeypatch) -> None:
    monkeypatch.setenv("SIGNALPOST_GOOGLE_NEWS_DIRECT_URL", "0")
    items = _search(_rss())
    assert len(items) == 1
    assert items[0]["url"] == "https://news.google.com/rss/articles/fixture-id"
    assert os.environ["SIGNALPOST_GOOGLE_NEWS_DIRECT_URL"] == "0"
