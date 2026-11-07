from __future__ import annotations

import os
import json
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from norway_company_agent.core.evidence import evidence  # noqa: E402
from norway_company_agent.core.http import FetchResult  # noqa: E402
from norway_company_agent.registry.batch import terminal_envelope  # noqa: E402
from norway_company_agent.registry.contract import build_contract_sections  # noqa: E402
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
        "VAT registered (2020-03-04)",
        "annual accounts for 2024 (period ended 2024-12-31)",
    ]
    assert all(claim["evidence_ids"] for claim in claims)
    assert not any(claim["field"] == "dated_news" for claim in claims)


def test_s52_dated_activity_maps_known_brreg_fields_and_drops_unknown_dates() -> None:
    profile = _profile()
    profile["raw"].update(
        {
            "registreringsdatoForetaksregisteret": "2020-02-04",
            "vedtektsdato": "2020-02-05",
            "kapital.innfort dato": "2020-02-06",
            "fravalgRevisjonBeslutningsDato": "2020-02-07",
            "fravalgRevisjonDato": "2020-02-08",
            "unknownDateFromPlanner": "2020-02-09",
        }
    )
    values = [claim["value"] for claim in _activity_claims(profile)]
    assert "registered in the Register of Business Enterprises (2020-02-04)" in values
    assert "articles of association dated (2020-02-05)" in values
    assert "share capital paid in (2020-02-06)" in values
    assert "audit exemption chosen (2020-02-07)" in values
    assert "audit exemption effective (2020-02-08)" in values
    assert not any("unknownDateFromPlanner" in value or "unknown date" in value for value in values)


def test_s52_dated_activity_label_switch_restores_legacy_accounts_wording() -> None:
    with patch.dict(os.environ, {"SIGNALPOST_DATED_ACTIVITY_LABELS": "0"}, clear=False):
        claims = _activity_claims(_profile())
    assert "annual accounts filed for 2025 (2024-12-31)" in [claim["value"] for claim in claims]


def test_s52_dated_activity_withholds_missing_dates_and_has_a_kill_switch() -> None:
    missing = _activity_claims(_profile(founding_date=None))
    assert not any("company founded" in claim["value"] for claim in missing)

    with patch.dict(os.environ, {"SIGNALPOST_DATED_ACTIVITY": "0"}, clear=False):
        assert _activity_claims(_profile()) == []


def _activity_source_urls(envelope: dict, claim: dict) -> set[str]:
    evidence_by_id = {row["id"]: row for row in envelope["evidence"]}
    return {evidence_by_id[identifier]["source_url"] for identifier in claim["evidence_ids"]}


def test_s52c_activity_prefers_same_date_per_organisation_registry_evidence() -> None:
    profile = _profile()
    csv_url = "https://data.brreg.no/enhetsregisteret/api/enheter/lastned/csv"
    org_url = "https://data.brreg.no/enhetsregisteret/api/enheter/912345678"
    profile["evidence"]["registry"]["source_url"] = csv_url
    profile["evidence"]["registry_live"] = evidence(
        "registry_live",
        "available",
        "official_registry_live",
        org_url,
        value={"stiftelsesdato": "2020-01-02"},
        retrieved_at="2026-11-06T10:00:01Z",
        content_sha256="c" * 64,
    )
    envelope = terminal_envelope(
        profile,
        run_id="s52c-org-citation",
        modules=["registry", "financials"],
        started_at="2026-11-06T10:00:00Z",
        completed_at="2026-11-06T10:01:00Z",
    )
    founded = next(claim for claim in envelope["claims"] if claim["field"] == "dated_activity" and claim["value"].startswith("company founded"))
    assert _activity_source_urls(envelope, founded) == {org_url}
    changed = next(sentence for sentence in envelope["synthesis"]["sentences"] if sentence["statement"].startswith("What changed:"))
    assert changed["source_url"] == org_url


def test_s52c_activity_uses_bulk_csv_when_org_evidence_is_absent_or_disabled() -> None:
    profile = _profile()
    csv_url = "https://data.brreg.no/enhetsregisteret/api/enheter/lastned/csv"
    profile["evidence"]["registry"]["source_url"] = csv_url
    envelope = terminal_envelope(
        profile,
        run_id="s52c-csv-citation",
        modules=["registry", "financials"],
        started_at="2026-11-06T10:00:00Z",
        completed_at="2026-11-06T10:01:00Z",
    )
    founded = next(claim for claim in envelope["claims"] if claim["field"] == "dated_activity" and claim["value"].startswith("company founded"))
    assert _activity_source_urls(envelope, founded) == {csv_url}

    profile["evidence"]["registry_live"] = evidence(
        "registry_live",
        "available",
        "official_registry_live",
        "https://data.brreg.no/enhetsregisteret/api/enheter/912345678",
        value={"stiftelsesdato": "2020-01-02"},
        retrieved_at="2026-11-06T10:00:01Z",
        content_sha256="d" * 64,
    )
    with patch.dict(os.environ, {"SIGNALPOST_ACTIVITY_ORG_CITATION": "0"}, clear=False):
        disabled = terminal_envelope(
            profile,
            run_id="s52c-csv-citation-off",
            modules=["registry", "financials"],
            started_at="2026-11-06T10:00:00Z",
            completed_at="2026-11-06T10:01:00Z",
        )
    founded = next(claim for claim in disabled["claims"] if claim["field"] == "dated_activity" and claim["value"].startswith("company founded"))
    assert _activity_source_urls(disabled, founded) == {csv_url}


