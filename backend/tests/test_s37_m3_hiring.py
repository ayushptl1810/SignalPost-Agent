from __future__ import annotations

import contextlib
import sys
from pathlib import Path
from unittest.mock import patch

from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from norway_company_agent.core.evidence import evidence  # noqa: E402
from norway_company_agent.site_facts import (  # noqa: E402
    _career_anchor_label,
    _career_page_candidate,
    _career_subdomain_candidates,
    _job_url_allowed,
    _job_page_is_career_url,
    enrich_site_facts,
    parse_html_metadata,
)
from norway_company_agent.web import website as website_module  # noqa: E402
from norway_company_agent.web.crawl_events import extract_page_event  # noqa: E402


def _profile(homepage: str = "https://example.no/") -> dict:
    html = "<html><head><title>Example AS</title></head><body><h1>Example AS</h1></body></html>"
    page = {"url": homepage, "html": html, **parse_html_metadata(html, homepage), "content_sha256": "a" * 64}
    return {
        "organisation_number": "912345678",
        "name": "Example AS",
        "evidence": {
            "website": evidence(
                "website",
                "available",
                "company_owned",
                homepage,
                value={"final_url": homepage, "pages": [page], **parse_html_metadata(html, homepage)},
                retrieved_at="2026-10-17T00:00:00Z",
                content_sha256="a" * 64,
            )
        },
    }


def test_s37_m3_career_paths_are_whole_words_and_labels_cover_competitor_forms() -> None:
    # Competitor idea: abhinavlenka's S27 careers regex; real pages include Justismuseet /utstillinger and Eurodent /timebestilling.
    negatives = (
        "https://example.no/utstillinger/",
        "https://example.no/timebestilling/",
        "https://example.no/jobbber/",
    )
    positives = (
        "https://example.no/karriere/",
        "https://example.no/en/careers/",
        "https://example.no/jobs/",
        "https://example.no/jobbe-hos-acme/",
        "https://example.no/om-oss/stilling-ledig/",
        "https://example.no/jobb-hos-oss/",
        "https://example.no/ledige-stillingar/",
    )
    assert all(not _job_page_is_career_url(url) for url in negatives)
    assert all(_job_page_is_career_url(url) for url in positives)
    assert all(_career_anchor_label(label) for label in ("Jobb i Example", "Bli med på laget", "Ledige stillinger", "Jobb hos oss", "Ledige stillingar"))
    assert not _career_anchor_label("Bestilling av time")
    assert _job_url_allowed("https://example.no/", "http://example.no/jobb/")
    assert not _job_url_allowed("https://example.no/", "http://other.no/jobb/")


def test_s38_standard_career_path_is_probed_before_subdomain_budget_is_spent() -> None:
    # Real pages: Nordic Shelter /careers/ and IBM /careers; competitor idea: career
    # subdomain probes are useful, but must not starve same-domain career paths.
    profile = _profile()
    requested: list[str] = []

    def fake_fetch(url: str, **_kwargs: object):
        requested.append(url)
        html = "<html><head><title>Not found</title></head><body><h1>Not found</h1></body></html>"
        return (
            {"kind": "html", "url": url, "final_url": url, "status_code": 404, "raw": html, **parse_html_metadata(html, url)},
            {"requests": 1, "bytes": len(html), "latencies_ms": [1], "phase_timings_ms": {}},
        )

    with patch("norway_company_agent.site_facts._fetch_fact_document", side_effect=fake_fetch):
        enrich_site_facts(profile, max_extra_requests=4, max_news_requests=0)
    assert "https://example.no/careers" in requested


def test_s38_metadata_only_career_page_uses_title_when_h1_is_a_slogan() -> None:
    # Real page: ConnectXnet /ledige-stillinger/ has the slogan h1
    # "Senior kompetanse. Praktisk ansvar." and the career title in metadata;
    # competitor idea: the existing H2 career-heading gate must inspect title/h1.
    candidate = _career_page_candidate(
        {
            "url": "https://connectxnet.no/ledige-stillinger/",
            "final_url": "https://connectxnet.no/ledige-stillinger/",
            "status_code": 200,
            "h1": "Senior kompetanse. Praktisk ansvar.",
            "title": "Ledige stillinger | ConnectXnet",
            "visible_text": "Karriere i ConnectXnet",
        },
        base_url="https://connectxnet.no/",
    )
    assert candidate is not None
    assert candidate["url"] == "https://connectxnet.no/ledige-stillinger/"


def test_s38_priority_links_recognize_nynorsk_and_jobb_hos_career_pages() -> None:
    # Real pages: Bystøl Entreprenør /ledige-stillingar/ and Union VVS /jobb-hos-oss;
    # competitor idea: one bounded priority page per semantic category.
    for path, label in (("/ledige-stillingar", "Ledige stillingar"), ("/jobb-hos-oss", "Jobb hos oss")):
        soup = BeautifulSoup(f"<a href='{path}'>{label}</a>", "html.parser")
        assert website_module._priority_links("https://example.no/", soup, limit=5) == [f"https://example.no{path}"]


