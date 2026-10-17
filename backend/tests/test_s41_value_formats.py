from __future__ import annotations

from norway_company_agent.core.evidence import evidence
from norway_company_agent.registry.batch import terminal_envelope


def test_builderr_value_formats_preserve_primary_website_and_normalize_social_mirror() -> None:
    website = evidence(
        "website",
        "available",
        "company_owned",
        "https://example.no/",
        value={
            "final_url": "https://www.example.no/",
            "registered_domain": "example.no",
            "social_links": [{"platform": "Facebook", "url": "https://www.Facebook.com/Example/"}],
            "pages": [],
        },
        retrieved_at="2026-10-17T00:00:00Z",
        content_sha256="a" * 64,
    )
    activity = evidence(
        "public_activity",
        "available",
        "company_owned",
        "https://example.no/news",
        value={"items": [{"title": "Launch", "published_at": "2026-10-16T12:00:00+02:00", "url": "https://example.no/news/launch"}]},
        retrieved_at="2026-10-17T00:00:00Z",
        content_sha256="b" * 64,
    )
    envelope = terminal_envelope(
        {"organisation_number": "912345678", "name": "Example AS", "evidence": {"website": website, "public_activity": activity}},
        run_id="s41-format",
        modules=["website"],
        started_at="2026-10-17T00:00:00Z",
        completed_at="2026-10-17T00:00:00Z",
    )
    social = next(claim for claim in envelope["claims"] if claim["field"] == "social_profile")
    assert social["value"] == "facebook.com/example"
    assert envelope["external"]["handles"] == [{"platform": "facebook", "url": "facebook.com/example", "rightsStatus": "approved"}]
    news = next(claim for claim in envelope["claims"] if claim["field"] == "dated_news")
    assert news["value"] == "Launch (2026-10-16T12:00:00+02:00)"
    assert website["value"]["registered_domain"] == "example.no"
