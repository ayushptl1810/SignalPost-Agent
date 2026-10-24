from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from norway_company_agent.core.evidence_archive import archive_bytes  # noqa: E402
from scripts.analysis.careers_replay import replay_site, run_replay  # noqa: E402


def test_offline_replay_reports_anchor_score_and_accepts_archived_career_page(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("SIGNALPOST_EVIDENCE_DIR", str(tmp_path))
    homepage = "https://example.no/"
    career_url = "https://example.no/careers"
    home = b'<html><body><h1>Example AS</h1><a href="/careers">Open positions</a></body></html>'
    career = b"<html><head><title>Example careers</title></head><body><h1>Welcome</h1><p>Open positions below.</p></body></html>"
    home_archive = archive_bytes(home)
    career_archive = archive_bytes(career)
    envelope = {
        "organisation_number": "912345678",
        "profile": {
            "name": "Example AS",
            "evidence": {
                "website": {
                    "status": "available",
                    "value": {
                        "final_url": homepage,
                        "content_sha256": home_archive["content_sha256"],
                        "archive_path": home_archive["archive_path"],
                        "pages": [{
                            "url": career_url,
                            "final_url": career_url,
                            "content_sha256": career_archive["content_sha256"],
                            "archive_path": career_archive["archive_path"],
                        }],
                    },
                }
            },
        },
        "claims": [{"field": "official_website", "availability": "available", "value": homepage}],
        "evidence": [],
    }

    result = replay_site(envelope, archive_root=tmp_path, mode="offline")

    assert result
    assert result["accepted"]["url"] == career_url
    assert result["anchor_candidates"][0]["score"] >= 100
    assert result["probes_tried"][0]["rejection_reason"] == "accepted"


def test_offline_replay_distinguishes_missing_probe_archives() -> None:
    homepage = "https://example.no/"
    envelope = {
        "organisation_number": "912345678",
        "profile": {"name": "Example AS", "evidence": {"website": {"status": "available", "value": {"final_url": homepage}}}},
        "claims": [{"field": "official_website", "availability": "available", "value": homepage}],
        "evidence": [],
    }

    rows, summary = run_replay([envelope], archive_root=Path("/private/tmp/no-s43-career-archive"), mode="offline")

    assert rows[0]["rejection_reason"] == "homepage_fetch_failed"
    assert summary["rejection_reasons"] == {"homepage_fetch_failed": 1}
