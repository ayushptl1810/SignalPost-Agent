from __future__ import annotations

import gzip
import hashlib
import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from norway_company_agent.discovery import candidate_domains, process_record  # noqa: E402
from norway_company_agent.discovery.constraints import enforce_domain_uniqueness  # noqa: E402
from norway_company_agent.discovery import external_candidates as seed_loader  # noqa: E402
from scripts.analysis.compare_runs import compare_runs  # noqa: E402
from scripts.build.convert_kilde_seeds import convert  # noqa: E402
from scripts.run.run_competition_batch import _accepted_seed_source_counts  # noqa: E402


ORG = "923609016"


def _write_gzip_json(path: Path, payload: object) -> None:
    with gzip.open(path, "wt", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))


def test_converter_orders_caps_filters_and_is_reproducible(tmp_path: Path) -> None:
    source = tmp_path / "kilde.json.gz"
    payload = {
        "built_at": "2026-10-13T10:40:19Z",
        "seeds": {
            ORG: [
                {"domain": "weak.no", "sources": ["commoncrawl_domain"]},
                {"domain": "blocked.proff.no", "sources": ["crawl_orgnr"]},
                {"domain": "signals.no", "sources": ["crawl_signals"]},
                {"domain": "phone.no", "sources": ["crawl_phone_email"]},
                {"domain": "strong.no", "sources": ["crawl_orgnr"]},
                {"domain": "osm.no", "sources": ["osm_orgnr"]},
                {"domain": "proff.no", "sources": ["crawl_orgnr"]},
            ],
            "123": [{"domain": "ignored.no", "sources": ["crawl_orgnr"]}],
        },
    }
    _write_gzip_json(source, payload)
    output_a = tmp_path / "a.json.gz"
    output_b = tmp_path / "b.json.gz"

    summary_a = convert(source, output_a)
    summary_b = convert(source, output_b)

    with gzip.open(output_a, "rt", encoding="utf-8") as handle:
        rows = json.load(handle)
    assert [item["domain"] for item in rows[ORG]] == [
        "https://strong.no/",
        "https://phone.no/",
        "https://signals.no/",
    ]
    assert all("proff.no" not in item["domain"] for item in rows[ORG])
    assert ORG in rows and "123" not in rows
    assert summary_a["domain_count"] == 3
    assert summary_a["source_counts"] == {
        "crawl_orgnr": 1,
        "crawl_phone_email": 1,
        "crawl_signals": 1,
    }
    assert summary_a["output_sha256"] == summary_b["output_sha256"]
    assert hashlib.sha256(output_a.read_bytes()).hexdigest() == summary_a["output_sha256"]
    assert output_a.read_bytes() == output_b.read_bytes()


def test_loader_default_path_kill_switch_missing_and_malformed(tmp_path: Path) -> None:
    default_path = tmp_path / "website-candidate-seeds.json.gz"
    _write_gzip_json(default_path, {ORG: [{"domain": "seed.no", "sources": ["crawl_orgnr"]}]})
    meta_path = tmp_path / "website-candidate-seeds.meta.json"
    meta_path.write_text(
        json.dumps({"input_sha256": "i" * 64, "output_sha256": "o" * 64, "input_built_at": "2026-10-13T00:00:00Z"}),
        encoding="utf-8",
    )
    with patch.dict(os.environ, {}, clear=True), patch.object(seed_loader, "DEFAULT_CANDIDATE_SEED_PATH", default_path), patch.object(seed_loader, "CANDIDATE_SEEDS_DEFAULT_ENABLED", True):
        candidates, stats = seed_loader.load_candidate_seed_file()
    assert candidates[ORG][0]["seed_sources"] == ["crawl_orgnr"]
    assert stats["meta"]["output_sha256"] == "o" * 64
    assert stats["input_sha256"] == "i" * 64

    with patch.dict(os.environ, {"SIGNALPOST_CANDIDATE_SEEDS": "0"}, clear=True):
        candidates, stats = seed_loader.load_candidate_seed_file()
    assert candidates == {}
    assert stats["enabled"] is False and stats["error"] == "disabled"
    with patch.dict(os.environ, {"SIGNALPOST_CANDIDATE_SEEDS": ""}, clear=True):
        candidates, stats = seed_loader.load_candidate_seed_file()
    assert candidates == {}
    assert stats["enabled"] is False

    missing, missing_stats = seed_loader.load_candidate_seed_file(tmp_path / "missing.json.gz")
    assert missing == {}
    assert missing_stats["error"] == "FileNotFoundError"
    malformed = tmp_path / "malformed.json.gz"
    malformed.write_bytes(b"not gzip")
    loaded, malformed_stats = seed_loader.load_candidate_seed_file(malformed)
    assert loaded == {}
    assert malformed_stats["error"] == "BadGzipFile"


