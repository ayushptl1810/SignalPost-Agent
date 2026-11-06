from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from norway_company_agent.core.evidence import evidence
from norway_company_agent.registry.batch import STARTER_MODULES, terminal_envelope, to_hybrid_envelope, to_starter_envelope
from scripts.analysis import contract_check
from scripts.analysis.starter_shape_check import check_rows
from scripts.run import run_competition_batch as batch


# Fixture provenance: ZRF's reported hybrid-envelope idea and the
# thepros2014/signalpost-company-agent source-snapshot contract are design
# references only; all values below are synthetic live-page-shaped evidence.


def _profile() -> dict:
    digest = "a" * 64
    website_url = "https://hybrid.example/"
    website_value = {
        "requested_url": website_url,
        "final_url": website_url,
        "registered_domain": "hybrid.example",
        "title": "Hybrid Example",
        "description": "A verified company site",
        "main_text_excerpt": "Hybrid Example AS",
        "identity_text_excerpt": "Hybrid Example AS",
        "social_links": [{"platform": "linkedin", "url": "https://www.linkedin.com/company/hybrid-example"}],
        "structured_organisations": [],
        "links": [{"url": "https://www.linkedin.com/company/hybrid-example", "text": "LinkedIn"}],
        "content_sha256": digest,
        "pages": [],
        "crawl_errors": [],
        "identity_assessment": {"publishable": True},
        "discovered_social_links": [],
        "social_link_assessments": [],
    }
    registry_value = {
        "organisation_number": "999999999",
        "name": "HYBRID EXAMPLE AS",
        "legal_form": "AS",
        "employees": 7,
        "bankrupt": False,
        "liquidating": False,
        "industry": {"kode": "62.010", "beskrivelse": "Programmeringstjenester"},
    }
    financial_records = [
        {
            "record_id": 2,
            "account_type": "SELSKAP",
            "period": {"fraDato": "2025-01-01", "tilDato": "2025-12-31"},
            "revenue": 1250,
            "assets": 2200,
        },
        {
            "record_id": 1,
            "account_type": "SELSKAP",
            "period": {"fraDato": "2024-01-01", "tilDato": "2024-12-31"},
            "revenue": 1000,
            "assets": 1900,
        },
    ]
    roles_value = {"roles": [{"name": "Ada Example", "role_code": "DAGL", "role": "Daglig leder"}, {"name": "Ada Example", "role_code": "LEDE", "role": "Styrets leder"}]}
    locations_value = {"locations": [{"organisation_number": "999999991", "name": "Hybrid branch"}]}
    return {
        "organisation_number": "999999999",
        "name": "HYBRID EXAMPLE AS",
        "legal_form": "AS",
        "employees": 7,
        "bankrupt": False,
        "liquidating": False,
        "industry_code": "62.010",
        "industry_label": "Programmeringstjenester",
        "website": website_url,
        "latest_submitted_accounts": {"year": 2025},
        "evidence": {
            "registry": evidence("registry", "available", "official_registry_bulk", "https://registry.example/bulk", value={"name": "HYBRID EXAMPLE AS"}, content_sha256=digest, retrieved_at="2026-10-17T00:00:00Z"),
            "accounting_obligation": {**evidence("accounting_obligation", "available", "official_rule_interpretation", "https://registry.example/rules", value={"classification": "filing_observed"}, content_sha256=digest, retrieved_at="2026-10-17T00:00:00Z"), "claim_span": "filing observed"},
            "registry_live": {**evidence("registry_live", "available", "official_registry_live", "https://registry.example/999999999", value=registry_value, content_sha256=digest, retrieved_at="2026-10-17T00:00:00Z"), "claim_span": "HYBRID EXAMPLE AS"},
            "financials": evidence("financials", "available", "official_annual_accounts", "https://registry.example/accounts/999999999", value={"records": financial_records}, content_sha256=digest, retrieved_at="2026-10-17T00:00:00Z"),
            "roles": {**evidence("roles", "available", "official_roles", "https://registry.example/999999999/roller", value=roles_value, content_sha256=digest, retrieved_at="2026-10-17T00:00:00Z"), "claim_span": "Ada Example"},
            "group": evidence("group", "not_found", "official_group_structure", "https://registry.example/group/999999999", note="HTTP 404", retrieved_at="2026-10-17T00:00:00Z"),
            "locations": {**evidence("locations", "available", "official_subunits", "https://registry.example/subunits/999999999", value=locations_value, content_sha256=digest, retrieved_at="2026-10-17T00:00:00Z"), "claim_span": "Hybrid branch"},
            "website": {**evidence("website", "available", "company_owned", website_url, value=website_value, content_sha256=digest, retrieved_at="2026-10-17T00:00:00Z"), "claim_span": "Hybrid Example"},
            "public_activity": evidence("public_activity", "available", "company_owned", website_url, value={"items": [{"title": "Hybrid launch", "published_at": "2026-10-16", "url": "https://hybrid.example/news/launch", "claim_span": "Hybrid launch"}]}, content_sha256=digest, retrieved_at="2026-10-17T00:00:00Z"),
            "hiring": evidence("hiring", "available", "nav_feed", "https://nav.example/feed", value={"careers_page_url": "https://hybrid.example/careers", "postings": [{"title": "Engineer", "url": "https://hybrid.example/careers/engineer", "claim_span": "Engineer"}]}, content_sha256=digest, retrieved_at="2026-10-17T00:00:00Z"),
            "company_brief": evidence("company_brief", "available", "company_owned", website_url, value={"summary": "A verified company site", "parts": [{"text": "A verified company site", "claim_span": "A verified company site", "source_class": "company_owned", "source_url": website_url}]}, content_sha256=digest, retrieved_at="2026-10-17T00:00:00Z"),
        },
        "run_metrics": {"requests": 10, "bytes": 1000, "elapsed_ms": 100},
    }


