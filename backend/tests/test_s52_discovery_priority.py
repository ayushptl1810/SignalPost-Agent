from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from scripts.run import run_competition_batch as batch  # noqa: E402


def _profile(org: str, *, website: str | None = None, email: str | None = None, employees: int | None = None, revenue: float | None = None, period: str = "2025-12-31") -> dict:
    raw = {"hjemmeside": website or "", "epostadresse": email or ""}
    profile = {"organisation_number": org, "website": website, "employees": employees, "raw": raw, "evidence": {}}
    if revenue is not None:
        profile["evidence"]["financials"] = {"value": {"records": [{"period": {"tilDato": period}, "revenue": revenue}]}}
    return profile


def test_discovery_priority_prefers_site_signal_then_employees_revenue_and_input_index() -> None:
    profiles = [
        _profile("100000001", employees=100, revenue=9),
        _profile("100000002", website="https://small.example/", employees=1, revenue=1),
        _profile("100000003", email="hello@company.example", employees=50, revenue=2),
        _profile("100000004", employees=0, revenue=999999),
        _profile("100000005", employees=100, revenue=10),
    ]
    ordered, report = batch.prioritize_discovery_profiles(profiles, input_order=[profile["organisation_number"] for profile in profiles])

    assert [profile["organisation_number"] for profile in ordered] == [
        "100000003", "100000002", "100000005", "100000001", "100000004"
    ]
    assert report["enabled"] is True
    assert report["order"] == [profile["organisation_number"] for profile in ordered]
    assert report["keys"]["100000003"]["registry_website_or_business_email"] is True
    assert report["keys"]["100000004"]["registered_employees"] == 0


def test_discovery_priority_is_deterministic_and_snapshot_output_stays_in_input_order() -> None:
    profiles = [
        _profile("100000001", employees=2, revenue=20),
        _profile("100000002", website="https://site.example/", employees=1, revenue=1),
        _profile("100000003", employees=2, revenue=20),
    ]
    input_order = [profile["organisation_number"] for profile in profiles]
    left, left_report = batch.prioritize_discovery_profiles(profiles, input_order=input_order)
    right, right_report = batch.prioritize_discovery_profiles(profiles, input_order=input_order)

    assert [profile["organisation_number"] for profile in left] == ["100000002", "100000001", "100000003"]
    assert [profile["organisation_number"] for profile in right] == ["100000002", "100000001", "100000003"]
    assert left_report == right_report
    assert [profile["organisation_number"] for profile in profiles] == input_order

    inputs = [{"organisation_number": org} for org in input_order]
    state = {profile["organisation_number"]: profile for profile in profiles}
    output, _envelopes, _validation = batch.build_output_snapshot(
        inputs,
        state,
        state,
        [],
        run_id="priority",
        started_at="2026-11-07T00:00:00Z",
        completed_at="2026-11-07T00:00:01Z",
        include_envelopes=False,
    )
    assert [profile["organisation_number"] for profile in output] == input_order


def test_discovery_priority_switch_restores_input_order() -> None:
    profiles = [
        _profile("100000001", employees=1),
        _profile("100000002", website="https://site.example/", employees=50),
    ]
    with patch.dict(os.environ, {"SIGNALPOST_DISCOVERY_PRIORITY": "0"}, clear=False):
        ordered, report = batch.prioritize_discovery_profiles(profiles, input_order=["100000001", "100000002"])
    assert [profile["organisation_number"] for profile in ordered] == ["100000001", "100000002"]
    assert report["enabled"] is False

