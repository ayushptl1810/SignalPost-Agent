from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from norway_company_agent.core.evidence import evidence  # noqa: E402
from norway_company_agent.site_facts import (  # noqa: E402
    extract_site_facts,
    parse_html_metadata,
    suppress_unverified_site_facts,
)


def _weak_registry_floor_profile() -> dict:
    # Real-page regression: Konnerud B1 AS was temporarily pointed at Eidra's
    # registry-linked https://eidra.no/ page; its identity assessment was related_or_uncertain.
    homepage = "https://eidra.no/"
    html = """
    <html><head><title>Eidra</title></head><body>
      <article><h2>Konnerud B1 news</h2><time datetime="2026-09-20">20.09.2026</time></article>
      <a href="/careers">Careers</a>
    </body></html>
    """
    page = {"url": homepage, "html": html, **parse_html_metadata(html, homepage), "content_sha256": "a" * 64}
    website_value = {
        "final_url": homepage,
        "pages": [page],
        **parse_html_metadata(html, homepage),
        "identity_assessment": {
            "status": "related_or_uncertain",
            "publishable": False,
            "score": 0.3,
            "reason": "registry-linked URL lacks strong exact-entity identity evidence",
        },
    }
    return {
        "organisation_number": "834330342",
        "name": "KONNERUD B1 AS",
        "evidence": {
            "website": evidence(
                "website",
                "available",
                "registry_linked_company_website",
                homepage,
                value=website_value,
                retrieved_at="2026-10-17T00:00:00Z",
                content_sha256="a" * 64,
            ),
            "registry_live": evidence(
                "registry_live",
                "available",
                "official_registry",
                "https://data.brreg.no/enhetsregisteret/api/enheter/834330342",
                value={"name": "KONNERUD B1 AS"},
                retrieved_at="2026-10-17T00:00:00Z",
                content_sha256="b" * 64,
            ),
        },
    }


def test_s37_m7_related_registry_floor_page_cannot_publish_activity_or_site_jobs() -> None:
    facts = extract_site_facts(_weak_registry_floor_profile())
    assert facts["public_activity"]["status"] == "not_available"
    assert facts["public_activity"]["value"]["items"] == []
    assert facts["hiring"]["status"] == "not_available"
    assert facts["hiring"]["value"]["company_site_postings"] == []
    assert facts["company_brief"]["source_class"] == "official_registry"
    assert facts["company_brief"]["value"]["registry_derived"] is True


def test_s37_m7_terminal_snapshot_sanitizes_resumed_eidra_facts() -> None:
    profile = _weak_registry_floor_profile()
    profile["evidence"].update(
        {
            "public_activity": evidence(
                "public_activity",
                "available",
                "company_owned",
                "https://eidra.no/",
                value={"items": [{"title": "Konnerud B1 news", "date": "2026-09-20"}]},
                retrieved_at="2026-10-17T00:00:00Z",
                content_sha256="c" * 64,
            ),
            "company_brief": evidence(
                "company_brief",
                "available",
                "company_owned",
                "https://eidra.no/",
                value={"summary": "Eidra", "registry_derived": False},
                retrieved_at="2026-10-17T00:00:00Z",
                content_sha256="c" * 64,
            ),
        }
    )
    suppress_unverified_site_facts(profile)
    assert profile["evidence"]["public_activity"]["value"]["items"] == []
    assert profile["evidence"]["public_activity"]["status"] == "not_available"
    assert profile["evidence"]["company_brief"]["source_class"] == "official_registry"
    assert profile["evidence"]["company_brief"]["value"]["registry_derived"] is True
