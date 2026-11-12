from __future__ import annotations

import copy
import json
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


def _bare_profile_with_generic_registry_rule() -> dict:
    return {
        "organisation_number": "912345678",
        "name": "Kitech AS",
        "evidence": {
            "registry": _record("registry", {"name": "Kitech AS"}, "https://data.brreg.no/enhetsregisteret/api/enheter/912345678"),
            "accounting_obligation": _record(
                "accounting_obligation",
                {"obligation": "unknown"},
                "https://www.brreg.no/en/submission-of-annual-accounts/reporting-obligations-to-the-register-of-company-accounts/who-has-an-accounting-obligation/",
            ),
        },
    }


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
    assert "NOK 1,000 to NOK 1,066" in trend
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


def test_s52_synthesis_amounts_are_deterministic_and_never_scientific() -> None:
    profile = _profile(
        filings=[
            {"period": {"tilDato": "2024-12-31"}, "currency": "NOK", "account_type": "SELSKAP", "revenue": 46589300, "annual_result": 0},
            {"period": {"tilDato": "2025-12-31"}, "currency": "NOK", "account_type": "SELSKAP", "revenue": 46150700, "annual_result": -12345678.9},
        ]
    )
    envelope = _envelope(profile)
    brief = next(claim for claim in envelope["claims"] if claim["field"] == "company_brief")["value"]
    rendered = json.dumps({"synthesis": envelope["synthesis"], "company_brief": brief}, ensure_ascii=False)

    assert "NOK 46.6 million" in rendered
    assert "NOK -12.3 million" in rendered
    assert "NOK 0" in rendered
    assert "e+" not in rendered.casefold()
    assert "e-" not in rendered.casefold()


def test_s52_synthesis_number_format_switch_restores_legacy_rendering() -> None:
    profile = _profile(
        filings=[
            {"period": {"tilDato": "2024-12-31"}, "currency": "NOK", "account_type": "SELSKAP", "revenue": 46589300},
            {"period": {"tilDato": "2025-12-31"}, "currency": "NOK", "account_type": "SELSKAP", "revenue": 46150700},
        ]
    )
    with patch.dict(os.environ, {"SIGNALPOST_SYNTHESIS_NUMBER_FORMAT": "0"}, clear=False):
        rendered = json.dumps(_envelope(profile)["synthesis"], ensure_ascii=False)
    assert "4.61507e+07" in rendered


def test_s52_synthesis_citations_stay_inside_claim_evidence_and_registry_fallback() -> None:
    envelope = _envelope(_profile(filings=[{"period": {"tilDato": "2024-12-31"}, "currency": "NOK", "account_type": "SELSKAP", "revenue": 1066}]))
    evidence_urls = {str(row["source_url"]) for row in envelope["evidence"] if row.get("source_url")}
    generic_url = "https://www.brreg.no/en/submission-of-annual-accounts/reporting-obligations-to-the-register-of-company-accounts/who-has-an-accounting-obligation/"
    for sentence in envelope["synthesis"]["sentences"]:
        assert sentence["source_url"] in evidence_urls
        assert set(sentence["source_urls"]) <= evidence_urls
        assert generic_url not in sentence["source_urls"]

    bare = _envelope(_bare_profile_with_generic_registry_rule())
    registry_url = "https://data.brreg.no/enhetsregisteret/api/enheter/912345678"
    for sentence in bare["synthesis"]["sentences"]:
        assert sentence["source_url"] == registry_url
        assert generic_url not in sentence["source_urls"]


def test_s52_synthesis_citation_switch_restores_legacy_fallback() -> None:
    generic_url = "https://www.brreg.no/en/submission-of-annual-accounts/reporting-obligations-to-the-register-of-company-accounts/who-has-an-accounting-obligation/"
    with patch.dict(os.environ, {"SIGNALPOST_SYNTHESIS_EVIDENCE_CITATIONS": "0"}, clear=False):
        envelope = _envelope(_bare_profile_with_generic_registry_rule())
    assert any(generic_url in sentence["source_urls"] for sentence in envelope["synthesis"]["sentences"])


def test_s52c_synthesis_says_not_checked_instead_of_not_found_for_unchecked_family() -> None:
    envelope = _envelope(_bare_profile_with_generic_registry_rule())
    footprint = next(sentence["statement"] for sentence in envelope["synthesis"]["sentences"] if sentence["statement"].startswith("Footprint:"))
    assert "news not checked" in footprint
    assert "news not found (not_checked)" not in footprint


def test_s52c_synthesis_removes_replacement_and_control_characters_from_site_text() -> None:
    profile = _profile(filings=[{"period": {"tilDato": "2024-12-31"}, "currency": "NOK", "account_type": "SELSKAP", "revenue": 100}])
    profile["evidence"]["website"]["value"]["description"] = "KITECH builds reliable software\x00 for teams\ufffd"
    envelope = _envelope(profile)
    statement = envelope["synthesis"]["what_it_does"][0]["statement"]
    assert "KITECH builds reliable software for teams" in statement
    assert "\ufffd" not in statement
    assert "\x00" not in statement


def test_s52c_synthesis_omits_unreported_nace_code() -> None:
    profile = _profile(filings=[{"period": {"tilDato": "2024-12-31"}, "currency": "NOK", "account_type": "SELSKAP", "revenue": 100}])
    profile["industry_code"] = "00.000"
    profile["industry_label"] = "Uoppgitt"
    envelope = _envelope(profile)
    statement = envelope["synthesis"]["what_it_does"][0]["statement"]
    assert "NACE 00.000" not in statement