def _recorded_entity_body() -> dict:
    return {
        "organisasjonsnummer": "928430812",
        "navn": "KITECH AS",
        "organisasjonsform": {"kode": "AS"},
        "antallAnsatte": 4,
        "konkurs": False,
        "underAvvikling": False,
        "hjemmeside": "https://kitech.no/",
        "naeringskode1": {"kode": "62.010", "beskrivelse": "Programmeringstjenester"},
        "forretningsadresse": {"kommune": "OSLO"},
        "postadresse": {"poststed": "OSLO"},
        "sisteInnsendteAarsregnskap": "2025",
        "stiftelsesdato": "2020-01-02",
        "registreringsdatoEnhetsregisteret": "2020-02-03",
        "registreringsdatoForetaksregisteret": "2020-02-04",
        "vedtektsdato": "2020-02-05",
        "kapital": {"innfortDato": "2020-02-06"},
        "registreringsdatoMerverdiavgiftsregisteret": "2020-03-04",
        "fravalgRevisjonBeslutningsDato": "2020-02-07",
        "fravalgRevisjonDato": "2020-02-08",
    }


def _contract_from_recorded_entity(*, include_live: bool = True) -> tuple[dict, str, str]:
    org = "928430812"
    csv_url = "https://data.brreg.no/enhetsregisteret/api/enheter/lastned/csv"
    entity_url = f"https://data.brreg.no/enhetsregisteret/api/enheter/{org}"
    body = _recorded_entity_body()
    csv_row = {
        "organisasjonsnummer": body["organisasjonsnummer"],
        "navn": body["navn"],
        "stiftelsesdato": body["stiftelsesdato"],
        "registreringsdatoEnhetsregisteret": body["registreringsdatoEnhetsregisteret"],
        "registreringsdatoForetaksregisteret": body["registreringsdatoForetaksregisteret"],
        "vedtektsdato": body["vedtektsdato"],
        "kapital.innfortDato": body["kapital"]["innfortDato"],
        "registreringsdatoMerverdiavgiftsregisteret": body["registreringsdatoMerverdiavgiftsregisteret"],
        "fravalgRevisjonBeslutningsDato": body["fravalgRevisjonBeslutningsDato"],
        "fravalgRevisjonDato": body["fravalgRevisjonDato"],
    }

    def fake_fetch(url: str) -> FetchResult:
        raw_body = json.dumps(body, ensure_ascii=False, sort_keys=True)
        return FetchResult(
            url=url,
            status=200,
            elapsed_ms=1,
            bytes_received=len(raw_body.encode()),
            body=body,
            content_sha256="c" * 64,
            retrieved_at="2026-11-07T10:00:00Z",
            raw_body=raw_body,
        )

    records = {}
    if include_live:
        records, _metrics = fetch_official_modules(org, {"registry_live"}, fetcher=fake_fetch)
        assert records["registry_live"]["content_sha256"] == "c" * 64
        assert records["registry_live"].get("quote")

    profile = {
        "organisation_number": org,
        "name": "KITECH AS",
        "raw": csv_row,
        "evidence": {
            "registry": evidence(
                "registry",
                "available",
                "official_registry_bulk",
                csv_url,
                value=csv_row,
                retrieved_at="2026-11-07T09:00:00Z",
                content_sha256="b" * 64,
            ),
            **records,
        },
    }
    contract = build_contract_sections(
        profile,
        run_id="s52c-normalize-entity",
        started_at="2026-11-07T10:00:00Z",
        completed_at="2026-11-07T10:01:00Z",
    )
    return contract, csv_url, entity_url


def test_s52c_normalized_recorded_entity_dates_cite_live_org_evidence() -> None:
    contract, csv_url, entity_url = _contract_from_recorded_entity()
    activity_claims = [claim for claim in contract["claims"] if claim["field"] == "dated_activity"]
    assert activity_claims
    evidence_by_id = {row["id"]: row for row in contract["evidence"]}
    assert all({evidence_by_id[item]["source_url"] for item in claim["evidence_ids"]} == {entity_url} for claim in activity_claims)
    assert all(csv_url not in {evidence_by_id[item]["source_url"] for item in claim["evidence_ids"]} for claim in activity_claims)
    changed = next(sentence for sentence in contract["synthesis"]["sentences"] if sentence["statement"].startswith("What changed:"))
    assert changed["source_url"] == entity_url


def test_s52c_recorded_entity_without_live_row_keeps_csv_citation() -> None:
    contract, csv_url, _entity_url = _contract_from_recorded_entity(include_live=False)
    activity_claims = [claim for claim in contract["claims"] if claim["field"] == "dated_activity"]
    evidence_by_id = {row["id"]: row for row in contract["evidence"]}
    assert activity_claims
    assert all({evidence_by_id[item]["source_url"] for item in claim["evidence_ids"]} == {csv_url} for claim in activity_claims)
    changed = next(sentence for sentence in contract["synthesis"]["sentences"] if sentence["statement"].startswith("What changed:"))
    assert changed["source_url"] == csv_url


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
