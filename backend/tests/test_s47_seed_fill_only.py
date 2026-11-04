from __future__ import annotations

import copy
import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from norway_company_agent.discovery import candidate_domains, process_record  # noqa: E402
from scripts.analysis.compare_runs import main as compare_main, compare_runs  # noqa: E402
from scripts.run.run_competition_batch import _merge_discovery_metrics  # noqa: E402


def _record(*, org: str, name: str, seed_url: str | None = None) -> dict:
    external = []
    if seed_url:
        external.append({"url": seed_url, "source": "candidate_seed_file", "seed_sources": ["crawl_orgnr"]})
    return {
        "organisation_number": org,
        "name": name,
        "website": "",
        "municipality": "Oslo",
        "raw": {
            "forretningsadresse.adresse": "Main Street 1",
            "forretningsadresse.postnummer": "0123",
            "forretningsadresse.poststed": "Oslo",
            "epostadresse": "",
        },
        "evidence": {},
        "_external_website_candidates": external,
    }


def _site(url: str, text: str) -> dict:
    return {
        "status": "available",
        "source_url": url,
        "retrieved_at": "2026-11-04T00:00:00Z",
        "content_sha256": "b" * 64,
        "value": {
            "final_url": url,
            "title": text,
            "main_text_excerpt": text,
            "identity_text_excerpt": text,
            "pages": [],
        },
    }


def _resolved(record: dict) -> dict[str, dict[str, bool]]:
    return {item["domain"]: {"resolved": True} for item in candidate_domains(record)}


def _published_url(result: dict) -> str | None:
    evidence = (result.get("website") or {}).get("evidence") or {}
    value = evidence.get("value") or {}
    return value.get("final_url") or evidence.get("source_url")


def test_seed_cannot_displace_name_verified_site_and_is_not_fetched() -> None:
    record_with_seed = _record(org="923609016", name="Example Drift AS", seed_url="https://seed.no/")
    record_without_seed = _record(org="923609016", name="Example Drift AS")
    calls: list[str] = []

    def fetcher(url: str, **_kwargs: object):
        calls.append(url)
        if "seed.no" in url:
            return _site(url, "Example Drift AS Org.nr 923609016"), {"requests": 1, "bytes": 10}
        if "exampledrift.no" in url:
            return _site(url, "Example Drift AS Org.nr 923609016"), {"requests": 1, "bytes": 10}
        return {"status": "failed", "source_url": url}, {"requests": 1, "bytes": 0, "failure_kind": "connect"}

    seeded = process_record(record_with_seed, gate="g3", resolved_domains=_resolved(record_with_seed), fetcher=fetcher)
    baseline = process_record(record_without_seed, gate="g3", resolved_domains=_resolved(record_without_seed), fetcher=fetcher)

    assert _published_url(seeded) == _published_url(baseline) == "https://exampledrift.no/"
    assert "https://seed.no/" not in calls
    assert seeded["metrics"]["seeds_skipped_other_source_won"] == 1


def test_seed_fill_uses_at_most_two_candidates_per_organisation() -> None:
    record = _record(org="923609074", name="Example Cap AS", seed_url="https://one-seed.no/")
    record["_external_website_candidates"].extend([
        {"url": "https://two-seed.no/", "source": "candidate_seed_file", "seed_sources": ["crawl_orgnr"]},
        {"url": "https://three-seed.no/", "source": "candidate_seed_file", "seed_sources": ["crawl_orgnr"]},
    ])

    seeds = [item for item in candidate_domains(record) if item["source"] == "candidate_seed_file"]

    assert [item["domain"] for item in seeds] == ["one-seed.no", "two-seed.no"]


def test_seed_fills_gap_after_all_non_seed_sources_fail() -> None:
    record = _record(org="923609025", name="Example Gap AS", seed_url="https://gap-seed.no/")

    def fetcher(url: str, **_kwargs: object):
        if "gap-seed.no" in url:
            return _site(url, "Example Gap AS Org.nr 923609025"), {"requests": 1, "bytes": 10}
        return {"status": "failed", "source_url": url}, {"requests": 1, "bytes": 0, "failure_kind": "connect"}

    result = process_record(record, gate="g3", resolved_domains=_resolved(record), fetcher=fetcher)

    assert _published_url(result) == "https://gap-seed.no/"
    assert result["metrics"]["seeds_consulted"] == 1
    assert result["metrics"]["seeds_published"] == 1
    assert result["metrics"]["seed_fetch_errors"] == 0
    assert result["metrics"]["seed_fetch_timeouts"] == 0