def _rich() -> dict:
    return terminal_envelope(
        _profile(),
        run_id="m6-test",
        modules=STARTER_MODULES,
        started_at="2026-10-17T00:00:00Z",
        completed_at="2026-10-17T00:01:00Z",
    )


def test_hybrid_keeps_starter_core_and_passes_both_checkers() -> None:
    rich = _rich()
    hybrid = to_hybrid_envelope(rich)
    starter = to_starter_envelope(rich)
    shape = json.loads((batch.ROOT / "tests/fixtures/starter_shape.json").read_text(encoding="utf-8"))

    assert {key: hybrid[key] for key in starter} == starter
    assert set(hybrid) == {
        "run_id", "organisation_number", "state", "started_at", "completed_at", "modules", "profile",
        "run", "claims", "evidence", "source_snapshots", "errors", "changes", "availability", "legal_name", "operations", "synthesis",
    }
    assert check_rows([hybrid], shape) == []
    report = contract_check.check_contract([hybrid], 1)
    assert report["passed"], report
    assert hybrid["legal_name"] == "HYBRID EXAMPLE AS"
    assert hybrid["source_snapshots"]


def test_hybrid_claims_are_atomic_deduplicated_and_null_consistent() -> None:
    hybrid = to_hybrid_envelope(_rich())
    claims = hybrid["claims"]

    fields = {claim["field"] for claim in claims}
    assert {"legal_name", "legal_form", "industry_code", "registered_employees", "bankrupt", "financial_figure", "role", "registered_workplace", "social_profile", "hiring_signal", "dated_news"} <= fields
    roles = [claim for claim in claims if claim["field"] == "role" and claim["availability"] == "available"]
    assert len(roles) == 2
    assert len({(claim["value_details"]["role_code"], claim["value_details"]["name"].casefold()) for claim in roles}) == 2
    workplaces = [claim for claim in claims if claim["field"] == "registered_workplace" and claim["availability"] == "available"]
    assert len({claim["value_details"]["organisation_number"] for claim in workplaces}) == 1
    assert all((claim["value"] is None) == (claim["availability"] != "available") for claim in claims)
    assert all("effective_at" in row for row in hybrid["evidence"])


def test_hybrid_is_default_and_starter_remains_an_explicit_rollback(tmp_path) -> None:
    output = tmp_path / "hybrid.jsonl"
    assert batch.resolve_envelope_shape(None, {}) == "hybrid"
    assert batch.resolve_envelope_shape(None, {"SIGNALPOST_ENVELOPE_SHAPE": "starter"}) == "starter"
    assert batch.resolve_envelope_shape("hybrid", {}) == "hybrid"
    assert batch.write_envelope_outputs(output, [_rich()], batch.resolve_envelope_shape(None, {})) is None
    assert not (tmp_path / "hybrid.full.jsonl").exists()
    written = json.loads(output.read_text(encoding="utf-8").splitlines()[0])
    assert written["claims"]
    assert set(written["profile"]["evidence"]) == set(STARTER_MODULES) | {"social_profile", "dated_news", "hiring"}

    starter_output = tmp_path / "starter.jsonl"
    assert batch.write_envelope_outputs(starter_output, [_rich()], "starter") == tmp_path / "starter.full.jsonl"
    assert "claims" not in json.loads(starter_output.read_text(encoding="utf-8").splitlines()[0])


def test_hybrid_keeps_ambiguous_values_and_scored_claims_are_strings() -> None:
    profile = _profile()
    profile["latest_submitted_accounts"] = {"year": 2026}
    rich = terminal_envelope(
        profile,
        run_id="m6-ambiguous",
        modules=STARTER_MODULES,
        started_at="2026-10-17T00:00:00Z",
        completed_at="2026-10-17T00:01:00Z",
    )
    hybrid = to_hybrid_envelope(rich)

    latest = next(item for item in hybrid["claims"] if item["field"] == "latest_annual_accounts")
    assert latest["availability"] == "ambiguous"
    assert latest["value"]
    for claim in hybrid["claims"]:
        if claim["availability"] == "available" and claim["field"] in {"official_website", "social_profile", "dated_news", "hiring_signal"}:
            assert isinstance(claim["value"], str)


def test_hybrid_adds_snapshot_path_for_archived_evidence() -> None:
    rich = _rich()
    row = next(item for item in rich["evidence"] if item["source_url"] == "https://hybrid.example/")
    archive_path = "out/evidence/" + ("a" * 64) + ".bin"
    row["archive_path"] = archive_path
    hybrid = to_hybrid_envelope(rich)
    published = next(item for item in hybrid["evidence"] if item["source_url"] == row["source_url"])
    assert published["snapshot_path"] == ("a" * 64) + ".bin"


def test_hybrid_shape_passes_starter_checker_with_both_quote_switches() -> None:
    shape = json.loads((batch.ROOT / "tests/fixtures/starter_shape.json").read_text(encoding="utf-8"))
    for setting in ("0", "1"):
        with patch.dict(os.environ, {"SIGNALPOST_PRIMARY_QUOTES": setting}, clear=False):
            hybrid = to_hybrid_envelope(_rich())
            assert check_rows([hybrid], shape) == []
