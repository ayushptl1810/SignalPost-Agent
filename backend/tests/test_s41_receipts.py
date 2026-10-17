from __future__ import annotations

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.analysis.receipt_check import check_receipts


def _row(org: str = "1") -> dict:
    return {
        "organisation_number": org,
        "profile": {
            "evidence": {
                "website": {
                    "field": "website",
                    "status": "available",
                    "source_url": "https://example.no/",
                    "retrieved_at": "2026-10-17T00:00:00Z",
                    "content_sha256": "a" * 64,
                    "value": {"registered_domain": "example.no"},
                    "extraction_method": "html_text_span",
                }
            }
        },
    }


def test_receipt_check_accepts_zero_and_false_values() -> None:
    row = _row()
    row["profile"]["evidence"]["website"]["value"] = {"registered_domain": "example.no", "employees": 0, "bankrupt": False}
    result = check_receipts([row])
    assert result["passed"], result
    assert result["counts"]["available"] == 1


def test_receipt_check_reports_every_missing_receipt() -> None:
    row = _row()
    row["profile"]["evidence"]["website"].update({"source_url": "", "retrieved_at": "yesterday", "content_sha256": "bad", "value": {}, "extraction_method": ""})
    result = check_receipts([row])
    assert not result["passed"]
    assert {item["missing"] for item in result["failures"]} == {"source_url", "retrieved_at", "content_sha256", "value", "extraction_method"}
