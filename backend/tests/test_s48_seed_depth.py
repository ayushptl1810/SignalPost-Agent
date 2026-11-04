from __future__ import annotations

import contextlib
import copy
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from norway_company_agent.discovery import candidate_domains, process_record  # noqa: E402
from norway_company_agent.registry.contract import build_contract_sections  # noqa: E402
from norway_company_agent.web import website as website_module  # noqa: E402


ORG = "929872827"


def _record(*, org: str = ORG, name: str = "Najoda AS", registry_url: str = "", seed_url: str = "https://najoda.no/") -> dict:
    external = []
    if seed_url:
        external.append({"url": seed_url, "source": "candidate_seed_file", "seed_sources": ["crawl_orgnr"]})
    return {
        "organisation_number": org,
        "name": name,
        "website": registry_url,
        "municipality": "Oslo",
        "raw": {
            "hjemmeside": registry_url,
            "forretningsadresse.adresse": "Main Street 1",
            "forretningsadresse.postnummer": "0123",
            "forretningsadresse.poststed": "Oslo",
            "epostadresse": "",
        },
        "evidence": {},
        "_external_website_candidates": external,
    }


def _page(url: str, text: str) -> dict:
    return {
        "url": url,
        "title": text,
        "main_text_excerpt": text,
        "identity_text_excerpt": text,
    }


def _site(url: str, *, org: str, secondary_org: str | None = None, contact_details: bool = True) -> dict:
    homepage = (
        "Najoda AS tilbyr prosjektarbeid, rådgivning og drift for kunder i hele Norge. "
        "Kontakt oss for mer informasjon om tjenestene våre og åpningstidene våre."
    )
    pages = []
    if secondary_org is not None:
        contact = f"Kontakt Najoda AS Org.nr {secondary_org}"
    else:
        contact = f"Kontakt Najoda AS Org.nr {org}"
    if contact_details:
        contact += " Main Street 1 0123 Oslo post@najoda.no"
    pages.append(_page("https://najoda.no/kontakt", contact))
    return {
        "status": "available",
        "source_url": url,
        "retrieved_at": "2026-11-04T00:00:00Z",
        "content_sha256": "c" * 64,
        "quote": {"exact": "Najoda AS tilbyr prosjektarbeid, rådgivning og drift for kunder i hele Norge."},
        "value": {
            "final_url": url,
            "title": "Najoda AS",
            "main_text_excerpt": homepage,
            "identity_text_excerpt": "Najoda AS",
            "pages": pages,
        },
    }


def _resolved(record: dict) -> dict[str, dict[str, bool]]:
    return {item["domain"]: {"resolved": True} for item in candidate_domains(record)}


def _published_url(result: dict) -> str | None:
    evidence = (result.get("website") or {}).get("evidence") or {}
    value = evidence.get("value") or {}
    return value.get("final_url") or evidence.get("source_url")


def test_seed_duplicate_of_name_domain_gets_seed_depth_and_publishes_contact_proof() -> None:
    record = _record()
    calls: list[tuple[str, int]] = []

    def fetcher(url: str, **kwargs: object):
        secondary_pages = int(kwargs.get("max_secondary_pages") or 0)
        calls.append((url, secondary_pages))
        if "najoda.no" in url:
            return _site(url, org=ORG, contact_details=False) if secondary_pages == 1 else {
                "status": "available",
                "source_url": url,
                "retrieved_at": "2026-11-04T00:00:00Z",
                "content_sha256": "c" * 64,
                "value": {"final_url": url, "title": "Najoda AS", "main_text_excerpt": "Najoda AS", "identity_text_excerpt": "Najoda AS", "pages": []},
            }, {"requests": 2 if secondary_pages == 1 else 1, "bytes": 100}
        return {"status": "failed", "source_url": url}, {"requests": 1, "bytes": 0, "failure_kind": "connect"}

    candidates = candidate_domains(record)
    name = next(item for item in candidates if item["domain"] == "najoda.no" and item["source"] == "name_derived_no")
    seed = next(item for item in candidates if item["domain"] == "najoda.no" and item["source"] == "candidate_seed_file")
    assert name["source"] == "name_derived_no"
    assert seed["seed_sources"] == ["crawl_orgnr"]
    assert candidates[-1]["domain"] == "najoda.no"

    result = process_record(record, gate="g4", resolved_domains=_resolved(record), fetcher=fetcher)

    assert _published_url(result) == "https://najoda.no/"
    evidence = result["website"]["evidence"]
    assert evidence["source_url"] == "https://najoda.no/"
    assert evidence["retrieved_at"] == "2026-11-04T00:00:00Z"
    assert evidence["content_sha256"] == "c" * 64
    assert evidence["quote"]["exact"].startswith("Najoda AS tilbyr")
    assert result["metrics"]["seeds_published"] == 1
    assert ("https://najoda.no/", 1) in calls

