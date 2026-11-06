from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from norway_company_agent.discovery import candidate_domains  # noqa: E402
from norway_company_agent.web.candidates import NAME_DOMAIN_LIMIT, name_domain_variants  # noqa: E402


def test_extra_slugs_are_after_existing_full_name_forms(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIGNALPOST_EXTRA_SLUGS", "1")
    slugs = name_domain_variants("Alpha Beta Gamma AS")

    assert slugs.index("alphabetagammaas") > slugs.index("alphabetagamma-as")
    assert slugs.index("alphagamma") > slugs.index("alphabetagamma-as")


def test_extra_slugs_have_an_explicit_rollback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIGNALPOST_EXTRA_SLUGS", "0")
    slugs = name_domain_variants("Alpha Beta Gamma AS")

    assert "alphabetagamma-as" in slugs
    assert "alphabetagammaas" not in slugs
    assert "alphagamma" not in slugs


def test_candidate_domain_lookup_cap_includes_no_more_than_six_name_candidates(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIGNALPOST_EXTRA_SLUGS", "1")
    profile = {
        "organisation_number": "923609016",
        "name": "Alpha Beta Gamma AS",
        "website": "",
        "raw": {},
        "evidence": {},
        "_external_website_candidates": [],
    }

    candidates = candidate_domains(profile)
    name_candidates = [item for item in candidates if str(item["source"]).startswith("name_")]

    assert len(name_candidates) <= NAME_DOMAIN_LIMIT
    assert [item["domain"] for item in name_candidates] == [item["domain"] for item in candidates if str(item["source"]).startswith("name_")]

