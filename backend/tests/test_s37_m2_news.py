from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from norway_company_agent.site_facts import (  # noqa: E402
    _activity_url_allowed,
    _news_article_url_shape,
    _news_subdomain,
    _path_has_news_segment,
    parse_activity_feed,
    parse_activity_html,
    parse_activity_wp_json,
)


def test_s37_m2_date_meta_ladder_keeps_source_span_and_full_offset() -> None:
    # Competitor idea: abhinavlenka's date-meta ladder; the real Builderr example keeps an ISO offset in the claim.
    cases = (
        ('<meta property="og:article:published_time" content="2026-09-22T20:00:00+02:00">', "og_article_published_time"),
        ('<time itemprop="datePublished" datetime="2026-09-22T20:00:00+02:00"></time>', "itemprop_datePublished"),
        ('<meta name="date" content="2026-09-22T20:00:00+02:00">', "meta_date"),
        ('<meta name="publish-date" content="2026-09-22T20:00:00+02:00">', "meta_publish_date"),
        ('<meta name="dcterms.created" content="2026-09-22T20:00:00+02:00">', "meta_dcterms_created"),
        ('<meta name="DC.date.issued" content="2026-09-22T20:00:00+02:00">', "meta_dc_date_issued"),
    )
    for marker, method_suffix in cases:
        html = f"<html><head><title>Launch announcement</title>{marker}</head><body><h1>Launch announcement</h1><p>We launched this service.</p></body></html>"
        items = parse_activity_html(html, "https://example.no/news/launch")
        assert len(items) == 1
        assert items[0]["date"] == "2026-09-22"
        assert items[0]["date_span"] == "2026-09-22T20:00:00+02:00"
        assert items[0]["published_at"] == "2026-09-22T20:00:00+02:00"
        assert items[0]["extraction_method"].endswith(method_suffix)
    future = '<html><head><meta name="date" content="2099-09-22"></head><body><h1>Future</h1></body></html>'
    assert parse_activity_html(future, "https://example.no/news/future") == []


def test_s37_m2_static_and_listing_pages_do_not_become_article_claims() -> None:
    # Competitor idea: abhinavlenka's static-page filter and article-URL shape; real sites mark /om-oss and /karriere as Article.
    static = '<html><head><script type="application/ld+json">{"@type":"Article","headline":"About us","datePublished":"2026-09-01"}</script></head><body><h1>Om oss</h1></body></html>'
    assert parse_activity_html(static, "https://example.no/om-oss") == []
    assert parse_activity_html(
        '<html><head><script type="application/ld+json">'
        '{"@type":"Article","headline":"About","datePublished":"2026-09-01"}'
        '</script></head><body><h1>Om</h1></body></html>',
        "https://example.no/om",
    ) == []
    career = '<html><head><meta property="article:published_time" content="2026-09-01"></head><body><h1>Karriere</h1></body></html>'
    assert parse_activity_html(career, "https://example.no/karriere") == []
    listing = """
    <script type="application/ld+json">{"@type":"Article","headline":"One","datePublished":"2026-09-01","url":"/news/one"}</script>
    <script type="application/ld+json">{"@type":"Article","headline":"Two","datePublished":"2026-09-02","url":"/news/two"}</script>
    """
    items = parse_activity_html(f"<html><head>{listing}</head><body><h1>News</h1></body></html>", "https://example.no/news")
    assert {item["url"] for item in items} == {"https://example.no/news/one", "https://example.no/news/two"}
    assert not any(item["url"].rstrip("/") == "https://example.no/news" for item in items)
    assert not _activity_url_allowed("https://example.no/news")
    assert _news_article_url_shape("https://example.no/news/one")


def test_s37_m2_blog_news_subdomains_are_first_party_news_listings() -> None:
    # Competitor idea: abhinavlenka's blog/news subdomain rule; only the verified registered domain is accepted.
    assert _news_subdomain("https://blog.example.no/")
    assert _news_subdomain("https://nyheter.example.no/")
    assert _news_subdomain("https://news.example.no/")
    assert not _news_subdomain("https://blog.other.no/", "https://example.no/")
    assert _path_has_news_segment("https://blog.example.no/")
    assert _news_article_url_shape("https://blog.example.no/launch")
    html = "<html><body><article><h2><a href='/launch'>Launch announcement</a></h2><time datetime='2026-09-20T10:00:00+02:00'>20 September</time></article></body></html>"
    items = parse_activity_html(html, "https://blog.example.no/")
    assert len(items) == 1
    assert items[0]["url"] == "https://blog.example.no/launch"


