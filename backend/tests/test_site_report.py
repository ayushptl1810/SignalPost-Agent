from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.analysis.section_completeness import completeness  # noqa: E402
from scripts.demo.build_report import build_report  # noqa: E402


class SiteReportTests(unittest.TestCase):
    def test_report_is_self_contained_and_has_find_compare_verify_responsive_controls(self) -> None:
        row = {
            "organisation_number": "912345678",
            "profile": {"name": "Example AS", "municipality": "Oslo", "raw": {"naeringskode1.beskrivelse": "Programvare"}},
            "claims": [{"field": "company_brief", "availability": "available", "value": {"parts": [{"text": "Programvare"}]}, "evidence_ids": ["ev-1"]}],
            "evidence": [{"id": "ev-1", "source_url": "https://example.no", "retrieved_at": "2026-10-01T00:00:00Z", "content_sha256": "a" * 64, "claim_span": "Programvare"}],
        }
        report = build_report([row])
        self.assertIn('type="search"', report)
        self.assertIn("Compare this company", report)
        self.assertIn("retrieved_at", report)
        self.assertIn("@media (max-width:360px)", report)
        self.assertNotIn('<script src="http', report)
        self.assertNotIn('<link href="http', report)

    def test_viewer_reads_hybrid_and_starter_rows(self) -> None:
        evidence = [{"id": "ev-1", "source_url": "https://example.no/", "retrieved_at": "2026-10-01T00:00:00Z", "content_sha256": "a" * 64, "claim_span": "Example"}]
        hybrid = {
            "organisation_number": "912345678",
            "profile": {"name": "Example AS", "municipality": "Oslo", "raw": {}},
            "claims": [{"field": "official_website", "availability": "available", "value": "https://example.no/", "evidence_ids": ["ev-1"]}],
            "evidence": evidence,
        }
        starter = {
            "organisation_number": "912345678",
            "profile": {
                "name": "Example AS",
                "municipality": "Oslo",
                "evidence": {"website": {"status": "available", "source_url": "https://example.no/", "retrieved_at": "2026-10-01T00:00:00Z", "value": {"final_url": "https://example.no/", "pages": []}, "content_sha256": "a" * 64}},
            },
        }
        hybrid_report = build_report([hybrid])
        starter_report = build_report([starter])
        self.assertIn('"field":"official_website"', hybrid_report)
        self.assertIn('"field":"official_website"', starter_report)

    def test_builderr_style_viewer_paginates_large_fixture_and_exposes_filters_and_table(self) -> None:
        # Fixture: Builderr sample prototype, expanded to the S39 300+ profile requirement.
        rows = []
        for index in range(301):
            org = f"91{index:07d}"
            evidence_id = f"ev-{index}"
            rows.append({
                "organisation_number": org,
                "profile": {"name": f"Example {index} AS", "legal_form": "AS", "municipality": "Oslo", "industry_label": "Software"},
                "claims": [
                    {"field": "company_brief", "availability": "available", "value": {"areas": {"company_brief": {"period_sentence": "Checked", "changed_sentence": "No change observed", "unknown_sentence": "None", "source_claim_ids": ["company_brief"], "evidence_ids": [evidence_id]}}}, "evidence_ids": [evidence_id]},
                    {"field": "official_website", "availability": "available", "value": f"https://example-{index}.no/", "evidence_ids": [evidence_id]},
                ],
                "evidence": [{"id": evidence_id, "source_url": f"https://example-{index}.no/", "retrieved_at": "2026-10-17T00:00:00Z", "content_sha256": "a" * 64, "claim_span": "Example AS"}],
            })
        report = build_report(rows)
        self.assertEqual(build_report(rows), report)
        for marker in ("Industry", "Municipality", "Legal form", "Financial year", "Side-by-side comparison table", "Revenue", "Result", "Assets", "Employees", "Period", "Currency", "Scope", "Latest news", "PAGE_SIZE = 50", "@media (max-width:375px)", "All five areas"):
            self.assertIn(marker, report)
        self.assertIn('"organisation_number":"910000000"', report)
        self.assertIn('"organisation_number":"910000300"', report)

    def test_builderr_viewer_stacks_every_control_at_375px_without_page_overflow(self) -> None:
        # Fixture: S39 planner screenshot out/s39-viewer-300-375.png; the
        # 375px viewport must use the same full-width controls as the sample
        # prototype instead of clipping the filter row.
        report = build_report([{
            "organisation_number": "912345678",
            "profile": {"name": "Example AS"},
            "claims": [],
            "evidence": [],
        }])
        self.assertIn("@media (max-width:520px)", report)
        self.assertIn(".toolbar { display:flex; flex-direction:column", report)
        self.assertIn(".toolbar label,.toolbar input,.toolbar select,.toolbar button { width:100%; }", report)
        self.assertIn(".compare-table-wrap { overflow-x:auto; max-width:100%; min-width:0; }", report)
        self.assertIn(".layout,.panel,.company-view { min-width:0; }", report)

    def test_viewer_uses_one_coverage_definition_and_humanizes_unknowns(self) -> None:
        # Fixture: S39 smoke-100 row 935095190 has no verified website; its
        # raw unknown keys must become labelled, reasoned viewer content while
        # the five-area badge comes from the same coverage function.
        import json

        smoke = Path(__file__).parent / "fixtures" / "smoke-100-rich" / "envelopes.full.jsonl"
        rows = [json.loads(line) for line in smoke.read_text(encoding="utf-8").splitlines() if line.strip()]
        report = build_report(rows)
        self.assertIn("const UNKNOWN_LABELS =", report)
        self.assertIn("const coverage = company =>", report)
        self.assertNotIn("function filled(company)", report)
        for label in (
            "Company profiles on other platforms",
            "Group links",
            "Hiring signal",
            "Company website",
            "Recent public activity",
            "Brand description",
            "Registered workplaces",
        ):
            self.assertIn(label, report)
        self.assertIn("not found", report)
        self.assertIn("not published", report)
        self.assertIn("not retrieved", report)

    def test_viewer_formats_check_timestamps_but_keeps_financial_periods(self) -> None:
        # Fixture: S39 synthesis period sentence; a checked-at timestamp is a
        # UI date, while a filing period remains the exact period-end value.
        row = {
            "organisation_number": "912345678",
            "profile": {"name": "Example AS"},
            "claims": [{
                "field": "company_brief",
                "availability": "available",
                "value": {"areas": {"company_brief": {"period_sentence": "Evidence checked through 2026-10-17T11:45:16.702652Z", "changed_sentence": "No change", "unknown_sentence": "None", "evidence_ids": []}}},
                "evidence_ids": [],
            }, {
                "field": "latest_annual_accounts",
                "availability": "available",
                "value": {"period": "2025-12-31", "currency": "NOK", "account_type": "SELSKAP"},
                "evidence_ids": [],
            }],
            "evidence": [],
        }
        report = build_report([row])
        self.assertIn("const formatPeriodText =", report)
        self.assertIn("getUTCDate()", report)
        self.assertIn("'Oct'", report)
        self.assertIn("2025-12-31", report)

    def test_viewer_uses_readable_claim_values_and_collapsed_details(self) -> None:
        # Fixture: Builderr-style profile values with structured financial,
        # hiring, refresh and activity data; visible UI text must not be a raw
        # JSON dump, while full retained objects remain inspectable.
        row = {
            "organisation_number": "912345678",
            "profile": {"name": "Example AS"},
            "claims": [
                {"field": "latest_annual_accounts", "availability": "available", "value": {"period": {"tilDato": "2025-12-31"}, "currency": "NOK", "account_type": "SELSKAP"}, "evidence_ids": []},
                {"field": "hiring", "availability": "available", "value": {"postings": [{"title": "Developer", "url": "https://example.no/jobs/developer"}], "careers_page_url": "https://example.no/careers"}, "evidence_ids": []},
                {"field": "refresh_metadata", "availability": "available", "value": {"run_id": "run-1", "run_metrics": {"requests": 2, "bytes": 40}}, "evidence_ids": []},
                {"field": "public_activity", "availability": "available", "value": {"items": [{"title": f"News {index}", "published_at": f"2026-10-{17-index:02d}T10:00:00+02:00", "url": "https://example.no/news"} for index in range(7)]}, "evidence_ids": []},
            ],
            "evidence": [],
        }
        report = build_report([row])
        for marker in ("formatFinancialPeriod", "period end", "scope", "currency", "Show full retained details", "JSON.stringify(value, null, 2)", "recentNewsList", "5", "more"):
            self.assertIn(marker, report)
        self.assertIn("${items.length-5} more", report)

    def test_section_completeness_flags_registry_fact_loss(self) -> None:
        row = {
            "organisation_number": "912345678",
            "profile": {"evidence": {"roles": {"value": {"roles": [{"name": "A"}, {"name": "B"}]}}, "locations": {"value": {"locations": [{"name": "L"}]}}}},
            "claims": [{"field": "leadership", "availability": "available", "value": [{"name": "A"}], "evidence_ids": []}, {"field": "registered_workplaces", "availability": "available", "value": [{"name": "L"}], "evidence_ids": []}],
        }
        result = completeness([row])
        self.assertFalse(result["passed"])
        self.assertEqual(result["registry_fact_deficits"][0]["field"], "leadership")


