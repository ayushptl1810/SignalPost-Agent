from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from norway_company_agent.discovery import candidate_domains, process_record  # noqa: E402


def _record(*, source_tags: list[str]) -> dict:
    return {
        "organisation_number": "923609019",
        "name": "Depth Proof AS",
        "website": "",
        "municipality": "Oslo",
        "raw": {
            "forretningsadresse.adresse": "Main Street 1",
            "forretningsadresse.postnummer": "0123",
            "forretningsadresse.poststed": "Oslo",
            "epostadresse": "",
        },
        "evidence": {},
        "_external_website_candidates": [{
            "url": "https://depth-proof.no/",
            "source": "candidate_seed_file",
            "seed_sources": source_tags,
        }],
    }


def _resolved(record: dict) -> dict[str, dict[str, bool]]:
    return {item["domain"]: {"resolved": True} for item in candidate_domains(record)}


def _published_url(result: dict) -> str | None:
    evidence = (result.get("website") or {}).get("evidence") or {}
    value = evidence.get("value") or {}
    return value.get("final_url") or evidence.get("source_url")


def test_strong_seed_fetches_three_identity_pages_and_publishes_personvern_proof() -> None:
    record = _record(source_tags=["crawl_orgnr"])
    calls: list[int] = []

    def fetcher(url: str, **kwargs: object):
        secondary = int(kwargs.get("max_secondary_pages") or 0)
        calls.append(secondary)
        if "depth-proof.no" not in url:
            return {"status": "failed", "source_url": url}, {"requests": 1, "failure_kind": "connect"}
        page = {
            "url": "https://depth-proof.no/personvern",
            "title": "Personvern",
            "main_text_excerpt": "Depth Proof AS Org.nr 923 609 019",
            "identity_text_excerpt": "Depth Proof AS Org.nr 923 609 019",
        }
        return {
            "status": "available",
            "source_url": url,
            "retrieved_at": "2026-11-05T00:00:00Z",
            "content_sha256": "d" * 64,
            "value": {
                "final_url": url,
                "title": "Depth Proof AS",
                "main_text_excerpt": "Depth Proof AS provides services in Norway.",
                "identity_text_excerpt": "Depth Proof AS",
                "pages": [page] if secondary >= 3 else [],
            },
        }, {"requests": 4 if secondary >= 3 else 1, "bytes": 100}

    result = process_record(record, gate="g3", resolved_domains=_resolved(record), fetcher=fetcher)

    assert _published_url(result) == "https://depth-proof.no/"
    assert 3 in calls
    assert result["metrics"]["seeds_published"] == 1


def test_weak_seed_remains_homepage_only() -> None:
    record = _record(source_tags=["nav"])
    calls: list[int] = []

    def fetcher(url: str, **kwargs: object):
        secondary = int(kwargs.get("max_secondary_pages") or 0)
        calls.append(secondary)
        return {
            "status": "available",
            "source_url": url,
            "value": {
                "final_url": url,
                "title": "Depth Proof AS",
                "main_text_excerpt": "Depth Proof AS provides services in Norway.",
                "identity_text_excerpt": "Depth Proof AS",
                "pages": [],
            },
        }, {"requests": 1, "bytes": 100}

    result = process_record(record, gate="g3", resolved_domains=_resolved(record), fetcher=fetcher)

    assert calls and all(value == 0 for value in calls if value is not None)
    assert _published_url(result) is None
