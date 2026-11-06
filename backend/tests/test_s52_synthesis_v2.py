from __future__ import annotations

import copy
import os
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from norway_company_agent.core.evidence import evidence  # noqa: E402
from norway_company_agent.registry.batch import terminal_envelope  # noqa: E402


def _record(field: str, value: object, url: str) -> dict:
    return evidence(
        field,
        "available",
        "official_test" if field != "website" else "company_owned",
        url,
        value=value,
        retrieved_at="2026-11-06T10:00:00Z",
        content_sha256=(field[:1] or "x").encode().hex().ljust(64, "0"),
    )


def _profile(*, filings: list[dict]) -> dict:
    return {
        "organisation_number": "912345678",
        "name": "Kitech AS",
        "industry_code": "62.010",
        "industry_label": "Software development",
        "raw": {"aktivitet": ["Software development"], "naeringskode1.beskrivelse": "Software development"},
        "evidence": {
            "registry": _record("registry", {"name": "Kitech AS"}, "https://data.brreg.no/enhetsregisteret/api/enheter/912345678"),
            "website": _record(
                "website",
                {"final_url": "https://kitech.no/", "description": "Kitech builds industrial software.", "social_links": []},
                "https://kitech.no/",
            ),
            "financials": _record("financials", {"records": filings}, "https://data.brreg.no/regnskapsregisteret/regnskap/912345678"),
            "roles": _record("roles", {"roles": [{"name": "Ada CEO", "role": "Daglig leder"}, {"name": "Bo Chair", "role": "Styrets leder"}]}, "https://data.brreg.no/enhetsregisteret/api/enheter/912345678/roller"),
            "hiring": _record("hiring", {"postings": [{"title": "Engineer", "url": "https://kitech.no/careers/engineer"}]}, "https://kitech.no/careers"),
            "public_activity": _record("public_activity", {"items": [{"title": "New release", "published_at": "2026-10-01", "url": "https://kitech.no/news/release", "claim_span": "New release"}]}, "https://kitech.no/news/release"),
        },
    }


def _envelope(profile: dict) -> dict:
    return terminal_envelope(
        profile,
        run_id="s52-synthesis",
        modules=["registry", "website", "financials", "roles", "hiring", "public_activity"],
        started_at="2026-11-06T10:00:00Z",
        completed_at="2026-11-06T10:01:00Z",
    )


def test_s52_synthesis_v2_is_sourced_and_reports_financial_direction() -> None:
    profile = _profile(
        filings=[
            {"period": {"tilDato": "2023-12-31"}, "currency": "NOK", "account_type": "SELSKAP", "revenue": 1000, "annual_result": -20},
            {"period": {"tilDato": "2024-12-31"}, "currency": "NOK", "account_type": "SELSKAP", "revenue": 1066, "annual_result": 30},
        ]
    )
    synthesis = _envelope(profile)["synthesis"]

    trend = synthesis["size_and_trend"][0]["statement"]
    assert "increased 6.6%" in trend
    assert "NOK 1000 to NOK 1066" in trend
    assert "loss to a profit" in trend
    assert 2 <= len(synthesis["size_and_trend"][0]["evidence_ids"])
    assert 60 <= len(synthesis["text"].split()) <= 120
    for sentence in synthesis["sentences"]:
        assert sentence["source_url"]
        assert sentence["retrieved_at"]
        assert sentence["evidence_ids"]
        assert f"[Source: {sentence['source_url']}]" in sentence["text"]


def test_s52_synthesis_v2_marks_one_filing_trend_unknown_and_is_deterministic() -> None:
    profile = _profile(filings=[{"period": {"tilDato": "2024-12-31"}, "currency": "NOK", "account_type": "SELSKAP", "revenue": 1066}])
    left = _envelope(copy.deepcopy(profile))["synthesis"]
    right = _envelope(copy.deepcopy(profile))["synthesis"]
    assert left == right
    assert "unknown" in left["size_and_trend"][0]["statement"].casefold()


def test_s52_synthesis_v2_switch_restores_legacy_only() -> None:
    profile = _profile(filings=[{"period": {"tilDato": "2024-12-31"}, "currency": "NOK", "account_type": "SELSKAP", "revenue": 1066}])
    with patch.dict(os.environ, {"SIGNALPOST_SYNTHESIS_V2": "0"}, clear=False):
        envelope = _envelope(profile)
    assert "synthesis" not in envelope
