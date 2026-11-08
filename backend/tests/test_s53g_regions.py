from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from norway_company_agent.external import third_party_news  # noqa: E402
from norway_company_agent.external.news_regions import (  # noqa: E402
    NEWS_REGION_COUNTIES,
    county_for_profile,
    mentioned_regions,
)


def _profile(
    name: str = "OLSEN RØR AS",
    *,
    organisation_number: str = "998000011",
    municipality: str = "Asker",
    municipality_number: str = "3203",
) -> dict:
    return {
        "organisation_number": organisation_number,
        "name": name,
        "legal_form": "AS",
        "municipality": municipality,
        "municipality_number": municipality_number,
        "raw": {
            "registreringsdatoEnhetsregisteret": "2020-01-01",
            "forretningsadresse.kommune": municipality,
            "forretningsadresse.kommunenummer": municipality_number,
            "forretningsadresse.poststed": "Vettre" if municipality == "Asker" else municipality,
            "naeringskode1.kode": "46.900",
        },
        "evidence": {},
    }


def test_s53g_region_map_has_every_specified_region_and_maps_asker() -> None:
    assert set(NEWS_REGION_COUNTIES) == {
        "nord norge", "vestlandet", "sorlandet", "ostlandet", "midt norge", "trondelag",
        "helgeland", "finnmark", "troms", "nordland", "lofoten", "vesteralen", "romsdal",
        "sunnmore", "nordmore", "hardanger", "sogn", "ryfylke", "jaeren", "hedmarken",
        "gudbrandsdalen", "valdres", "hallingdal", "telemark",
    }
    assert county_for_profile(_profile()) == "akershus"
    assert county_for_profile({"municipality": "Asker"}) == "akershus"
    assert mentioned_regions("Anter etablerer seg i Nord-Norge") == {"nord norge"}


def test_s53g_nord_norge_is_withheld_for_asker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIGNALPOST_NEWS_NAME_COLLISION", "0")
    monkeypatch.setenv("SIGNALPOST_NEWS_POISONED_FEED", "0")
    profile = _profile(organisation_number="929265211")

    assert third_party_news._feed_identity_allowed(
        profile,
        "Anter kjøper Olsen Rør AS og etablerer seg i Nord-Norge",
        "",
        "VVS Aktuelt",
    ) is False


def test_s53g_all_anter_items_are_withheld_for_asker() -> None:
    profile = _profile(organisation_number="929265211")
    titles = [
        "Anter kjøper opp Olsen Rør AS i Bardufoss",
        "Anter kjøper opp Olsen Rør i Bardufoss",
        "Anter kjøper Olsen Rør AS og etablerer seg i Nord-Norge",
    ]

    assert all(
        not third_party_news._feed_identity_allowed(profile, title, "Anter kjøper Olsen Rør", "VVS Aktuelt")
        for title in titles
    )


def test_s53g_region_guard_handles_i_fra_and_rollback(monkeypatch: pytest.MonkeyPatch) -> None:
    profile = _profile()

    assert third_party_news._feed_identity_allowed(profile, "Olsen Rør AS flytter i Nord-Norge", "", "VVS") is False
    assert third_party_news._feed_identity_allowed(profile, "Olsen Rør AS kommer fra Nord-Norge", "", "VVS") is False
    monkeypatch.setenv("SIGNALPOST_NEWS_REGION_GUARD", "0")
    assert third_party_news._feed_identity_allowed(
        profile,
        "Olsen Rør AS flytter i Nord-Norge",
        "",
        "VVS",
    ) is True
    assert third_party_news.news_region_guard_enabled({}) is True
    assert third_party_news.news_region_guard_enabled({"SIGNALPOST_NEWS_REGION_GUARD": "0"}) is False


@pytest.mark.parametrize(
    ("municipality", "municipality_number", "region"),
    [("Tromsø", "5501", "Nord-Norge"), ("Bergen", "4601", "Vestlandet"), ("Stavanger", "1103", "Ryfylke")],
)
def test_s53g_matching_region_still_publishes(
    municipality: str,
    municipality_number: str,
    region: str,
) -> None:
    profile = _profile(municipality=municipality, municipality_number=municipality_number)
    assert county_for_profile(profile)
    assert third_party_news._feed_identity_allowed(
        profile,
        f"Olsen Rør AS etablerer seg i {region}",
        "",
        "Lokalavisen",
    ) is True
