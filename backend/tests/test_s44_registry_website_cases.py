from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from norway_company_agent.discovery.engine import candidate_domains, process_record  # noqa: E402
from norway_company_agent.web.first_party import assess_g4_ownership  # noqa: E402
from norway_company_agent.web.website import registered_domain  # noqa: E402


CASES = json.loads((ROOT / "tests/fixtures/s44_registry_website_cases.json").read_text(encoding="utf-8"))


def _fake_fetcher(pages: dict[str, dict]):
    def fetch(url: str, **_kwargs: object):
        domain = registered_domain(url)
        page = copy.deepcopy(pages.get(domain))
        if page is None:
            return {"status": "not_found", "source_url": url, "value": {}}, {"requests": 1, "bytes": 0, "latencies_ms": [1], "status_code": 404}
        page["source_url"] = url
        value = page.setdefault("value", {})
        value["requested_url"] = url
        return page, {"requests": 1, "bytes": 100, "latencies_ms": [1], "status_code": 200}

    return fetch


def _discover(case_name: str, *, page_domain: str, gate: str = "g4") -> dict:
    case = CASES[case_name]
    profile = copy.deepcopy(case["profile"])
    candidates = candidate_domains(profile)
    resolved = {item["domain"]: {"resolved": True} for item in candidates}
    pages = {page_domain: copy.deepcopy(case["page"])}
    return process_record(
        profile,
        gate=gate,
        fetcher=_fake_fetcher(pages),
        resolved_domains=resolved,
        max_seconds=5.0,
        timeout=2.0,
    )


def test_registry_redirect_case_publishes_only_with_destination_identity_and_records_chain() -> None:
    result = _discover("appelx_redirect", page_domain="appelx.no")

    assert result["states"]["official_website_g4"] == "available"
    evidence = result["website_g4"]["evidence"]
    assert evidence["value"]["final_url"] == "https://studiox.no/"
    assert evidence["value"]["redirect_chain"] == ["https://www.appelx.no/", "https://studiox.no/"]


def test_betakst_registry_website_fixture_matches_starter_available_case() -> None:
    result = _discover("betakst_same_domain", page_domain="betakst.no")

    assert result["states"]["official_website_g4"] == "available"
    assert result["website_g4"]["evidence"]["value"]["final_url"] == "https://www.betakst.no/"


def test_unrelated_registry_redirect_is_rejected() -> None:
    result = _discover("unrelated_redirect", page_domain="appelx.no")

    assert result["states"]["official_website_g4"] != "available"
    assert all(item.get("state") != "available" for item in result["candidates"])


def test_non_registry_redirect_does_not_receive_registry_redirect_exception() -> None:
    case = CASES["non_registry_redirect"]
    profile = copy.deepcopy(case["profile"])
    page = copy.deepcopy(case["page"])
    assessment = assess_g4_ownership(
        profile,
        page,
        candidate_source="name_derived_no",
        g3_assessment={"publishable": False, "status": "insufficient_evidence", "signals": {}},
    )

    assert assessment["publishable"] is False
