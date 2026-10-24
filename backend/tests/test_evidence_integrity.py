from __future__ import annotations

import hashlib
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from norway_company_agent.core.evidence_archive import archive_bytes, quote_for  # noqa: E402
from norway_company_agent.registry.batch import validate_envelopes  # noqa: E402
from scripts.analysis import contract_check  # noqa: E402
from scripts.analysis.evidence_integrity import audit_rows  # noqa: E402


def test_archive_quote_hash_and_offset_contract(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("SIGNALPOST_EVIDENCE_DIR", str(tmp_path))
    raw = b'{"name":"Example AS","employees":12}'
    archived = archive_bytes(raw)
    quote = quote_for('"name":"Example AS"', raw.decode(), json_pointer="/name")
    assert quote
    rows = [{
        "claims": [{"field": "legal_identity", "availability": "available", "evidence_ids": ["ev-1"]}],
        "evidence": [{
            "id": "ev-1",
            "source_url": "https://data.brreg.no/example",
            "retrieved_at": "2026-10-23T00:00:00Z",
            "content_sha256": hashlib.sha256(raw).hexdigest(),
            "archive_path": archived["archive_path"],
            "quote": quote,
        }],
    }]
    assert audit_rows(rows, tmp_path)["passed"]


def test_integrity_rejects_non_available_values_and_bad_quotes(tmp_path: Path) -> None:
    rows = [{
        "claims": [{"field": "hiring_signal", "availability": "not_available", "value": {}, "evidence_ids": []}],
        "evidence": [],
    }]
    report = audit_rows(rows, tmp_path)
    assert not report["passed"]
    assert report["failures"][0]["kind"] == "non_available_value_or_reference"


def test_integrity_allows_ambiguous_claims_to_retain_their_value(tmp_path: Path) -> None:
    rows = [{
        "claims": [{
            "field": "latest_annual_accounts",
            "availability": "ambiguous",
            "value": {"period": {"tilDato": "2025-12-31"}},
            "evidence_ids": [],
            "note": "Registry lists a newer filing than the retained copy.",
        }],
        "evidence": [],
    }]

    assert audit_rows(rows, tmp_path)["passed"]


def test_runtime_contract_accepts_stale_registry_ambiguous_claim() -> None:
    value = {"period": {"tilDato": "2024-12-31"}, "revenue": 150.0}
    note = "Registry lists a 2025 filing that was not retrieved."
    envelope = {
        "run_id": "s43-ambiguous",
        "organisation_number": "917364907",
        "state": "complete",
        "run": {
            "run_id": "s43-ambiguous",
            "started_at": "2026-10-23T00:00:00Z",
            "completed_at": "2026-10-23T00:00:01Z",
            "terminal_status": "complete",
        },
        "claims": [{
            "field": "latest_annual_accounts",
            "availability": "ambiguous",
            "stale_vs_registry": True,
            "value": value,
            "note": note,
            "evidence_ids": ["ev-accounts"],
        }],
        "evidence": [{
            "id": "ev-accounts",
            "source_url": "https://data.brreg.no/regnskapsregisteret/regnskap/917364907",
            "source_class": "official_annual_accounts",
            "retrieved_at": "2026-10-23T00:00:00Z",
            "content_sha256": "a" * 64,
            "claim_span": "2024-12-31",
        }],
        "errors": [],
        "operations": {"requests": 1, "runtime_ms": 1, "third_party_cost_usd": 0.0},
    }

    validation = validate_envelopes([envelope], 1)
    assert validation["passed"], validation
    assert envelope["claims"][0]["value"] == value
    assert envelope["claims"][0]["note"] == note

    checked = contract_check.check_contract([envelope], 1)
    assert checked["passed"], checked
