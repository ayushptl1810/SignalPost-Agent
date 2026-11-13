from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from norway_company_agent.web.first_party import _g4_address_match  # noqa: E402


@pytest.mark.parametrize(
    ("text", "street", "postcode", "expected"),
    [
        ("Flyttebutikk: Theresesgate 46, 0168 Oslo", "Thereses gate 46", "0168", True),
        ("Adresse: Kongensgt 26, 6002 Ålesund", "Kongens gate 26", "6002", True),
        ("Adresse: Kongens gt. 26, 6002 Ålesund", "Kongens gate 26", "6002", True),
        ("Flyplassveien 14A, 9152 Sørkjosen", "Flyplassvegen 14A", "9152", True),
        # Another house number or another postcode is not the registered address.
        ("Raveien 205, 3184 Borre", "Raveien 215", "3184", False),
        ("Theresesgate 46, 0169 Oslo", "Thereses gate 46", "0168", False),
    ],
)
def test_s63_compact_street_spelling_matches_registered_address(text: str, street: str, postcode: str, expected: bool) -> None:
    assert _g4_address_match(text, street, postcode) is expected


def test_s63_compact_street_match_has_rollback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIGNALPOST_STREET_COMPACT_MATCH", "0")
    assert _g4_address_match("Theresesgate 46, 0168 Oslo", "Thereses gate 46", "0168") is False