def test_najoda_single_page_budget_prefers_contact_over_about() -> None:
    homepage = b"<html><head><title>Najoda AS</title></head><body><a href='/om-oss'>Om oss</a><a href='/kontakt'>Kontakt</a></body></html>"
    calls: list[str] = []

    class Response:
        headers = {"content-type": "text/html"}

        def geturl(self) -> str:
            return "https://najoda.no/"

    @contextlib.contextmanager
    def open_response(*_args: object, **_kwargs: object):
        yield Response()

    def secondary_page(url: str, **_kwargs: object):
        calls.append(url)
        text = "Kontakt Najoda AS Org.nr 929872827" if url.endswith("/kontakt") else "Om oss Najoda AS"
        return _page(url, text), [], 2, 100, 1, None

    with (
        patch.object(website_module, "assert_public_url"),
        patch.object(website_module, "_robots_policy", return_value=(True, [])),
        patch.object(website_module, "_open_response", open_response),
        patch.object(website_module, "_read_response", return_value=homepage),
        patch.object(website_module, "_discover_sitemap_pages", return_value=([], 0, 0, [], [])),
        patch.object(website_module, "_fetch_secondary_page", side_effect=secondary_page),
    ):
        website_module._fetch_website_once("https://najoda.no/", max_secondary_pages=1)
        assert calls == ["https://najoda.no/kontakt"]
        calls.clear()
        with patch.dict(os.environ, {"SIGNALPOST_SECONDARY_PAGE_PRIORITY": "0"}, clear=False):
            website_module._fetch_website_once("https://najoda.no/", max_secondary_pages=1)

    assert calls == ["https://najoda.no/om-oss"]


def test_registry_winner_keeps_seed_unfetched_and_publication_is_unchanged() -> None:
    seeded = _record(registry_url="https://registry.no/")
    baseline = copy.deepcopy(seeded)
    baseline["_external_website_candidates"] = []
    calls: list[str] = []

    def fetcher(url: str, **kwargs: object):
        calls.append(url)
        if "registry.no" in url:
            return _site(url, org=ORG), {"requests": 1, "bytes": 100}
        return {"status": "failed", "source_url": url}, {"requests": 1, "bytes": 0, "failure_kind": "connect"}

    seeded_result = process_record(seeded, gate="g3", resolved_domains=_resolved(seeded), fetcher=fetcher)
    seeded_calls = list(calls)
    baseline_result = process_record(baseline, gate="g3", resolved_domains=_resolved(baseline), fetcher=fetcher)

    assert seeded_result["claims"] == baseline_result["claims"]
    assert seeded_result["states"] == baseline_result["states"]
    assert seeded_result["website"] == baseline_result["website"]
    seed_candidates = [item for item in seeded_result["candidates"] if item["source"] == "candidate_seed_file"]
    assert seed_candidates and all(not item.get("fetch_attempted") for item in seed_candidates)
    assert seeded_result["metrics"]["seeds_skipped_other_source_won"] == 1


