from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from norway_company_agent.search import optional
from norway_company_agent.search.optional import OptionalProviderMember, OptionalSearchPool
from norway_company_agent.search.providers import ProviderFatalError, ProviderTransientError
from norway_company_agent.web.first_party import assess_g4_ownership
from scripts.run import run_competition_batch as batch


class _ScriptedAdapter:
    def __init__(self, outcomes: list[object]) -> None:
        self.outcomes = list(outcomes)
        self.calls = 0

    def search(self, _query: str, **_kwargs: object):
        self.calls += 1
        outcome = self.outcomes[min(self.calls - 1, len(self.outcomes) - 1)]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome, {"bytes": 10, "latency_ms": 1}


def _result(url: str = "https://example.no/") -> list[dict[str, object]]:
    return [{"url": url, "title": "Example AS", "snippet": "Example AS", "position": 1}]


def test_429_honours_retry_after_once_before_success(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _ScriptedAdapter([
        ProviderTransientError("rate limited", status=429, headers={"retry-after": "8"}),
        _result(),
    ])
    pool = OptionalSearchPool([OptionalProviderMember("serper", "retry-secret", adapter)], max_queries=4)
    sleeps: list[float] = []
    monkeypatch.setattr(optional.time, "sleep", sleeps.append)

    results, operation = pool.search("Example")

    assert results == _result()
    assert adapter.calls == 2
    assert sleeps == [2.0]
    assert operation["retry_count"] == 1
    assert not pool.members[0].disabled
    assert "retry-secret" not in json.dumps(pool.report())


def test_repeated_429_disables_only_the_member_and_fails_over() -> None:
    failing = _ScriptedAdapter([
        ProviderTransientError("rate limited", status=429),
        ProviderTransientError("rate limited", status=429),
    ])
    healthy = _ScriptedAdapter([_result("https://healthy.no/")])
    pool = OptionalSearchPool(
        [OptionalProviderMember("serper", "first-secret", failing), OptionalProviderMember("serper", "second-secret", healthy)],
        max_queries=6,
    )

    results, operation = pool.search("Example")

    assert results[0]["url"] == "https://healthy.no/"
    assert failing.calls == 2
    assert healthy.calls == 1
    assert pool.members[0].disabled
    assert operation["provider_attempts"] == 3


@pytest.mark.parametrize(
    "failure",
    [
        ProviderFatalError("unauthorised", status=403, disable=True),
        ProviderFatalError("unauthorised", status=401, disable=True),
        ProviderTransientError("malformed response"),
        TimeoutError("provider timeout"),
        ProviderTransientError("unreachable provider"),
    ],
)
def test_provider_failures_fail_open_without_secret_text(failure: BaseException) -> None:
    secret = "failure-secret"
    pool = OptionalSearchPool([OptionalProviderMember("serper", secret, _ScriptedAdapter([failure]))], max_queries=3)

    results, operation = pool.search("Example")

    assert results == []
    assert operation["error"] == "search_unavailable"
    assert secret not in json.dumps(operation)
    assert secret not in json.dumps(pool.report())


def test_empty_provider_results_are_a_successful_noop() -> None:
    pool = OptionalSearchPool([OptionalProviderMember("serper", "empty-secret", _ScriptedAdapter([[]]))], max_queries=3)

    results, operation = pool.search("Example")

    assert results == []
    assert operation["search_queries"] == 1
    assert "error" not in operation


def test_repeated_transient_failures_open_the_provider_circuit() -> None:
    adapter = _ScriptedAdapter([ProviderTransientError("down", status=503)])
    pool = OptionalSearchPool([OptionalProviderMember("serper", "circuit-secret", adapter)], max_queries=10)

    for index in range(3):
        pool.search(f"Example {index}")

    assert pool.circuits == {"serper"}
    assert pool.search("after circuit")[1]["error"] == "search_unavailable"
    assert adapter.calls == 3


def test_search_batch_is_parallel_but_returns_input_order(monkeypatch: pytest.MonkeyPatch) -> None:
    active = 0
    maximum = 0
    lock = threading.Lock()

    def fake_search(profile: dict, **_kwargs: object):
        nonlocal active, maximum
        with lock:
            active += 1
            maximum = max(maximum, active)
        time.sleep(0.03 if profile["organisation_number"] == "1" else 0.01)
        with lock:
            active -= 1
        return {"evidence": {"value": {"final_url": f"https://{profile['organisation_number']}.no/"}}}, {
            "published": 1,
            "organisation_number": profile["organisation_number"],
        }

    monkeypatch.setattr(batch, "run_optional_search_for_profile", fake_search)
    profiles = [{"organisation_number": str(index), "name": f"Example {index} AS"} for index in (1, 2, 3, 4)]

    results = batch.run_optional_search_batch(profiles, pool=object(), workers=3, deadline=time.monotonic() + 2)

    assert [item[0] for item in results] == ["1", "2", "3", "4"]
    assert maximum >= 2


def test_search_cap_is_at_most_quarter_budget_and_300(monkeypatch: pytest.MonkeyPatch) -> None:
    assert batch.resolve_search_wall_cap(1500.0, {"SIGNALPOST_SEARCH_WALL_SECONDS": "999"}, configured=True) == 300.0
    assert batch.resolve_search_wall_cap(600.0, {}, configured=True) == 150.0
    assert batch.resolve_search_wall_cap(1500.0, {"SIGNALPOST_SEARCH_WALL_SECONDS": "12"}, configured=True) == 12.0
    assert batch.resolve_search_wall_cap(1500.0, {"SIGNALPOST_SEARCH_WALL_SECONDS": "12"}, configured=False) == 0.0
    monkeypatch.setattr(batch.os, "environ", {})
    assert batch.resolve_search_workers() == 6


def test_candidate_diagnostics_include_gate_signals_without_provider_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    profile = {
        "organisation_number": "926790137",
        "name": "Musikk i Innlandet AS",
        "municipality": "Lillehammer",
        "postal_code": "2609",
        "raw": {
            "organisasjonsnummer": "926790137",
            "navn": "Musikk i Innlandet AS",
            "forretningsadresse.postnummer": "2609",
            "forretningsadresse.poststed": "Lillehammer",
        },
        "evidence": {},
        "claims": {},
    }
    fetched = {
        "status": "available",
        "source_url": "https://musikkinnlandet.no/",
        "value": {
            "final_url": "https://musikkinnlandet.no/",
            "title": "Musikk i Innlandet",
            "main_text_excerpt": "Musikk i Innlandet Org.nr 926 790 137 2609 Lillehammer",
            "identity_text_excerpt": "Musikk i Innlandet Org.nr 926 790 137",
            "pages": [],
        },
    }

    class GoodPool:
        def search(self, *_args: object, **_kwargs: object):
            return [{"url": "https://musikkinnlandet.no/", "title": "Musikk i Innlandet", "snippet": "Musikk i Innlandet 926 790 137", "position": 1}], {"provider_attempts": 1, "search_queries": 1, "provider": "fake"}

    fetch_kwargs: list[dict[str, object]] = []

    def fetch(_url: str, **kwargs: object):
        fetch_kwargs.append(kwargs)
        return fetched, {"requests": 1, "bytes": 10, "latencies_ms": [1]}

    monkeypatch.setattr(batch, "fetch_website", fetch)
    result, operation = batch.run_optional_search_for_profile(profile, pool=GoodPool())

    assert result is not None
    assert operation["candidate_diagnostics"]
    candidate = operation["candidate_diagnostics"][0]
    assert candidate["organisation_number"] == "926790137"
    assert candidate["registered_domain"] == "musikkinnlandet.no"
    assert set(candidate["g4_signals"]) >= {"name_tokens", "registered_postcode", "street_address", "org_number_evidence", "vetoes"}
    assert "fake" not in json.dumps(candidate)
    assert fetch_kwargs and all(item["max_secondary_pages"] == 0 for item in fetch_kwargs)


def test_search_fill_name_postcode_rule_mirrors_audited_g4_name_derived_postcode() -> None:
    # Fixture: real-page pattern from lodoenbygg.no in the S42 verified-but-
    # unpublished audit; the search candidate must pass the same vetoes and
    # name+postcode+registered-name-domain proof as G4.
    profile = {
        "organisation_number": "931638920",
        "name": "LØDØEN BYGG AS",
        "municipality": "OSLO",
        "raw": {
            "organisasjonsnummer": "931638920",
            "navn": "LØDØEN BYGG AS",
            "forretningsadresse.postnummer": "1188",
            "forretningsadresse.adresse": ["Enebakkveien 302B"],
            "forretningsadresse.poststed": "OSLO",
        },
    }
    website = {
        "status": "available",
        "source_url": "https://www.lodoenbygg.no/",
        "value": {
            "final_url": "https://www.lodoenbygg.no/",
            "title": "Hjem | Lødøen Bygg AS",
            "main_text_excerpt": "Lødøen Bygg AS. 1188 Oslo. Tømrerfaget.",
            "identity_text_excerpt": "Lødøen Bygg AS",
            "pages": [],
            "identity_assessment": {
                "status": "exact",
                "score": 0.95,
                "publishable": True,
                "legal_name_tokens": ["lødøen", "bygg"],
                "matched_tokens": ["lødøen", "bygg"],
                "page_organisation_numbers": [],
                "contradicted": False,
            },
        },
    }

    assessment = assess_g4_ownership(profile, website, candidate_source="search_fill")

    assert assessment["publishable"] is True
    assert assessment["rule"] == "search_fill_name_derived_postcode"


def test_audited_search_fill_candidate_replays_without_a_paid_query(monkeypatch: pytest.MonkeyPatch) -> None:
    # Replay fixture: the verified-but-unpublished lodoenbygg.no result from
    # the S42 keyed audit.  A cache hit must use the live company page and
    # publish only after the search-fill G4 rule passes.
    profile = {
        "organisation_number": "931638920",
        "name": "LØDØEN BYGG AS",
        "municipality": "OSLO",
        "raw": {
            "organisasjonsnummer": "931638920",
            "navn": "LØDØEN BYGG AS",
            "forretningsadresse.postnummer": "1188",
            "forretningsadresse.adresse": ["Enebakkveien 302B"],
            "forretningsadresse.poststed": "OSLO",
        },
        "evidence": {},
        "claims": {},
    }
    fetched = {
        "status": "available",
        "source_url": "https://www.lodoenbygg.no/",
        "value": {
            "final_url": "https://www.lodoenbygg.no/",
            "title": "Hjem | Lødøen Bygg AS",
            "main_text_excerpt": "Lødøen Bygg AS. 1188 Oslo. Tømrerfaget.",
            "identity_text_excerpt": "Lødøen Bygg AS",
            "pages": [],
            "identity_assessment": {
                "status": "exact",
                "score": 0.95,
                "publishable": True,
                "legal_name_tokens": ["lødøen", "bygg"],
                "matched_tokens": ["lødøen", "bygg"],
                "page_organisation_numbers": [],
                "contradicted": False,
            },
        },
    }

    class NoPaidQueryPool:
        def search(self, *_args: object, **_kwargs: object):  # pragma: no cover - a paid call is a failure
            raise AssertionError("cache replay attempted a paid provider query")

    monkeypatch.setattr(batch, "fetch_website", lambda _url, **_kwargs: (fetched, {"requests": 1, "bytes": 10, "latencies_ms": [1]}))
    result, operation = batch.run_optional_search_for_profile(
        profile,
        pool=NoPaidQueryPool(),
        search_cache_row={
            "organisation_number": "931638920",
            "queries": [{
                "query": '"LØDØEN BYGG AS" 931638920',
                "results": [{
                    "url": "https://www.lodoenbygg.no/",
                    "title": "Lødøen Bygg AS",
                    "snippet": "Lødøen Bygg AS 1188 Oslo",
                    "position": 1,
                }],
            }],
        },
    )

    assert result is not None
    assert operation["cache_replays"] == 1
    assert operation["published"] == 1
    assert operation["candidate_diagnostics"][0]["rule_applied"] == "search_fill_name_derived_postcode"


def test_budget_and_wall_exhaustion_are_terminal_and_reported() -> None:
    profile = {"organisation_number": "923609016", "name": "Example AS", "municipality": "Oslo", "evidence": {}, "claims": {}}

    budget_pool = OptionalSearchPool([OptionalProviderMember("serper", "budget-secret", _ScriptedAdapter([[]]))], max_queries=1)
    _result_value, budget_operation = batch.run_optional_search_for_profile(profile, pool=budget_pool)
    assert budget_operation["error"] == "query_budget_exhausted"
    assert budget_operation["provider_errors"][-1]["error"] == "query_budget_exhausted"

    wall_pool = OptionalSearchPool([OptionalProviderMember("serper", "wall-secret", _ScriptedAdapter([_result()]))], max_queries=4)
    wall_results = batch.run_optional_search_batch(
        [profile, {**profile, "organisation_number": "923609017"}],
        pool=wall_pool,
        workers=2,
        deadline=time.monotonic() - 1,
    )
    assert len(wall_results) == 2
    assert all(item[2]["error"] == "search_wall_cap_exhausted" for item in wall_results)
    assert wall_pool.queries == 0


def test_key_text_is_absent_from_report_cache_profile_and_envelope_outputs(tmp_path: Path) -> None:
    secrets = {"failure-secret-one", "failure-secret-two"}
    pool = OptionalSearchPool(
        [OptionalProviderMember("serper", "failure-secret-one", _ScriptedAdapter([ProviderFatalError("unauthorised", status=403, disable=True)]))],
        max_queries=2,
    )
    _results, operation = pool.search("Example")
    cache_row = {"organisation_number": "923609016", "queries": [], "candidate_diagnostics": []}
    outputs = {
        "report.json": {"search": pool.report(), "operation": operation},
        "search-fill-cache.jsonl": cache_row,
        "profiles.jsonl": {"organisation_number": "923609016", "claims": {}, "evidence": {}},
        "envelopes.jsonl": {"profile": {"organisation_number": "923609016", "claims": {}, "evidence": {}}},
    }
    for filename, value in outputs.items():
        path = tmp_path / filename
        path.write_text(json.dumps(value), encoding="utf-8")
        text = path.read_text(encoding="utf-8")
        assert not any(secret in text for secret in secrets)
    assert "failure-secret-one" not in json.dumps(pool.report())
