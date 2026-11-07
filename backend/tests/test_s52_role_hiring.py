from __future__ import annotations

import os
import sys
from datetime import date
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from norway_company_agent.core.evidence import evidence  # noqa: E402
from norway_company_agent.registry.batch import terminal_envelope  # noqa: E402
from norway_company_agent.site_facts import parse_jobs_html, role_level_hiring_enabled, role_title_precision_enabled  # noqa: E402


def _jsonld_fixture() -> str:
    return """<html><body><h1>Careers</h1>
    <script type="application/ld+json">{
      "@context":"https://schema.org",
      "@graph":[
        {"@type":"JobPosting","title":"Senior Engineer","datePosted":"2026-10-01","validThrough":"2099-01-01","url":"https://example.no/jobs/senior-engineer","hiringOrganization":{"@type":"Organization","name":"Example AS","url":"https://example.no/"}},
        {"@type":"JobPosting","title":"Expired Engineer","datePosted":"2026-01-01","validThrough":"2026-01-02","url":"https://example.no/jobs/expired","hiringOrganization":{"name":"Example AS","url":"https://example.no/"}},
        {"@type":"JobPosting","title":"Parent Group Engineer","datePosted":"2026-10-01","url":"https://example.no/jobs/parent","hiringOrganization":{"name":"Example Group AS","url":"https://group.example.com/"}},
        {"@type":"JobPosting","title":"Undated Engineer","url":"https://example.no/jobs/undated","hiringOrganization":{"name":"Example AS","url":"https://example.no/"}}
      ]
    }</script></body></html>"""


def test_role_jsonld_walks_graph_and_withholds_expired_parent_and_undated_roles() -> None:
    jobs, parseable = parse_jobs_html(
        _jsonld_fixture(),
        "https://example.no/karriere",
        as_of=date(2026, 11, 6),
        company_name="Example AS",
        company_domain="example.no",
    )
    assert parseable
    assert [(job["title"], job["url"]) for job in jobs] == [
        ("Senior Engineer", "https://example.no/jobs/senior-engineer"),
    ]
    assert jobs[0]["role_level"] is True


def test_role_level_claim_keeps_careers_claim_and_captures_title_and_direct_url() -> None:
    careers_url = "https://example.no/karriere"
    posting_url = "https://example.no/jobs/senior-engineer"
    profile = {
        "organisation_number": "912345678",
        "name": "Example AS",
        "evidence": {
            "hiring": evidence(
                "hiring",
                "available",
                "company_owned",
                careers_url,
                value={
                    "careers_page_url": careers_url,
                    "career_claim_span": "Careers",
                    "postings": [{"title": "Senior Engineer", "url": posting_url, "role_level": True, "claim_span": "Senior Engineer"}],
                },
                retrieved_at="2026-11-06T10:00:00Z",
                content_sha256="a" * 64,
            )
        },
    }
    envelope = terminal_envelope(
        profile,
        run_id="s52-role",
        modules=["hiring"],
        started_at="2026-11-06T10:00:00Z",
        completed_at="2026-11-06T10:01:00Z",
    )
    hiring_claims = [claim for claim in envelope["claims"] if claim["field"] == "hiring_signal"]
    assert {claim["value"] for claim in hiring_claims} == {careers_url, f"Senior Engineer - {posting_url}"}
    role = next(claim for claim in hiring_claims if claim["value"].startswith("Senior Engineer"))
    assert role["value_details"]["url"] == posting_url


