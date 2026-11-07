from __future__ import annotations

import sys
from copy import deepcopy
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from norway_company_agent.core.evidence import evidence  # noqa: E402
from norway_company_agent.registry.batch import terminal_envelope, to_hybrid_envelope  # noqa: E402


def _menova_profile() -> dict:
    website_url = "https://menova.no/"
    website_value = {
        "final_url": website_url,
        "registered_domain": "menova.no",
        "identity_assessment": {"status": "exact", "confidence": 0.95, "publishable": True},
        "pages": [],
    }
    return {
        "organisation_number": "997000001",
        "name": "MENOVA AS",
        "evidence": {
            "website": evidence(
                "website",
                "available",
                "company_owned",
                website_url,
                value=website_value,
                retrieved_at="2026-11-07T10:00:00Z",
                content_sha256="a" * 64,
            ),
        },
    }


def test_s52c_c5_menova_withheld_claim_demotes_profile_and_keeps_diagnostic_value() -> None:
    profile = _menova_profile()
    original_value = deepcopy(profile["evidence"]["website"]["value"])

    envelope = terminal_envelope(
        profile,
        run_id="s52c-c5-menova",
        modules=["website"],
        started_at="2026-11-07T10:00:00Z",
        completed_at="2026-11-07T10:01:00Z",
    )

    claim = next(item for item in envelope["claims"] if item["field"] == "official_website")
    website = envelope["profile"]["evidence"]["website"]

    assert claim["availability"] == "not_available"
    assert "missing verbatim claim span" in claim["note"]
    assert website["status"] == "not_available"
    assert website["value"] is None
    assert website["withheld_value"] == original_value
    assert website["note"] == claim["note"]

    hybrid_website = to_hybrid_envelope(envelope)["profile"]["evidence"]["website"]
    assert hybrid_website["status"] == "not_available"
    assert hybrid_website["value"]["final_url"] == original_value["final_url"]
    assert hybrid_website["value"]["registered_domain"] == original_value["registered_domain"]


def test_s52c_c5_menova_profile_and_claim_availability_agree() -> None:
    envelope = to_hybrid_envelope(
        terminal_envelope(
            _menova_profile(),
            run_id="s52c-c5-invariant",
            modules=["website"],
            started_at="2026-11-07T10:00:00Z",
            completed_at="2026-11-07T10:01:00Z",
        )
    )
    website = envelope["profile"]["evidence"]["website"]
    claims = [item for item in envelope["claims"] if item["field"] == "official_website"]

    assert claims
    assert {item["availability"] for item in claims} == {"not_available"}
    assert website["status"] == "not_available"


def test_s52c_c5_alignment_kill_switch_preserves_diagnostic_profile(monkeypatch) -> None:
    monkeypatch.setenv("SIGNALPOST_PROFILE_CLAIM_ALIGNMENT", "0")
    envelope = terminal_envelope(
        _menova_profile(),
        run_id="s52c-c5-switch",
        modules=["website"],
        started_at="2026-11-07T10:00:00Z",
        completed_at="2026-11-07T10:01:00Z",
    )

    claim = next(item for item in envelope["claims"] if item["field"] == "official_website")
    website = envelope["profile"]["evidence"]["website"]
    assert claim["availability"] == "not_available"
    assert website["status"] == "available"
    assert website["value"]["registered_domain"] == "menova.no"
