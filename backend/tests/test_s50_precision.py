from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from norway_company_agent.discovery import candidate_domains, process_record  # noqa: E402
from norway_company_agent.web.first_party import assess_first_party_ownership  # noqa: E402
from scripts.analysis.corroboration_audit import audit_rows  # noqa: E402


def _profile(
    *,
    org: str,
    name: str,
    website: str,
    email: str = "",
    phone: str = "",
    postcode: str = "0123",
    town: str = "Oslo",
    street: str = "Main Street 1",
) -> dict:
    return {
        "organisation_number": org,
        "name": name,
        "website": website,
        "municipality": town,
        "phone": phone,
        "email": email,
        "raw": {
            "hjemmeside": website,
            "epostadresse": email,
            "telefon": phone,
            "forretningsadresse.adresse": street,
            "forretningsadresse.postnummer": postcode,
            "forretningsadresse.poststed": town,
        },
        "evidence": {},
        "_external_website_candidates": [],
    }


def _page(profile: dict, *, final_url: str, title: str, text: str, pages: list[dict] | None = None) -> dict:
    requested = str(profile["website"])
    return {
        "status": "available",
        "source_url": requested,
        "retrieved_at": "2026-11-05T00:00:00Z",
        "content_sha256": "a" * 64,
        "value": {
            "requested_url": requested,
            "final_url": final_url,
            "redirect_chain": [requested, final_url] if requested != final_url else [requested],
            "title": title,
            "main_text_excerpt": text,
            "identity_text_excerpt": title,
            "pages": pages or [],
            "status_code": 200,
        },
    }


def _run(profile: dict, page: dict) -> dict:
    domains = {item["domain"]: {"resolved": True} for item in candidate_domains(profile)}

    def fetcher(_url: str, **_kwargs: object):
        return page, {"requests": 1, "bytes": 100, "status_code": 200}

    return process_record(profile, gate="g4", resolved_domains=domains, fetcher=fetcher)


def _published_url(result: dict) -> str | None:
    evidence = (result.get("website") or {}).get("evidence") or {}
    value = evidence.get("value") or {}
    return value.get("final_url") or evidence.get("source_url")


@pytest.mark.parametrize(
    ("org", "name", "website", "final_url", "title", "text"),
    [
        (
            "926089269",
            "AQL AS",
            "https://aql.no/",
            "https://aql.com/",
            "AQL",
            "AQL provides communications technology and support services for customers worldwide.",
        ),
        (
            "977048931",
            "SMA MINERAL AS",
            "https://smamineral.com/",
            "https://smamineral.se/en/",
            "SMA Mineral AB",
            "SMA Mineral AB operates limestone quarries in Filipstad, Sweden. Contact our Swedish office.",
        ),
        (
            "979905483",
            "CGG SERVICES (NORWAY) AS",
            "https://www.viridiengroup.com/",
            "https://www.viridiengroup.com/",
            "Viridien Group",
            "Viridien Group is a global technology group headquartered in Paris. CGG Services is one of our companies.",
        ),
    ],
)
def test_w1_withholds_foreign_and_group_fixture_sites(
    org: str,
    name: str,
    website: str,
    final_url: str,
    title: str,
    text: str,
) -> None:
    profile = _profile(org=org, name=name, website=website)
    result = _run(profile, _page(profile, final_url=final_url, title=title, text=text))

    assert _published_url(result) is None
    assert result["states"]["official_website_g4"] != "available"
    candidate = next(item for item in result["candidates"] if item["source"] == "registry_website")
    assert candidate["state"] in {"ambiguous", "not_available"}


def test_w1_org_number_on_contact_page_still_publishes() -> None:
    profile = _profile(org="923609016", name="Example Drift AS", website="https://example.no/")
    page = _page(
        profile,
        final_url="https://example.no/",
        title="Example Drift AS",
        text="Example Drift AS provides services across Norway.",
        pages=[{
            "url": "https://example.no/kontakt",
            "title": "Kontakt Example Drift AS",
            "main_text_excerpt": "Example Drift AS Org.nr 923 609 016 Main Street 1 0123 Oslo",
            "identity_text_excerpt": "Example Drift AS Org.nr 923 609 016",
        }],
    )

    result = _run(profile, page)

    assert _published_url(result) == "https://example.no/"


def test_w1_postcode_and_phone_are_independent_corroboration() -> None:
    profile = _profile(
        org="923609017",
        name="Phone Proof AS",
        website="https://phoneproof.no/",
        phone="22 33 44 55",
        postcode="0123",
    )
    page = _page(
        profile,
        final_url="https://phoneproof.no/",
        title="Phone Proof AS",
        text="Phone Proof AS 0123 Oslo 22 33 44 55",
    )

    result = _run(profile, page)

    assert _published_url(result) == "https://phoneproof.no/"


def test_w1_single_token_registry_email_domain_remains_publishable() -> None:
    profile = _profile(
        org="916981880",
        name="FALKOR AS",
        website="https://falkor.com/",
        email="post@falkor.com",
    )
    page = _page(
        profile,
        final_url="https://falkor.com/",
        title="Falkor",
        text="Falkor develops technology and services for customers in Norway and abroad. post@falkor.com",
    )

    result = _run(profile, page)

    assert _published_url(result) == "https://falkor.com/"


def test_w1_precision_guard_has_an_emergency_off_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    profile = _profile(org="926089269", name="AQL AS", website="https://aql.com/")
    page = _page(
        profile,
        final_url="https://aql.com/",
        title="AQL",
        text="AQL provides communications technology and support services for customers worldwide.",
    )
    monkeypatch.setenv("SIGNALPOST_PRECISION_GUARDS", "0")

    result = _run(profile, page)

    assert _published_url(result) == "https://aql.com/"


def test_corroboration_audit_lists_proof_and_flags_zero_corroboration() -> None:
    rows = [
        {
            "organisation_number": "923609016",
            "claims": [{"field": "official_website", "availability": "available", "value": "https://good.no/"}],
            "evidence": {"website": {"status": "available", "value": {"final_url": "https://good.no/", "identity_assessment": {"page_organisation_numbers": ["923609016"]}}}},
        },
        {
            "organisation_number": "926089269",
            "claims": [{"field": "official_website_g4", "availability": "available", "value": "https://aql.com/"}],
            "evidence": {"website": {"status": "available", "value": {"final_url": "https://aql.com/", "identity_assessment": {"page_organisation_numbers": []}}}},
        },
    ]

    report = audit_rows(rows)

    assert [row["organisation_number"] for row in report["published"]] == ["923609016", "926089269"]
    assert report["published"][0]["proof_type"] == "org_number"
    assert report["zero_corroboration"] == [{
        "organisation_number": "926089269",
        "url": "https://aql.com/",
        "proof_type": "none",
    }]
