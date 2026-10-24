from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from norway_company_agent.core.evidence import evidence
from norway_company_agent.site_facts import (
    extract_site_facts,
    parse_activity_feed,
    parse_activity_html,
    parse_html_metadata,
    parse_sitemap_activity,
)


def _profile(registration_date: str = "2026-01-01") -> dict:
    root = "https://example.no/"
    html = "<html><body><h1>Example AS</h1></body></html>"
    metadata = parse_html_metadata(html, root)
    page = {"url": root, "html": html, **metadata}
    return {
        "organisation_number": "912345678",
        "name": "Example AS",
        "raw": {"registreringsdatoenhetsregisteret": registration_date},
        "evidence": {
            "website": evidence(
                "website",
                "available",
                "company_owned",
                root,
                value={"final_url": root, "pages": [page], **metadata},
                retrieved_at="2026-10-01T12:00:00Z",
                content_sha256="a" * 64,
            )
        },
    }


def test_news_v2_vetoes_default_cms_titles_and_future_slug_years() -> None:
    feed = """<rss><channel>
      <item><title>Hello world</title><pubDate>2026-08-01</pubDate><link>/news/hello-world</link></item>
      <item><title>Hei, verden</title><pubDate>2026-08-02</pubDate><link>/news/hei-verden-copy</link></item>
      <item><title>Lorem ipsum dolor sit amet</title><pubDate>2026-08-03</pubDate><link>/news/lorem-ipsum</link></item>
      <item><title>Preview</title><pubDate>2026-08-04</pubDate><link>/news/2027-preview</link></item>
      <item><title>Real announcement</title><pubDate>2026-08-05</pubDate><link>/news/real-announcement</link></item>
    </channel></rss>"""
    assert [item["title"] for item in parse_activity_feed(feed, "https://example.no/feed.xml")] == ["Real announcement"]

    html = """<html><body><article><h2>Preview</h2>
      <time datetime="2026-08-04">4. august 2026</time>
      <a href="/news/2027-preview">Read</a></article></body></html>"""
    assert parse_activity_html(html, "https://example.no/news") == []


def test_news_v2_drops_posts_before_registry_registration_date() -> None:
    feed = """<rss><channel>
      <item><title>Before registration</title><pubDate>2025-12-31</pubDate><link>/news/before</link></item>
      <item><title>After registration</title><pubDate>2026-02-01</pubDate><link>/news/after</link></item>
    </channel></rss>"""
    facts = extract_site_facts(_profile(), extra_documents=[{"kind": "feed", "url": "https://example.no/feed.xml", "raw": feed}])
    assert [item["title"] for item in facts["public_activity"]["value"]["items"]] == ["After registration"]


def test_news_v2_sitemap_lastmod_is_not_a_publication_date_and_switch_restores_legacy_helper() -> None:
    sitemap = "<urlset><url><loc>https://example.no/news/real</loc><lastmod>2026-08-01</lastmod></url></urlset>"
    assert parse_sitemap_activity(sitemap, "https://example.no/sitemap.xml") == []
    with patch.dict(os.environ, {"SIGNALPOST_NEWS_V2": "0"}, clear=False):
        assert parse_sitemap_activity(sitemap, "https://example.no/sitemap.xml")[0]["published_at"] == "2026-08-01"


def test_feed_contract_emits_one_checkable_row_per_item(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("SIGNALPOST_EVIDENCE_DIR", str(tmp_path))
    feed = """<rss><channel>
      <item><title>First release</title><pubDate>2026-09-20T10:00:00+02:00</pubDate><link>/news/first</link><description>First update.</description></item>
      <item><title>Second release</title><pubDate>2026-09-19</pubDate><link>/news/second</link><description>Second update.</description></item>
    </channel></rss>"""
    profile = _profile()
    facts = extract_site_facts(profile, extra_documents=[{"kind": "feed", "url": "https://example.no/feed.xml", "raw": feed}])
    profile["evidence"].update(facts)

    from norway_company_agent.registry.batch import terminal_envelope

    envelope = terminal_envelope(profile, run_id="feed-rows", modules=["website"], started_at="2026-10-01T00:00:00Z", completed_at="2026-10-01T00:00:01Z")
    news_ids = {
        reference
        for claim in envelope["claims"]
        if claim.get("field") == "dated_news"
        for reference in claim.get("evidence_ids") or []
    }
    rows = [row for row in envelope["evidence"] if row.get("id") in news_ids]

    assert len(rows) == 2
    assert {row["source_url"] for row in rows} == {"https://example.no/news/first", "https://example.no/news/second"}
    assert all(isinstance(row.get("effective_at"), str) for row in rows)
    assert all(row["quote"]["exact"] in feed for row in rows)
