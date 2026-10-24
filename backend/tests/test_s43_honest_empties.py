from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from norway_company_agent.core.evidence import evidence
from norway_company_agent.registry.batch import (
    STARTER_MODULES,
    terminal_envelope,
    to_starter_envelope,
    validate_envelopes,
)


def _profile() -> dict:
    registry_url = "https://registry.example/912345678"
    profile = {
        "organisation_number": "912345678",
        "name": "Honest Empty AS",
        "legal_form": "AS",
        "evidence": {},
    }
    for module in STARTER_MODULES:
        status = "available"
        source = "official_registry"
        value: object = {"module": module}
        url = registry_url
        if module == "financials":
            value = {"records": [{"period": {"tilDato": "2025-12-31"}, "revenue": 10}]}
        elif module == "group":
            status, value = "not_found", {"parent": None}
        elif module == "locations":
            status, value = "not_found", {"locations": []}
        elif module == "website":
            status, source, value, url = "blocked", "company_owned", {"pages": [], "crawl_errors": ["robots"]}, "https://honest-empty.example/"
        profile["evidence"][module] = evidence(
            module,
            status,
            source,
            url,
            value=value,
            note="robots.txt disallowed" if status == "blocked" else None,
            retrieved_at="2026-10-23T00:00:00Z",
            content_sha256="a" * 64,
        )
    profile["evidence"]["hiring"] = evidence(
        "hiring",
        "not_found",
        "nav_feed",
        "https://arbeidsplassen.nav.no/stillinger",
        value={"ads": []},
        retrieved_at="2026-10-23T00:00:00Z",
        content_sha256="b" * 64,
    )
    return profile


def test_non_available_claims_and_primary_evidence_are_empty_and_unreferenced() -> None:
    envelope = terminal_envelope(
        _profile(),
        run_id="s43-empty-fixture",
        modules=STARTER_MODULES,
        started_at="2026-10-23T00:00:00Z",
        completed_at="2026-10-23T00:00:01Z",
    )

    for claim in envelope["claims"]:
        if claim["availability"] != "available":
            assert claim["value"] is None, claim
            assert claim["evidence_ids"] == [], claim

    for record in envelope["profile"]["evidence"].values():
        if record["status"] != "available":
            assert record["value"] is None, record

    assert envelope["modules"]["group"]["state"] == "not_found"
    assert envelope["modules"]["group"]["availability"] == "not_available"
    assert envelope["modules"]["group"]["detail_state"] == "not_found"
    assert envelope["modules"]["website"]["availability"] == "blocked"
    assert envelope["modules"]["website"]["detail_state"] == "blocked_robots"

    validation = validate_envelopes([envelope], 1)
    assert validation["passed"], validation

    starter = to_starter_envelope(envelope)
    assert starter["profile"]["evidence"]["group"]["value"] is None
    assert starter["profile"]["evidence"]["website"]["value"] is None
