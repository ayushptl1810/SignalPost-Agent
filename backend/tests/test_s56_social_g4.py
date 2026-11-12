from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from norway_company_agent.core.evidence import evidence  # noqa: E402
from norway_company_agent.core.identity import (  # noqa: E402
    apply_g4_site_social_links,
    apply_website_identity_gate,
    social_g4_site_enabled,
)
from norway_company_agent.discovery import engine  # noqa: E402
from norway_company_agent.discovery import process_record  # noqa: E402


def _profile(name: str) -> dict:
    return {"organisation_number": "985911487", "name": name, "evidence": {}}


def _website(links: list[dict[str, str]], *, context: list[dict[str, str]] | None = None) -> dict:
    return evidence(
        "website",
        "available",
        "company_owned",
        "https://cementen.no/",
        value={
            "final_url": "https://cementen.no/",
            "registered_domain": "cementen.no",
            "discovered_social_links": links,
            "social_link_context": context or [],
        },
    )


def _g4_identity(profile: dict, website: dict) -> dict:
    with patch(
        "norway_company_agent.core.identity.assess_website_identity",
        return_value={"publishable": False, "status": "related_or_uncertain", "score": 0.3},
    ):
        return apply_website_identity_gate(profile, website)["website"]


def test_s56_cementen_g4_site_keeps_legal_name_social_handle() -> None:
    profile = _profile("CEMENTEN AS")
    identity = _g4_identity(
        profile,
        _website([{"platform": "facebook", "url": "https://facebook.com/cementen"}]),
    )

    assert identity["value"]["social_links"] == []
    assert identity["value"]["social_link_assessments"][0]["publishable"] is True

    published = apply_g4_site_social_links(identity)

    assert published["value"]["social_links"] == [{"platform": "facebook", "url": "https://facebook.com/cementen"}]


def test_s56_sjoslag_g4_site_keeps_facebook_and_instagram_handles() -> None:
    profile = _profile("SJØSLAG RESTAURANT AS")
    identity = _g4_identity(
        profile,
        _website([
            {"platform": "facebook", "url": "https://facebook.com/sjoslagrestaurant"},
            {"platform": "instagram", "url": "https://instagram.com/sjoslagrestaurant"},
        ]),
    )

    published = apply_g4_site_social_links(identity)

    assert {item["url"] for item in published["value"]["social_links"]} == {
        "https://facebook.com/sjoslagrestaurant",
        "https://instagram.com/sjoslagrestaurant",
    }


def test_s56_g4_site_drops_homepage_chrome_only_item() -> None:
    profile = _profile("CEMENTEN AS")
    url = "https://facebook.com/unrelated"
    identity = _g4_identity(
        profile,
        _website([{"platform": "facebook", "url": url}], context=[{"url": url, "location": "footer"}]),
    )

    assert identity["value"]["social_link_assessments"][0]["reason"] == "link appears in verified homepage header or footer"
    assert apply_g4_site_social_links(identity)["value"]["social_links"] == []


def test_s56_g4_site_keeps_at_most_two_legal_name_handles_per_platform() -> None:
    profile = _profile("CEMENTEN AS")
    identity = _g4_identity(
        profile,
        _website([
            {"platform": "facebook", "url": "https://facebook.com/cementen"},
            {"platform": "facebook", "url": "https://facebook.com/cementen-no"},
            {"platform": "facebook", "url": "https://facebook.com/cementen-group"},
        ]),
    )

    published = apply_g4_site_social_links(identity)

    assert len(published["value"]["social_links"]) == 2
    assert all(item["platform"] == "facebook" for item in published["value"]["social_links"])


def test_s56_g4_site_switch_defaults_on_and_zero_restores_current_behavior(monkeypatch) -> None:
    profile = _profile("CEMENTEN AS")
    identity = _g4_identity(
        profile,
        _website([{"platform": "facebook", "url": "https://facebook.com/cementen"}]),
    )

    monkeypatch.delenv("SIGNALPOST_SOCIAL_G4_SITE", raising=False)
    assert social_g4_site_enabled() is True
    assert apply_g4_site_social_links(identity)["value"]["social_links"]

    monkeypatch.setenv("SIGNALPOST_SOCIAL_G4_SITE", "0")
    assert social_g4_site_enabled() is False
    assert apply_g4_site_social_links(identity)["value"]["social_links"] == []


def test_s56_discovery_publishes_social_links_from_g4_record() -> None:
    record = {"organisation_number": "985911487", "name": "CEMENTEN AS", "website": "", "raw": {}}
    candidate = {
        "url": "https://cementen.no/",
        "domain": "cementen.no",
        "source": "name_derived_no",
        "related_only": "false",
    }
    page = {
        "status": "available",
        "source_url": candidate["url"],
        "retrieved_at": "2026-11-12T00:00:00Z",
        "content_sha256": "a" * 64,
        "value": {
            "final_url": candidate["url"],
            "title": "Cementen",
            "main_text_excerpt": "Cementen",
            "pages": [],
            "discovered_social_links": [{"platform": "facebook", "url": "https://facebook.com/cementen"}],
        },
    }

    def fetcher(_url: str, **_kwargs: object):
        return page, {"requests": 1, "bytes": 100, "status_code": 200}

    with patch.object(engine, "candidate_domains", return_value=[candidate]), patch.object(
        engine,
        "assess_first_party_ownership",
        return_value={"publishable": False, "status": "related_or_uncertain", "signals": {}},
    ), patch.object(engine, "detect_related_only_site", return_value={"related_only": False}), patch.object(
        engine,
        "assess_g4_ownership",
        return_value={"publishable": True, "rule": "g4_name_address", "g4_signals": {}},
    ), patch.object(engine, "final_website_publish_gate", return_value={"publishable": True}), patch(
        "norway_company_agent.core.identity.assess_website_identity",
        return_value={"publishable": False, "status": "related_or_uncertain", "score": 0.3},
    ):
        result = process_record(
            record,
            gate="g4",
            resolved_domains={"cementen.no": {"resolved": True}},
            fetcher=fetcher,
            max_seconds=5.0,
        )

    assert result["states"]["official_website"] == "ambiguous"
    assert result["states"]["official_website_g4"] == "available"
    assert result["website"] == {}
    assert result["website_g4"]["evidence"]["value"]["social_links"] == [
        {"platform": "facebook", "url": "https://facebook.com/cementen"}
    ]
    assert result["claims"]["social_profiles"] == result["website_g4"]["evidence"]["value"]["social_links"]
