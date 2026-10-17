from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from norway_company_agent.discovery.engine import candidate_domains  # noqa: E402
from norway_company_agent.discovery.external_candidates import (  # noqa: E402
    load_candidate_seed_file,
    fagfolkguiden_slug,
    fetch_wikidata_candidates,
    parse_fagfolkguiden_jsonld,
)


class _Response:
    def __init__(self, body: bytes) -> None:
        self.body = body

    def __enter__(self) -> "_Response":
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self) -> bytes:
        return self.body


def _wikidata_body() -> bytes:
    return json.dumps({
        "results": {"bindings": [
            {"orgnr": {"value": "923 609 016"}, "item": {"value": "http://www.wikidata.org/entity/Q1"}, "website": {"value": "https://example.no/"}},
            {"orgnr": {"value": "923609024"}, "item": {"value": "http://www.wikidata.org/entity/Q2"}, "website": {"value": "https://one.example/"}},
            {"orgnr": {"value": "923609024"}, "item": {"value": "http://www.wikidata.org/entity/Q3"}, "website": {"value": "https://two.example/"}},
        ]}
    }).encode("utf-8")


def test_wikidata_accepts_plain_and_spaced_org_numbers_but_rejects_duplicate_items() -> None:
    calls: list[object] = []

    def opener(request: object, **_kwargs: object) -> _Response:
        calls.append(request)
        return _Response(_wikidata_body())

    candidates, stats = fetch_wikidata_candidates(
        [{"organisation_number": "923609016"}, {"organisation_number": "923609024"}],
        opener=opener,
        chunk_size=200,
    )
    assert candidates == {"923609016": [{"url": "https://example.no/", "source": "wikidata_p856"}]}
    assert stats["chunks"] == 1
    assert len(calls) == 1


def test_wikidata_failure_is_fail_open() -> None:
    def opener(*_args: object, **_kwargs: object) -> _Response:
        raise TimeoutError("offline")

    candidates, stats = fetch_wikidata_candidates([{"organisation_number": "923609016"}], opener=opener)
    assert candidates == {}
    assert stats["error"] == "TimeoutError"


def test_fagfolkguiden_jsonld_and_slug_are_deterministic() -> None:
    html = '<script type="application/ld+json">{"@type":"LocalBusiness","url":"https://fagfolkguiden.no/bedrift/x","sameAs":["https://right.example.no/","https://www.fagfolkguiden.no/ignore"]}</script>'
    assert parse_fagfolkguiden_jsonld(html) == ["https://right.example.no/"]
    assert fagfolkguiden_slug("Ærlig VVS & Bygg AS") == "aerlig-vvs-bygg"


def test_subunit_email_and_website_domains_are_candidates() -> None:
    # Fixture: S29 W2, NAV/Brreg sub-unit hjemmeside and e-mail-domain idea.
    record = {
        "organisation_number": "923609016",
        "name": "Example AS",
        "raw": {},
        "evidence": {
                "locations": {"value": {"locations": [{"website": "https://branch.example.no/", "email": "hello@branch-mail.no"}]}}
        },
    }
    sources = {item["source"] for item in candidate_domains(record)}
    domains = {item["domain"] for item in candidate_domains(record)}
    assert "subunit_website_or_email_domain" in sources
    assert {"example.no", "branch.example.no", "branch-mail.no"}.intersection(domains)


def test_nav_homepage_and_email_domain_are_candidates() -> None:
    # Fixture: S29 W3, the real NAV employer.homepage field and contact email domain.
    record = {"organisation_number": "923609016", "name": "Example AS", "raw": {}}
    found = candidate_domains(record, nav_index={"923609016": {"homepages": ["https://nav-homepage.example.no/"], "contact_email_domains": ["nav-mail.example.com"]}})
    sources = {item["source"] for item in found}
    domains = {item["domain"] for item in found}
    assert {"nav_employer_homepage", "nav_contact_email_domain"}.issubset(sources)
    assert {"example.no", "example.com"}.issubset(domains)


def test_candidate_seed_loader_is_gzip_org_keyed_and_fail_open(tmp_path: Path) -> None:
    # Fixture: CVasilopoulos/signalpost-anchor candidate-seed-file idea; seeds nominate only.
    import gzip

    path = tmp_path / "candidate-seeds.json.gz"
    with gzip.open(path, "wt", encoding="utf-8") as handle:
        json.dump({"923 609 016": ["https://seed.example.no/", "seed.example.no", "not a URL"], "123": ["https://ignored.example.no/"]}, handle)
    candidates, stats = load_candidate_seed_file(path)
    assert candidates == {"923609016": [{"url": "https://seed.example.no/", "source": "candidate_seed_file"}]}
    assert stats["organisations"] == 1
    assert stats["candidates"] == 1
    assert stats["rejected"] >= 1
    assert load_candidate_seed_file(None) == ({}, {"enabled": False, "path": None, "organisations": 0, "candidates": 0, "rejected": 0, "error": None})
