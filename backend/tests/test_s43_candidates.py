from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from norway_company_agent.discovery import candidate_domains, process_record  # noqa: E402
from norway_company_agent.discovery.external_candidates import load_wikidata_cache  # noqa: E402
from norway_company_agent.web.candidates import name_domain_variants  # noqa: E402


def _profile(name: str) -> dict:
    return {
        "organisation_number": "923609016",
        "name": name,
        "website": "",
        "raw": {"forretningsadresse.postnummer": "0123", "forretningsadresse.poststed": "Oslo"},
        "evidence": {},
    }


def _site(url: str, text: str) -> dict:
    return {"status": "available", "source_url": url, "value": {"final_url": url, "title": text, "main_text_excerpt": text, "pages": []}}


def test_s43_name_guesses_fold_accents_skip_generic_one_word_and_keep_acronyms() -> None:
    assert "elanakeri" in name_domain_variants("Élan Åkeri AS")
    assert name_domain_variants("Service AS") == []
    assert "abk" in name_domain_variants("ABK AS")


def test_s52_unicode_acronym_boundary_does_not_split_norwegian_names() -> None:
    for name, fragments in (
        ("BJØRN AS", ("bj", "rn")),
        ("GÅRD AS", ("rd",)),
        ("OLSSØN CONSULTING AS", ("olss",)),
    ):
        variants = name_domain_variants(name)
        assert all(fragment not in variants and f"{fragment}-as" not in variants for fragment in fragments)
    assert "abc" in name_domain_variants("ABC BYGG AS")


def test_s43_name_guess_cap_marks_part_of_name_candidates() -> None:
    found = candidate_domains(_profile("Kencha Byggservice AS"))
    partial = [item for item in found if item["domain"] == "kencha.no"]
    assert partial and partial[0]["part_of_name"] is True
    assert len([item for item in found if item["source"].startswith("name_derived")]) <= 6


def test_s43_partial_name_domain_without_full_name_or_registry_contact_cannot_publish() -> None:
    profile = _profile("Kencha Byggservice AS")
    candidates = candidate_domains(profile)
    target = next(item for item in candidates if item["domain"] == "kencha.no")
    result = process_record(
        profile,
        gate="g4",
        resolved_domains={target["domain"]: {"resolved": True}},
        fetcher=lambda url, **_kwargs: (_site(url, "Kencha official services"), {"requests": 1, "bytes": 20}),
    )
    row = next(item for item in result["candidates"] if item["domain"] == "kencha.no")
    assert row["part_of_name"] is True
    assert row["part_name_proof"] is False
    assert result["states"]["official_website_g4"] != "available"


def test_s43_wikidata_cache_is_org_keyed_and_carries_quote_hash_and_social(tmp_path: Path) -> None:
    path = tmp_path / "wikidata.tsv"
    quote = '{"orgnr":{"value":"923609016"},"website":{"value":"https://example.no/"}}'
    path.write_text(
        "organisation_number\tp856_url\tp2013_url\tp2003_url\tp2002_url\tp4264_url\tretrieved_at\tresponse_sha256\tsource_quote\n"
        f"923609016\thttps://example.no/\thttps://facebook.com/example\t\t\thttps://www.linkedin.com/company/example\t2026-10-23T00:00:00Z\t{'a' * 64}\t{quote}\n",
        encoding="utf-8",
    )
    candidates, stats = load_wikidata_cache(path)
    assert stats["organisations"] == 1
    assert stats["candidates"] == 1
    item = candidates["923609016"][0]
    assert item["source"] == "wikidata_p856_cache"
    assert {link["platform"] for link in item["wikidata_social_links"]} == {"facebook", "linkedin"}
    assert item["wikidata_proof"]["quote"]["exact"] == quote
    assert len(item["wikidata_proof"]["content_sha256"]) == 64


def test_s43_wikidata_cache_kill_switch_is_fail_open(tmp_path: Path) -> None:
    path = tmp_path / "wikidata.tsv"
    path.write_text("organisation_number\tp856_url\n", encoding="utf-8")
    with patch.dict(os.environ, {"SIGNALPOST_WIKIDATA_CACHE": "0"}, clear=False):
        candidates, stats = load_wikidata_cache(path)
    assert candidates == {}
    assert stats["enabled"] is False
    assert stats["error"] == "disabled"