def _profile(*, org: str = ORG, name: str = "Example Drift AS", seed_url: str = "https://seed.no/") -> dict:
    return {
        "organisation_number": org,
        "name": name,
        "website": "",
        "municipality": "Oslo",
        "raw": {
            "forretningsadresse.adresse": "Main Street 1",
            "forretningsadresse.postnummer": "0123",
            "forretningsadresse.poststed": "Oslo",
            "epostadresse": "post@example.no",
        },
        "evidence": {},
        "_external_website_candidates": [{"url": seed_url, "source": "candidate_seed_file", "seed_sources": ["crawl_orgnr"]}],
    }


def _site(url: str, text: str) -> dict:
    return {
        "status": "available",
        "source_url": url,
        "retrieved_at": "2026-10-01T00:00:00Z",
        "content_sha256": "a" * 64,
        "value": {
            "final_url": url,
            "title": text,
            "main_text_excerpt": text,
            "identity_text_excerpt": text,
            "pages": [],
        },
    }


def test_seed_identity_gate_rejects_wrong_company_and_publishes_verified_live_fetch() -> None:
    calls: list[str] = []

    def fetcher(url: str, **_kwargs: object):
        calls.append(url)
        return _site(url, "Other Company AS Org.nr 999999999"), {"requests": 1, "bytes": 10}

    rejected = process_record(_profile(), gate="g4", resolved_domains={"seed.no": {"resolved": True}}, fetcher=fetcher)
    assert rejected["states"]["official_website_g4"] != "available"

    def matching_fetcher(url: str, **_kwargs: object):
        return _site(url, "Example Drift AS Org.nr 923609016 Main Street 1 0123 Oslo"), {"requests": 1, "bytes": 10}

    accepted = process_record(_profile(), gate="g3", resolved_domains={"seed.no": {"resolved": True}}, fetcher=matching_fetcher)
    assert accepted["states"]["official_website"] == "available"
    candidate = next(item for item in accepted["candidates"] if item["source"] == "candidate_seed_file")
    assert candidate["seed_sources"] == ["crawl_orgnr"]
    assert accepted["website"]["evidence"]["source_url"] == "https://seed.no/"
    assert accepted["website"]["evidence"]["retrieved_at"] == "2026-10-01T00:00:00Z"
    assert accepted["website"]["evidence"]["content_sha256"] == "a" * 64


def test_seed_candidates_are_after_stronger_sources_and_do_not_displace_registry() -> None:
    profile = _profile(seed_url="https://seed.no/")
    profile["website"] = "https://registry.no/"
    profile["raw"]["hjemmeside"] = "https://registry.no/"
    seen: list[str] = []

    def fetcher(url: str, **_kwargs: object):
        seen.append(url)
        return _site(url, "Example Drift AS Org.nr 923609016 Main Street 1 0123 Oslo"), {"requests": 1, "bytes": 10}

    candidates = candidate_domains(profile)
    sources = [item["source"] for item in candidates]
    assert sources.index("registry_website") < sources.index("candidate_seed_file")
    result = process_record(profile, gate="g4", resolved_domains={item["domain"]: {"resolved": True} for item in candidates}, fetcher=fetcher)
    assert result["states"]["official_website_g4"] == "available"
    assert "https://seed.no/" not in seen


