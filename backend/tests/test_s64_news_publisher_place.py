from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import norway_company_agent.external.third_party_news as news  # noqa: E402


def _profile(municipality: str, number: str, town: str) -> dict:
    return {
        "organisation_number": "931654004",
        "name": "BLOMSTERBUTIKKEN AS",
        "municipality": municipality,
        "raw": {"forretningsadresse.kommune": municipality, "forretningsadresse.kommunenummer": number, "forretningsadresse.poststed": town},
    }


@pytest.fixture(autouse=True)
def _places(monkeypatch: pytest.MonkeyPatch) -> None:
    # Owners: us in Brønnøy (1813), others in Vestnes (1535) and Tinn (4026).
    monkeypatch.setattr(news, "_NEWS_COLLISION_PLACES", {"blomsterbutikken": ["1535", "1813", "4026"]})


def test_s64_local_paper_named_after_own_town_proves_identity() -> None:
    assert news._feed_collision_proof(_profile("BRØNNØY", "1813", "BRØNNØYSUND"), "Blomsterbutikken AS feirer 30 år", "", "Brønnøysunds Avis")


@pytest.mark.parametrize(
    ("profile", "publisher"),
    [
        (_profile("BRØNNØY", "1813", "BRØNNØYSUND"), "Romsdals Budstikke"),  # paper from another town
        (_profile("BRØNNØY", "1813", "BRØNNØYSUND"), ""),
        (_profile("MOLDE", "1506", "MOLDE"), "Moldes Avis"),  # Vestnes owner is in the same county
    ],
)
def test_s64_publisher_place_proof_fails_closed(profile: dict, publisher: str) -> None:
    assert not news._feed_collision_proof(profile, "Blomsterbutikken AS feirer 30 år", "", publisher)


def test_s64_publisher_place_proof_has_rollback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIGNALPOST_NEWS_PUBLISHER_PLACE_PROOF", "0")
    assert not news._feed_collision_proof(_profile("BRØNNØY", "1813", "BRØNNØYSUND"), "Blomsterbutikken AS feirer 30 år", "", "Brønnøysunds Avis")
