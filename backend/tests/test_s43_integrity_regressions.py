from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from norway_company_agent.core.evidence import evidence  # noqa: E402
from norway_company_agent.core.evidence_archive import archive_bytes, quote_for  # noqa: E402
from norway_company_agent.external.nav_jobs import verify_public_page  # noqa: E402
from norway_company_agent.registry.batch import terminal_envelope  # noqa: E402
from norway_company_agent.site_facts import extract_site_facts, parse_html_metadata  # noqa: E402
from norway_company_agent.web.website import normalize_social_url  # noqa: E402
from scripts.analysis.evidence_integrity import audit_rows  # noqa: E402


def _profile(website: dict) -> dict:
    return {
        "organisation_number": "923609016",
        "name": "Example AS",
        "website": "https://example.no/",
        "raw": {"navn": "Example AS"},
        "evidence": {"website": website},
    }


def test_archived_career_page_metadata_gets_a_verbatim_quote(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("SIGNALPOST_EVIDENCE_DIR", str(tmp_path))
    url = "https://example.no/karriere"
    html = "<html><head><title>Karriere</title></head><body><h1>Karriere</h1><p>Join our team</p></body></html>"
    raw = html.encode()
    archived = archive_bytes(raw)
    page = {
        "url": url,
        "final_url": url,
        "status_code": 200,
        "content_sha256": archived["content_sha256"],
        "archive_path": archived["archive_path"],
        **parse_html_metadata(html, url),
    }
    website = evidence(
        "website",
        "available",
        "registry_linked_company_website",
        "https://example.no/",
        value={
            "final_url": "https://example.no/",
            "identity_assessment": {"publishable": True},
            "pages": [page],
        },
        content_sha256=archived["content_sha256"],
        retrieved_at="2026-10-24T00:00:00Z",
    )
    website["archive_path"] = archived["archive_path"]
    facts = extract_site_facts(_profile(website))

    hiring = facts["hiring"]
    assert hiring["value"]["career_quote"]["exact"] == "Karriere"
    assert hiring["value"]["career_quote"]["exact"] in raw.decode()
    assert hiring["archive_path"] == archived["archive_path"]


def test_hiring_hash_uses_career_archive_when_homepage_also_has_postings(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("SIGNALPOST_EVIDENCE_DIR", str(tmp_path))
    homepage_url = "https://example.no/"
    career_url = "https://example.no/karriere/"
    homepage = b"""<html><head><title>Example AS</title></head><body>
    <h1>Example AS</h1><a href='/karriere/'>Karriere</a>
    <article class='job'><h2>Network Consultant</h2><a href='/jobs/network-consultant'>Les mer</a></article>
    </body></html>"""
    career = """<html><head><title>Karriere</title></head><body>
    <h1>Karriere</h1><p>Vi søker nye kolleger.</p>
    </body></html>""".encode()
    home_archive = archive_bytes(homepage)
    career_archive = archive_bytes(career)
    home_page = {
        "url": homepage_url,
        "final_url": homepage_url,
        "status_code": 200,
        "content_sha256": home_archive["content_sha256"],
        "archive_path": home_archive["archive_path"],
        **parse_html_metadata(homepage.decode(), homepage_url),
    }
    career_page = {
        "url": career_url,
        "final_url": career_url,
        "status_code": 200,
        "content_sha256": career_archive["content_sha256"],
        "archive_path": career_archive["archive_path"],
        **parse_html_metadata(career.decode(), career_url),
    }
    website = evidence(
        "website",
        "available",
        "registry_linked_company_website",
        homepage_url,
        value={
            "final_url": homepage_url,
            "identity_assessment": {"publishable": True},
            "pages": [home_page, career_page],
        },
        content_sha256=home_archive["content_sha256"],
        retrieved_at="2026-10-24T00:00:00Z",
    )
    website["archive_path"] = home_archive["archive_path"]

    profile = _profile(website)
    facts = extract_site_facts(profile)
    hiring = facts["hiring"]

    assert hiring["value"]["postings"]
    assert hiring["value"]["careers_page_url"] == career_url
    assert hiring["content_sha256"] == career_archive["content_sha256"]
    assert hiring["archive_path"] == career_archive["archive_path"]
    assert hashlib.sha256(Path(hiring["archive_path"]).read_bytes()).hexdigest() == hiring["content_sha256"]
    profile["evidence"].update(facts)
    envelope = terminal_envelope(
        profile,
        run_id="s43-integrity-career-pair",
        modules=["website", "hiring"],
        started_at="2026-10-24T00:00:00Z",
        completed_at="2026-10-24T00:00:01Z",
    )
    hiring_claims = [item for item in envelope["claims"] if item.get("field") in {"hiring", "hiring_signal"}]
    assert hiring_claims
    hiring_ids = {reference for claim in hiring_claims for reference in claim.get("evidence_ids") or []}
    hiring_envelope = {
        **envelope,
        "claims": hiring_claims,
        "evidence": [item for item in envelope["evidence"] if item.get("id") in hiring_ids],
    }
    assert audit_rows([hiring_envelope], tmp_path)["passed"]


def test_runtime_drops_claim_when_archive_hash_does_not_match(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("SIGNALPOST_EVIDENCE_DIR", str(tmp_path))
    raw = b"<html><body><h1>Example AS</h1></body></html>"
    archived = archive_bytes(raw)
    website = evidence(
        "website",
        "available",
        "company_owned",
        "https://example.no/",
        value={
            "final_url": "https://example.no/",
            "title": "Example AS",
            "identity_assessment": {"publishable": True},
        },
        content_sha256="a" * 64,
        retrieved_at="2026-10-24T00:00:00Z",
    )
    website.update({
        "archive_path": archived["archive_path"],
        "quote": quote_for("Example AS", raw.decode()),
        "claim_span": "Example AS",
    })
    envelope = terminal_envelope(
        _profile(website),
        run_id="s43-integrity-mismatch",
        modules=["website"],
        started_at="2026-10-24T00:00:00Z",
        completed_at="2026-10-24T00:00:01Z",
    )
    claim = next(item for item in envelope["claims"] if item.get("field") == "official_website")

    assert claim["availability"] == "not_available"
    assert claim["value"] is None
    assert claim["evidence_ids"] == []
    assert audit_rows([envelope], tmp_path)["passed"]


def test_nav_public_page_archives_and_quotes_the_title(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("SIGNALPOST_EVIDENCE_DIR", str(tmp_path))
    html = (ROOT / "tests/fixtures/nav_jobs/nav_page_active.html").read_text(encoding="utf-8")
    result = verify_public_page(
        "https://arbeidsplassen.nav.no/stillinger/stilling/nav-fixture-active",
        organisation_number="923609016",
        now=__import__("datetime").datetime(2026, 10, 10, tzinfo=__import__("datetime").timezone.utc),
        fetcher=lambda _url, _timeout: html,
    )

    assert result["ok"]
    assert result["quote"]["exact"] == "Fiskearbeider"
    assert result["quote"]["exact"] in html
    assert result["archive_path"]
    assert hashlib.sha256(Path(result["archive_path"]).read_bytes()).hexdigest() == result["content_sha256"]


def test_secondary_page_social_quote_uses_secondary_archive(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("SIGNALPOST_EVIDENCE_DIR", str(tmp_path))
    home = b'<html><body><h1>Example AS</h1></body></html>'
    secondary = b'<html><script type="application/ld+json">{"@type":"Organization","name":"Example AS","sameAs":["https://www.example.social/example"]}</script></html>'
    home_archive = archive_bytes(home)
    social = "https://www.instagram.com/example/"
    social_key = normalize_social_url(social)["url"].casefold()
    secondary = secondary.replace(b"https://www.example.social/example", social.encode())
    secondary_archive = archive_bytes(secondary)
    secondary_quote = quote_for(social, secondary.decode(), text_view="raw")
    page = {
        "url": "https://example.no/about",
        "content_sha256": secondary_archive["content_sha256"],
        "archive_path": secondary_archive["archive_path"],
        "json_ld": [{"@type": "Organization", "name": "Example AS", "sameAs": [social]}],
        "social_link_quotes": {social_key: secondary_quote},
    }
    website = evidence(
        "website",
        "available",
        "registry_linked_company_website",
        "https://example.no/",
        value={
            "final_url": "https://example.no/",
            "title": "Example AS",
            "main_text_excerpt": "Example AS",
            "identity_assessment": {"publishable": True},
            "social_links": [{"platform": "example", "url": social}],
            "json_ld": page["json_ld"],
            "pages": [page],
            "content_sha256": home_archive["content_sha256"],
            "archive_path": home_archive["archive_path"],
            "quote": quote_for("Example AS", home.decode()),
        },
        content_sha256=home_archive["content_sha256"],
        retrieved_at="2026-10-24T00:00:00Z",
    )
    website["archive_path"] = home_archive["archive_path"]
    website["quote"] = quote_for("Example AS", home.decode())
    envelope = terminal_envelope(_profile(website), run_id="s43-integrity", modules=[], started_at="2026-10-24T00:00:00Z", completed_at="2026-10-24T00:00:01Z")
    social_rows = [row for row in envelope["evidence"] if row.get("extraction_method") == "jsonld_sameas"]

    assert social_rows
    assert social_rows[0]["archive_path"] == secondary_archive["archive_path"]
    assert audit_rows([envelope], tmp_path)["passed"]
