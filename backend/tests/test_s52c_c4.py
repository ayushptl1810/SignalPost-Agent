from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from norway_company_agent.core.evidence import evidence  # noqa: E402
from norway_company_agent.registry.batch import terminal_envelope, to_hybrid_envelope, to_starter_envelope  # noqa: E402
from scripts.analysis.receipt_check import check_receipts  # noqa: E402
from scripts.run.run_competition_batch import stream_output_snapshot  # noqa: E402


def _kitech_profile_without_verified_social() -> dict:
    website_url = "https://www.kitech.no/"
    return {
        "organisation_number": "983850456",
        "name": "KITECH AS",
        "evidence": {
            "website": evidence(
                "website",
                "available",
                "company_owned",
                website_url,
                value={
                    "final_url": website_url,
                    "registered_domain": "kitech.no",
                    "title": "KITECH AS",
                    "social_links": [],
                    "discovered_social_links": [],
                    "pages": [],
                },
                retrieved_at="2026-11-06T10:00:00Z",
                content_sha256="a" * 64,
            ),
        },
    }


def test_s52c_c4_kitech_social_family_is_not_available_without_verified_profiles() -> None:
    rich = terminal_envelope(
        _kitech_profile_without_verified_social(),
        run_id="s52c-c4-kitech",
        modules=["website"],
        started_at="2026-11-06T10:00:00Z",
        completed_at="2026-11-06T10:01:00Z",
    )

    starter = to_starter_envelope(rich)
    social = starter["profile"]["evidence"]["social_profile"]

    assert social["status"] == "not_available"
    assert social["value"] is None
    assert social["note"] == "No company-owned social profile was verified."


def test_s52c_c4_root_fixture_is_deterministic() -> None:
    first = to_starter_envelope(
        terminal_envelope(
            _kitech_profile_without_verified_social(),
            run_id="s52c-c4-kitech",
            modules=["website"],
            started_at="2026-11-06T10:00:00Z",
            completed_at="2026-11-06T10:01:00Z",
        )
    )
    second = to_starter_envelope(
        terminal_envelope(
            _kitech_profile_without_verified_social(),
            run_id="s52c-c4-kitech",
            modules=["website"],
            started_at="2026-11-06T10:00:00Z",
            completed_at="2026-11-06T10:01:00Z",
        )
    )

    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)


def test_s52c_c4_available_hiring_family_keeps_extraction_method() -> None:
    profile = _kitech_profile_without_verified_social()
    profile["evidence"]["hiring"] = evidence(
        "hiring",
        "available",
        "company_owned",
        "https://www.kitech.no/careers",
        value={
            "careers_page_url": "https://www.kitech.no/careers",
            "career_claim_span": "Careers",
            "postings": [],
        },
        retrieved_at="2026-11-06T10:00:00Z",
        content_sha256="b" * 64,
        extraction_method="careers_page_link",
    )

    rich = terminal_envelope(
        profile,
        run_id="s52c-c4-hiring",
        modules=["website", "hiring"],
        started_at="2026-11-06T10:00:00Z",
        completed_at="2026-11-06T10:01:00Z",
    )

    hiring = to_starter_envelope(rich)["profile"]["evidence"]["hiring"]

    assert hiring["status"] == "available"
    assert hiring["extraction_method"] == "careers_page_link"


def _receipt_profile(*, social: bool, hiring: bool) -> dict:
    profile = _kitech_profile_without_verified_social()
    profile["evidence"]["registry_live"] = evidence(
        "registry_live",
        "available",
        "official_registry_live",
        "https://data.brreg.no/enhetsregisteret/api/enheter/983850456",
        value={
            "organisation_number": "983850456",
            "name": "KITECH AS",
            "stiftelsesdato": "2020-01-02",
        },
        retrieved_at="2026-11-06T10:00:00Z",
        content_sha256="d" * 64,
        extraction_method="registry_json",
    )
    profile["evidence"]["public_activity"] = evidence(
        "public_activity",
        "available",
        "company_owned",
        "https://www.kitech.no/news/launch",
        value={
            "items": [
                {
                    "title": "KITECH launches a new service",
                    "published_at": "2026-11-01",
                    "url": "https://www.kitech.no/news/launch",
                    "claim_span": "KITECH launches a new service",
                }
            ]
        },
        retrieved_at="2026-11-06T10:00:00Z",
        content_sha256="c" * 64,
        extraction_method="html_text_span",
    )
    if social:
        profile["evidence"]["website"]["value"]["social_links"] = [
            {"platform": "LinkedIn", "url": "https://www.linkedin.com/company/kitech/"}
        ]
    if hiring:
        profile["evidence"]["hiring"] = evidence(
            "hiring",
            "available",
            "company_owned",
            "https://www.kitech.no/careers",
            value={
                "careers_page_url": "https://www.kitech.no/careers",
                "career_claim_span": "Careers",
                "postings": [],
            },
            retrieved_at="2026-11-06T10:00:00Z",
            content_sha256="b" * 64,
            extraction_method="careers_page_link",
        )
    return profile


