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


def _profile(
    name: str,
    organisation_number: str,
    municipality: str,
    *,
    poststed: str | None = None,
    employees: int | None = 4,
    nace: str = "46.900",
) -> dict:
    return {
        "organisation_number": organisation_number,
        "name": name,
        "legal_form": "AS",
        "municipality": municipality,
        "raw": {
            "registreringsdatoEnhetsregisteret": "2020-01-01",
            "forretningsadresse.kommune": municipality,
            "forretningsadresse.poststed": poststed or municipality,
            "antallAnsatte": employees,
            "naeringskode1.kode": nace,
        },
        "evidence": {},
    }


def _rss(*, title: str, description: str = "", outlet: str = "Publisher Norge", source_url: str = "https://publisher.no/news") -> bytes:
    escaped_title = html.escape(title)
    escaped_description = html.escape(description)
    escaped_outlet = html.escape(outlet)
    escaped_source_url = html.escape(source_url, quote=True)
    return f"""<rss><channel><item>
      <title>{escaped_title}</title>
      <link>https://publisher.no/articles/item</link>
      <description>{escaped_description}</description>
      <source url="{escaped_source_url}">{escaped_outlet}</source>
      <pubDate>Fri, 06 Nov 2026 12:00:00 GMT</pubDate>
    </item></channel></rss>""".encode()


def _document(raw: bytes) -> dict:
    return {
        "url": "https://news.google.com/rss/search?q=fixture",
        "raw": raw,
        "text": raw.decode(),
        "content_sha256": hashlib.sha256(raw).hexdigest(),
    }


def _feed_items(profile: dict, raw: bytes) -> tuple[list[dict], dict]:
    with patch.object(
        third_party_news,
        "_fetch_bytes",
        return_value=(_document(raw), {"requests": 1, "bytes": len(raw), "latencies_ms": [1]}),
    ):
        return third_party_news._search_google_feed_bytes(profile, timeout=1.0)


@pytest.mark.parametrize(
    ("case", "profile", "raw", "published"),
    [
        (
            "kvitberget",
            _profile("KVITBERGET EIENDOMSFORVALTNING AS", "998000001", "Oslo"),
            _rss(title="2025-regnskapet: Kvitberget Eiendomsforvaltning AS leverer"),
            True,
        ),
        (
            "menova",
            _profile("MENOVA AS", "998000002", "Ringerike"),
            _rss(title="Kommune vil kjøpe Menova-lokaler", outlet="Ringerikes Blad"),
            True,
        ),
        (
            "helleseth-holding",
            _profile("HELLESETH HOLDING AS", "998000003", "Bergen"),
            _rss(title="Helleseth & Hovland AS inngår avtale"),
            False,
        ),
        (
            "langesund-bad-holding",
            _profile("LANGESUND BAD HOLDING AS", "998000004", "Bamble", poststed="Langesund", employees=0, nace="68.209"),
            _rss(title="Langesund Bad åpner for sommersesongen"),
            False,
        ),
    ],
)
def test_s53_n1_live_company_cases(case: str, profile: dict, raw: bytes, published: bool) -> None:
    items, report = _feed_items(profile, raw)
    assert bool(items) is published, case
    if not published:
        assert report["rejection_reasons"]["feed_identity_gate"] == 1


def test_s53_n1_org_number_is_an_exact_identity_match() -> None:
    profile = _profile("UNIQUE WORKS AS", "923609016", "Oslo")
    raw = _rss(title="New contract announced", description="Org.nr 923 609 016")
    items, _report = _feed_items(profile, raw)
    assert len(items) == 1


def test_s53_n1_same_name_in_a_different_town_is_withheld() -> None:
    profile = _profile("NORDIC WIDGETS AS", "998000006", "Oslo")
    raw = _rss(title="Nordic Widgets expands in Bergen", description="Nordic Widgets Bergen")
    items, report = _feed_items(profile, raw)
    assert items == []
    assert report["rejection_reasons"]["feed_identity_gate"] == 1


def test_s53_n1_query_keeps_non_trailing_identity_words() -> None:
    profile = _profile("HELLESETH HOLDING AS", "998000007", "Bergen")
    assert third_party_news._query_terms(profile) == [
        ("registered_name_core", '"helleseth holding"'),
    ]


def test_s53_n1_value_details_keep_outlet_and_source_url() -> None:
    profile = _profile("MENOVA AS", "998000008", "Ringerike")
    raw = _rss(title="Kommune vil kjøpe Menova-lokaler", outlet="Ringerikes Blad", source_url="https://ringerikesblad.no/")
    items, _report = _feed_items(profile, raw)
    assert items
    third_party_news.attach_third_party_news(profile, items, {})
    envelope = terminal_envelope(
        profile,
        run_id="s53-n1-value-details",
        modules=["public_activity"],
        started_at="2026-11-07T00:00:00Z",
        completed_at="2026-11-07T00:01:00Z",
    )
    claim = next(item for item in envelope["claims"] if item["field"] == "dated_news")
    assert claim["value"] == "Kommune vil kjøpe Menova-lokaler (2026-11-06T12:00:00Z)"
    assert claim["value_details"]["outlet"] == "Ringerikes Blad"
    assert claim["value_details"]["source_url"] == "https://ringerikesblad.no/"


def test_s53_n1_google_source_suffix_is_removed_from_title() -> None:
    profile = _profile("MENOVA AS", "998000009", "Ringerike")
    raw = _rss(title="Kommune vil kjøpe Menova-lokaler - Ringerikes Blad", outlet="Ringerikes Blad")
    items, _report = _feed_items(profile, raw)
    assert items
    assert items[0]["title"] == "Kommune vil kjøpe Menova-lokaler"
    assert items[0]["quote"]["exact"] == "Kommune vil kjøpe Menova-lokaler"


def test_s53_n1_exact_gate_kill_switch_restores_nomination_only(monkeypatch) -> None:
    monkeypatch.setenv("SIGNALPOST_NEWS_EXACT_GATE", "0")
    profile = _profile("HELLESETH HOLDING AS", "998000010", "Bergen")
    raw = _rss(title="Helleseth & Hovland AS inngår avtale")
    items, _report = _feed_items(profile, raw)
    assert items
    assert os.environ["SIGNALPOST_NEWS_EXACT_GATE"] == "0"
