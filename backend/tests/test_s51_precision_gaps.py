from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from norway_company_agent.core.evidence import evidence  # noqa: E402
from norway_company_agent.discovery import candidate_domains, process_record  # noqa: E402
from norway_company_agent.web.first_party import final_website_publish_gate  # noqa: E402
from scripts.run import run_competition_batch as batch  # noqa: E402
from norway_company_agent.discovery.engine import fetch_with_http_fallback, https_preference_enabled  # noqa: E402


def _profile(
    *,
    org: str,
    name: str,
    website: str,
    email: str = "post@example.no",
    phone: str = "22 33 44 55",
    postcode: str = "0123",
    town: str = "Oslo",
    street: str = "Main Street 1",
    external: list[dict] | None = None,
) -> dict:
    return {
        "organisation_number": org,
        "name": name,
        "website": website,
        "email": email,
        "phone": phone,
        "municipality": town,
        "raw": {
            "hjemmeside": website,
            "epostadresse": email,
            "telefon": phone,
            "forretningsadresse.adresse": street,
            "forretningsadresse.postnummer": postcode,
            "forretningsadresse.poststed": town,
        },
        "evidence": {},
        "_external_website_candidates": external or [],
    }


def _page(url: str, *, title: str, text: str) -> dict:
    return {
        "status": "available",
        "source_url": url,
        "retrieved_at": "2026-11-05T00:00:00Z",
        "content_sha256": "a" * 64,
        "value": {
            "requested_url": url,
            "final_url": url,
            "redirect_chain": [url],
            "title": title,
            "main_text_excerpt": text,
            "identity_text_excerpt": title,
            "pages": [],
            "status_code": 200,
        },
    }


def _not_found(url: str) -> tuple[dict, dict]:
    return evidence("website", "not_found", "registry_linked_company_website", url, note="fixture 404"), {
        "requests": 0,
        "bytes": 0,
        "status_code": 404,
        "latencies_ms": [1],
    }


def _run_fixture(profile: dict, pages: dict[str, dict]) -> dict:
    domains = {item["domain"]: {"resolved": True} for item in candidate_domains(profile)}

    def fetcher(url: str, **_kwargs: object):
        page = pages.get(url)
        return (page, {"requests": 1, "bytes": 100, "status_code": 200}) if page else _not_found(url)

    return process_record(profile, gate="g4", resolved_domains=domains, fetcher=fetcher)


@pytest.mark.parametrize("source", [
    "registry_website",
    "candidate_seed_file",
    "wikidata_p856_cache",
    "nav_employer_homepage",
    "name_derived_no",
])
def test_s51_final_gate_rejects_related_identity_without_org_number(source: str) -> None:
    org = "931482580"
    profile = _profile(org=org, name="IBM NORGE AS", website="https://ibm.example.no/")
    website = _page(
        "https://www.ibm.com/contact/global",
        title="IBM Global Contact",
        text="IBM Global Contact Main Street 1 0123 Oslo 22 33 44 55 post@example.no",
    )
    website["value"]["identity_assessment"] = {
        "status": "related_or_uncertain",
        "score": 0.3,
        "page_organisation_numbers": [],
    }

    result = final_website_publish_gate(
        profile,
        website,
        candidate_source=source,
        first_party={"publishable": False, "status": "insufficient_evidence", "signals": {"phone_match": True, "address_match": True, "registry_email_domain_match": True}},
        g4={"publishable": True, "rule": "g4_registry_declared"},
    )

    assert result["publishable"] is False
    assert "related_or_uncertain_without_org_number" in result["reasons"]


def test_s51_final_gate_rejects_foreign_entity_form_on_seed_path() -> None:
    profile = _profile(
        org="977048931",
        name="SMA MINERAL AS",
        website="https://smamineral.com/",
        email="post@smamineral.com",
        external=[{"url": "https://smamineral.se/", "source": "candidate_seed_file", "seed_sources": ["crawl_orgnr"]}],
    )
    seed_url = "https://smamineral.se/"
    page = _page(
        seed_url,
        title="SMA Mineral AB",
        text="SMA Mineral AB Main Street 1 0123 Oslo 22 33 44 55 post@smamineral.com Sweden",
    )

    result = _run_fixture(profile, {seed_url: page})

    assert (result["states"]["official_website_g4"]) != "available"
    assert not (result.get("website_g4") or {}).get("evidence")
    seed = next(item for item in result["candidates"] if item["source"] == "candidate_seed_file")
    assert seed["final_publish_gate"]["publishable"] is False
    assert "foreign_entity_form" in seed["final_publish_gate"]["reasons"]


def test_s51_final_gate_rejects_eidra_style_related_site_even_with_contact_proof() -> None:
    profile = _profile(
        org="834330342",
        name="KONNERUD B1 AS",
        website="https://eidra.no/",
        email="post@eidra.no",
    )
    url = "https://eidra.no/"
    page = _page(url, title="Eidra", text="Eidra Main Street 1 0123 Oslo post@eidra.no")

    result = _run_fixture(profile, {url: page})

    assert result["states"]["official_website_g4"] != "available"
    candidate = next(item for item in result["candidates"] if item["source"] == "registry_website")
    assert candidate["final_publish_gate"]["publishable"] is False


