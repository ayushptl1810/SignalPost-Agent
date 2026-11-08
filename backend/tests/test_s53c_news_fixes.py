from __future__ import annotations

import hashlib
import html
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from norway_company_agent.external import third_party_news  # noqa: E402
from norway_company_agent.registry.batch import terminal_envelope  # noqa: E402


E24_URL = "https://e24.no/naeringsliv/i/3J31dv/aagotnes-sveis-kjoeper-to-enheter-av-a2g-industri-as"


def _profile(*, name: str = "ÅGOTNES SVEIS AS", organisation_number: str = "923609016", municipality: str = "Øygarden") -> dict:
    return {
        "organisation_number": organisation_number,
        "name": name,
        "legal_form": "AS",
        "municipality": municipality,
        "raw": {
            "registreringsdatoEnhetsregisteret": "2020-01-01",
            "forretningsadresse.kommune": municipality,
            "forretningsadresse.poststed": municipality,
        },
        "evidence": {},
    }


def _bing_recorded_item() -> bytes:
    return f'''<rss xmlns:News="https://www.bing.com/news/namespace"><channel><item>
      <title>&#197;gotnes Sveis kj&#248;per to enheter av A2G Industri AS</title>
      <link>http://www.bing.com/news/apiclick.aspx?ref=FexRss&amp;aid=&amp;tid=6aef72c994084d50a5be5975a931f460&amp;url=https%3a%2f%2fe24.no%2fnaeringsliv%2fi%2f3J31dv%2faagotnes-sveis-kjoeper-to-enheter-av-a2g-industri-as&amp;c=8589493809627643891&amp;mkt=nb-no</link>
      <description>&#197;gotnes Sveis AS kj&#248;per den kommersielle virksomheten i A2G Industri AS</description>
      <pubDate>Fri, 03 Sep 2021 10:06:00 GMT</pubDate>
      <News:Source>E24</News:Source>
    </item></channel></rss>'''.encode()


def _document(raw: bytes) -> dict:
    return {
        "url": "https://www.bing.com/news/search?q=%22agotnes+sveis%22&format=rss&mkt=nb-NO",
        "raw": raw,
        "text": raw.decode(),
        "content_sha256": hashlib.sha256(raw).hexdigest(),
    }


def _search_bing(raw: bytes) -> tuple[list[dict], dict]:
    with patch.object(
        third_party_news,
        "_fetch_bytes",
        return_value=(_document(raw), {"requests": 1, "bytes": len(raw), "latencies_ms": [1]}),
    ), patch.object(third_party_news.safe_web, "assert_public_url"):
        return third_party_news._search_bing_feed_bytes(_profile(), timeout=1.0)


def _stress_rss(title: str) -> bytes:
    return f"""<rss><channel><item>
      <title>{html.escape(title)}</title>
      <link>https://publisher.no/news/stress</link>
      <description>{html.escape(title)}</description>
      <source url="https://publisher.no/news">Publisher Norge</source>
      <pubDate>Fri, 06 Nov 2026 12:00:00 GMT</pubDate>
    </item></channel></rss>""".encode()


def _search_google(raw: bytes, profile: dict) -> tuple[list[dict], dict]:
    document = {
        "url": "https://news.google.com/rss/search?q=fixture",
        "raw": raw,
        "text": raw.decode(),
        "content_sha256": hashlib.sha256(raw).hexdigest(),
    }
    with patch.object(
        third_party_news,
        "_fetch_bytes",
        return_value=(document, {"requests": 1, "bytes": len(raw), "latencies_ms": [1]}),
    ):
        return third_party_news._search_google_feed_bytes(profile, timeout=1.0)


def test_s53c_bing_namespace_source_and_decoded_outlet_publish_e24_url() -> None:
    items, report = _search_bing(_bing_recorded_item())

    assert report.get("rejection_reasons") is None
    assert len(items) == 1
    assert items[0]["publisher"] == "E24"
    assert items[0]["url"] == E24_URL
    assert items[0]["candidate_url"] == E24_URL

    profile = _profile()
    third_party_news.attach_third_party_news(profile, items, {})
    envelope = terminal_envelope(
        profile,
        run_id="s53c-bing-source",
        modules=["public_activity"],
        started_at="2026-11-08T00:00:00Z",
        completed_at="2026-11-08T00:01:00Z",
    )
    claim = next(item for item in envelope["claims"] if item["field"] == "dated_news")
    assert claim["availability"] == "available"
    assert claim["value_details"]["url"] == E24_URL


