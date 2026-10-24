from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import patch

from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from norway_company_agent.core.evidence import evidence  # noqa: E402
from norway_company_agent.core.identity import apply_website_identity_gate  # noqa: E402
from norway_company_agent.site_facts import parse_html_metadata  # noqa: E402
from norway_company_agent.web.website import _social_link_context, structured_social_links  # noqa: E402


def _website(links: list[dict[str, str]], context: list[dict[str, str]] | None = None) -> dict:
    return evidence(
        "website",
        "available",
        "company_owned",
        "https://example.no/",
        value={
            "final_url": "https://example.no/",
            "registered_domain": "example.no",
            "identity_assessment": {"publishable": True},
            "discovered_social_links": links,
            "social_link_context": context or [],
        },
    )


def test_social_v2_accepts_verified_chrome_links_caps_platforms_and_rejects_body_noise() -> None:
    links = [
        {"platform": "facebook", "url": "https://facebook.com/unrelated"},
        {"platform": "linkedin", "url": "https://linkedin.com/company/example"},
        {"platform": "linkedin", "url": "https://linkedin.com/company/example-norge"},
        {"platform": "linkedin", "url": "https://linkedin.com/company/example-group"},
    ]
    with patch(
        "norway_company_agent.core.identity.assess_website_identity",
        return_value={"publishable": True, "status": "exact"},
    ):
        result = apply_website_identity_gate(
            {"organisation_number": "912345678", "name": "Example AS", "evidence": {}},
            _website(links, [{"platform": "facebook", "url": "https://facebook.com/unrelated", "location": "footer"}]),
        )
    value = result["website"]["value"]
    assert {item["url"] for item in value["social_links"]} == {
        "https://facebook.com/unrelated",
        "https://linkedin.com/company/example",
        "https://linkedin.com/company/example-norge",
    }
    assert value["social_link_assessments"][-1]["reason"] == "platform_cap_exceeded"


def test_social_v2_kill_switch_restores_old_platform_cap() -> None:
    links = [
        {"platform": "linkedin", "url": "https://linkedin.com/company/example"},
        {"platform": "linkedin", "url": "https://linkedin.com/company/example-norge"},
        {"platform": "linkedin", "url": "https://linkedin.com/company/example-group"},
    ]
    with patch.dict(os.environ, {"SIGNALPOST_SOCIAL_V2": "0"}, clear=False):
        result = apply_website_identity_gate(
            {"organisation_number": "912345678", "name": "Example AS", "evidence": {}},
            _website(links),
        )
    assert result["website"]["value"]["social_links"] == []


def test_social_provenance_quotes_links_and_filters_unmatched_jsonld_organizations() -> None:
    html = """<html><body>
      <header><a href="https://facebook.com/unrelated">Facebook</a></header>
      <footer><a href="https://linkedin.com/company/example">LinkedIn</a></footer>
      <script type="application/ld+json">{
        "@context": "https://schema.org", "@type": "Organization",
        "name": "Example AS", "identifier": "912345678",
        "sameAs": ["https://x.com/example"]
      }</script>
      <script type="application/ld+json">{
        "@type": "Organization", "name": "Other AS", "identifier": "998765432",
        "sameAs": ["https://instagram.com/other"]
      }</script>
    </body></html>"""
    soup = BeautifulSoup(html, "html.parser")
    contexts = _social_link_context("https://example.no/", soup)
    assert {item["location"] for item in contexts} == {"header", "footer"}
    metadata = parse_html_metadata(html, "https://example.no/")
    assert metadata["links"][0]["quote"]["exact"] == "https://facebook.com/unrelated"
    assert structured_social_links(
        metadata["json_ld"], legal_name="Example AS", organisation_number="912345678"
    ) == [{"platform": "x", "url": "https://x.com/example"}]