def test_s37_m3_career_subdomains_are_candidates_and_can_prove_a_careers_page() -> None:
    # Competitor idea: abhinavlenka's career subdomain probes; the verified-domain rule keeps ATS/cross-company pages out.
    assert _career_subdomain_candidates("https://www.example.no/") == [
        "https://career.example.no/",
        "https://careers.example.no/",
        "https://jobs.example.no/",
        "https://karriere.example.no/",
    ]
    profile = _profile()
    requested: list[str] = []

    def fake_fetch(url: str, **_kwargs: object):
        requested.append(url)
        html = "<html><head><title>Careers</title></head><body><h1>Careers</h1><p>No open positions.</p></body></html>"
        return (
            {"kind": "html", "url": url, "final_url": url, "status_code": 200, "raw": html, **parse_html_metadata(html, url)},
            {"requests": 1, "bytes": len(html), "latencies_ms": [1], "phase_timings_ms": {}},
        )

    with patch("norway_company_agent.site_facts._fetch_fact_document", side_effect=fake_fetch):
        facts, _metrics = enrich_site_facts(profile, max_extra_requests=1)
    assert requested == ["https://career.example.no/"]
    assert facts["hiring"]["status"] == "available"
    assert facts["hiring"]["value"]["careers_page_url"] == "https://career.example.no/"


def test_s37_m3_priority_links_use_one_path_or_label_match_per_category() -> None:
    # Competitor idea: abhinavlenka's one-page-per-category budget rule; real-site navigation often repeats a label and a path link.
    html = """
    <a href="/overview">About label</a><a href="/company">About path</a>
    <a href="/reach-us">Contact label</a><a href="/contact">Contact path</a>
    <a href="/join">Bli med på laget</a><a href="/careers">Careers path</a>
    <a href="/updates">News label</a><a href="/news">News path</a>
    <a href="/people">People path</a><a href="/offices">Locations label</a><a href="/locations">Locations path</a>
    <a href="/careers">Duplicate careers</a>
    """
    links = website_module._priority_links("https://example.no/", BeautifulSoup(html, "html.parser"))
    assert links == [
        "https://example.no/company",
        "https://example.no/contact",
        "https://example.no/careers",
        "https://example.no/news",
        "https://example.no/people",
    ]
    assert len(links) == len(set(links)) == 5


def test_s37_m3_bot_challenges_are_blocked_before_site_identity_extraction() -> None:
    # Competitor idea: abhinavlenka's Cloudflare/stock-challenge guard; the titles are real challenge-page variants.
    for title in ("Just a moment...", "Attention Required!", "Access denied", "Checking your browser"):
        html = f"<html><head><title>{title}</title></head><body>Please wait</body></html>"
        assert website_module._bot_challenge_reason(html) == title
        event = extract_page_event(
            organisation_number="912345678",
            requested_url="https://example.no/",
            final_url="https://example.no/",
            status_code=200,
            content_type="text/html",
            body=html.encode(),
            page_kind="homepage",
        )
        assert event["status"] == "blocked"
        assert "Bot challenge response" in event["error"]
        assert "title" not in event
    ordinary = "<html><head><title>Access denied policy</title></head><body>" + ("A normal company page. " * 20) + "</body></html>"
    assert website_module._bot_challenge_reason(ordinary) is None

    class Response:
        headers = {"content-type": "text/html"}

        def geturl(self) -> str:
            return "https://example.no/"

    @contextlib.contextmanager
    def open_response(*_args, **_kwargs):
        yield Response()

    with (
        patch.object(website_module, "assert_public_url"),
        patch.object(website_module, "_robots_policy", return_value=(True, [])),
        patch.object(website_module, "_open_response", open_response),
        patch.object(website_module, "_read_response", return_value=b"<html><head><title>Just a moment...</title></head><body>Please wait</body></html>"),
    ):
        record, _metrics = website_module._fetch_website_once("https://example.no/", max_secondary_pages=0)
    assert record["status"] == "blocked"
    assert record.get("value") in ({}, None)


def test_s37_m3_dns_state_is_not_found_and_transient_is_retried_once() -> None:
    # Competitor idea: Ajai's DNS-state distinction; permanent NXDOMAIN is absence, while transient resolution remains retryable.
    permanent = website_module.PublicURLResolutionError("NXDOMAIN", failure_class="permanent")
    transient = website_module.PublicURLResolutionError("temporary DNS", failure_class="transient")
    with patch.object(website_module, "assert_public_url", side_effect=permanent):
        record, metrics = website_module._fetch_website_once("https://missing.example/", max_secondary_pages=0)
    assert record["status"] == "not_found"
    assert metrics["failure_kind"] == "resolution"
    assert metrics["failure_class"] == "permanent"
    with patch.object(website_module, "assert_public_url", side_effect=transient):
        record, metrics = website_module._fetch_website_once("https://temporary.example/", max_secondary_pages=0)
    assert record["status"] == "failed"
    assert metrics["failure_class"] == "transient"

    failed = (evidence("website", "failed", "registry_linked_company_website", "https://temporary.example/", note="temporary DNS"), {"requests": 1, "latencies_ms": [1], "failure_kind": "resolution", "failure_class": "transient"})
    with patch.object(website_module, "_fetch_website_once", return_value=failed) as fetch, patch.object(website_module.time, "sleep"):
        record, metrics = website_module.fetch_website("https://temporary.example/", timeout=1, max_total_seconds=2)
    assert record["status"] == "failed"
    assert fetch.call_count == 2
    assert metrics["retry_count"] == 1
