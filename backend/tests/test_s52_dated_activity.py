from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from norway_company_agent.core.evidence import evidence  # noqa: E402
from norway_company_agent.core.http import FetchResult  # noqa: E402
from norway_company_agent.registry.batch import terminal_envelope  # noqa: E402
from norway_company_agent.registry.official import BRREG_UPDATES, fetch_official_modules  # noqa: E402


def _profile(*, founding_date: str | None = "2020-01-02") -> dict:
    registry_value = {
        "organisasjonsnummer": "912345678",
        "navn": "Kitech AS",
        "stiftelsesdato": founding_date,
        "registreringsdatoEnhetsregisteret": "2020-02-03",
        "registreringsdatoMerverdiavgiftsregisteret": "2020-03-04",
    }
    registry = evidence(
        "registry",
        "available",
        "official_test",
        "https://registry.test/912345678",
        value=registry_value,
        retrieved_at="2026-11-06T10:00:00Z",
        content_sha256="a" * 64,
    )
    financials = evidence(
        "financials",
        "available",
        "official_test",
        "https://accounts.test/912345678",
        value={"records": [{"period": {"tilDato": "2024-12-31"}, "currency": "NOK", "account_type": "SELSKAP", "revenue": 100}]},
        retrieved_at="2026-11-06T10:00:00Z",
        content_sha256="b" * 64,
    )
    return {
        "organisation_number": "912345678",
        "name": "Kitech AS",
        "latest_submitted_accounts": "2025",
        "raw": registry_value,
        "evidence": {"registry": registry, "financials": financials},
    }


def _activity_claims(profile: dict) -> list[dict]:
    envelope = terminal_envelope(
        profile,
        run_id="s52-activity",
        modules=["registry", "financials"],
        started_at="2026-11-06T10:00:00Z",
        completed_at="2026-11-06T10:01:00Z",
    )
    return [claim for claim in envelope["claims"] if claim["field"] == "dated_activity"]


def test_s52_dated_activity_emits_registry_and_accounts_events_without_news() -> None:
    claims = _activity_claims(_profile())
    assert [claim["value"] for claim in claims] == [
        "company founded (2020-01-02)",
        "registered in the Entity Register (2020-02-03)",
        "VAT registration (2020-03-04)",
        "annual accounts filed for 2025 (2024-12-31)",
    ]
    assert all(claim["evidence_ids"] for claim in claims)
    assert not any(claim["field"] == "dated_news" for claim in claims)


def test_s52_dated_activity_withholds_missing_dates_and_has_a_kill_switch() -> None:
    missing = _activity_claims(_profile(founding_date=None))
    assert not any("company founded" in claim["value"] for claim in missing)

    with patch.dict(os.environ, {"SIGNALPOST_DATED_ACTIVITY": "0"}, clear=False):
        assert _activity_claims(_profile()) == []


def test_s52_brreg_updates_are_default_off_and_one_request_when_enabled() -> None:
    calls: list[str] = []

    def fake_fetch(url: str) -> FetchResult:
        calls.append(url)
        return FetchResult(
            url=url,
            status=200,
            elapsed_ms=1,
            bytes_received=2,
            body={"updates": []},
            content_sha256="c" * 64,
            retrieved_at="2026-11-06T10:00:00Z",
            raw_body="{}",
        )

    with patch.dict(os.environ, {"SIGNALPOST_BRREG_UPDATES": "0"}, clear=False):
        records, _metrics = fetch_official_modules("912345678", {"registry_live"}, fetcher=fake_fetch)
    assert calls == ["https://data.brreg.no/enhetsregisteret/api/enheter/912345678"]
    assert "brreg_updates" not in records

    calls.clear()
    with patch.dict(os.environ, {"SIGNALPOST_BRREG_UPDATES": "1"}, clear=False):
        records, _metrics = fetch_official_modules("912345678", {"registry_live"}, fetcher=fake_fetch)
    assert calls == [
        "https://data.brreg.no/enhetsregisteret/api/enheter/912345678",
        BRREG_UPDATES.format(org="912345678"),
    ]
    assert records["brreg_updates"]["status"] == "available"
