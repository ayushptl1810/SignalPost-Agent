from __future__ import annotations

import copy
import gc
import sys
import tracemalloc
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from norway_company_agent.discovery import candidate_domains, process_record  # noqa: E402
from scripts.run.run_competition_batch import _merge_discovery_metrics  # noqa: E402


def _record(*, org: str, name: str, seeds: list[str] | None = None, registry_url: str = "") -> dict:
    return {
        "organisation_number": org,
        "name": name,
        "website": registry_url,
        "municipality": "Oslo",
        "raw": {
            "hjemmeside": registry_url,
            "forretningsadresse.adresse": "Main Street 1",
            "forretningsadresse.postnummer": "0123",
            "forretningsadresse.poststed": "Oslo",
            "epostadresse": "",
        },
        "evidence": {},
        "_external_website_candidates": [
            {"url": url, "source": "candidate_seed_file", "seed_sources": ["crawl_orgnr"]}
            for url in seeds or []
        ],
    }


def _site(url: str, text: str, *, pages: list[dict] | None = None) -> dict:
    return {
        "status": "available",
        "source_url": url,
        "retrieved_at": "2026-11-04T00:00:00Z",
        "content_sha256": "a" * 64,
        "value": {
            "final_url": url,
            "title": text,
            "main_text_excerpt": text,
            "identity_text_excerpt": text,
            "pages": pages or [],
        },
    }


def _failed(url: str) -> tuple[dict, dict]:
    return {"status": "failed", "source_url": url}, {"requests": 1, "bytes": 0, "failure_kind": "connect"}


def _resolved(record: dict) -> dict[str, dict[str, bool]]:
    return {item["domain"]: {"resolved": True} for item in candidate_domains(record)}


def _published_url(result: dict) -> str | None:
    evidence = (result.get("website") or {}).get("evidence") or {}
    value = evidence.get("value") or {}
    return value.get("final_url") or evidence.get("source_url")


def _stable_publication(result: dict) -> dict:
    return {
        "website": result.get("website"),
        "website_g4": result.get("website_g4"),
        "claims": result.get("claims"),
        "states": result.get("states"),
    }


def test_name_candidate_is_untouched_and_voso_style_seed_is_not_fetched() -> None:
    record = _record(
        org="933793311",
        name="Voso AS",
        seeds=["https://voso.no/", "https://gusto.no/"],
    )
    candidates = candidate_domains(record)
    name_candidate = next(item for item in candidates if item["domain"] == "voso.no" and item["source"] == "name_derived_no")
    seed_candidate = next(item for item in candidates if item["domain"] == "voso.no" and item["source"] == "candidate_seed_file")
    assert name_candidate.get("part_of_name", False) is False
    assert seed_candidate["seed_sources"] == ["crawl_orgnr"]
    assert candidates.index(name_candidate) < candidates.index(seed_candidate)
    assert next(item for item in candidates if item["domain"] == "gusto.no")["source"] == "candidate_seed_file"

    calls: list[tuple[str, int]] = []

    def fetcher(url: str, **kwargs: object):
        calls.append((url, int(kwargs.get("max_secondary_pages") or 0)))
        if "voso.no" in url:
            return _site(url, "Voso AS Org.nr 933793311 Main Street 1 0123 Oslo"), {"requests": 1, "bytes": 10}
        return _failed(url)

    seeded = process_record(record, gate="g3", resolved_domains=_resolved(record), fetcher=fetcher)
    baseline_record = copy.deepcopy(record)
    baseline_record["_external_website_candidates"] = []
    baseline = process_record(baseline_record, gate="g3", resolved_domains=_resolved(baseline_record), fetcher=fetcher)

    assert _stable_publication(seeded) == _stable_publication(baseline)
    assert all("gusto.no" not in url for url, _secondary_pages in calls)
    assert seeded["metrics"]["seeds_skipped_other_source_won"] == 2
    assert not any(item["source"] == "candidate_seed_file" and item["fetch_attempted"] for item in seeded["candidates"])


def test_name_failure_allows_strong_seed_second_look_with_three_secondary_pages() -> None:
    record = _record(org="929872827", name="Najoda AS", seeds=["https://najoda.no/"])
    calls: list[tuple[str, int, float, float | None]] = []

    def fetcher(url: str, **kwargs: object):
        secondary_pages = int(kwargs.get("max_secondary_pages") or 0)
        calls.append((url, secondary_pages, float(kwargs["timeout"]), kwargs.get("max_total_seconds")))
        homepage = "Najoda AS tilbyr prosjektarbeid, rådgivning og drift for kunder i hele Norge. Kontakt oss for mer informasjon."
        if secondary_pages == 0:
            return _site(url, homepage), {"requests": 1, "bytes": 10}
        page = {
            "url": "https://najoda.no/kontakt",
            "title": "Kontakt Najoda AS",
            "main_text_excerpt": "Kontakt Najoda AS Org.nr 929872827",
            "identity_text_excerpt": "Kontakt Najoda AS Org.nr 929872827",
        }
        return _site(url, homepage, pages=[page]), {"requests": 2, "bytes": 20}

    result = process_record(record, gate="g3", resolved_domains=_resolved(record), fetcher=fetcher)

    assert _published_url(result) == "https://najoda.no/"
    assert [secondary_pages for _url, secondary_pages, _timeout, _total in calls[:-1]] == [0, 0, 0, 0]
    assert calls[-1][1] == 3
    assert calls[-1][2] == 10.0
    assert calls[-1][3] == 9.0
    najoda_calls = [item for item in calls if "najoda.no" in item[0]]
    assert [item[1] for item in najoda_calls] == [0, 3]
    seed_result = next(item for item in result["candidates"] if item["source"] == "candidate_seed_file")
    assert seed_result["fetch_mode"] == "seed"
    assert result["metrics"]["seed_re_evaluations"] == 1
    assert result["metrics"]["seed_re_evaluation_published"] == 1


