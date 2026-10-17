from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.analysis.determinism_check import compare_published_runs  # noqa: E402


def _profile(*, value: str = "same", content_sha256: str = "a" * 64, retrieved_at: str = "2026-10-17T00:00:00Z") -> dict:
    return {
        "organisation_number": "923609016",
        "name": "Example AS",
        "run_metrics": {"requests": 1, "retrieved_at": retrieved_at},
        "evidence": {
            "website": {
                "field": "website",
                "status": "available",
                "source_class": "company_owned",
                "source_url": "https://example.no/",
                "retrieved_at": retrieved_at,
                "value": {"title": value, "content_sha256": content_sha256},
                "content_sha256": content_sha256,
            }
        },
        "claims": {"official_website": {"final_url": "https://example.no/"}},
    }


def test_competitor_double_run_ignores_run_scoped_timestamps() -> None:
    # Fixture: AnSa30-06/signalpost-norway determinism check, reduced to a published website row.
    result = compare_published_runs([_profile()], [_profile(retrieved_at="2026-10-17T00:01:00Z")])
    assert result["passed"] is True
    assert result["differences"] == []


def test_competitor_double_run_rejects_published_value_or_hash_changes() -> None:
    # Fixture: AnSa30-06/signalpost-norway comparison must fail on source/value drift.
    changed_value = compare_published_runs([_profile()], [_profile(value="changed")])
    changed_hash = compare_published_runs([_profile()], [_profile(content_sha256="b" * 64)])
    assert changed_value["passed"] is False
    assert changed_hash["passed"] is False
