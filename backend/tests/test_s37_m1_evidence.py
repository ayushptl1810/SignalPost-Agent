from __future__ import annotations

import json
import sys
import urllib.error
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from norway_company_agent.core.evidence import evidence  # noqa: E402
from norway_company_agent.core.http import FetchResult, fetch_json  # noqa: E402
from norway_company_agent.core.snapshots import SnapshotFetcher  # noqa: E402
from norway_company_agent.registry.batch import terminal_envelope  # noqa: E402
from norway_company_agent.registry.official import fetch_official_modules  # noqa: E402
from norway_company_agent.site_facts import extract_site_facts, parse_activity_html, parse_html_metadata  # noqa: E402
from norway_company_agent.web.crawl_events import error_page_event, extract_page_event  # noqa: E402
from scripts.run.run_competition_batch import _enrich_and_attach_site_facts  # noqa: E402
from scripts.analysis.evidence_hygiene import audit_evidence  # noqa: E402


ORG = "912345678"


def _website_profile(*, description: str = "Example builds software for Norwegian businesses.") -> dict:
    # Real smoke page fixture: arkjv.no exposed "Powered by SmugMug" as page furniture.
    url = "https://example.no/"
    html = f"<html><head><title>Example AS</title><meta name='description' content='{description}'></head><body><h1>Example AS</h1></body></html>"
    metadata = parse_html_metadata(html, url)
    page = {"url": url, "html": html, "content_sha256": "a" * 64, **metadata}
    website = evidence(
        "website",
        "available",
        "company_owned",
        url,
        value={"final_url": url, "pages": [page], **metadata},
        retrieved_at="2026-10-17T00:00:00Z",
        content_sha256="a" * 64,
    )
    return {
        "organisation_number": ORG,
        "name": "Example AS",
        "municipality": "Oslo",
        "industry_label": "Programvareutvikling",
        "raw": {
            "navn": "Example AS",
            "forretningsadresse.kommune": "Oslo",
            "naeringskode1.beskrivelse": "Programvareutvikling",
        },
        "evidence": {"website": website},
    }


def test_empty_http_error_body_has_no_content_hash() -> None:
    # abhinavlenka-style evidence hygiene: an empty 404 body is not content.
    error = urllib.error.HTTPError("https://example.no/missing", 404, "Not found", {}, None)
    error.read = lambda: b""  # type: ignore[method-assign]
    with patch("norway_company_agent.core.http.urllib.request.urlopen", side_effect=error):
        result = fetch_json("https://example.no/missing", attempts=1)
    assert result.status == 404
    assert result.content_sha256 is None


def test_snapshot_empty_error_body_has_no_content_hash() -> None:
    # Evaluator snapshot equivalent of a live empty 404 response.
    fetcher = SnapshotFetcher({"responses": {"https://example.no/missing": {"status": 404, "body": None}}})
    result = fetcher("https://example.no/missing")
    assert result.status == 404
    assert result.content_sha256 is None


def test_crawl_error_events_do_not_hash_empty_bodies() -> None:
    # Scrapy ledger error rows must preserve the distinction between no body and content.
    page = extract_page_event(
        organisation_number=ORG,
        requested_url="https://example.no/missing",
        final_url="https://example.no/missing",
        status_code=404,
        content_type="text/html",
        body=b"",
        page_kind="homepage",
    )
    missing = error_page_event(
        organisation_number=ORG,
        requested_url="https://example.no/blocked",
        page_kind="homepage",
        error="robots.txt disallows this user agent",
    )
    assert page["content_sha256"] is None
    assert missing["content_sha256"] is None