def _starter_receipt_fixture(*, social: bool, hiring: bool) -> dict:
    return to_starter_envelope(
        terminal_envelope(
            _receipt_profile(social=social, hiring=hiring),
            run_id=f"s52c-c4-receipt-{social}-{hiring}",
            modules=["website", "hiring"],
            started_at="2026-11-06T10:00:00Z",
            completed_at="2026-11-06T10:01:00Z",
        )
    )


def _rich_receipt_fixture(*, social: bool, hiring: bool) -> dict:
    return terminal_envelope(
        _receipt_profile(social=social, hiring=hiring),
        run_id=f"s52c-c4-rich-{social}-{hiring}",
        modules=["website", "hiring", "public_activity"],
        started_at="2026-11-06T10:00:00Z",
        completed_at="2026-11-06T10:01:00Z",
    )


def test_s52c_c4_receipt_check_passes_with_social_and_hiring_present_or_absent() -> None:
    rows = [
        _starter_receipt_fixture(social=True, hiring=True),
        _starter_receipt_fixture(social=False, hiring=False),
    ]

    result = check_receipts(rows)

    assert result["passed"], result
    assert result["counts"]["extraction_method_required"] >= 1
    assert result["counts"]["extraction_method_required"] == result["counts"]["extraction_method_present"]


def test_s52c_c4_scored_claim_status_matches_profile_family_status() -> None:
    row = to_hybrid_envelope(_rich_receipt_fixture(social=True, hiring=True))
    profile_evidence = row["profile"]["evidence"]
    family_rows = {
        "official_website": profile_evidence["website"],
        "social_profile": profile_evidence["social_profile"],
        "hiring_signal": profile_evidence["hiring"],
        "dated_news": profile_evidence["dated_news"],
        "dated_activity": profile_evidence["registry_live"],
    }

    for field, evidence_row in family_rows.items():
        claims = [claim for claim in row["claims"] if claim.get("field") == field]
        assert claims
        expected = "available" if evidence_row["status"] == "available" else "not_available"
        assert {claim["availability"] for claim in claims} == {expected}


def _stream_guard_fixture(tmp_path: Path, *, enabled: bool) -> tuple[dict, dict]:
    profile = _kitech_profile_without_verified_social()
    profile["evidence"]["hiring"] = evidence(
        "hiring",
        "available",
        "company_owned",
        "https://www.kitech.no/careers",
        value=None,
        retrieved_at="2026-11-06T10:00:00Z",
        content_sha256="b" * 64,
        extraction_method="careers_page_link",
    )
    org = profile["organisation_number"]
    inputs = [{"organisation_number": org}]
    profiles = {org: profile}
    with patch.dict(os.environ, {"SIGNALPOST_EMPTY_AVAILABLE_GUARD": "1" if enabled else "0"}, clear=False):
        _sidecar, validation, _count = stream_output_snapshot(
            tmp_path / "profiles.jsonl",
            tmp_path / "envelopes.jsonl",
            inputs,
            profiles,
            profiles,
            ["website", "hiring"],
            shape="hybrid",
            run_id="s52c-c4-guard",
            started_at="2026-11-06T10:00:00Z",
            completed_at="2026-11-06T10:01:00Z",
        )
    return json.loads((tmp_path / "envelopes.jsonl").read_text(encoding="utf-8").splitlines()[0]), validation


def test_s52c_c4_final_guard_rewrites_empty_available_and_counts_it(tmp_path: Path) -> None:
    row, validation = _stream_guard_fixture(tmp_path, enabled=True)
    hiring = row["profile"]["evidence"]["hiring"]

    assert hiring["status"] == "not_available"
    assert hiring["value"] is None
    assert hiring["note"] == "no_verified_value"
    assert validation["empty_available_guard_rows"] == 1


def test_s52c_c4_final_guard_switch_preserves_legacy_row(tmp_path: Path) -> None:
    row, validation = _stream_guard_fixture(tmp_path, enabled=False)
    hiring = row["profile"]["evidence"]["hiring"]

    assert hiring["status"] == "available"
    assert hiring["value"] is None
    assert validation["empty_available_guard_rows"] == 0
