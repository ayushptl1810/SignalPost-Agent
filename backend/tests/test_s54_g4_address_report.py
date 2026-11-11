from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from norway_company_agent.web import first_party  # noqa: E402
from scripts.analysis import report_g4_address_tiebreak as report  # noqa: E402


def _candidate(*, text: str = "") -> dict:
    return {
        "source": "name_derived_no",
        "domain": "cementen.no",
        "requested_url": "https://cementen.no/",
        "final_url": "https://cementen.no/",
        "page_title": "Cementen",
        "identity": {"status": "related_or_uncertain", "score": 0.3, "publishable": False, "page_organisation_numbers": []},
        "first_party": {
            "publishable": False,
            "status": "insufficient_evidence",
            "signals": {"identity_verified": False, "delegated_contact": False},
        },
        "g4": {
            "publishable": False,
            "rule": None,
            "g4_signals": {"unique_name_proof": {"reason": "name_key_not_unique"}},
            "evidence_span": text,
        },
        "final_publish_gate": {"publishable": False},
    }


def _record(candidate: dict) -> dict:
    return {
        "organisation_number": "985911487",
        "name": "CEMENTEN AS",
        "raw": {
            "forretningsadresse.adresse": "Strandkaien 24",
            "forretningsadresse.postnummer": "4005",
            "forretningsadresse.poststed": "Stavanger",
        },
        "discovery": {"state": "not_available", "candidates": [candidate]},
    }


def test_report_lists_stored_address_tiebreak_publication(tmp_path: Path) -> None:
    text = "G4 legal name, registered address and postcode: Cementen Adresse Strandkaien 24 4005 Stavanger"
    path = tmp_path / "profiles.jsonl"
    path.write_text(json.dumps(_record(_candidate(text=text))) + "\n", encoding="utf-8")
    peers = [
        {"organisation_number": "985911487", "street": "Strandkaien 24", "postcode": "4005"},
        {"organisation_number": "999000001", "street": "Sjøgata 1", "postcode": "4006"},
    ]
    with patch.object(first_party, "registry_name_key_count", return_value=2), patch.object(first_party, "registry_name_key_addresses", return_value=peers), patch.object(first_party, "domain_owner_guard", return_value={"blocked": False, "owners": [], "other_owners": []}):
        result = report.build_report(path)
    assert result["summary"]["new_task_1"] == 1
    assert result["summary"]["new_task_2"] == 0
    assert result["rows"] == [{
        "organisation_number": "985911487",
        "name": "CEMENTEN AS",
        "domain": "cementen.no",
        "source": "name_derived_no",
        "task": 1,
        "rule": "g4_address_tiebreak",
        "matched_postcode": "4005",
        "matched_street": "Strandkaien 24",
        "evidence_source": "stored",
    }]


def test_report_refetch_is_bounded_to_home_plus_two_secondary_pages(tmp_path: Path) -> None:
    path = tmp_path / "profiles.jsonl"
    path.write_text(json.dumps(_record(_candidate())) + "\n", encoding="utf-8")
    calls: list[dict] = []

    def fake_fetch(url: str, **kwargs: object):
        calls.append(kwargs)
        return {
            "status": "available",
            "source_url": url,
            "value": {
                "requested_url": url,
                "final_url": url,
                "title": "Cementen",
                "main_text_excerpt": "Cementen Adresse Strandkaien 24 4005 Stavanger",
                "identity_assessment": {"status": "related_or_uncertain", "score": 0.3, "publishable": False, "page_organisation_numbers": []},
                "pages": [],
            },
        }, {"requests": 1}

    peers = [{"organisation_number": "985911487", "street": "Strandkaien 24", "postcode": "4005"}]
    with patch.object(first_party, "registry_name_key_count", return_value=2), patch.object(first_party, "registry_name_key_addresses", return_value=peers), patch.object(first_party, "domain_owner_guard", return_value={"blocked": False, "owners": [], "other_owners": []}):
        result = report.build_report(path, refetch=True, fetcher=fake_fetch)
    assert result["summary"]["refetched_candidates"] == 1
    assert result["rows"][0]["evidence_source"] == "refetch"
    assert calls[0]["max_secondary_pages"] == 2