def test_s53c_bing_outlet_source_fix_has_a_rollback_switch(monkeypatch) -> None:
    monkeypatch.setenv("SIGNALPOST_BING_NEWS_OUTLET_FIX", "0")
    items, report = _search_bing(_bing_recorded_item())

    assert items == []
    assert report["rejection_reasons"] == {"feed_outlet_not_no": 1}
    assert third_party_news.bing_news_outlet_fix_enabled({}) is True
    assert third_party_news.bing_news_outlet_fix_enabled({"SIGNALPOST_BING_NEWS_OUTLET_FIX": "0"}) is False


def test_s53c_fold_transliterates_norwegian_letters_before_nfkd() -> None:
    assert third_party_news._fold("Æ æ Ø ø Å å") == "ae ae o o a a"


@pytest.mark.parametrize(
    ("name", "query"),
    [
        ("LØDØEN BYGG AS", '"lødøen bygg"'),
        ("IGLO ENTREPRENØR AS", '"iglo entreprenør"'),
    ],
)
def test_s53c_news_queries_keep_norwegian_letters(name: str, query: str, monkeypatch) -> None:
    monkeypatch.setenv("SIGNALPOST_NEWS_ORGNR_QUERY", "0")
    assert third_party_news._query_terms(_profile(name=name)) == [("registered_name_core", query)]


def test_s53c_norwegian_name_matches_news_title(monkeypatch) -> None:
    monkeypatch.setenv("SIGNALPOST_NEWS_EXACT_GATE", "1")
    assert third_party_news._feed_identity_allowed(
        _profile(name="LØDØEN BYGG AS"),
        "Lødøen Bygg AS får ny kontrakt",
        "",
        "E24",
    ) is True


def test_s53c_norwegian_letters_have_a_legacy_fold_switch(monkeypatch) -> None:
    monkeypatch.setenv("SIGNALPOST_NEWS_NORWEGIAN_LETTERS", "0")
    monkeypatch.setenv("SIGNALPOST_NEWS_ORGNR_QUERY", "0")

    assert third_party_news.news_norwegian_letters_enabled({}) is True
    assert third_party_news.news_norwegian_letters_enabled({"SIGNALPOST_NEWS_NORWEGIAN_LETTERS": "0"}) is False
    assert third_party_news._query_terms(_profile(name="LØDØEN BYGG AS")) == [
        ("registered_name_core", '"lden bygg"'),
    ]


def test_s53c_legal_form_must_be_uppercase_in_original_feed_text() -> None:
    profile = _profile(name="STRESS AS", municipality="Molde")

    withheld, withheld_report = _search_google(_stress_rss("Stress as a risk factor"), profile)
    published, _published_report = _search_google(_stress_rss("Stress AS leverer rekordår"), profile)

    assert withheld == []
    assert withheld_report["rejection_reasons"] == {"feed_identity_gate": 1}
    assert len(published) == 1
    assert published[0]["url"] == "https://publisher.no/news/stress"


def test_s53c_uppercase_legal_form_rule_has_a_rollback_switch(monkeypatch) -> None:
    monkeypatch.setenv("SIGNALPOST_NEWS_UPPERCASE_LEGAL_FORM", "0")
    profile = _profile(name="STRESS AS", municipality="Molde")

    published, _report = _search_google(_stress_rss("Stress as a risk factor"), profile)

    assert len(published) == 1
    assert third_party_news.news_uppercase_legal_form_enabled({}) is True
    assert third_party_news.news_uppercase_legal_form_enabled({"SIGNALPOST_NEWS_UPPERCASE_LEGAL_FORM": "0"}) is False


def test_s53c_longer_entity_rejection_remains_case_insensitive() -> None:
    profile = _profile(name="HELLESETH AS", municipality="Bergen")

    assert third_party_news._feed_identity_allowed(
        profile,
        "helleseth holding as inngår avtale",
        "",
        "Publisher Norge",
    ) is False
