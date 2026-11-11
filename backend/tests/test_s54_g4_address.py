from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from norway_company_agent.web import first_party


def _profile(*, organisation_number: str, name: str, address: str, postcode: str) -> dict:
    return {
        "organisation_number": organisation_number,
        "name": name,
        "website": "",
        "raw": {
            "forretningsadresse.adresse": address,
            "forretningsadresse.postnummer": postcode,
            "forretningsadresse.poststed": "Stavanger",
        },
    }


def _site(domain: str, text: str, *, identity: dict | None = None) -> dict:
    return {
        "status": "available",
        "source_url": f"https://{domain}/",
        "value": {
            "requested_url": f"https://{domain}/",
            "final_url": f"https://{domain}/",
            "registered_domain": domain,
            "title": text,
            "main_text_excerpt": text,
            "identity_assessment": identity or {"publishable": False, "score": 0.3, "status": "related_or_uncertain"},
            "pages": [],
        },
    }


def test_address_tiebreak_is_off_by_default_and_publishes_cementen_when_enabled() -> None:
    profile = _profile(organisation_number="985911487", name="CEMENTEN AS", address="Strandkaien 24", postcode="4005")
    page = _site("cementen.no", "Cementen Alkoholbruk og kulturmisbruk. Adresse: Strandkaien 24, 4005 Stavanger")
    peers = [
        {"organisation_number": "985911487", "name": "CEMENTEN AS", "street": "Strandkaien 24", "postcode": "4005"},
        {"organisation_number": "999000001", "name": "BORETTSLAGET CEMENTEN", "street": "Sjøgata 1", "postcode": "4006"},
    ]
    with patch.object(first_party, "registry_name_key_count", return_value=2), patch.object(first_party, "registry_name_key_addresses", return_value=peers):
        os.environ.pop("SIGNALPOST_G4_ADDRESS_TIEBREAK", None)
        off = first_party.assess_g4_ownership(profile, page, candidate_source="name_derived_no")
        assert off["publishable"] is False

        with patch.dict(os.environ, {"SIGNALPOST_G4_ADDRESS_TIEBREAK": "1"}, clear=False):
            on = first_party.assess_g4_ownership(profile, page, candidate_source="name_derived_no")
    assert on["publishable"] is True
    assert on["rule"] == "g4_address_tiebreak"
    assert on["g4_signals"]["address_tiebreak"]["matched_postcode"] == "4005"
    assert on["g4_signals"]["address_tiebreak"]["matched_street"] == "Strandkaien 24"
def test_address_tiebreak_chain_veto_withholds_skyland() -> None:
    profile = _profile(organisation_number="916202237", name="SKYLAND TRAMPOLINEPARK AS", address="Lumberveien 35A", postcode="4621")
    page = _site(
        "skyland.no",
        "Skyland Trampolinepark Lumberveien 35A 4621 Stavanger. Skyland Bergen 5000. Skyland Oslo 5010.",
        identity={"publishable": True, "score": 0.95, "status": "exact"},
    )
    peers = [
        {"organisation_number": "916202237", "name": "SKYLAND TRAMPOLINEPARK AS", "street": "Lumberveien 35A", "postcode": "4621"},
        {"organisation_number": "999000002", "name": "SKYLAND BERGEN AS", "street": "Bergenveien 1", "postcode": "5000"},
        {"organisation_number": "999000003", "name": "SKYLAND OSLO AS", "street": "Osloveien 1", "postcode": "5010"},
    ]
    with patch.dict(os.environ, {"SIGNALPOST_G4_ADDRESS_TIEBREAK": "1"}, clear=False), patch.object(first_party, "registry_name_key_count", return_value=3), patch.object(first_party, "registry_name_key_addresses", return_value=peers):
        result = first_party.assess_g4_ownership(profile, page, candidate_source="name_derived_no")
    assert result["publishable"] is False
    assert result["g4_signals"]["address_tiebreak"]["chain_veto"] is True


def test_truncated_name_rule_is_separate_and_same_address_group_withholds_rotnes() -> None:
    profile = _profile(organisation_number="927372193", name="ROTNES BRUK DRIFT AS", address="Stasjonsveien 1", postcode="1482")
    page = _site("rotnesbruk.no", "Rotnes Bruk Stasjonsveien 1 1482 Nittedal")
    peers = [
        {"organisation_number": "927372193", "name": "ROTNES BRUK DRIFT AS", "street": "Stasjonsveien 1", "postcode": "1482"},
        {"organisation_number": "999000004", "name": "ROTNES BRUK AS", "street": "Stasjonsveien 1", "postcode": "1482"},
    ]
    with patch.object(first_party, "registry_name_key_count", return_value=2), patch.object(first_party, "registry_name_prefix_addresses", return_value=peers), patch.object(first_party, "domain_owner_guard", return_value={"blocked": False, "owners": [], "other_owners": []}):
        with patch.dict(os.environ, {"SIGNALPOST_G4_TRUNCATED_NAME": "0"}, clear=False):
            off = first_party.assess_g4_ownership(profile, page, candidate_source="registry_email_domain")
            assert off["publishable"] is False
        with patch.dict(os.environ, {"SIGNALPOST_G4_TRUNCATED_NAME": "1"}, clear=False):
            on = first_party.assess_g4_ownership(profile, page, candidate_source="registry_email_domain")
    assert on["publishable"] is False
    assert on["g4_signals"]["truncated_name_tiebreak"]["same_address_entity"] is True


def test_truncated_name_rule_publishes_unique_foobar_fixture() -> None:
    profile = _profile(organisation_number="999000005", name="FOO BAR DRIFT AS", address="Fjordvegen 7", postcode="1234")
    page = _site("foobar.no", "FOO BAR DRIFT AS Fjordveien 7 1234 Foo")
    peers = [{"organisation_number": "999000005", "name": "FOO BAR DRIFT AS", "street": "Fjordvegen 7", "postcode": "1234"}]
    with patch.object(first_party, "registry_name_key_count", return_value=1), patch.object(first_party, "registry_name_prefix_addresses", return_value=peers), patch.object(first_party, "domain_owner_guard", return_value={"blocked": False, "owners": [], "other_owners": []}):
        with patch.dict(os.environ, {"SIGNALPOST_G4_TRUNCATED_NAME": "1"}, clear=False):
            result = first_party.assess_g4_ownership(profile, page, candidate_source="name_derived_no")
    assert result["publishable"] is True
    assert result["rule"] == "g4_truncated_name_address"
