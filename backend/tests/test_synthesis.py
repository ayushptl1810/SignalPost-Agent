from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from norway_company_agent.registry.batch import terminal_envelope  # noqa: E402


MODULES = ["registry", "registry_live", "financials", "roles", "locations", "hiring", "public_activity", "company_brief"]


def _record(field: str, value: object, url: str, *, status: str = "available") -> dict:
    return {"field": field, "status": status, "source_url": url, "source_class": "official_test", "retrieved_at": "2026-10-11T00:00:00Z", "value": value, "content_sha256": f"hash-{field}"}


def _profile(records: list[dict], *, latest_submitted_accounts: str = "2025", employees: object = 12) -> dict:
    return {
        "organisation_number": "923609016",
        "name": "Signal Example AS",
        "employees": employees,
        "latest_submitted_accounts": latest_submitted_accounts,
        "raw": {"antallAnsatte": "12"} if employees is not None else {},
        "evidence": {item["field"]: item for item in records},
    }


def _base_records(revenues: tuple[float, float] | None) -> list[dict]:
    records = [
        _record("registry", {"organisasjonsnummer": "923609016", "navn": "Signal Example AS"}, "https://bulk.test/registry"),
        _record("registry_live", {"organisation_number": "923609016", "name": "Signal Example AS", "employees": 12}, "https://data.brreg.no/enhetsregisteret/api/enheter/923609016"),
        _record("roles", {"roles": [{"name": "A. Leader", "role": "Daglig leder", "last_changed": "2026-04-01", "inactive": False}]}, "https://registry.test/roles"),
        _record("locations", {"locations": [{"name": "New office", "registered_at": "2026-05-01"}]}, "https://registry.test/locations"),
        _record("hiring", {"postings": [{"title": "Engineer", "url": "https://signal.example/jobs/1"}], "nav_ads": []}, "https://signal.example/careers"),
        _record("public_activity", {"items": [{"title": "Company update", "date": "2026-09-01", "published_at": "2026-09-01", "url": "https://signal.example/news/update", "claim_span": "Company update"}]}, "https://signal.example/news/update"),
        _record("company_brief", {"summary": "A deterministic brief."}, "https://data.brreg.no/enhetsregisteret/api/enheter/923609016"),
    ]
    if revenues is not None:
        records.append(_record("financials", {"records": [{"period": {"tilDato": "2024-12-31"}, "currency": "NOK", "account_type": "SELSKAP", "revenue": revenues[0]}, {"period": {"tilDato": "2025-12-31"}, "currency": "NOK", "account_type": "SELSKAP", "revenue": revenues[1]}]}, "https://data.brreg.no/regnskapsregisteret/regnskap/923609016"))
    else:
        records.append(_record("financials", {"records": []}, "https://data.brreg.no/regnskapsregisteret/regnskap/923609016", status="not_found"))
    return records


def _brief(profile: dict) -> dict:
    envelope = terminal_envelope(profile, run_id="synthesis", modules=MODULES, started_at="2026-10-11T00:00:00Z", completed_at="2026-10-11T00:00:00Z")
    return next(claim["value"] for claim in envelope["claims"] if claim["field"] == "company_brief")


def test_growth_synthesis_has_sourced_signals_and_named_inference() -> None:
    brief = _brief(_profile(_base_records((100.0, 150.0))))
    kinds = {item["kind"] for item in brief["signals"]}
    assert {"revenue_change", "registered_employees", "hiring_signal", "latest_dated_news", "leadership_change", "new_sub_unit"} <= kinds
    assert brief["signals"][0]["evidence_ids"]
    assert all(item["signal_ids"] for item in brief["inference"])
    assert "signal_revenue_change" in {signal_id for item in brief["inference"] for signal_id in item["signal_ids"]}


def test_decline_is_a_sourced_signal_not_a_missing_value() -> None:
    brief = _brief(_profile(_base_records((150.0, 100.0))))
    revenue = next(item for item in brief["signals"] if item["kind"] == "revenue_change")
    assert revenue["value"]["change"] == -50.0
    assert revenue["value"]["change_percent"] == -33.33


def test_no_accounts_has_no_revenue_signal_and_keeps_unknown() -> None:
    brief = _brief(_profile(_base_records(None)))
    assert not any(item["kind"] == "revenue_change" for item in brief["signals"])
    assert "latest_annual_accounts" in brief["unknowns"]


