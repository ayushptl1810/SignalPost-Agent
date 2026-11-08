"""Deterministic county coverage for Norwegian news-region phrases."""
from __future__ import annotations

import json
import re
import unicodedata
from pathlib import Path
from typing import Any


def _fold(value: Any) -> str:
    text = str(value or "").translate(str.maketrans({"æ": "ae", "Æ": "Ae", "ø": "o", "Ø": "O", "å": "a", "Å": "A"}))
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().casefold()
    return " ".join(re.findall(r"[a-z0-9]+", text))


# County names are the normalized values used by the registry/NAV snapshots.
NEWS_REGION_COUNTIES: dict[str, frozenset[str]] = {
    "nord norge": frozenset({"nordland", "troms", "finnmark"}),
    "vestlandet": frozenset({"vestland", "more og romsdal", "rogaland"}),
    "sorlandet": frozenset({"agder"}),
    "ostlandet": frozenset({"oslo", "akershus", "ostfold", "buskerud", "innlandet", "vestfold", "telemark"}),
    "midt norge": frozenset({"trondelag", "more og romsdal"}),
    "trondelag": frozenset({"trondelag"}),
    "helgeland": frozenset({"nordland"}),
    "finnmark": frozenset({"finnmark"}),
    "troms": frozenset({"troms"}),
    "nordland": frozenset({"nordland"}),
    "lofoten": frozenset({"nordland"}),
    "vesteralen": frozenset({"nordland"}),
    "romsdal": frozenset({"more og romsdal"}),
    "sunnmore": frozenset({"more og romsdal"}),
    "nordmore": frozenset({"more og romsdal"}),
    "hardanger": frozenset({"vestland"}),
    "sogn": frozenset({"vestland"}),
    "ryfylke": frozenset({"rogaland"}),
    "jaeren": frozenset({"rogaland"}),
    "hedmarken": frozenset({"innlandet"}),
    "gudbrandsdalen": frozenset({"innlandet"}),
    "valdres": frozenset({"innlandet"}),
    "hallingdal": frozenset({"buskerud"}),
    "telemark": frozenset({"telemark"}),
}

MUNICIPALITY_COUNTY_PATH = Path(__file__).resolve().parents[3] / "data" / "norwegian-municipality-counties.json"

# Current municipality-number prefixes from the local kommune/registry data.
# These are county codes, not heuristic name matches; unknown codes fail closed
# when a region phrase is present.
COUNTY_BY_MUNICIPALITY_PREFIX: dict[str, str] = {
    "03": "oslo",
    "11": "rogaland",
    "15": "more og romsdal",
    "18": "nordland",
    "21": "svalbard",
    "31": "ostfold",
    "32": "akershus",
    "33": "buskerud",
    "34": "innlandet",
    "39": "vestfold",
    "40": "telemark",
    "42": "agder",
    "46": "vestland",
    "50": "trondelag",
    "55": "troms",
    "56": "finnmark",
}

_REGION_TOKENS = sorted(
    ((region, tuple(region.split())) for region in NEWS_REGION_COUNTIES),
    key=lambda item: (-len(item[1]), item[0]),
)


def _load_municipality_counties(path: Path = MUNICIPALITY_COUNTY_PATH) -> dict[str, dict[str, str]]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        return {"by_number": {}, "by_name": {}}
    if not isinstance(payload, dict):
        return {"by_number": {}, "by_name": {}}
    result: dict[str, dict[str, str]] = {}
    for key in ("by_number", "by_name"):
        value = payload.get(key)
        result[key] = {
            str(identifier): str(county)
            for identifier, county in value.items()
            if isinstance(value, dict) and str(identifier).strip() and str(county).strip()
        } if isinstance(value, dict) else {}
    return result


MUNICIPALITY_COUNTIES = _load_municipality_counties()


def _raw(profile: dict[str, Any]) -> dict[str, Any]:
    value = profile.get("raw")
    return value if isinstance(value, dict) else {}


def county_for_profile(profile: dict[str, Any]) -> str | None:
    """Return the registered county from explicit data or municipality code."""
    raw = _raw(profile)
    for key in (
        "county", "fylke", "forretningsadresse.fylke", "postadresse.fylke",
        "forretningsadresse.county", "postadresse.county",
    ):
        value = _fold(profile.get(key) if key in profile else raw.get(key))
        if value in {county for counties in NEWS_REGION_COUNTIES.values() for county in counties}:
            return value
    for key in ("municipality_number", "forretningsadresse.kommunenummer", "postadresse.kommunenummer"):
        value = str(profile.get(key) if key in profile else raw.get(key) or "")
        digits = "".join(character for character in value if character.isdigit())
        if digits in MUNICIPALITY_COUNTIES["by_number"]:
            return MUNICIPALITY_COUNTIES["by_number"][digits]
        if len(digits) >= 2 and digits[:2] in COUNTY_BY_MUNICIPALITY_PREFIX:
            return COUNTY_BY_MUNICIPALITY_PREFIX[digits[:2]]
    for key in ("municipality", "forretningsadresse.kommune", "postadresse.kommune"):
        value = _fold(profile.get(key) if key in profile else raw.get(key))
        if value in MUNICIPALITY_COUNTIES["by_name"]:
            return MUNICIPALITY_COUNTIES["by_name"][value]
    return None


def mentioned_regions(text: str) -> set[str]:
    """Find only ``i/fra Region`` and ``etablerer seg i Region`` phrases."""
    tokens = _fold(text).split()
    found: set[str] = set()
    for index, token in enumerate(tokens):
        starts = index + 1 if token in {"i", "fra"} else index + 3 if tokens[index:index + 3] == ["etablerer", "seg", "i"] else None
        if starts is None:
            continue
        for region, region_tokens in _REGION_TOKENS:
            if tokens[starts:starts + len(region_tokens)] == list(region_tokens):
                found.add(region)
                break
    return found


def region_conflicts(profile: dict[str, Any], text: str) -> set[str]:
    """Return mentioned regions that do not cover the registered county."""
    regions = mentioned_regions(text)
    if not regions:
        return set()
    county = county_for_profile(profile)
    if not county:
        return regions
    return {region for region in regions if county not in NEWS_REGION_COUNTIES[region]}


__all__ = [
    "COUNTY_BY_MUNICIPALITY_PREFIX",
    "MUNICIPALITY_COUNTY_PATH",
    "MUNICIPALITY_COUNTIES",
    "NEWS_REGION_COUNTIES",
    "county_for_profile",
    "mentioned_regions",
    "region_conflicts",
]