def test_seed_timeout_does_not_change_non_seed_claims() -> None:
    record_with_seed = _record(org="923609033", name="Example Timeout AS", seed_url="https://timeout-seed.no/")
    record_without_seed = _record(org="923609033", name="Example Timeout AS")

    def fetcher(url: str, **_kwargs: object):
        if "timeout-seed.no" in url:
            raise TimeoutError("fixture timeout")
        return {"status": "failed", "source_url": url}, {"requests": 1, "bytes": 0, "failure_kind": "connect"}

    seeded = process_record(record_with_seed, gate="g3", resolved_domains=_resolved(record_with_seed), fetcher=fetcher)
    baseline = process_record(record_without_seed, gate="g3", resolved_domains=_resolved(record_without_seed), fetcher=fetcher)

    for key in ("claims", "states", "website", "website_g4"):
        assert seeded[key] == baseline[key]
    assert seeded["metrics"]["seed_fetch_timeouts"] == 1
    assert seeded["metrics"]["seed_fetch_errors"] == 0
    assert seeded["metrics"]["seeds_published"] == 0


def test_seed_on_websites_are_a_superset_without_changing_existing_values() -> None:
    records = [
        _record(org="923609041", name="Alpha Drift AS", seed_url="https://alpha-seed.no/"),
        _record(org="923609052", name="Beta Gap AS", seed_url="https://beta-seed.no/"),
        _record(org="923609063", name="Gamma Empty AS", seed_url="https://gamma-seed.no/"),
    ]

    def run(record: dict, *, with_seed: bool) -> dict:
        current = copy.deepcopy(record)
        if not with_seed:
            current["_external_website_candidates"] = []

        def fetcher(url: str, **_kwargs: object):
            if "alpha-seed.no" in url or "alphadrift.no" in url:
                return _site(url, "Alpha Drift AS Org.nr 923609041"), {"requests": 1, "bytes": 10}
            if "beta-seed.no" in url:
                return _site(url, "Beta Gap AS Org.nr 923609052"), {"requests": 1, "bytes": 10}
            return {"status": "failed", "source_url": url}, {"requests": 1, "bytes": 0, "failure_kind": "connect"}

        return process_record(current, gate="g3", resolved_domains=_resolved(current), fetcher=fetcher)

    off = {record["organisation_number"]: _published_url(run(record, with_seed=False)) for record in records}
    on = {record["organisation_number"]: _published_url(run(record, with_seed=True)) for record in records}
    off_published = {(org, url) for org, url in off.items() if url}
    on_published = {(org, url) for org, url in on.items() if url}

    assert off_published <= on_published
    assert all(on[org] == url for org, url in off.items() if url)
    assert on["923609052"] == "https://beta-seed.no/"


def test_compare_runs_reports_identity_and_returns_nonzero_for_website_regression(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    before = tmp_path / "before.jsonl"
    after = tmp_path / "after.jsonl"
    before.write_text(
        json.dumps({
            "organisation_number": "923609016",
            "claims": [{"field": "official_website", "availability": "available", "value": "https://old.example/"}],
        }) + "\n",
        encoding="utf-8",
    )
    after.write_text(
        "\n".join([
            json.dumps({
                "organisation_number": "923609016",
                "claims": [{"field": "official_website", "availability": "available", "value": "https://new.example/"}],
            }),
            json.dumps({
                "organisation_number": "923609025",
                "claims": [{
                    "field": "official_website",
                    "availability": "available",
                    "value": "https://filled.example/",
                    "value_details": {"pages": [{"identity_assessment": {
                        "status": "exact",
                        "score": 0.95,
                        "organisation_number_on_page": True,
                        "matched_tokens": ["example", "gap"],
                    }}]},
                }],
            }),
        ]) + "\n",
        encoding="utf-8",
    )

    report = compare_runs(before, after)
    assert report["official_website_regressions"] == [{
        "organisation_number": "923609016",
        "kind": "changed",
        "before": ["https://old.example/"],
        "after": ["https://new.example/"],
    }]
    assert report["official_website_regression_counts"] == {"lost": 0, "changed": 1}
    assert report["newly_published_websites"] == [{
        "organisation_number": "923609025",
        "url": "https://filled.example/",
        "identity_assessment": {
            "status": "exact",
            "score": 0.95,
            "organisation_number_on_page": True,
            "matched_tokens": ["example", "gap"],
        },
    }]

    with patch.object(sys, "argv", ["compare_runs.py", "--before", str(before), "--after", str(after)]):
        with pytest.raises(SystemExit) as raised:
            compare_main()
    assert raised.value.code == 1
    captured = capsys.readouterr()
    assert "923609016" in captured.out
    assert "official_website changed: 1" in captured.err
    assert "official_website lost: 0" in captured.err


def test_seed_run_report_counters_aggregate_from_discovery_metrics() -> None:
    target = {}
    _merge_discovery_metrics(target, {"metrics": {
        "seeds_consulted": 2,
        "seeds_skipped_other_source_won": 3,
        "seeds_published": 1,
        "seed_fetch_errors": 1,
        "seed_fetch_timeouts": 1,
    }})
    assert {key: target[key] for key in (
        "seeds_consulted",
        "seeds_skipped_other_source_won",
        "seeds_published",
        "seed_fetch_errors",
        "seed_fetch_timeouts",
    )} == {
        "seeds_consulted": 2,
        "seeds_skipped_other_source_won": 3,
        "seeds_published": 1,
        "seed_fetch_errors": 1,
        "seed_fetch_timeouts": 1,
    }