def test_seed_phase_runs_before_name_guesses_when_stronger_candidates_fail() -> None:
    profile = _profile(seed_url="https://seed.no/")
    candidates = candidate_domains(profile)
    seen: list[str] = []

    def fetcher(url: str, **_kwargs: object):
        seen.append(url)
        if "seed.no" in url or "example.no" in url:
            return {"status": "failed", "source_url": url}, {"requests": 1, "bytes": 0, "failure_kind": "connect"}
        return _site(url, "Example Drift AS Org.nr 923609016 Main Street 1 0123 Oslo"), {"requests": 1, "bytes": 10}

    process_record(
        profile,
        gate="g3",
        resolved_domains={item["domain"]: {"resolved": True} for item in candidates},
        fetcher=fetcher,
    )
    seed_index = next(index for index, url in enumerate(seen) if "seed.no" in url)
    name_index = next(index for index, url in enumerate(seen) if "exampledrift.no" in url)
    assert seed_index < name_index


def test_shared_seed_domain_is_demoted_for_both_organisations() -> None:
    profiles = []
    for org, name in (("923609016", "First Company AS"), ("923609025", "Second Company AS")):
        row = {
            "organisation_number": org,
            "name": name,
            "evidence": {
                "website": {
                    "status": "available",
                    "source_url": "https://shared.no/",
                    "value": {"final_url": "https://shared.no/", "title": name, "main_text_excerpt": name},
                }
            },
            "claims": {"official_website": {"final_url": "https://shared.no/"}},
            "discovery": {"candidates": [{"source": "candidate_seed_file", "state": "available", "seed_sources": ["crawl_orgnr"]}]},
        }
        profiles.append(row)
    conflicts = enforce_domain_uniqueness(profiles)
    assert len(conflicts) == 2
    assert all((row["evidence"]["website"]["status"] == "not_found") for row in profiles)
    assert all("official_website" not in row["claims"] for row in profiles)


def test_compare_runs_reports_family_deltas_and_new_urls(tmp_path: Path) -> None:
    before = tmp_path / "before.jsonl"
    after = tmp_path / "after.jsonl"
    before.write_text(
        json.dumps({"organisation_number": ORG, "claims": [{"field": "official_website", "availability": "available", "value": "https://old.example/"}]}) + "\n",
        encoding="utf-8",
    )
    after.write_text(
        "\n".join([
            json.dumps({"organisation_number": ORG, "claims": [{"field": "official_website", "availability": "available", "value": "https://old.example/"}]}),
            json.dumps({"organisation_number": "923609025", "claims": [{"field": "official_website", "availability": "available", "value": "https://new.example/"}, {"field": "social_profile", "availability": "available", "value": "https://social.example/profile"}]}),
        ]) + "\n",
        encoding="utf-8",
    )
    report = compare_runs(before, after)
    assert report["families"]["official_website"] == {"before": 1, "after": 2, "delta": 1}
    assert report["families"]["social_profile"] == {"before": 0, "after": 1, "delta": 1}
    assert report["newly_published_websites"] == [{"organisation_number": "923609025", "url": "https://new.example/"}]


def test_run_report_acceptance_counts_only_seed_sites_left_after_uniqueness() -> None:
    profiles = [
        {
            "evidence": {"website": {"status": "available"}},
            "discovery": {"candidates": [{"source": "candidate_seed_file", "state": "available", "seed_sources": ["crawl_orgnr", "commoncrawl"]}]},
        },
        {
            "evidence": {"website": {"status": "not_found"}},
            "discovery": {"candidates": [{"source": "candidate_seed_file", "state": "available", "seed_sources": ["nav"]}]},
        },
    ]
    assert _accepted_seed_source_counts(profiles) == {"commoncrawl": 1, "crawl_orgnr": 1}