def test_official_module_evidence_uses_the_fetched_endpoint_and_hash() -> None:
    # S29 W2/T7 rule: roles, group, locations and accounts cite the response actually fetched.
    bodies = {
        "roles": {"rollegrupper": []},
        "group": {"parent": None},
        "locations": {"_embedded": {"underenheter": []}},
        "financials": [],
    }

    def fake_fetch(url: str) -> FetchResult:
        module = next(name for name, endpoint in {
            "roles": "/roller",
            "group": "/konsernstruktur/",
            "locations": "/underenheter?",
            "financials": "/regnskapsregisteret/regnskap/",
        }.items() if endpoint in url)
        raw = json.dumps(bodies[module], separators=(",", ":"))
        return FetchResult(
            url=url,
            status=200,
            elapsed_ms=1,
            bytes_received=len(raw),
            body=bodies[module],
            content_sha256="b" * 64,
            retrieved_at="2026-10-17T00:00:00Z",
            raw_body=raw,
        )

    records, _metrics = fetch_official_modules(ORG, {"roles", "group", "locations", "financials"}, fetcher=fake_fetch)
    assert records["roles"]["source_url"].endswith(f"/{ORG}/roller")
    assert records["group"]["source_url"].endswith(f"/{ORG}")
    assert "overordnetEnhet=" + ORG in records["locations"]["source_url"]
    assert records["financials"]["source_url"].endswith(f"/{ORG}")
    assert all(records[field]["content_sha256"] == "b" * 64 for field in bodies)


def test_registry_derived_brief_keeps_registry_source_when_site_disagrees() -> None:
    # Real smoke page: arkjv.no was a company URL paired with an official_registry brief row.
    profile = _website_profile(description="Powered by SmugMug")
    profile["industry_label"] = "Arkitektvirksomhet"
    profile["raw"]["naeringskode1.beskrivelse"] = "Arkitektvirksomhet"
    registry_url = f"https://data.brreg.no/enhetsregisteret/api/enheter/{ORG}"
    profile["evidence"]["registry_live"] = evidence(
        "registry_live",
        "available",
        "official_registry_live",
        registry_url,
        value={"name": "Example AS"},
        retrieved_at="2026-10-17T00:00:00Z",
        content_sha256="c" * 64,
    )
    facts = extract_site_facts(profile)
    assert facts["company_brief"]["source_class"] == "official_registry"
    assert facts["company_brief"]["source_url"] == registry_url


def test_public_brand_omits_smugmug_page_furniture() -> None:
    # Real smoke page: arkjv.no returned the template string "Powered by SmugMug".
    from norway_company_agent.registry.batch import terminal_envelope

    envelope = terminal_envelope(
        _website_profile(description="Powered by SmugMug"),
        run_id="m1-brand",
        modules=["website"],
        started_at="2026-10-17T00:00:00Z",
        completed_at="2026-10-17T00:00:01Z",
    )
    brand = next(claim for claim in envelope["claims"] if claim["field"] == "public_brand")
    assert brand["value"] == {"title": "Example AS"}


def test_unverifiable_available_claim_is_downgraded() -> None:
    # Biswajeet/Jaswanth evidence rule: a claim without a real hash is not publishable.
    profile = {
        "organisation_number": ORG,
        "evidence": {
            "registry": evidence(
                "registry",
                "available",
                "official_registry_live",
                f"https://data.brreg.no/enhetsregisteret/api/enheter/{ORG}",
                value={"name": "Example AS"},
                retrieved_at="2026-10-17T00:00:00Z",
            )
        },
    }
    envelope = terminal_envelope(profile, run_id="m1-verifiability", modules=[], started_at="2026-10-17T00:00:00Z", completed_at="2026-10-17T00:00:01Z")
    identity = next(claim for claim in envelope["claims"] if claim["field"] == "legal_identity")
    assert identity["availability"] == "not_available"
    assert "verif" in str(identity.get("note") or "").casefold()


