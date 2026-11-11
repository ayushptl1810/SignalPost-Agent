from __future__ import annotations

import hashlib
import os
import sys
from collections import Counter
from pathlib import Path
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
        "raw": {"registreringsdatoEnhetsregisteret": "2020-01-01"},
        "evidence": {},
    }


def _sorry_document() -> dict:
    raw = b"<html><body><h1>Sorry...</h1><p>Google News is unavailable.</p></body></html>"
    return {
        "url": "https://news.google.com/rss/search?q=fixture",
        "raw": raw,
        "text": raw.decode(),
        "status": 200,
        "content_type": "text/html; charset=UTF-8",
        "content_sha256": hashlib.sha256(raw).hexdigest(),
    }


@pytest.mark.parametrize(
    ("failure_kind", "document", "fetch_metrics"),
    [
        (
            "http_503",
            None,
            {"status_code": 503, "error": "HTTPError: 503", "requests": 1, "bytes": 0, "latencies_ms": [1]},
        ),
        (
            "html_instead_of_rss",
            _sorry_document(),
            {"status_code": 200, "requests": 1, "bytes": 78, "latencies_ms": [1]},
        ),
    ],
)
def test_s53b_news_feed_failures_open_after_two_company_calls(
    failure_kind: str,
    document: dict | None,
    fetch_metrics: dict,
) -> None:
    calls: list[str] = []

    def search(profile: dict, **kwargs):
        calls.append(str(profile["organisation_number"]))
        return third_party_news._search_google_feed_bytes(profile, **kwargs)

    shared: dict[str, dict] = {}
    with patch.dict(
        os.environ,
        {
            "SIGNALPOST_THIRD_PARTY_NEWS": "1",
            "SIGNALPOST_NEWS_FEED_BYTES": "1",
            "SIGNALPOST_BING_NEWS": "0",
            "SIGNALPOST_NEWS_BREAKER_ENHANCEMENTS": "1",
        },
        clear=False,
    ), patch.object(third_party_news, "_fetch_bytes", return_value=(document, fetch_metrics)), patch.object(
        third_party_news,
        "_query_terms",
        return_value=[("registered_name_core", '"signal example"')],
    ), patch.object(third_party_news, "_search_gdelt", return_value=([], {"source": "gdelt_news", "metrics": {}})):
        first_items, first_metrics = third_party_news.collect_third_party_news(
            _profile(),
            search_fetcher=search,
            shared_circuit=shared,
            policy_path=str(ROOT / "config" / "connector-policy.json"),
        )
        second_items, second_metrics = third_party_news.collect_third_party_news(
            _profile(),
            search_fetcher=search,
            shared_circuit=shared,
            policy_path=str(ROOT / "config" / "connector-policy.json"),
        )

    assert first_items == second_items == []
    assert calls == ["923609016", "923609016"]
    assert second_metrics["circuit_breaker"]["google_news_rss"]["open"] is True
    assert second_metrics["circuit_breaker"]["google_news_rss"]["errors_by_kind"] == {failure_kind: 2}
    assert second_metrics["circuit_breaker"]["google_news_rss"]["circuit_opened_at_company"] == "923609016"


def test_s53b_news_rejection_reasons_from_search_are_aggregated() -> None:
    def search(*_args, **_kwargs):
        return [], {
            "source": "google_news_rss",
            "metrics": {"requests": 1, "bytes": 10, "latencies_ms": [1]},
            "rejection_reasons": {"feed_identity_gate": 2, "feed_date_gate": 1},
        }

    with patch.dict(os.environ, {"SIGNALPOST_THIRD_PARTY_NEWS": "1", "SIGNALPOST_BING_NEWS": "0"}, clear=False), patch.object(
        third_party_news,
        "_query_terms",
        return_value=[("registered_name_core", '"signal example"')],
    ), patch.object(third_party_news, "_search_gdelt", return_value=([], {"source": "gdelt_news", "metrics": {}})):
        items, metrics = third_party_news.collect_third_party_news(
            _profile(),
            search_fetcher=search,
            policy_path=str(ROOT / "config" / "connector-policy.json"),
        )

    assert items == []
    assert metrics["rejection_reasons"] == {"feed_date_gate": 1, "feed_identity_gate": 2}


def test_s53b_news_breaker_enhancement_switch_restores_old_503_behavior(monkeypatch) -> None:
    monkeypatch.setenv("SIGNALPOST_NEWS_BREAKER_ENHANCEMENTS", "0")
    state = {"open": False, "consecutive_failures": 0}
    report = {"error_kind": "http_503", "metrics": {"status_code": 503}}

    third_party_news._record_circuit_failure(state, report)
    third_party_news._record_circuit_failure(state, report)

    assert state["open"] is False
    assert state["consecutive_failures"] == 0


def test_s53b_org_number_query_is_off_by_default_and_restores_old_terms(monkeypatch) -> None:
    monkeypatch.setenv("SIGNALPOST_NEWS_ORGNR_QUERY", "0")
    assert third_party_news.news_orgnr_query_enabled() is False
    assert third_party_news._query_terms(_profile()) == [("registered_name_core", '"signal example"')]

    monkeypatch.setenv("SIGNALPOST_NEWS_ORGNR_QUERY", "1")
    assert third_party_news.news_orgnr_query_enabled() is True
    assert third_party_news._query_terms(_profile()) == [
        ("registered_name_core", '"signal example"'),
        ("organisation_number", '"923609016"'),
    ]


def test_s53b_default_query_count_is_one_per_company_per_enabled_source() -> None:
    calls: Counter[str] = Counter()

    def search(source: str):
        def run(*_args, **_kwargs):
            calls[source] += 1
            return [], {"source": source, "metrics": {"requests": 1, "latencies_ms": [1]}}

        return run

    profiles = [{**_profile(), "organisation_number": f"92360901{index}"} for index in range(6, 9)]
    with patch.dict(
        os.environ,
        {
            "SIGNALPOST_THIRD_PARTY_NEWS": "1",
            "SIGNALPOST_BING_NEWS": "1",
            "SIGNALPOST_NEWS_ORGNR_QUERY": "0",
        },
        clear=False,
    ), patch.object(third_party_news, "_search_bing", side_effect=search("bing_news_rss")), patch.object(
        third_party_news,
        "_search_gdelt",
        side_effect=search("gdelt_news"),
    ):
        for profile in profiles:
            third_party_news.collect_third_party_news(
                profile,
                search_fetcher=search("google_news_rss"),
                policy_path=str(ROOT / "config" / "connector-policy.json"),
            )

    assert calls == Counter({"google_news_rss": 3, "bing_news_rss": 3, "gdelt_news": 3})
