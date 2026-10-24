from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from norway_company_agent.core.evidence import evidence
from norway_company_agent.core.evidence_archive import archive_bytes, quote_for
from norway_company_agent.registry.batch import STARTER_MODULES, terminal_envelope, to_starter_envelope
from scripts.run import run_competition_batch as batch


def _rich_envelope() -> dict:
    url = "https://example.test/"
    social = "https://facebook.com/example"
    profile = {
        "organisation_number": "912345678",
        "name": "Example AS",
        "evidence": {
            "website": evidence(
                "website",
                "available",
                "company_owned",
                url,
                value={
                    "final_url": url,
                    "registered_domain": "example.test",
                    "social_links": [{"platform": "facebook", "url": social}],
                    "discovered_social_links": [],
                    "pages": [],
                },
                retrieved_at="2026-10-23T00:00:00Z",
                content_sha256="a" * 64,
            ),
            "public_activity": evidence(
                "public_activity",
                "available",
                "company_owned",
                "https://example.test/news",
                value={"items": [{
                    "title": "Launch",
                    "published_at": "2026-10-22T12:00:00+02:00",
                    "url": "https://example.test/news/launch",
                    "claim_span": "Launch",
                }]},
                retrieved_at="2026-10-23T00:00:00Z",
                content_sha256="b" * 64,
            ),
            "hiring": evidence(
                "hiring",
                "available",
                "company_owned",
                "https://example.test/careers",
                value={
                    "careers_page_url": "https://example.test/careers",
                    "career_claim_span": "Careers",
                    "postings": [{
                        "title": "Developer",
                        "url": "https://example.test/jobs/developer",
                        "claim_span": "Developer",
                    }],
                },
                retrieved_at="2026-10-23T00:00:00Z",
                content_sha256="c" * 64,
            ),
        },
    }
    return terminal_envelope(
        profile,
        run_id="s43-families",
        modules=STARTER_MODULES,
        started_at="2026-10-23T00:00:00Z",
        completed_at="2026-10-23T00:00:01Z",
    )


def test_primary_family_blocks_mirror_sidecar_claims_and_flat_signals() -> None:
    rich = _rich_envelope()
    primary = to_starter_envelope(rich, primary_families=True)
    evidence = primary["profile"]["evidence"]

    assert {"social_profile", "dated_news", "hiring"} <= set(evidence)
    assert primary["profile"]["signals"] == {
        "website_url": "https://example.test/",
        "social_urls": ["https://facebook.com/example"],
        "news_items": [{
            "title": "Launch",
            "url": "https://example.test/news/launch",
            "published_at": "2026-10-22T12:00:00+02:00",
            "source_url": "https://example.test/news/launch",
        }],
        "hiring_url": "https://example.test/careers",
    }
    assert evidence["social_profile"]["value"]["profiles"][0]["url"] == "https://facebook.com/example"
    assert evidence["dated_news"]["value"]["items"][0]["title"] == "Launch"
    assert evidence["hiring"]["value"]["careers_url"] == "https://example.test/careers"
    assert evidence["website"]["value"]["social_links"]

    sidecar_claims = rich["claims"]
    for field in ("social_profile", "dated_news", "hiring_signal"):
        expected = {
            reference
            for claim in sidecar_claims
            if claim.get("field") == field and claim.get("availability") == "available"
            for reference in claim.get("evidence_ids") or []
        }
        primary_field = "hiring" if field == "hiring_signal" else field
        assert set(evidence[primary_field]["evidence_ids"]) == expected


def test_primary_family_switch_off_preserves_the_pre_family_projection(tmp_path: Path) -> None:
    rich = _rich_envelope()
    legacy = to_starter_envelope(rich, primary_families=False)
    assert not {"social_profile", "dated_news", "hiring"} & set(legacy["profile"]["evidence"])
    assert "signals" not in legacy["profile"]

    output = tmp_path / "envelopes.jsonl"
    with patch.dict(os.environ, {"SIGNALPOST_PRIMARY_FAMILIES": "0"}, clear=False):
        batch.write_envelope_outputs(output, [rich], "starter")
    written = json.loads(output.read_text(encoding="utf-8").splitlines()[0])
    assert written == legacy


def test_primary_family_blocks_keep_quotes_from_the_sidecar_archives(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("SIGNALPOST_EVIDENCE_DIR", str(tmp_path))

    def proof(body: bytes, exact: str) -> dict:
        archived = archive_bytes(body)
        quote = quote_for(exact, body.decode())
        assert quote
        return {
            "content_sha256": archived["content_sha256"],
            "archive_path": archived["archive_path"],
            "quote": quote,
            "claim_span": quote["exact"],
        }

    rich = _rich_envelope()
    website_proof = proof(b"<html><body>Example site</body></html>", "Example site")
    activity_body = b"<rss><item><title>Launch</title><pubDate>2026-10-22</pubDate></item></rss>"
    activity_proof = proof(activity_body, "Launch")
    hiring_proof = proof(b"<html><h1>Careers</h1></html>", "Careers")
    profile = rich["profile"]["evidence"]
    profile["website"].update(website_proof)
    profile["public_activity"].update(activity_proof)
    profile["public_activity"]["value"]["items"][0].update(activity_proof)
    profile["hiring"].update(hiring_proof)
    profile["hiring"]["value"]["career_quote"] = hiring_proof["quote"]

    rich = terminal_envelope(
        rich["profile"],
        run_id="s43-family-quotes",
        modules=STARTER_MODULES,
        started_at="2026-10-23T00:00:00Z",
        completed_at="2026-10-23T00:00:01Z",
    )
    primary = to_starter_envelope(rich, primary_families=True)

    for field in ("website", "social_profile", "dated_news", "hiring"):
        record = primary["profile"]["evidence"][field]
        if record["status"] != "available":
            continue
        assert record["quote"]["exact"]
        assert record["claim_span"] == record["quote"]["exact"]
        archive = Path(record["archive_path"])
        assert record["quote"]["exact"] in archive.read_bytes().decode()
