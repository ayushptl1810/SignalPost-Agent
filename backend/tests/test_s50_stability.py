from __future__ import annotations

import sys
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from scripts.run.run_competition_batch import (  # noqa: E402
    _second_chance_failure_kind_counts,
    _second_chance_retry_orgs,
    _second_chance_selection_reason_counts,
    resolve_transient_retry_enabled,
)
from scripts.analysis.compare_runs import compare_runs  # noqa: E402
from norway_company_agent.discovery import candidate_domains  # noqa: E402


def _candidate(source: str, *, failure_kind: str | None = None, status_code: int | None = None, failure_class: str | None = "transient", **extra: object) -> dict:
    return {
        "source": source,
        "requested_url": f"https://{source}.example/",
        "state": "failed",
        "website_status": "failed",
        "failure_kind": failure_kind,
        "status_code": status_code,
        "failure_class": failure_class,
        **extra,
    }


def test_s50_transient_retry_selects_only_allowed_sources_and_failure_kinds() -> None:
    state = {
        "registry": {"discovery": {"state": "failed", "candidates": [_candidate("registry_website", failure_kind="timeout")]}},
        "seed": {"discovery": {"state": "failed", "candidates": [_candidate("candidate_seed_file", status_code=503)]}},
        "wikidata": {"discovery": {"state": "failed", "candidates": [_candidate("wikidata_p856_cache", failure_kind="connect")]}},
        "name": {"discovery": {"state": "failed", "candidates": [_candidate("name_derived_no", failure_kind="timeout")]}},
        "nxdomain": {"discovery": {"state": "not_available", "candidates": [_candidate("registry_website", failure_kind="resolution", failure_class="permanent")]}},
        "robots": {"discovery": {"state": "not_available", "candidates": [_candidate("candidate_seed_file", failure_kind="connect", block_reason="robots.txt disallow")]}},
        "http_404": {"discovery": {"state": "not_available", "candidates": [_candidate("registry_website", status_code=404, failure_class=None)]}},
    }

    selected = _second_chance_retry_orgs(state)

    assert selected == ["registry", "nxdomain", "seed", "wikidata"]
    assert _second_chance_selection_reason_counts(state, selected) == {
        "registry_declared": 2,
        "seed": 1,
        "wikidata_cache": 1,
    }
    assert _second_chance_failure_kind_counts(state, selected) == {
        "connect": 1,
        "http_5xx": 1,
        "nxdomain": 1,
        "timeout": 1,
    }


def test_s50_transient_retry_kill_switch_defaults_on_and_supports_zero() -> None:
    assert resolve_transient_retry_enabled({}) is True
    assert resolve_transient_retry_enabled({"SIGNALPOST_RETRY_TRANSIENT": "0"}) is False


def test_s50_retry_discovery_source_filter_does_not_generate_name_guesses() -> None:
    record = {
        "organisation_number": "1",
        "name": "Example Company AS",
        "website": "https://registry.no/",
        "raw": {"epostadresse": "post@contact.no"},
        "_external_website_candidates": [
            {"url": "https://seed.no/", "source": "candidate_seed_file", "seed_sources": ["crawl_orgnr"]},
            {"url": "https://wikidata.no/", "source": "wikidata_p856_cache"},
        ],
    }

    sources = {item["source"] for item in candidate_domains(record, allowed_sources={"registry_website", "registry_email_domain", "candidate_seed_file", "wikidata_p856_cache"})}

    assert sources == {"registry_website", "registry_email_domain", "candidate_seed_file", "wikidata_p856_cache"}


def test_s50_compare_runs_stability_reports_presence_flips(tmp_path: Path) -> None:
    before = tmp_path / "before.jsonl"
    after = tmp_path / "after.jsonl"
    before.write_text(
        "\n".join([
            json.dumps({"organisation_number": "1", "claims": [{"field": "official_website", "availability": "available", "value": "https://one.no/"}]}),
            json.dumps({"organisation_number": "2", "claims": [{"field": "social_profile", "availability": "available", "value": "https://social.no/"}]}),
        ]) + "\n",
        encoding="utf-8",
    )
    after.write_text(
        "\n".join([
            json.dumps({"organisation_number": "1", "claims": []}),
            json.dumps({"organisation_number": "2", "claims": [{"field": "social_profile", "availability": "available", "value": "https://social.no/"}, {"field": "hiring_signal", "availability": "available", "value": "https://one.no/jobs"}]}),
        ]) + "\n",
        encoding="utf-8",
    )

    report = compare_runs(before, after, mode="stability")

    assert report["families"]["official_website"] == {"before": 1, "after": 0, "delta": -1}
    assert report["presence_flip_counts"] == {
        "official_website": 1,
        "social_profile": 0,
        "hiring_signal": 1,
        "dated_news": 0,
    }
    assert report["presence_flips"]["official_website"] == [{"organisation_number": "1", "before": True, "after": False}]