def test_seed_secondary_page_with_different_org_number_is_rejected() -> None:
    record = _record()

    def fetcher(url: str, **kwargs: object):
        if "najoda.no" in url:
            return _site(url, org=ORG, secondary_org="999999999"), {"requests": 2, "bytes": 100}
        return {"status": "failed", "source_url": url}, {"requests": 1, "bytes": 0, "failure_kind": "connect"}

    result = process_record(record, gate="g3", resolved_domains=_resolved(record), fetcher=fetcher)

    assert _published_url(result) is None
    candidate = next(item for item in result["candidates"] if item["source"] == "candidate_seed_file")
    assert candidate["identity"]["contradicted"] is True
    assert "999999999" in candidate["identity"]["contradicting_organisation_numbers"]
    assert result["metrics"]["seeds_published"] == 0


def test_secondary_page_claim_span_is_preserved_when_homepage_has_no_text() -> None:
    homepage = b"<html><head></head><body><a href='/kontakt'></a></body></html>"
    secondary = {
        "url": "https://menova.no/kontakt",
        "title": "Kontakt MENOVA",
        "main_text_excerpt": "MENOVA AS Org.nr 965102671",
        "identity_text_excerpt": "MENOVA AS Org.nr 965102671",
        "content_sha256": "d" * 64,
        "text_sha256": "e" * 64,
    }

    class Response:
        headers = {"content-type": "text/html"}

        def geturl(self) -> str:
            return "https://menova.no/"

    @contextlib.contextmanager
    def open_response(*_args: object, **_kwargs: object):
        yield Response()

    with (
        patch.object(website_module, "assert_public_url"),
        patch.object(website_module, "_robots_policy", return_value=(True, [])),
        patch.object(website_module, "_open_response", open_response),
        patch.object(website_module, "_read_response", return_value=homepage),
        patch.object(website_module, "_discover_sitemap_pages", return_value=([], 0, 0, [], [])),
        patch.object(website_module, "_fetch_secondary_page", return_value=(secondary, [], 2, 100, 1, None)),
    ):
        result, _metrics = website_module._fetch_website_once("https://menova.no/", max_secondary_pages=1)
        with patch.dict(os.environ, {"SIGNALPOST_SECONDARY_PAGE_QUOTES": "0"}, clear=False):
            disabled, _disabled_metrics = website_module._fetch_website_once("https://menova.no/", max_secondary_pages=1)

    assert result["quote"]["exact"] == "MENOVA AS Org.nr 965102671"
    assert result["claim_span"] == result["quote"]["exact"]
    assert disabled["quote"] is None
    contract = build_contract_sections(
        {"organisation_number": "965102671", "name": "MENOVA AS", "evidence": {"website": result}},
        run_id="s48-menova",
        started_at="2026-11-04T00:00:00Z",
        completed_at="2026-11-04T00:00:01Z",
    )
    website_claim = next(item for item in contract["claims"] if item["field"] == "official_website")
    assert website_claim["availability"] == "available"


def test_oversized_homepage_stays_blocked_by_the_existing_byte_cap() -> None:
    class Response:
        headers = {"content-type": "text/html"}

        def geturl(self) -> str:
            return "https://fotballbilletter.no/"

    @contextlib.contextmanager
    def open_response(*_args: object, **_kwargs: object):
        yield Response()

    with (
        patch.object(website_module, "assert_public_url"),
        patch.object(website_module, "_robots_policy", return_value=(True, [])),
        patch.object(website_module, "_open_response", open_response),
        patch.object(website_module, "_read_response", return_value=b"x" * (2_000_001)),
    ):
        result, metrics = website_module._fetch_website_once("https://fotballbilletter.no/")

    assert result["status"] == "blocked"
    assert result["note"] == "Homepage exceeds byte limit"
    assert metrics["bytes"] == 2_000_001