def test_s52c_synthesis_uses_period_wording_for_unchanged_revenue() -> None:
    profile = _profile(
        filings=[
            {"period": {"tilDato": "2024-12-31"}, "currency": "NOK", "account_type": "SELSKAP", "revenue": 102000},
            {"period": {"tilDato": "2025-12-31"}, "currency": "NOK", "account_type": "SELSKAP", "revenue": 102000},
        ]
    )
    envelope = _envelope(profile)
    statement = envelope["synthesis"]["size_and_trend"][0]["statement"]
    assert "Revenue was unchanged at NOK 102,000 (2024 to 2025)" in statement
    assert "unchanged at 0%" not in statement


def test_s52c_synthesis_wording_switch_restores_legacy_cosmetics() -> None:
    profile = _profile(
        filings=[
            {"period": {"tilDato": "2024-12-31"}, "currency": "NOK", "account_type": "SELSKAP", "revenue": 102000},
            {"period": {"tilDato": "2025-12-31"}, "currency": "NOK", "account_type": "SELSKAP", "revenue": 102000},
        ]
    )
    profile["industry_code"] = "00.000"
    profile["industry_label"] = "Uoppgitt"
    profile["evidence"]["website"]["value"]["description"] = "KITECH\x00 text\ufffd"
    with patch.dict(os.environ, {"SIGNALPOST_SYNTHESIS_WORDING": "0"}, clear=False):
        bare = _envelope(_bare_profile_with_generic_registry_rule())
        envelope = _envelope(profile)
    footprint = next(sentence["statement"] for sentence in bare["synthesis"]["sentences"] if sentence["statement"].startswith("Footprint:"))
    assert "news not found (not_checked)" in footprint
    assert "\ufffd" in envelope["synthesis"]["what_it_does"][0]["statement"]
    assert "NACE 00.000" in envelope["synthesis"]["what_it_does"][0]["statement"]
    assert "unchanged at 0%" in envelope["synthesis"]["size_and_trend"][0]["statement"]


def _footprint(envelope: dict) -> str:
    return next(s["statement"] for s in envelope["synthesis"]["sentences"] if s["statement"].startswith("Footprint:"))


def test_s61_checked_news_without_items_is_not_found_in_synthesis_and_claims_agree() -> None:
    profile = _profile(filings=[{"period": {"tilDato": "2024-12-31"}, "currency": "NOK", "account_type": "SELSKAP", "revenue": 100}])
    profile["evidence"]["public_activity"] = evidence(
        "public_activity", "not_available", "company_owned", "https://kitech.no/", value=None,
        retrieved_at="2026-11-06T10:00:00Z", content_sha256="p".encode().hex().ljust(64, "0"),
    )
    envelope = _envelope(profile)
    assert "news not checked" not in _footprint(envelope)
    assert "news checked, none found" in _footprint(envelope)
    with patch.dict(os.environ, {"SIGNALPOST_SYNTHESIS_ENGLISH": "0"}, clear=False):
        assert "news not found (not_available)" in _footprint(_envelope(profile))
    with patch.dict(os.environ, {"SIGNALPOST_SYNTHESIS_NEWS_STATE": "0"}, clear=False):
        assert "news not checked" in _footprint(_envelope(profile))


def test_s61_english_overview_and_official_industry_title() -> None:
    profile = _profile(filings=[{"period": {"tilDato": "2024-12-31"}, "currency": "NOK", "account_type": "SELSKAP", "revenue": 100}])
    profile.update({"legal_form": "AS", "municipality": "NORD-AURDAL", "employees": 6, "industry_code": "68.200"})
    profile["raw"]["stiftelsesdato"] = "2001-10-18"
    synthesis = _envelope(profile)["synthesis"]
    overview = synthesis["overview"][0]["statement"]
    assert overview == (
        "Kitech AS is a limited company (AS) registered in Nord-Aurdal, working in rental and operating of own or leased real estate (NACE 68.200); "
        "founded 2001-10-18, 6 registered employees."
    )
    assert synthesis["sentences"][0]["statement"] == overview
    assert synthesis["overview"][0]["evidence_ids"]
    assert synthesis["what_it_does"][0]["statement"] == 'What it does, in its own words (website): "Kitech builds industrial software".'
    assert "This summary uses retained" not in synthesis["text"]


def test_s61_english_switch_restores_previous_wording() -> None:
    profile = _profile(filings=[{"period": {"tilDato": "2024-12-31"}, "currency": "NOK", "account_type": "SELSKAP", "revenue": 100}])
    with patch.dict(os.environ, {"SIGNALPOST_SYNTHESIS_ENGLISH": "0"}, clear=False):
        synthesis = _envelope(profile)["synthesis"]
    assert "overview" not in synthesis
    assert "This summary uses retained" in synthesis["text"]


def test_s61_quote_body_keeps_one_level_of_quotes() -> None:
    from norway_company_agent.registry.contract import _quote_body

    assert _quote_body('Å drive eiendommen "Skjeggelia"') == "Å drive eiendommen 'Skjeggelia'"
    assert _quote_body('"Fornøyde kunder og fullt utleide bygg."') == "Fornøyde kunder og fullt utleide bygg"
    assert _quote_body("Kitech builds software.") == "Kitech builds software"
