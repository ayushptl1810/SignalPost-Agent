from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from norway_company_agent.site_facts import (  # noqa: E402
    _career_anchor_label,
    _career_page_candidate,
    _job_page_is_career_url,
    enrich_site_facts,
    parse_html_metadata,
)
from norway_company_agent.core.evidence import evidence  # noqa: E402


def _profile() -> dict:
    url = "https://example.no/"
    html = "<html><body><h1>Example AS</h1><a href='/careers'>Careers</a></body></html>"
    return {
        "organisation_number": "912345678",
        "name": "Example AS",
        "evidence": {
            "website": evidence(
                "website",
                "available",
                "company_owned",
                url,
                value={"final_url": url, "pages": [{"url": url, "html": html, **parse_html_metadata(html, url)}]},
                retrieved_at="2026-10-23T00:00:00Z",
                content_sha256="a" * 64,
            )
        },
    }


def test_career_tokens_reject_false_positive_slugs_and_accept_explicit_forms() -> None:
    for path in ("/utstillinger", "/bestilling", "/bli-medlem", "/timebestilling"):
        assert not _job_page_is_career_url("https://example.no" + path)
    for path in ("/join-us", "/work-with-us", "/bli-med", "/ledige-stillinger"):
        assert _job_page_is_career_url("https://example.no" + path)
    assert _job_page_is_career_url("https://example.no/rekruttering")
    assert _career_anchor_label("Open positions")
    assert _career_anchor_label("Join the team")


def test_careers_kill_switch_disables_new_url_fetches() -> None:
    requested: list[str] = []

    def fake_fetch(url: str, **_kwargs):
        requested.append(url)
        return None, {"requests": 1, "bytes": 0, "latencies_ms": [], "error": "fixture"}

    with patch.dict(os.environ, {"SIGNALPOST_CAREERS_URL": "0"}, clear=False), patch(
        "norway_company_agent.site_facts._fetch_fact_document", side_effect=fake_fetch
    ):
        enrich_site_facts(_profile(), max_extra_requests=8, max_news_requests=0)
    assert not any(_job_page_is_career_url(url) for url in requested)


def test_ats_career_page_requires_company_identity_and_redirect_is_rejected() -> None:
    assert _career_page_candidate(
        {
            "url": "https://teamtailor.com/acme/jobs",
            "final_url": "https://teamtailor.com/acme/jobs",
            "status_code": 200,
            "title": "Careers",
            "visible_text": "Open positions",
        },
        base_url="https://example.no/",
        company_name="Example AS",
    ) is None
    assert _career_page_candidate(
        {
            "url": "https://teamtailor.com/acme/jobs",
            "final_url": "https://teamtailor.com/acme/jobs",
            "status_code": 200,
            "title": "Example AS careers",
            "visible_text": "Example AS jobs",
        },
        base_url="https://example.no/",
        company_name="Example AS",
    ) is not None
    assert _career_page_candidate(
        {
            "requested_url": "https://example.no/careers",
            "url": "https://example.no/",
            "final_url": "https://example.no/",
            "status_code": 200,
            "title": "Careers",
            "visible_text": "Careers",
        },
        base_url="https://example.no/",
        company_name="Example AS",
    ) is None


def test_recall_v2_uses_body_hiring_markers_but_keeps_soft_404_rejected() -> None:
    body_marker = {
        "url": "https://example.no/careers",
        "final_url": "https://example.no/careers",
        "status_code": 200,
        "title": "Example",
        "h1": "Welcome",
        "visible_text": "We're hiring — open positions are listed below.",
    }
    soft_404 = {
        **body_marker,
        "h1": "Careers",
        "visible_text": "Careers Page not found",
    }
    assert _career_page_candidate(body_marker, base_url="https://example.no/") is not None
    assert _career_page_candidate(soft_404, base_url="https://example.no/") is None

    with patch.dict(os.environ, {"SIGNALPOST_CAREER_RECALL_V2": "0"}, clear=False):
        assert _career_page_candidate(body_marker, base_url="https://example.no/") is None