def test_seed_re_evaluation_is_not_starved_by_ordinary_seed_budget() -> None:
    record = _record(
        org="929872827",
        name="Najoda AS",
        seeds=["https://najoda.no/", "https://other-seed.no/"],
    )
    calls: list[tuple[str, int, float, float | None]] = []

    def fetcher(url: str, **kwargs: object):
        calls.append((url, int(kwargs.get("max_secondary_pages") or 0), float(kwargs["timeout"]), kwargs.get("max_total_seconds")))
        return _failed(url)

    result = process_record(record, gate="g3", resolved_domains=_resolved(record), fetcher=fetcher)

    reeval = next(item for item in calls if "najoda.no" in item[0] and item[1] == 3)
    ordinary = next(item for item in calls if "other-seed.no" in item[0])
    assert reeval[2:] == (10.0, 9.0)
    assert ordinary[2] == 10.0
    assert ordinary[3] is not None and float(ordinary[3]) <= 8.0
    assert result["metrics"]["seed_re_evaluations"] == 1


def test_mixed_seed_fixture_is_a_website_superset_without_changed_values() -> None:
    records = [
        _record(org="923609016", name="Registry Winner AS", seeds=["https://registry-seed.no/"], registry_url="https://registry.no/"),
        _record(org="923609025", name="Name Winner AS", seeds=["https://namewinner-seed.no/" ]),
        _record(org="923609036", name="Seed Only AS", seeds=["https://seed-only.no/" ]),
    ]

    def run(record: dict, *, seeds_on: bool) -> dict:
        current = copy.deepcopy(record)
        if not seeds_on:
            current["_external_website_candidates"] = []

        def fetcher(url: str, **_kwargs: object):
            if "registry.no" in url:
                return _site(url, "Registry Winner AS Org.nr 923609016 Main Street 1 0123 Oslo"), {"requests": 1, "bytes": 10}
            if "namewinner.no" in url:
                return _site(url, "Name Winner AS Org.nr 923609025 Main Street 1 0123 Oslo"), {"requests": 1, "bytes": 10}
            if "seed-only.no" in url:
                return _site(url, "Seed Only AS Org.nr 923609036 Main Street 1 0123 Oslo"), {"requests": 1, "bytes": 10}
            return _failed(url)

        return process_record(current, gate="g3", resolved_domains=_resolved(current), fetcher=fetcher)

    off = {record["organisation_number"]: _published_url(run(record, seeds_on=False)) for record in records}
    on = {record["organisation_number"]: _published_url(run(record, seeds_on=True)) for record in records}
    assert {(org, url) for org, url in off.items() if url} <= {(org, url) for org, url in on.items() if url}
    assert all(on[org] == url for org, url in off.items() if url)
    assert on["923609036"] == "https://seed-only.no/"


def test_seed_phase_does_not_retain_secondary_body_per_company() -> None:
    record = _record(org="923609074", name="Memory Gap AS", seeds=["https://memory-seed.no/"])

    def traced_run(*, seeds_on: bool) -> tuple[int, int]:
        current = copy.deepcopy(record)
        if not seeds_on:
            current["_external_website_candidates"] = []

        def fetcher(url: str, **_kwargs: object):
            if "memory-seed.no" in url:
                large = "x" * 2_000_000
                return {
                    "status": "failed",
                    "source_url": url,
                    "value": {"main_text_excerpt": large, "pages": [{"main_text_excerpt": large}]},
                }, {"requests": 1, "bytes": len(large), "failure_kind": "connect"}
            return _failed(url)

        gc.collect()
        tracemalloc.start()
        result = process_record(current, gate="g3", resolved_domains=_resolved(current), fetcher=fetcher)
        current_bytes, _peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        retained_bytes = len(repr(result).encode("utf-8"))
        return current_bytes, retained_bytes

    baseline_current, baseline_retained = traced_run(seeds_on=False)
    seeded_current, seeded_retained = traced_run(seeds_on=True)
    assert seeded_retained - baseline_retained < 100_000
    assert seeded_current - baseline_current < 250_000


def test_run_report_aggregates_seed_reevaluation_counters() -> None:
    target: dict = {}
    _merge_discovery_metrics(target, {"metrics": {
        "seed_re_evaluations": 2,
        "seed_re_evaluation_published": 1,
    }})
    assert target["seed_re_evaluations"] == 2
    assert target["seed_re_evaluation_published"] == 1