def test_s51_falkor_style_registry_email_proof_still_publishes() -> None:
    profile = _profile(
        org="916981880",
        name="FALKOR AS",
        website="https://falkor.com/",
        email="post@falkor.com",
    )
    url = "https://falkor.com/"
    page = _page(
        url,
        title="Falkor",
        text="Falkor develops technology and services for customers in Norway and abroad. Main Street 1 0123 Oslo post@falkor.com",
    )

    result = _run_fixture(profile, {url: page})

    assert result["states"]["official_website_g4"] == "available"
    assert (result["website_g4"]["evidence"]["value"]["final_url"]) == url


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("FALKOR AS", "Falkor solved limited flow control of MEG injection. Main Street 1 0123 Oslo post@falkor.com"),
        ("TIND ØKONOMI AS", "Tind Økonomi AS og Balanco Oy slår seg sammen. Main Street 1 0123 Oslo post@falkor.com"),
    ],
)
def test_s63_foreign_form_away_from_own_name_does_not_withhold(name: str, text: str) -> None:
    profile = _profile(org="916981880", name=name, website="https://falkor.com/", email="post@falkor.com")
    url = "https://falkor.com/"
    result = _run_fixture(profile, {url: _page(url, title=name.title(), text=text)})

    assert result["states"]["official_website_g4"] == "available"


def test_s63_foreign_form_adjacency_has_rollback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIGNALPOST_FOREIGN_FORM_NAME_ADJACENT", "0")
    profile = _profile(org="916981880", name="FALKOR AS", website="https://falkor.com/", email="post@falkor.com")
    url = "https://falkor.com/"
    page = _page(url, title="Falkor", text="Falkor solved limited flow control. Main Street 1 0123 Oslo post@falkor.com")

    assert _run_fixture(profile, {url: page})["states"]["official_website_g4"] != "available"


def test_s51_final_gate_allows_own_org_number_on_page() -> None:
    org = "923609016"
    profile = _profile(org=org, name="Example Drift AS", website="https://example.no/")
    website = _page(
        "https://example.no/",
        title="Example Drift AS",
        text="Example Drift AS Org.nr 923 609 016 Main Street 1 0123 Oslo",
    )
    website["value"]["identity_assessment"] = {
        "status": "related_or_uncertain",
        "score": 0.65,
        "page_organisation_numbers": [org],
    }

    result = final_website_publish_gate(
        profile,
        website,
        candidate_source="candidate_seed_file",
        first_party={"publishable": False, "status": "insufficient_evidence", "signals": {}},
        g4={"publishable": True, "rule": "g4_registry_declared"},
    )

    assert result["publishable"] is True


def test_s51_final_gate_has_explicit_emergency_off_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    profile = _profile(org="931482580", name="IBM NORGE AS", website="https://ibm.example.no/")
    website = _page("https://www.ibm.com/contact/global", title="IBM Global Contact", text="IBM Global Contact")
    website["value"]["identity_assessment"] = {"status": "related_or_uncertain", "page_organisation_numbers": []}
    monkeypatch.setenv("SIGNALPOST_FINAL_PUBLISH_GATE", "0")

    result = final_website_publish_gate(
        profile,
        website,
        candidate_source="registry_website",
        first_party={"publishable": False, "status": "insufficient_evidence", "signals": {}},
        g4={"publishable": True, "rule": "g4_registry_declared"},
    )

    assert result["publishable"] is True
    assert result["enabled"] is False


def test_s51_https_is_preferred_when_both_schemes_answer() -> None:
    calls: list[str] = []

    def fetcher(url: str, **_kwargs: object):
        calls.append(url)
        return _page(url, title="Tananger Tannlegene", text="Tananger Tannlegene AS Main Street 1 0123 Oslo"), {"requests": 1, "bytes": 10, "status_code": 200}

    result, _metrics = fetch_with_http_fallback(fetcher, "http://tananger-tannlegene.no/", timeout=1.0, request_policy=None)

    assert calls == ["https://tananger-tannlegene.no/"]
    assert result["value"]["final_url"] == "https://tananger-tannlegene.no/"


def test_s51_https_preference_has_explicit_rollback(monkeypatch: pytest.MonkeyPatch) -> None:
    assert https_preference_enabled({}) is True
    assert https_preference_enabled({"SIGNALPOST_HTTPS_PREFERENCE": "0"}) is False
    calls: list[str] = []

    def fetcher(url: str, **_kwargs: object):
        calls.append(url)
        return _page(url, title="Tananger Tannlegene", text="Tananger Tannlegene AS"), {"requests": 1, "bytes": 10, "status_code": 200}

    monkeypatch.setenv("SIGNALPOST_HTTPS_PREFERENCE", "0")
    result, _metrics = fetch_with_http_fallback(fetcher, "http://tananger-tannlegene.no/", timeout=1.0, request_policy=None)

    assert calls == ["http://tananger-tannlegene.no/"]
    assert result["value"]["final_url"] == "http://tananger-tannlegene.no/"


def test_s51_dns_burst_selects_only_zero_request_registry_and_seed_failures() -> None:
    def candidate(source: str, *, requests: int, failure_class: str = "permanent") -> dict:
        return {
            "source": source,
            "state": "not_available",
            "website_status": "not_available",
            "failure_kind": "resolution",
            "failure_class": failure_class,
            "requests": requests,
            "fetch_attempted": False,
            "requested_url": f"https://{source}.example/",
        }

    state = {
        "registry": {"discovery": {"state": "not_available", "candidates": [candidate("registry_website", requests=0)]}},
        "seed": {"discovery": {"state": "not_available", "candidates": [candidate("candidate_seed_file", requests=0)]}},
        "registry_fetched": {"discovery": {"state": "not_available", "candidates": [candidate("registry_website", requests=1)]}},
        "name": {"discovery": {"state": "not_available", "candidates": [candidate("name_derived_no", requests=0)]}},
    }

    assert batch._second_chance_retry_orgs(state) == ["registry", "seed"]
    assert batch._second_chance_failure_kind_counts(state, ["registry", "seed"]) == {
        "connect": 0,
        "http_5xx": 0,
        "nxdomain": 2,
        "timeout": 0,
    }
