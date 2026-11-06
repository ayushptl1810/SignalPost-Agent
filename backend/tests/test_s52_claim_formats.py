from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from norway_company_agent.core.evidence import evidence  # noqa: E402
from norway_company_agent.registry.batch import terminal_envelope  # noqa: E402


def _profile() -> dict:
    website_url = "https://www.kitech.no/"
    website = evidence(
        "website",
        "available",
        "company_owned",
        website_url,
        value={
            "final_url": website_url,
            "registered_domain": "kitech.no",
            "title": "Kitech AS",
            "description": "Industrial technology services.",
            "opengraph": {"og:site_name": "Kitech AS"},
            "social_links": [{"platform": "LinkedIn", "url": "https://www.linkedin.com/company/Kitech/"}],
            "pages": [{"url": website_url, "title": "Kitech AS"}],
        },
        retrieved_at="2026-11-06T10:00:00Z",
        content_sha256="a" * 64,
    )
    hiring = evidence(
        "hiring",
        "available",
        "company_owned",
        "https://www.kitech.no/careers",
        value={
            "careers_page_url": "https://www.kitech.no/careers",
            "postings": [{"title": "Engineer", "url": "https://jobs.kitech.no/engineer"}],
        },
        retrieved_at="2026-11-06T10:00:00Z",
        content_sha256="b" * 64,
    )
    activity = evidence(
        "public_activity",
        "available",
        "company_owned",
        "https://www.kitech.no/news",
        value={
            "items": [
                {"title": "Kitech AS", "published_at": "2026-11-01", "url": website_url},
                {"title": "Kitech launches a new service", "published_at": "2026-11-02", "url": "https://www.kitech.no/news/launch"},
            ]
        },
        retrieved_at="2026-11-06T10:00:00Z",
        content_sha256="c" * 64,
    )
    return {
        "organisation_number": "912345678",
        "name": "Kitech AS",
        "evidence": {"website": website, "hiring": hiring, "public_activity": activity},
    }


def _envelope() -> dict:
    return terminal_envelope(
        _profile(),
        run_id="s52-format",
        modules=["website", "hiring", "public_activity"],
        started_at="2026-11-06T10:00:00Z",
        completed_at="2026-11-06T10:01:00Z",
    )


def test_s52_claim_values_use_pool_formats_and_keep_starter_url() -> None:
    envelope = _envelope()
    claims = envelope["claims"]

    website = next(item for item in claims if item["field"] == "official_website")
    assert website["value"] == "kitech.no"
    assert website["url"] == "https://www.kitech.no/"
    assert envelope["profile"]["evidence"]["website"]["value"]["final_url"] == "https://www.kitech.no/"

    social = next(item for item in claims if item["field"] == "social_profile")
    assert social["value"] == "linkedin.com/company/kitech"

    hiring = [item for item in claims if item["field"] == "hiring_signal"]
    assert {item["value"] for item in hiring} == {"https://www.kitech.no/careers", "https://jobs.kitech.no/engineer"}

    news = [item for item in claims if item["field"] == "dated_news"]
    assert [item["value"] for item in news] == ["Kitech launches a new service (2026-11-02)"]


def test_s52_claim_value_switch_restores_legacy_url_and_homepage_news() -> None:
    with patch.dict(os.environ, {"SIGNALPOST_CLAIM_VALUE_FORMAT": "0"}, clear=False):
        envelope = _envelope()

    website = next(item for item in envelope["claims"] if item["field"] == "official_website")
    assert website["value"] == "https://www.kitech.no/"
    assert website["url"] == "https://www.kitech.no/"
    news = [item for item in envelope["claims"] if item["field"] == "dated_news"]
    assert [item["value"] for item in news] == [
        "Kitech AS (2026-11-01)",
        "Kitech launches a new service (2026-11-02)",
    ]
