from __future__ import annotations

import hashlib
from pathlib import Path

from scripts.analysis.public_citation_check import check_rows


def _row(snapshot_dir: Path, *, value: object = "https://example.no", snapshot_path: str = "body.bin", **evidence_overrides: object) -> dict:
    body = b"Company evidence body"
    digest = hashlib.sha256(body).hexdigest()
    (snapshot_dir / "body.bin").write_bytes(body)
    evidence = {
        "id": "e1",
        "source_url": "https://example.no/about",
        "source_class": "company_owned",
        "retrieved_at": "2026-10-25T00:00:00Z",
        "content_sha256": digest,
        "claim_span": "Company evidence",
        "snapshot_path": snapshot_path,
    }
    evidence.update(evidence_overrides)
    return {
        "organisation_number": "123456789",
        "claims": [{"field": "official_website", "value": value, "availability": "available", "evidence_ids": ["e1"]}],
        "evidence": [evidence],
    }


def test_public_citation_check_accepts_a_valid_row(tmp_path: Path) -> None:
    report = check_rows([_row(tmp_path)], tmp_path)

    assert report == {
        "validator": "signalpost_public_citation_v1",
        "valid": True,
        "envelopes_checked": 1,
        "citations_checked": 1,
        "factual_support_verified": False,
        "entity_binding_verified": False,
        "findings": [],
    }


def test_public_citation_check_treats_zero_false_and_empty_list_as_values(tmp_path: Path) -> None:
    row = _row(tmp_path, value=0)
    row["claims"] = [
        {"field": "zero", "value": 0, "availability": "available", "evidence_ids": ["e1"]},
        {"field": "false", "value": False, "availability": "available", "evidence_ids": ["e1"]},
        {"field": "empty_list", "value": [], "availability": "available", "evidence_ids": ["e1"]},
    ]

    report = check_rows([row], tmp_path)

    assert report["valid"] is True
    assert report["citations_checked"] == 1


def test_public_citation_check_reports_missing_and_unknown_citations(tmp_path: Path) -> None:
    row = _row(tmp_path)
    row["claims"] = [
        {"field": "missing", "value": "x", "availability": "available", "evidence_ids": []},
        {"field": "unknown", "value": "x", "availability": "available", "evidence_ids": ["missing-id"]},
    ]

    report = check_rows([row], tmp_path)

    assert report["valid"] is False
    assert [item["code"] for item in report["findings"]] == ["missing_evidence_id", "unknown_evidence_id"]
    assert report["citations_checked"] == 1


def test_public_citation_check_reports_duplicate_evidence_ids(tmp_path: Path) -> None:
    row = _row(tmp_path)
    row["evidence"].append(dict(row["evidence"][0]))

    report = check_rows([row], tmp_path)

    assert report["valid"] is False
    assert report["findings"][0]["code"] == "duplicate_evidence_id"
    assert set(report["findings"][0]) == {"line", "organisation_number", "claim_index", "evidence_id", "code", "message"}


def test_public_citation_check_reports_url_timestamp_and_digest_errors(tmp_path: Path) -> None:
    row = _row(tmp_path, source_url="https://user:password@example.no/about", retrieved_at="2026-10-25", content_sha256="bad")

    report = check_rows([row], tmp_path)

    assert report["valid"] is False
    assert [item["code"] for item in report["findings"]] == ["invalid_content_sha256", "invalid_retrieved_at", "invalid_source_url"]


def test_public_citation_check_rejects_path_escape_and_hash_mismatch(tmp_path: Path) -> None:
    row = _row(tmp_path, snapshot_path="../outside.bin")
    (tmp_path.parent / "outside.bin").write_bytes(b"not the cited body")

    report = check_rows([row], tmp_path)

    assert report["valid"] is False
    assert report["findings"][0]["code"] == "invalid_snapshot_path"

    row = _row(tmp_path, snapshot_path="wrong.bin")
    (tmp_path / "wrong.bin").write_bytes(b"different")
    report = check_rows([row], tmp_path)
    assert [item["code"] for item in report["findings"]] == ["snapshot_hash_mismatch"]


def test_public_citation_check_empty_input_is_valid_and_deterministic(tmp_path: Path) -> None:
    expected = {
        "validator": "signalpost_public_citation_v1",
        "valid": True,
        "envelopes_checked": 0,
        "citations_checked": 0,
        "factual_support_verified": False,
        "entity_binding_verified": False,
        "findings": [],
    }

    assert check_rows([], tmp_path) == expected
    assert check_rows([], tmp_path) == expected