def test_role_level_switch_disables_only_new_role_claims() -> None:
    profile = {
        "organisation_number": "912345678",
        "name": "Example AS",
        "evidence": {
            "hiring": evidence(
                "hiring",
                "available",
                "company_owned",
                "https://example.no/karriere",
                value={
                    "careers_page_url": "https://example.no/karriere",
                    "postings": [{"title": "Senior Engineer", "url": "https://example.no/jobs/senior-engineer", "role_level": True}],
                },
                retrieved_at="2026-11-06T10:00:00Z",
                content_sha256="a" * 64,
            )
        },
    }
    with patch.dict(os.environ, {"SIGNALPOST_ROLE_LEVEL_HIRING": "0"}, clear=False):
        envelope = terminal_envelope(profile, run_id="s52-role-off", modules=["hiring"], started_at="2026-11-06T10:00:00Z", completed_at="2026-11-06T10:01:00Z")
    assert [claim["value"] for claim in envelope["claims"] if claim["field"] == "hiring_signal"] == ["https://example.no/karriere"]
    assert role_level_hiring_enabled({"SIGNALPOST_ROLE_LEVEL_HIRING": "0"}) is False


def test_role_level_heading_card_keeps_direct_same_site_link() -> None:
    html = """<html><body><h1>Careers</h1><article class="job"><h2>Senior Engineer</h2><a href="/jobs/senior-engineer">View role</a></article></body></html>"""
    jobs, _parseable = parse_jobs_html(html, "https://example.no/careers", company_name="Example AS", company_domain="example.no")
    assert len(jobs) == 1
    assert jobs[0]["title"] == "Senior Engineer"
    assert jobs[0]["url"] == "https://example.no/jobs/senior-engineer"
    assert jobs[0]["role_level"] is True


def test_role_title_precision_withholds_arkwright_navigation_and_board_links() -> None:
    html = """<html><body><main>
      <a href="https://emp.jobylon.com/jobs/280573-arkwright-consulting-rekrutteringsmiddag-cbs/">What We Do</a>
      <a href="https://emp.jobylon.com/companies/2526/">Se andre jobber hos Arkwright Consulting</a>
    </main></body></html>"""
    jobs, parseable = parse_jobs_html(
        html,
        "https://arkwright.com/careers",
        company_name="Arkwright Consulting AS",
        company_domain="arkwright.com",
    )
    assert parseable
    assert jobs == []


def test_role_title_precision_keeps_jsonld_title_and_plain_board_claim() -> None:
    jsonld = """<script type="application/ld+json">
      {"@type":"JobPosting","title":"Senior Strategy Consultant",
       "datePosted":"2026-10-01",
       "url":"https://arkwright.com/jobs/280573-senior-strategy-consultant/",
       "hiringOrganization":{"name":"Arkwright Consulting AS"}}
    </script>"""
    jobs, _parseable = parse_jobs_html(
        jsonld,
        "https://arkwright.com/careers",
        as_of=date(2026, 11, 6),
        company_name="Arkwright Consulting AS",
        company_domain="arkwright.com",
    )
    assert [(job["title"], job["url"]) for job in jobs] == [
        ("Senior Strategy Consultant", "https://arkwright.com/jobs/280573-senior-strategy-consultant/")
    ]
    assert jobs[0]["role_level"] is True

    board_profile = {
        "organisation_number": "813302632",
        "name": "Arkwright Consulting AS",
        "evidence": {
            "hiring": evidence(
                "hiring",
                "available",
                "company_owned",
                "https://arkwright.com/careers",
                value={
                    "careers_page_url": "https://emp.jobylon.com/companies/2526/",
                    "postings": [],
                },
                retrieved_at="2026-11-06T10:00:00Z",
                content_sha256="a" * 64,
            )
        },
    }
    envelope = terminal_envelope(
        board_profile,
        run_id="s52b-board",
        modules=["hiring"],
        started_at="2026-11-06T10:00:00Z",
        completed_at="2026-11-06T10:01:00Z",
    )
    hiring_claims = [claim for claim in envelope["claims"] if claim["field"] == "hiring_signal"]
    assert [claim["value"] for claim in hiring_claims] == ["https://emp.jobylon.com/companies/2526/"]
    assert all(claim.get("value_details", {}).get("kind") != "posting" for claim in hiring_claims)


