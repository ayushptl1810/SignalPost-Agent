from __future__ import annotations

import gzip
import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from norway_company_agent.discovery import candidate_domains  # noqa: E402
from norway_company_agent.discovery.external_candidates import (  # noqa: E402
    OVERTURE_SEED_ENV,
    candidate_seed_file_enabled_by_env,
    load_candidate_seed_file,
    overture_seeds_enabled,
)
from scripts.build.convert_overture_seeds import (  # noqa: E402
    build_seed_map,
    encode_seed_map,
    normalize_place_name,
    normalize_postcode,
    place_key,
)
from scripts.run.run_competition_batch import (  # noqa: E402
    OVERTURE_REPORT_ENV,
    _load_candidate_seed_sources,
    _overture_seed_report_counts,
    overture_seed_report_enabled,
)


ORG = "923609016"


def _registry(org: str = ORG, name: str = "Fjell & Fjord AS", postcode: str = "0123") -> dict:
    raw = {
        "organisasjonsnummer": org,
        "navn": name,
        "forretningsadresse.postnummer": postcode,
        "konkurs": "false",
        "underAvvikling": "false",
    }
    return {"organisation_number": org, "name": name, "raw": raw}


def test_normalized_name_and_postcode_match_and_artifact_bytes_are_deterministic() -> None:
    places = [{"name": "Fjell og Fjord AS", "postcode": "0123", "websites": ["https://fjordexample.no/"]}]
    registry = [_registry(name="Fjell og Fjord AS")]

    first, first_stats = build_seed_map(places, registry)
    second, second_stats = build_seed_map(reversed(places), reversed(registry))

    assert normalize_place_name("Fjell & Fjord AS") == "fjell fjord"
    assert normalize_postcode("01 23") == "0123"
    assert place_key("Fjell og Fjord AS", "0123") == ("fjell fjord", "0123")
    assert first == second == {
        ORG: [{"domain": "https://fjordexample.no/", "sources": ["overture_website"]}]
    }
    assert encode_seed_map(first) == encode_seed_map(second)
    assert first_stats == second_stats


def test_wrong_postcode_is_rejected_even_when_name_matches() -> None:
    seeds, stats = build_seed_map(
        [{"name": "Fjell og Fjord AS", "postcode": "9999", "websites": ["https://fjordexample.no/"]}],
        [_registry(name="Fjell og Fjord AS", postcode="0123")],
    )

    assert seeds == {}
    assert stats["unmatched_keys"] == 1


def test_ambiguous_name_and_postcode_is_rejected() -> None:
    seeds, stats = build_seed_map(
        [{"name": "Fjell og Fjord AS", "postcode": "0123", "websites": ["https://fjordexample.no/"]}],
        [_registry(org=ORG, name="Fjell og Fjord AS"), _registry(org="923609024", name="Fjell og Fjord AS")],
    )

    assert seeds == {}
    assert stats["ambiguous_keys"] == 1


def test_overture_kill_switch_is_default_on_and_explicit_zero_off() -> None:
    with patch.dict(os.environ, {}, clear=True):
        assert overture_seeds_enabled() is True
    with patch.dict(os.environ, {OVERTURE_SEED_ENV: "0"}, clear=True):
        assert overture_seeds_enabled() is False
    with patch.dict(os.environ, {"SIGNALPOST_CANDIDATE_SEEDS": "0"}, clear=True):
        assert candidate_seed_file_enabled_by_env() is False


def test_overture_report_counts_merged_seed_rows_by_tag() -> None:
    profiles = [
        {
            "discovery": {
                "candidates": [
                    {"source": "candidate_seed_file", "seed_sources": ["overture_website"], "state": "not_available", "website_status": "failed"},
                    {"source": "candidate_seed_file", "seed_sources": ["overture_website"], "state": "available", "website_status": "available"},
                    {"source": "candidate_seed_file", "seed_sources": ["crawl_orgnr"], "state": "available", "website_status": "available"},
                    {"source": "candidate_seed_file", "seed_sources": ["overture_website"], "state": "not_available", "website_status": "not_available", "block_reason": "other_source_published"},
                ]
            }
        }
    ]

    assert _overture_seed_report_counts(profiles) == {
        "seeds_consulted": 2,
        "seeds_published": 1,
        "verified": 1,
    }


def test_overture_report_has_a_rollback_switch() -> None:
    assert overture_seed_report_enabled({}) is True
    assert overture_seed_report_enabled({OVERTURE_REPORT_ENV: "0"}) is False
    assert _overture_seed_report_counts([], enabled=False) == {
        "seeds_consulted": 0,
        "seeds_published": 0,
        "verified": 0,
    }


def test_all_seed_kill_switch_prevents_overture_loader_call() -> None:
    calls: list[object] = []

    def fake_loader(path: object = None):
        calls.append(path)
        return {}, {"enabled": False, "error": None}

    with patch.dict(os.environ, {"SIGNALPOST_CANDIDATE_SEEDS": "0", OVERTURE_SEED_ENV: "1"}, clear=True):
        with patch("scripts.run.run_competition_batch.load_candidate_seed_file", side_effect=fake_loader):
            candidates, _seed_stats, overture_stats, _path = _load_candidate_seed_sources(discovery_enabled=True)

    assert candidates == {}
    assert Path("data/overture-website-seeds.json.gz") not in calls
    assert overture_stats["error"] == "disabled"


def test_overture_seed_keeps_fill_only_order_and_source_tag() -> None:
    record = {
        "organisation_number": ORG,
        "name": "Fjord Example AS",
        "raw": {"hjemmeside": "", "epostadresse": ""},
        "_external_website_candidates": [{
            "url": "https://fjordexample.no/",
            "source": "candidate_seed_file",
            "seed_sources": ["overture_website"],
        }],
    }

    candidates = candidate_domains(record)
    name_index = next(index for index, item in enumerate(candidates) if item["source"].startswith("name_derived"))
    seed_index = next(index for index, item in enumerate(candidates) if item["source"] == "candidate_seed_file")
    assert name_index < seed_index
    assert candidates[seed_index]["seed_sources"] == ["overture_website"]


def test_encoded_artifact_is_the_existing_loader_shape() -> None:
    raw = encode_seed_map({ORG: [{"domain": "https://fjordexample.no/", "sources": ["overture_website"]}]})
    assert json.loads(gzip.decompress(raw).decode("utf-8")) == {
        ORG: [{"domain": "https://fjordexample.no/", "sources": ["overture_website"]}]
    }


def test_overture_artifact_uses_existing_loader_and_sidecar(tmp_path: Path) -> None:
    artifact = tmp_path / "overture-website-seeds.json.gz"
    artifact.write_bytes(encode_seed_map({ORG: [{"domain": "https://fjordexample.no/", "sources": ["overture_website"]}]}))
    artifact.with_name("overture-website-seeds.meta.json").write_text(
        json.dumps({"input_built_at": "2026-10-21.0", "output_sha256": "a" * 64, "source_counts": {"overture_website": 1}}),
        encoding="utf-8",
    )

    loaded, stats = load_candidate_seed_file(artifact)

    assert loaded[ORG][0]["seed_sources"] == ["overture_website"]
    assert stats["meta"]["input_built_at"] == "2026-10-21.0"
