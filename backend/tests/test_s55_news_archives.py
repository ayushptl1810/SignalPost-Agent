from __future__ import annotations

import contextlib
import hashlib
import os
import sys
from pathlib import Path
from urllib.parse import quote
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from norway_company_agent.external import third_party_news  # noqa: E402
from norway_company_agent.registry.batch import terminal_envelope, to_hybrid_envelope  # noqa: E402
from scripts.analysis.public_citation_check import check_rows  # noqa: E402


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
            "forretningsadresse.adresse": "Main Street 1",
        },
        "evidence": {},
    }


def _google_rss() -> bytes:
    return b"""<rss><channel><item>
      <title>Signal Example wins a Nordic contract</title>
      <link>https://publisher.no/articles/signal-contract</link>
      <description>Org.nr 923 609 016</description>
      <source url="https://publisher.no/news">Publisher Norge</source>
      <pubDate>Sat, 10 Oct 2026 12:00:00 GMT</pubDate>
    </item></channel></rss>"""


def _bing_rss() -> bytes:
    publisher = "https://publisher.no/news/signal-contract"
    redirect = "https://www.bing.com/news/apiclick.aspx?ref=fixture&url=" + quote(publisher, safe="")
    return f"""<rss><channel><item>
      <title>Signal Example AS wins a contract</title>
      <link>{redirect.replace('&', '&amp;')}</link>
      <description>Org.nr 923 609 016</description>
      <source url="https://publisher.no/news">Publisher Norge</source>
      <pubDate>Sat, 10 Oct 2026 12:00:00 GMT</pubDate>
    </item></channel></rss>""".encode()


def _publisher_html() -> bytes:
    return b"""<html><head><title>Signal Example opens a new office</title></head><body>
    <article><h1>Signal Example opens a new office</h1>
    <time datetime="2026-10-10">10 October 2026</time>
    <p>Signal Example AS, organisation number 923 609 016, Main Street 1, Oslo.</p>
    </article></body></html>"""


class _Response:
    def __init__(self, url: str) -> None:
        self._url = url
        self.headers = {"content-type": "application/rss+xml"}

    def geturl(self) -> str:
        return self._url

    def getcode(self) -> int:
        return 200

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *_args: object) -> bool:
        return False


@contextlib.contextmanager
def _open_response(request, *_args: object, **_kwargs: object):
    yield _Response(request.full_url)


@pytest.mark.parametrize("source", ["google", "bing"])
def test_s55_feed_fixture_is_archived_and_checkable(source: str, tmp_path: Path, monkeypatch) -> None:
    raw = _google_rss() if source == "google" else _bing_rss()
    search = third_party_news._search_google_feed_bytes if source == "google" else third_party_news._search_bing_feed_bytes
    monkeypatch.setenv("SIGNALPOST_EVIDENCE_ARCHIVE", "1")
    monkeypatch.setenv("SIGNALPOST_EVIDENCE_DIR", str(tmp_path))
    monkeypatch.setenv("SIGNALPOST_BING_NEWS_MARKET", "1")

    with patch.object(third_party_news.safe_web, "assert_public_url"), patch.object(
        third_party_news.safe_web, "_open_response", side_effect=_open_response
    ), patch.object(third_party_news.safe_web, "_read_response", return_value=raw):
        items, report = search(_profile(), timeout=1.0)

    assert report["candidates"] == 1
    assert len(items) == 1
    item = items[0]
    archive_path = Path(item["archive_path"])
    assert archive_path.exists()
    assert archive_path.read_bytes() == raw
    assert hashlib.sha256(archive_path.read_bytes()).hexdigest() == item["content_sha256"]

    profile = _profile()
    third_party_news.attach_third_party_news(profile, items, {})
    assert profile["evidence"]["public_activity"]["archive_path"] == item["archive_path"]
    envelope = to_hybrid_envelope(terminal_envelope(
        profile,
        run_id=f"s55-{source}",
        modules=["public_activity"],
        started_at="2026-11-06T00:00:00Z",
        completed_at="2026-11-06T00:00:01Z",
    ))
    dated_ids = {
        evidence_id
        for claim in envelope["claims"]
        if claim.get("field") == "dated_news"
        for evidence_id in claim.get("evidence_ids") or []
    }
    dated_rows = [row for row in envelope["evidence"] if row.get("id") in dated_ids]
    assert dated_rows
    assert all(row.get("snapshot_path") for row in dated_rows)
    citation_report = check_rows([envelope], tmp_path)
    assert citation_report["findings"] == [], citation_report


def test_s55_article_html_archive_matches_article_hash(tmp_path: Path) -> None:
    raw = _publisher_html()
    url = "https://publisher.no/news/signal-example-office"
    candidate = {
        "connector": "gdelt_news",
        "candidate_url": url,
        "title": "Signal Example opens a new office",
    }

    with patch.dict(
        os.environ,
        {"SIGNALPOST_EVIDENCE_ARCHIVE": "1", "SIGNALPOST_EVIDENCE_DIR": str(tmp_path)},
        clear=False,
    ), patch.object(third_party_news.safe_web, "assert_public_url"), patch.object(
        third_party_news.safe_web, "_open_response", side_effect=_open_response
    ), patch.object(third_party_news.safe_web, "_read_response", return_value=raw):
        article, report = third_party_news._qualify_candidate(_profile(), candidate, timeout=1.0)

    assert report["reason"] == "verified"
    assert article is not None
    archive_path = Path(article["article_archive_path"])
    assert archive_path.exists()
    assert hashlib.sha256(archive_path.read_bytes()).hexdigest() == article["article_content_sha256"]


def test_s55_news_archive_switch_leaves_no_path_when_disabled(tmp_path: Path) -> None:
    raw = _google_rss()
    with patch.dict(
        os.environ,
        {"SIGNALPOST_EVIDENCE_ARCHIVE": "0", "SIGNALPOST_EVIDENCE_DIR": str(tmp_path)},
        clear=False,
    ), patch.object(third_party_news.safe_web, "assert_public_url"), patch.object(
        third_party_news.safe_web, "_open_response", side_effect=_open_response
    ), patch.object(third_party_news.safe_web, "_read_response", return_value=raw):
        items, _report = third_party_news._search_google_feed_bytes(_profile(), timeout=1.0)

    assert len(items) == 1
    assert "archive_path" not in items[0]
    assert items[0]["content_sha256"] == hashlib.sha256(raw).hexdigest()


def test_s55_news_archive_cap_leaves_hash_but_no_snapshot(tmp_path: Path) -> None:
    raw = b"x" * 2_000_001
    with patch.dict(
        os.environ,
        {"SIGNALPOST_EVIDENCE_ARCHIVE": "1", "SIGNALPOST_EVIDENCE_DIR": str(tmp_path)},
        clear=False,
    ), patch.object(third_party_news.safe_web, "assert_public_url"), patch.object(
        third_party_news.safe_web, "_open_response", side_effect=_open_response
    ), patch.object(third_party_news.safe_web, "_read_response", return_value=raw):
        document, _metrics = third_party_news._fetch_bytes(
            "https://publisher.no/news/large", timeout=1.0, max_bytes=len(raw) + 1
        )

    assert document is not None
    assert "archive_path" not in document
    assert document["content_sha256"] == hashlib.sha256(raw).hexdigest()