def test_live_structured_records_do_not_get_synthetic_json_spans() -> None:
    # Jaswanth's span rule: the registry CSV/ruleset and an empty NAV feed are
    # not verbatim page fragments, so they must not receive json.dumps spans.
    profile = {
        "organisation_number": ORG,
        "evidence": {
            "registry": evidence(
                "registry",
                "available",
                "official_registry_bulk",
                "https://data.brreg.no/enhetsregisteret/api/enheter/lastned/csv",
                value={"navn": "Example AS", "organisasjonsnummer": ORG},
                retrieved_at="2026-10-17T00:00:00Z",
                content_sha256="a" * 64,
            ),
            "accounting_obligation": evidence(
                "accounting_obligation",
                "available",
                "official_rule_interpretation",
                "https://www.brreg.no/en/submission-of-annual-accounts/reporting-obligations-to-the-register-of-company-accounts/who-has-an-accounting-obligation/",
                value={"classification": "filing_observed", "reason": "Registry filing observed."},
                retrieved_at="2026-10-17T00:00:00Z",
                content_sha256="b" * 64,
            ),
            "hiring": evidence(
                "hiring",
                "not_found",
                "nav_feed",
                "https://arbeidsplassen.nav.no/stillinger",
                value={"ads": []},
                retrieved_at="2026-10-17T00:00:00Z",
                content_sha256="c" * 64,
            ),
        },
    }
    envelope = terminal_envelope(profile, run_id="m1-spans", modules=[], started_at="2026-10-17T00:00:00Z", completed_at="2026-10-17T00:00:01Z")
    rows = {row["source_class"]: row for row in envelope["evidence"]}
    assert rows["official_registry_bulk"]["claim_span"] == "Example AS"
    assert rows["official_rule_interpretation"]["claim_span"] is None
    assert rows["nav_feed"]["claim_span"] is None


def test_news_span_drops_cms_navigation_pipe_fragment() -> None:
    # Real smoke page pattern: Zaptec's press-room extractor joined its title
    # to navigation; the item title is the verbatim fragment to retain.
    html = """
    <html><body><article>
      <h2><a href="/press-room">Press room</a></h2>
      <p>Press room and media contacts for Zaptec EV | Zaptec | Company</p>
      <time datetime="2026-10-15">15 October 2026</time>
    </article></body></html>
    """
    items = parse_activity_html(html, "https://www.zaptec.com/press-room")
    assert items[0]["claim_span"] == "Press room and media contacts for Zaptec EV"
    assert " | " not in items[0]["claim_span"]


def test_bounded_site_fact_errors_name_failed_sources_without_blaming_website() -> None:
    # S29 budget rule: a failed bounded news/careers probe is an extra-source error,
    # not a failure of the already verified homepage.
    profile = _website_profile()
    facts = {}
    metrics = {
        "extra_errors": [
            {"kind": "activity", "url": "https://example.no/nyheter", "error": "HTTPError"},
            {"kind": "career", "url": "https://example.no/karriere", "error": "robots_blocked"},
        ]
    }
    with patch("scripts.run.run_competition_batch.enrich_site_facts", return_value=(facts, metrics)):
        updated, _run_metrics, _fact_metrics = _enrich_and_attach_site_facts(
            profile,
            request_policy=None,
            timeout=1.0,
            total_budget_seconds=1.0,
            deadline=None,
            requested_modules={"website"},
        )
    errors = updated.get("errors") or []
    assert len(errors) == 1
    assert errors[0]["module"] == "site_facts"
    assert "/nyheter" in errors[0]["detail"]
    assert "/karriere" in errors[0]["detail"]
    assert not any(item.get("module") == "website" for item in errors)


def test_m1_audit_reports_all_six_patterns() -> None:
    # Jaswanth-style span audit fixture: every published claim is source-complete.
    clean = [{
        "organisation_number": ORG,
        "claims": [{
            "field": "legal_identity",
            "availability": "available",
            "evidence_ids": ["ev-clean"],
        }],
        "evidence": [{
            "id": "ev-clean",
            "source_url": "https://data.brreg.no/enhetsregisteret/api/enheter/" + ORG,
            "source_class": "official_registry_live",
            "retrieved_at": "2026-10-17T00:00:00Z",
            "content_sha256": "d" * 64,
            "claim_span": "{\"navn\":\"Example AS\"}",
        }],
    }]
    report = audit_evidence(clean)
    assert report["passed"] is True, report
    assert set(report["hit_counts"]) == {
        "empty_body_hash",
        "roles_wrong_source_url",
        "official_registry_company_url",
        "composed_or_synthetic_span",
        "boilerplate_brand_text",
        "available_unverifiable",
    }