def test_latest_claim_is_marked_stale_when_registry_lists_a_newer_filing() -> None:
    # Fixture: PAJOMI AS (917364907), registry 2025 versus retained accounts through 2024.
    records = _base_records((100.0, 150.0))
    financial = next(item for item in records if item["field"] == "financials")
    financial["value"]["records"] = [{"period": {"tilDato": "2024-12-31"}, "currency": "NOK", "account_type": "SELSKAP", "revenue": 150.0}]
    brief = _brief(_profile(records, latest_submitted_accounts="2025"))
    envelope = terminal_envelope(_profile(records, latest_submitted_accounts="2025"), run_id="stale", modules=MODULES, started_at="2026-10-11T00:00:00Z", completed_at="2026-10-11T00:00:00Z")
    latest = next(claim for claim in envelope["claims"] if claim["field"] == "latest_annual_accounts")
    assert latest["stale_vs_registry"] is True
    assert latest["availability"] == "ambiguous"
    assert "Registry lists a 2025 filing that was not retrieved." in latest["note"]
    assert "stale_vs_registry" in brief["unknowns"]
    assert "stale_vs_registry" in envelope["unknown_areas"]


def test_financial_synthesis_requires_same_account_scope_and_currency() -> None:
    # Fixture: Builderr evidence-leader same-scope principle; group and company filings are not comparable.
    records = _base_records(None)
    financial = next(item for item in records if item["field"] == "financials")
    financial["status"] = "available"
    financial["value"] = {"records": [
        {"period": {"tilDato": "2025-12-31"}, "currency": "NOK", "account_type": "KONSERN", "revenue": 500.0},
        {"period": {"tilDato": "2024-12-31"}, "currency": "NOK", "account_type": "SELSKAP", "revenue": 400.0},
    ]}
    brief = _brief(_profile(records))
    assert not any(item["kind"] == "revenue_change" for item in brief["signals"])
    assert "not comparable" in " ".join(item["statement"] for item in brief["signals"]).lower()


def test_zero_revenue_never_gets_a_direction_sentence() -> None:
    # Fixture: S39 planted 0-revenue pair; zero is not evidence of growth or decline.
    brief = _brief(_profile(_base_records((0.0, 10.0))))
    statements = " ".join(item["statement"] for item in brief["signals"] + brief["inference"]).lower()
    assert "revenue increased" not in statements
    assert "revenue decreased" not in statements
    assert "revenue was unchanged" not in statements


def test_negative_result_is_described_as_a_loss_not_a_margin() -> None:
    # Fixture: planted negative operating result; the sentence must not make
    # the negative result sound positive and must mention one account scope.
    records = _base_records((100.0, 150.0))
    financial = next(item for item in records if item["field"] == "financials")
    financial["value"]["records"][-1]["operating_result"] = -25.0
    financial["value"]["records"][-1]["annual_result"] = -30.0
    brief = _brief(_profile(records))
    signal = next(item for item in brief["signals"] if item["kind"] == "profitability")
    assert "operating loss" in signal["statement"]
    assert "margin" not in signal["statement"]
    assert signal["statement"].count("selskap") == 1


def test_positive_profitability_requires_positive_revenue_growth() -> None:
    # Fixture: a positive result paired with a revenue decline must not be
    # presented as growth or profitability.
    records = _base_records((150.0, 100.0))
    financial = next(item for item in records if item["field"] == "financials")
    financial["value"]["records"][-1]["operating_result"] = 25.0
    brief = _brief(_profile(records))
    assert not any(item["kind"] == "profitability" for item in brief["signals"])


def test_positive_profitability_is_allowed_with_positive_revenue_growth() -> None:
    records = _base_records((100.0, 150.0))
    financial = next(item for item in records if item["field"] == "financials")
    financial["value"]["records"][-1]["operating_result"] = 25.0
    brief = _brief(_profile(records))
    signal = next(item for item in brief["signals"] if item["kind"] == "profitability")
    assert "positive operating result" in signal["statement"]
    assert "revenue increased" in signal["statement"]


def test_careers_url_without_postings_does_not_infer_active_hiring() -> None:
    # Fixture: Builderr sample careers-page-only record; a URL is not an active posting.
    records = _base_records((100.0, 150.0))
    hiring = next(item for item in records if item["field"] == "hiring")
    hiring["value"] = {"postings": [], "nav_ads": [], "careers_page_url": "https://signal.example/careers"}
    brief = _brief(_profile(records))
    assert not any(item["kind"] == "hiring_signal" for item in brief["signals"])


def test_synthesis_exposes_the_five_viewer_areas_with_source_claim_ids() -> None:
    # Fixture: Builderr prototype five-area layout, with missing evidence kept explicit.
    brief = _brief(_profile(_base_records((100.0, 150.0))))
    assert {"company_brief", "latest_financials", "who_runs_it", "working_here", "recent_activity"} <= set(brief["areas"])
    assert all(item["source_claim_ids"] for item in brief["areas"].values())
    assert all(item["period_sentence"] and item["changed_sentence"] and item["unknown_sentence"] for item in brief["areas"].values())