def test_s38_source_owned_root_articles_survive_without_a_news_path() -> None:
    # Real page: Hjertås Bygg /tilbygg-og-terrasse-i-sandefjord/; competitor idea: Kilde's
    # first-party feed/Article metadata is stronger than a URL-shape heuristic.
    feed = """<rss><channel>
      <item><title>Tilbygg og terrasse i Sandefjord</title><pubDate>Mon, 31 Aug 2026 10:00:00 +0200</pubDate><link>https://hjertasbygg.no/tilbygg-og-terrasse-i-sandefjord/</link><description>Et nytt prosjekt fra Hjertås Bygg.</description></item>
    </channel></rss>"""
    feed_items = parse_activity_feed(feed, "https://hjertasbygg.no/feed/")
    assert len(feed_items) == 1
    assert feed_items[0]["url"].endswith("/tilbygg-og-terrasse-i-sandefjord/")
    article = '<html><head><script type="application/ld+json">{"@type":"BlogPosting","headline":"Tilbygg og terrasse i Sandefjord","datePublished":"2026-08-31","url":"https://hjertasbygg.no/tilbygg-og-terrasse-i-sandefjord/","description":"Et nytt prosjekt fra Hjertås Bygg."}</script></head></html>'
    article_items = parse_activity_html(article, "https://hjertasbygg.no/tilbygg-og-terrasse-i-sandefjord/")
    assert len(article_items) == 1
    wp = '[{"link":"https://hjertasbygg.no/tilbygg-og-terrasse-i-sandefjord/","title":{"rendered":"Tilbygg og terrasse i Sandefjord"},"date":"2026-08-31T08:00:00","date_gmt":"2026-08-31T08:00:00"}]'
    assert len(parse_activity_wp_json(wp, "https://hjertasbygg.no/wp-json/wp/v2/posts")) == 1


def test_s38_later_year_guard_only_rejects_an_explicit_wrong_date_line() -> None:
    # Real page: Asker Marina /gjor-baten-klar-for-vinteren mentions 2026-2027 in body text;
    # competitor idea: Kilde's reused-post guard must inspect a date line, not ordinary prose.
    feed = """<rss><channel>
      <item><title>Winter planning</title><pubDate>Mon, 22 Sep 2025 20:00:00 +0200</pubDate><link>https://example.no/news/winter-planning</link><description>Our 2025 launch returns in 2027.</description></item>
      <item><title>Wrong date line</title><pubDate>Mon, 22 Sep 2025 20:00:00 +0200</pubDate><link>https://example.no/news/wrong-date</link><description>Published: 2027-09-22. This page was reposted.</description></item>
      <item><title>Valid launch</title><pubDate>Mon, 22 Sep 2025 20:00:00 +0200</pubDate><link>https://example.no/news/valid-launch</link><description>Our 2025 launch was announced.</description></item>
    </channel></rss>"""
    items = parse_activity_feed(feed, "https://example.no/feed.xml")
    assert [item["title"] for item in items] == ["Winter planning", "Valid launch"]


def test_s38_pipe_split_remains_a_source_span_guard() -> None:
    # Real page pattern: CMS feeds that append navigation after a pipe; keep the source fragment only.
    feed = """<rss><channel><item><title>Pipe title</title><pubDate>Mon, 22 Sep 2025 20:00:00 +0200</pubDate><link>https://example.no/news/pipe-title</link><description>First-party claim | Home | Contact</description></item></channel></rss>"""
    item = parse_activity_feed(feed, "https://example.no/feed.xml")[0]
    assert item["claim_span"] == "First-party claim"


def test_s37_m2_feed_rules_skip_comments_use_atom_fallback_and_keep_offset() -> None:
    # Competitor idea: fjordlens/kilde feed breadth; real RSS/Atom feeds expose comment feeds and Atom published/updated variants.
    comment_feed = "<rss><channel><item><title>Comment noise</title><pubDate>Mon, 22 Sep 2025 20:00:00 +0200</pubDate><link>https://example.no/news/comment</link></item></channel></rss>"
    assert parse_activity_feed(comment_feed, "https://example.no/comments/feed") == []
    atom = """<feed><entry><title>Atom launch</title><published>not-a-date</published><updated>2025-09-22T20:00:00+02:00</updated><link href="https://example.no/news/atom-launch"/></entry>
    <entry><title>Foreign launch</title><published>2025-09-22T20:00:00+02:00</published><link href="https://other.no/news/foreign"/></entry></feed>"""
    items = parse_activity_feed(atom, "https://example.no/atom.xml")
    assert len(items) == 1
    assert items[0]["published_at"] == "2025-09-22T20:00:00+02:00"
    assert items[0]["date_span"] == "2025-09-22T20:00:00+02:00"
    assert items[0]["url"] == "https://example.no/news/atom-launch"