if __name__ == "__main__":
    unittest.main()


def test_s61_embedded_viewer_data_parses_and_keeps_summary_and_repeated_facts() -> None:
    import json
    import re

    evidence = [{"id": "ev-1", "source_url": "https://example.no/", "retrieved_at": "2026-10-01T00:00:00Z", "content_sha256": "a" * 64, "claim_span": "Example"}]
    rows = [
        {
            "organisation_number": org,
            "profile": {"name": f"Example {org} AS", "municipality": "Oslo", "raw": {}},
            "claims": [
                {"field": "official_website", "availability": "available", "value": "example.no", "evidence_ids": ["ev-1"]},
                {"field": "social_profile", "availability": "available", "value": "facebook.com/example", "evidence_ids": ["ev-1"]},
                {"field": "social_profile", "availability": "available", "value": "instagram.com/example", "evidence_ids": ["ev-1"]},
            ],
            "evidence": evidence,
            "synthesis": {"sentences": [{"statement": "Example AS is a limited company (AS).", "source_url": "https://example.no/"}]},
        }
        for org in ("912345678", "912345679")
    ]
    report = build_report(rows)
    payload = re.search(r'id="report-data"[^>]*>(.*?)</script>', report, re.S).group(1)
    companies = json.loads(payload)
    assert [c["organisation_number"] for c in companies] == ["912345678", "912345679"]
    assert [item["value"] for item in companies[0]["found_online"]["social_profile"]] == ["facebook.com/example", "instagram.com/example"]
    assert companies[0]["summary"][0]["text"] == "Example AS is a limited company (AS)."


def test_s64_viewer_counts_repeated_news_and_hiring_claims() -> None:
    import json
    import re

    evidence = [{"id": "ev-1", "source_url": "https://bt.no/a", "retrieved_at": "2026-10-01T00:00:00Z", "content_sha256": "a" * 64, "claim_span": "Example"}]
    row = {
        "organisation_number": "912345678",
        "profile": {"name": "Example AS", "municipality": "Bergen", "raw": {}},
        "claims": [
            {"field": "dated_news", "availability": "available", "value": "Example AS vokser (2025-08-01)", "evidence_ids": ["ev-1"]},
            {"field": "dated_news", "availability": "available", "value": "Example AS ansetter (2025-09-01)", "evidence_ids": ["ev-1"]},
            {"field": "hiring_signal", "availability": "available", "value": "Elektriker", "evidence_ids": ["ev-1"]},
        ],
        "evidence": evidence,
    }
    payload = re.search(r'id="report-data"[^>]*>(.*?)</script>', build_report([row]), re.S).group(1)
    company = json.loads(payload)[0]
    assert (company["news_count"], company["hiring_count"]) == (2, 1)
