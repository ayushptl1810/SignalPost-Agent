from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from norway_company_agent.external import third_party_news  # noqa: E402
from scripts.run import run_competition_batch as batch  # noqa: E402


def _profile(*, name: str = "Signal Example AS", municipality: str = "Oslo") -> dict:
    return {
        "organisation_number": "923609016",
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


def _feed_candidate() -> dict:
    return {
        "connector": "google_news_rss",
        "feed_bytes": True,
        "candidate_url": "https://publisher.no/news/signal-example",
        "source_url": "https://news.google.com/rss/search?q=fixture",
        "url": "https://publisher.no/news/signal-example",
        "title": "Signal Example AS kjøper lokale",
        "publisher": "Publisher Norge",
        "published_at": "2026-11-01T12:00:00Z",
        "date": "2026-11-01T12:00:00Z",
    }


def test_s53h_feed_candidate_is_not_dropped_after_deadline() -> None:
    clock = {"value": 0.0}

    def monotonic() -> float:
        return clock["value"]

    def slow_search(*_args, **_kwargs):
        clock["value"] = 1.0
        return [_feed_candidate()], {
            "source": "google_news_rss",
            "metrics": {"requests": 1, "bytes": 100, "latencies_ms": [1]},
        }

    with patch.dict(os.environ, {"SIGNALPOST_THIRD_PARTY_NEWS": "1", "SIGNALPOST_NEWS_FEED_BYTES": "1", "SIGNALPOST_BING_NEWS": "0"}, clear=False), patch.object(
        third_party_news.time,
        "monotonic",
        side_effect=monotonic,
    ), patch.object(third_party_news, "_search_gdelt", return_value=([], {"source": "gdelt_news", "metrics": {}})):
        items, metrics = third_party_news.collect_third_party_news(
            _profile(),
            search_fetcher=slow_search,
            total_budget_seconds=0.1,
            policy_path=str(ROOT / "config" / "connector-policy.json"),
        )

    assert [item["title"] for item in items] == ["Signal Example AS kjøper lokale"]
    assert metrics["rejection_reasons"]["skipped_deadline"] == 1
    assert metrics["circuit_breaker"]["gdelt_news"]["skipped_deadline"] == 1


def test_s53h_network_candidate_deadline_skip_is_counted_by_source() -> None:
    clock = {"value": 0.0}

    def monotonic() -> float:
        return clock["value"]

    def slow_search(*_args, **_kwargs):
        clock["value"] = 1.0
        return [{
            "connector": "google_news_rss",
            "candidate_url": "https://publisher.no/news/signal-example",
            "title": "Signal Example AS kjøper lokale",
            "publisher": "Publisher Norge",
        }], {"source": "google_news_rss", "metrics": {"requests": 1}}

    with patch.dict(os.environ, {"SIGNALPOST_THIRD_PARTY_NEWS": "1", "SIGNALPOST_BING_NEWS": "0"}, clear=False), patch.object(
        third_party_news.time,
        "monotonic",
        side_effect=monotonic,
    ), patch.object(third_party_news, "_search_gdelt", return_value=([], {"source": "gdelt_news", "metrics": {}})):
        items, metrics = third_party_news.collect_third_party_news(
            _profile(),
            search_fetcher=slow_search,
            total_budget_seconds=0.1,
            policy_path=str(ROOT / "config" / "connector-policy.json"),
        )

    assert items == []
    assert metrics["circuit_breaker"]["google_news_rss"]["requests"] == 1
    assert metrics["circuit_breaker"]["google_news_rss"]["skipped_deadline"] == 1
    assert metrics["rejection_reasons"]["skipped_deadline"] == 2


def test_s53h_diagnostics_switch_restores_legacy_late_feed_skip(monkeypatch) -> None:
    clock = {"value": 0.0}

    def monotonic() -> float:
        return clock["value"]

    def slow_search(*_args, **_kwargs):
        clock["value"] = 1.0
        return [_feed_candidate()], {"source": "google_news_rss", "metrics": {"requests": 1}}

    monkeypatch.setenv("SIGNALPOST_NEWS_DIAGNOSTICS", "0")
    with patch.dict(os.environ, {"SIGNALPOST_THIRD_PARTY_NEWS": "1", "SIGNALPOST_NEWS_FEED_BYTES": "1", "SIGNALPOST_BING_NEWS": "0"}, clear=False), patch.object(
        third_party_news.time,
        "monotonic",
        side_effect=monotonic,
    ), patch.object(third_party_news, "_search_gdelt", return_value=([], {"source": "gdelt_news", "metrics": {}})):
        items, metrics = third_party_news.collect_third_party_news(
            _profile(),
            search_fetcher=slow_search,
            total_budget_seconds=0.1,
            policy_path=str(ROOT / "config" / "connector-policy.json"),
        )

    assert items == []
    assert "skipped_deadline" not in metrics["rejection_reasons"]
    assert metrics["circuit_breaker"]["gdelt_news"]["skipped_deadline"] == 0
    assert third_party_news.news_diagnostics_enabled({}) is True
    assert third_party_news.news_diagnostics_enabled({"SIGNALPOST_NEWS_DIAGNOSTICS": "0"}) is False


def test_s53h_report_aggregates_breaker_counters_and_reasons() -> None:
    report = batch._aggregate_third_party_news_report(
        {
            "923609016": {
                "published": 0,
                "requests": 1,
                "rejection_reasons": {"skipped_circuit_open": 1},
                "skipped_reasons": ["google_news_rss:skipped_circuit_open"],
                "circuit_breaker": {
                    "google_news_rss": {
                        "open": True,
                        "circuit_opened_at_company": "923609016",
                        "errors_by_kind": {"http_503": 2},
                        "requests": 1,
                        "skipped_deadline": 0,
                        "skipped_circuit_open": 1,
                    }
                },
                "source_diagnostics": {
                    "google_news_rss": {
                        "requests": 1,
                        "skipped_deadline": 0,
                        "skipped_circuit_open": 1,
                        "errors_by_kind": {"http_503": 2},
                    }
                },
            },
            "923609017": {
                "published": 0,
                "requests": 0,
                "note": "global budget reserved for terminalization",
                "skipped_reasons": ["global_budget_reserved_for_terminalization"],
                "circuit_breaker": {},
            },
        },
        enabled=True,
    )

    assert report["circuit_breaker"]["google_news_rss"] == {
        "open": True,
        "opened_at_company": "923609016",
        "errors_by_kind": {"http_503": 2},
        "requests": 1,
        "skipped_deadline": 0,
        "skipped_circuit_open": 1,
    }
    assert report["rejection_reasons"] == {"skipped_circuit_open": 1}
    assert report["companies_skipped_or_incomplete"] == [
        {"organisation_number": "923609016", "reason": "google_news_rss:skipped_circuit_open"},
        {"organisation_number": "923609017", "reason": "global_budget_reserved_for_terminalization"},
    ]


def test_s53h_one_way_fold_does_not_match_plain_a_to_aa() -> None:
    profile = _profile(name="HEIAMYRA AS", municipality="Stavanger")

    assert third_party_news._feed_identity_allowed(
        profile,
        "30 nye modul-leiligheter til flyktninger",
        "Boligene ligger i Heiamyrå 16A.",
        "Stavanger kommune",
    ) is False


def test_s53h_one_way_fold_keeps_ascii_and_norwegian_name_forms() -> None:
    rennesoy = _profile(name="RENNESØY STEIN AS", municipality="Rennesøy")
    agotnes = _profile(name="ÅGOTNES SVEIS AS", municipality="Øygarden")

    assert third_party_news._feed_identity_allowed(
        rennesoy,
        "Rennesoy Stein AS får ny kontrakt",
        "",
        "E24",
    ) is True
    assert third_party_news._feed_identity_allowed(
        agotnes,
        "Ågotnes Sveis AS kjøper virksomhet",
        "",
        "E24",
    ) is True


def test_s53h_one_way_fold_has_a_rollback_switch(monkeypatch) -> None:
    monkeypatch.setenv("SIGNALPOST_NEWS_ONE_WAY_FOLD", "0")
    profile = _profile(name="HEIAMYRA AS", municipality="Stavanger")

    assert third_party_news._feed_identity_allowed(
        profile,
        "Heiamyrå AS får nye lokaler",
        "",
        "Stavanger Aftenblad",
    ) is True
    assert third_party_news.news_one_way_fold_enabled({}) is True
    assert third_party_news.news_one_way_fold_enabled({"SIGNALPOST_NEWS_ONE_WAY_FOLD": "0"}) is False


def test_s53h_house_number_after_name_is_not_company_news() -> None:
    profile = _profile(name="HEIAMYRÅ AS", municipality="Stavanger")

    assert third_party_news._feed_identity_allowed(
        profile,
        "30 nye modul-leiligheter til flyktninger",
        "Boligene ligger i Heiamyrå 16A.",
        "Stavanger kommune",
    ) is False


def test_s53h_locative_venue_name_is_withheld() -> None:
    profile = _profile(name="RINDALSHALLEN AS", municipality="Rindal")

    assert third_party_news._feed_identity_allowed(
        profile,
        "Ingen grunn til jubel etter kampen mot Frøya",
        "De spilte heime i Rindalshallen søndag.",
        "Rindal Driva",
    ) is False
    assert third_party_news._feed_identity_allowed(
        profile,
        "Sliter med økonomien i Rindalshallen",
        "",
        "Rindal Driva",
    ) is False


def test_s53h_non_locative_name_and_legal_form_controls_publish() -> None:
    rindalshallen = _profile(name="RINDALSHALLEN AS", municipality="Rindal")
    profil = _profile(name="PROFIL MONTERING AS", municipality="Oslo")

    assert third_party_news._feed_identity_allowed(
        rindalshallen,
        "Har valgt entreprenør til Rindalshallen",
        "",
        "Rindal Driva",
    ) is True
    assert third_party_news._feed_identity_allowed(
        profil,
        "Har valgt leverandør hos Profil montering AS",
        "",
        "Bygg.no",
    ) is True


def test_s53h_address_venue_guard_has_a_rollback_switch(monkeypatch) -> None:
    monkeypatch.setenv("SIGNALPOST_NEWS_ADDRESS_VENUE_GUARD", "0")
    profile = _profile(name="HEIAMYRÅ AS", municipality="Stavanger")

    assert third_party_news._feed_identity_allowed(
        profile,
        "30 nye modul-leiligheter til flyktninger",
        "Boligene ligger i Heiamyrå 16A.",
        "Stavanger kommune",
    ) is True
    assert third_party_news.news_address_venue_guard_enabled({}) is True
    assert third_party_news.news_address_venue_guard_enabled({"SIGNALPOST_NEWS_ADDRESS_VENUE_GUARD": "0"}) is False
