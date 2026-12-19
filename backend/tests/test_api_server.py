from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from fastapi import HTTPException

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from api_server.answers import answer_question  # noqa: E402
from api_server.main import _org_or_422  # noqa: E402


@pytest.fixture()
def envelope() -> dict:
    path = ROOT / "tests/fixtures/smoke-100-rich/envelopes.full.jsonl"
    with path.open(encoding="utf-8") as stream:
        return json.loads(next(line for line in stream if line.strip()))


def test_answers_are_grounded_in_the_selected_envelope(envelope: dict) -> None:
    result = answer_question("What are the latest financials?", envelope)

    assert result["topic"] == "financials"
    assert "NOK" in result["answer"]
    assert result["run_id"] == envelope["run_id"]
    assert result["sources"]
    assert all(source["url"] for source in result["sources"])


def test_unknown_answers_preserve_abstention(envelope: dict) -> None:
    result = answer_question("What remains unknown?", envelope)

    assert result["topic"] == "gaps"
    assert "unavailable rather than inferred" in result["answer"]
    assert result["unknown_areas"] == envelope["unknown_areas"]


def test_organisation_numbers_are_checksum_validated() -> None:
    assert _org_or_422("985 589 003") == "985589003"
    with pytest.raises(HTTPException) as error:
        _org_or_422("123456789")
    assert error.value.status_code == 422



def test_coverage_score_counts_areas_in_hybrid_and_legacy_envelopes() -> None:
    from api_server.db import _coverage_score

    def claim(field: str, availability: str = "available") -> dict:
        return {"field": field, "availability": availability}

    hybrid = {"claims": [claim("legal_name"), claim("financial_figure"), claim("financial_figure"), claim("role"), claim("official_website"), claim("dated_news")]}
    assert _coverage_score(hybrid) == 5
    assert _coverage_score({"claims": [claim("legal_name"), claim("role", "not_available")]}) == 1
    assert _coverage_score({"claims": [claim("legal_identity"), claim("leadership")]}) == 2
    assert _coverage_score({}) == 0


def _hybrid_envelope() -> dict:
    def c(field, value, details=None, availability="available"):
        return {"field": field, "value": value, "availability": availability, "evidence_ids": ["ev-1"], "value_details": details or {}}

    def fig(metric, value, end):
        return c("financial_figure", value, {"metric": metric, "reporting_period": {"end": end}})

    return {
        "organisation_number": "933989208",
        "run": {"run_id": "r1"},
        "profile": {"name": "TEST AS"},
        "evidence": [{"id": "ev-1", "source_url": "https://data.brreg.no/x", "source_class": "official_registry", "retrieved_at": "2026-01-01"}],
        "claims": [
            fig("revenue", 100.0, "2023-12-31"), fig("revenue", 900.0, "2024-12-31"), fig("annual_result", 5.0, "2024-12-31"),
            c("role", {"name": "Ola Nordmann", "role": "Styrets leder", "inactive": False}),
            c("role", {"name": ["BORI BBL"], "role": "Regnskapsfører", "inactive": False}),
            c("registered_workplace", {"address": {"adresse": ["Gata 1"], "poststed": "OSLO", "kommune": "OSLO"}}),
            c("hiring_signal", None, availability="not_available"),
            c("dated_activity", "company founded (2020-01-01)", {"date": "2020-01-01"}),
            c("dated_news", "Big news (2025-05-05)", {"date": "2025-05-05"}),
        ],
    }


def test_answers_read_hybrid_claims() -> None:
    env = _hybrid_envelope()
    fin = answer_question("What are the financials?", env)
    assert "2024-12-31" in fin["answer"] and "NOK 900" in fin["answer"] and "NOK 100" not in fin["answer"]
    assert fin["sources"]
    lead = answer_question("Who is the leader?", env)["answer"]
    assert "Ola Nordmann (Styrets leder)" in lead and "BORI BBL" in lead
    assert "Gata 1" in answer_question("Where is the office?", env)["answer"]
    assert "No current hiring roles" in answer_question("Are they hiring?", env)["answer"]
    assert "Big news" in answer_question("Any recent news?", env)["answer"]