def test_role_title_precision_switch_restores_legacy_ats_title_filter() -> None:
    html = """<a href="https://emp.jobylon.com/jobs/280573-example/">What We Do</a>"""
    with patch.dict(os.environ, {"SIGNALPOST_ROLE_TITLE_PRECISION": "0"}, clear=False):
        jobs, _parseable = parse_jobs_html(html, "https://example.no/careers", company_name="Example AS", company_domain="example.no")
    assert jobs[0]["title"] == "What We Do"
    assert role_title_precision_enabled({"SIGNALPOST_ROLE_TITLE_PRECISION": "0"}) is False


def test_c1_posting_heading_withholds_information_event_and_ats_pages() -> None:
    cases = (
        ("https://acme.no/karriere/vare-verdier", "Våre verdier"),
        ("https://acme.no/karriere/medarbeiderhistorier/kari", "Møt Kari, prosjektleder i 10 år"),
        ("https://acme.no/jobb/slik-soker-du", "Slik søker du"),
        ("https://emp.jobylon.com/jobs/280573-arkwright-consulting-rekrutteringsmiddag-cbs/", "Rekrutteringsmiddag CBS"),
    )
    for url, heading in cases:
        jobs, _parseable = parse_jobs_html(
            f"<html><body><h1>{heading}</h1></body></html>",
            url,
            company_name="Acme AS",
            company_domain="acme.no",
        )
        assert jobs == [], (url, jobs)


def test_c1_posting_heading_requires_apply_affordance_and_strips_brand_suffix() -> None:
    valid, _parseable = parse_jobs_html(
        """<html><body><h1>Elektriker søkes</h1><button>Søk på stillingen</button></body></html>""",
        "https://acme.no/karriere/elektriker",
        company_name="Acme AS",
        company_domain="acme.no",
    )
    assert [job["title"] for job in valid] == ["Elektriker søkes"]

    branded, _parseable = parse_jobs_html(
        """<html><body><h1>Prosjektleder | Acme</h1><a href="/sok">Søk på stillingen</a></body></html>""",
        "https://acme.no/karriere/prosjektleder",
        company_name="Acme AS",
        company_domain="acme.no",
    )
    assert [job["title"] for job in branded] == ["Prosjektleder"]


def test_c1_jsonld_jobposting_does_not_need_heading_apply_affordance() -> None:
    html = """<html><body><script type="application/ld+json">
      {"@type":"JobPosting","title":"Senior Engineer","datePosted":"2026-10-01",
       "url":"https://acme.no/karriere/senior-engineer",
       "hiringOrganization":{"name":"Acme AS"}}
    </script></body></html>"""
    jobs, _parseable = parse_jobs_html(
        html,
        "https://acme.no/karriere",
        as_of=date(2026, 11, 6),
        company_name="Acme AS",
        company_domain="acme.no",
    )
    assert [(job["title"], job["url"]) for job in jobs] == [
        ("Senior Engineer", "https://acme.no/karriere/senior-engineer")
    ]


def test_role_level_claims_are_capped_at_ten_per_company() -> None:
    careers_url = "https://example.no/careers"
    postings = [{"title": f"Engineer {index}", "url": f"https://example.no/jobs/{index}", "role_level": True} for index in range(11)]
    profile = {
        "organisation_number": "912345678",
        "name": "Example AS",
        "evidence": {
            "hiring": evidence(
                "hiring",
                "available",
                "company_owned",
                careers_url,
                value={"careers_page_url": careers_url, "postings": postings},
                retrieved_at="2026-11-06T10:00:00Z",
                content_sha256="a" * 64,
            )
        },
    }
    envelope = terminal_envelope(profile, run_id="s52-role-cap", modules=["hiring"], started_at="2026-11-06T10:00:00Z", completed_at="2026-11-06T10:01:00Z")
    roles = [claim for claim in envelope["claims"] if claim["field"] == "hiring_signal" and claim.get("value_details", {}).get("kind") == "posting"]
    assert len(roles) == 10
