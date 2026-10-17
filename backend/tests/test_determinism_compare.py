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
    assert changed_value["passed"] is False


def test_live_source_byte_drift_is_informational_when_url_is_unchanged() -> None:
    # Fixture: The Well live-page drift from S38; same source URL, new bytes, no hard failure.
    changed_source = compare_published_runs(
        [_profile(value="old", content_sha256="a" * 64)],
        [_profile(value="new", content_sha256="b" * 64)],
    )
    assert changed_source["passed"] is True
    assert len(changed_source["source_drift"]) == 1


def test_same_source_hash_with_value_drift_still_fails() -> None:
    # Fixture: deterministic replay must reject a value change when fetched bytes are identical.
    changed_value = compare_published_runs(
        [_profile(value="old", content_sha256="a" * 64)],
        [_profile(value="new", content_sha256="a" * 64)],
    )
    assert changed_value["passed"] is False


def test_nested_page_hash_drift_is_informational_for_same_source_url() -> None:
    # Fixture: The Well page bundle can change a nested page hash while the
    # evidence row's top-level hash remains stable between clean passes.
    before = _profile()
    after = _profile()
    before["evidence"]["website"]["value"]["pages"] = [{"url": "https://example.no/", "title": "old", "content_sha256": "a" * 64}]
    after["evidence"]["website"]["value"]["pages"] = [{"url": "https://example.no/", "title": "new", "content_sha256": "b" * 64}]
    changed_source = compare_published_runs([before], [after])
    assert changed_source["passed"] is True
    assert len(changed_source["source_drift"]) == 1
