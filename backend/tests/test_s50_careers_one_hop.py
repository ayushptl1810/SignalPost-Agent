from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from norway_company_agent.site_facts import careers_one_hop_enabled, enrich_site_facts, parse_html_metadata  # noqa: E402


def _profile(target: str, label: str) -> dict:
    base = "https://atlas.example/"
    homepage_html = f"<html><head><title>Atlas Eiendom</title></head><body><h1>Atlas Eiendom</h1><a href='{target}'>{label}</a></body></html>"
    homepage = {"url": base, "html": homepage_html, **parse_html_metadata(homepage_html, base)}
    return {
        "organisation_number": "921176317",
        "name": "Atlas Eiendom AS",
        "raw": {"navn": "Atlas Eiendom AS"},
        "evidence": {
            "website": {
                "status": "available",
                "source_url": base,
                "value": {
                    "final_url": base,
                    "identity_assessment": {"publishable": True},
                    "pages": [homepage],
                },
            },
        },
    }


def _career_document(url: str) -> dict:
    html = "<html><head><title>Ledige stillinger</title></head><body><h1>Karriere</h1><p>Ledige stillinger hos Atlas Eiendom</p></body></html>"
    return {"url": url, "requested_url": url, "status_code": 200, "html": html, "title": "Ledige stillinger", "h1": "Karriere"}


def test_s50_one_hop_fetches_atlas_and_sjoeslag_shapes_once_and_uses_t4() -> None:
    for target, label in (("https://atlas.example/omoss", "Karriere"), ("https://atlas.example/jobb", "Jobb")):
        profile = _profile(target, label)
        calls: list[str] = []

        def fake_fetch(url: str, **_kwargs: object):
            calls.append(url)
            return _career_document(url), {"requests": 1, "bytes": 100, "latencies_ms": [1]}

        with patch("norway_company_agent.site_facts._fetch_fact_document", side_effect=fake_fetch):
            facts, metrics = enrich_site_facts(profile, max_extra_requests=1, max_news_requests=0, total_budget_seconds=1.0)

        assert calls == [target]
        assert metrics["careers_one_hop_enabled"] is True
        assert metrics["careers_one_hop_candidates"] == 1
        assert metrics["careers_one_hop_fetched"] == 1
        assert facts["hiring"]["value"]["careers_page_found"] is True
        assert facts["hiring"]["value"]["checked_url"] == target


def test_s50_one_hop_kill_switch_skips_homepage_link() -> None:
    target = "https://atlas.example/omoss"
    profile = _profile(target, "Karriere")
    calls: list[str] = []

    def fake_fetch(url: str, **_kwargs: object):
        calls.append(url)
        return None, {"requests": 1, "bytes": 0, "latencies_ms": [1]}

    with patch.dict(os.environ, {"SIGNALPOST_CAREERS_ONE_HOP": "0"}), patch("norway_company_agent.site_facts._fetch_fact_document", side_effect=fake_fetch):
        facts, metrics = enrich_site_facts(profile, max_extra_requests=1, max_news_requests=0, total_budget_seconds=1.0)

    assert careers_one_hop_enabled({"SIGNALPOST_CAREERS_ONE_HOP": "0"}) is False
    assert target not in calls
    assert metrics["careers_one_hop_enabled"] is False
    assert metrics["careers_one_hop_fetched"] == 0
    assert facts["hiring"]["status"] == "not_available"
    assert "careers_page_url" not in facts["hiring"]["value"]

