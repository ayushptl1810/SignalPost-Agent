from __future__ import annotations

import csv
import gzip
import json
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from norway_company_agent.external.nav_jobs import load_index  # noqa: E402
from norway_company_agent.registry.batch import profiles_from_bulk, read_organisation_inputs, terminal_envelope, validate_envelopes  # noqa: E402
from scripts.analysis.envelope_audit import audit  # noqa: E402
from scripts.analysis.website_state_report import build_report  # noqa: E402
from scripts.run.run_competition_batch import _fresh_nav_index, _input_error_profile, _missing_registry_profile  # noqa: E402


class SubmissionHardeningTests(unittest.TestCase):
    def test_input_reader_sniffs_aliases_json_csv_and_leading_zeroes(self) -> None:
        # Fixture: Builderr starter batch input contract, including evaluator aliases.
        fixtures = {
            "payload.data": json.dumps({"companies": [{"orgnr": "12 345 678"}, {"organisationNumber": "923.609.016"}]}),
            "payload.csv": "org_number,name\n12345678,One\n923609016,Two\n",
            "payload.lines": "12345678\n923609016\n",
        }
        with tempfile.TemporaryDirectory() as directory:
            paths = []
            for name, content in fixtures.items():
                path = Path(directory) / name
                path.write_text(content, encoding="utf-8")
                paths.append(path)
            self.assertEqual(
                [row["organisation_number"] for row in read_organisation_inputs(paths[0])],
                ["012345678", "923609016"],
            )
            self.assertEqual(
                [row["organisation_number"] for row in read_organisation_inputs(paths[1])],
                ["012345678", "923609016"],
            )
            self.assertEqual(
                [row["organisation_number"] for row in read_organisation_inputs(paths[2])],
                ["012345678", "923609016"],
            )

    def test_validator_and_audit_accept_1100_input_envelopes(self) -> None:
        envelopes = []
        for offset in range(1100):
            organisation_number = str(900000000 + offset)
            profile = {
                "organisation_number": organisation_number,
                "name": f"Scale fixture {offset} AS",
                "evidence": {
                    "registry": {
                        "status": "available",
                        "source_url": "https://registry.test/enheter/" + organisation_number,
                        "source_class": "official_registry",
                        "retrieved_at": "2026-10-01T00:00:00Z",
                        "value": {"organisation_number": organisation_number},
                    }
                },
            }
            envelopes.append(
                terminal_envelope(
                    profile,
                    run_id="scale-1100",
                    modules=["registry"],
                    started_at="2026-10-01T00:00:00Z",
                    completed_at="2026-10-01T00:00:01Z",
                )
            )

        validation = validate_envelopes(envelopes, 1100)
        self.assertTrue(validation["passed"], validation)
        audited = audit(envelopes)
        self.assertTrue(audited["passed"], audited)
        self.assertEqual(validation["checks"]["exact_expected_count"], True)

    def test_tolerant_input_keeps_empty_malformed_duplicate_and_non_numeric_rows(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "organisations.jsonl"
            path.write_text('923609016\n"not-an-org"\noops\n\n{"organisation_number":"923609016"}\n', encoding="utf-8")
            rows = read_organisation_inputs(path, tolerant=True)
        self.assertEqual(len(rows), 5)
        self.assertEqual(rows[0], {"organisation_number": "923609016"})
        self.assertEqual(rows[1]["input_error"]["kind"], "invalid_organisation_number")
        self.assertEqual(rows[2]["input_error"]["kind"], "malformed_json")
        self.assertEqual(rows[3]["input_error"]["kind"], "empty_line")
        self.assertEqual(rows[4]["input_error"]["kind"], "duplicate_input")

    def test_absent_registry_row_and_input_error_have_terminal_module_results(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            bulk = Path(directory) / "bulk.csv.gz"
            with gzip.open(bulk, "wt", encoding="utf-8", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=["organisasjonsnummer", "navn", "organisasjonsform.kode"])
                writer.writeheader()
                writer.writerow({"organisasjonsnummer": "923609016", "navn": "Present AS", "organisasjonsform.kode": "AS"})
            profiles, _ = profiles_from_bulk(bulk, ["923609016", "999999999"], allow_missing=True)
        self.assertTrue(profiles[1]["_missing_registry"])
        envelope = terminal_envelope(
            _input_error_profile({"organisation_number": "", "input_error": {"kind": "malformed_json"}}, ["registry", "website"]),
            run_id="test",
            modules=["registry", "website"],
            started_at="2026-01-01T00:00:00Z",
            completed_at="2026-01-01T00:00:01Z",
        )
        self.assertEqual(envelope["state"], "submission_error")
        self.assertEqual({item["state"] for item in envelope["modules"].values()}, {"source_error"})
        self.assertTrue(validate_envelopes([envelope], 1)["passed"])

    def test_blocked_snapshot_marks_unretrieved_fields_without_inventing_values(self) -> None:
        # Fixture: Brreg snapshot URL blocked; no live fallback means identity,
        # accounts, roles and company-site fields must remain explicit source
        # errors, not ordinary absence or fabricated values.
        profile = {
            "organisation_number": "923609016",
            "name": None,
            "raw": {},
            "_missing_registry": True,
            "_registry_unavailable_reason": "registry snapshot unavailable: HTTP 403; live fallback disabled",
            "evidence": {},
        }
        requested = ["registry", "accounting_obligation", "registry_live", "financials", "roles", "group", "locations", "website", "public_activity", "company_brief", "hiring"]
        _missing_registry_profile(profile, requested)
        envelope = terminal_envelope(
            profile,
            run_id="blocked-snapshot",
            modules=requested,
            started_at="2026-10-17T00:00:00Z",
            completed_at="2026-10-17T00:00:01Z",
        )
        self.assertTrue(all(profile["evidence"][module]["status"] == "source_error" for module in requested))
        self.assertTrue(all("registry snapshot unavailable" in profile["evidence"][module]["note"] for module in requested))
        self.assertIn("legal_identity", envelope["unknown_areas"])
        self.assertIn("official_website", envelope["unknown_areas"])
        self.assertIn("hiring", envelope["unknown_areas"])
        self.assertFalse(envelope["claims"])
        self.assertIsNone(profile["name"])
        self.assertEqual(profile["raw"], {})
        self.assertIsNone(profile["evidence"]["website"].get("value"))

    def test_financial_claim_is_byte_identical_and_auditable(self) -> None:
        record = {"period": "2025", "currency": "NOK", "revenue": 12345}
        profile = {
            "organisation_number": "923609016",
            "evidence": {
                "registry": {"status": "available", "source_url": "https://registry.test", "source_class": "official", "retrieved_at": "2026-01-01T00:00:00Z", "value": {"organisation_number": "923609016"}},
                "financials": {"status": "available", "source_url": "https://accounts.test", "source_class": "official", "retrieved_at": "2026-01-01T00:00:00Z", "value": {"records": [record]}},
            },
        }
        envelope = terminal_envelope(profile, run_id="audit", modules=["registry", "financials"], started_at="2026-01-01T00:00:00Z", completed_at="2026-01-01T00:00:01Z")
        self.assertTrue(validate_envelopes([envelope], 1)["passed"])
        result = audit([envelope])
        self.assertTrue(result["passed"], result)
        self.assertFalse(result["financial_value_mismatches"])

    def test_nav_expiry_and_fourteen_day_staleness_are_explicit(self) -> None:
        now = datetime.now(timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            index = Path(directory) / "nav.jsonl"
            index.write_text(
                json.dumps({"organisation_number": "923609016", "ads": [{"uuid": "expired", "expires": (now - timedelta(days=1)).isoformat()}, {"uuid": "live", "expires": (now + timedelta(days=1)).isoformat()}]}) + "\n",
                encoding="utf-8",
            )
            self.assertEqual([item["uuid"] for item in load_index(index)["923609016"]["ads"]], ["live"])
            meta = Path(str(index) + ".meta.json")
            meta.write_text(json.dumps({"complete": True, "built_at": (now - timedelta(days=15)).isoformat()}), encoding="utf-8")
            loaded, metadata = _fresh_nav_index(str(index))
        self.assertIn("923609016", loaded)
        self.assertTrue(metadata["stale"])

    def test_nav_freshness_warning_starts_after_seven_days(self) -> None:
        now = datetime.now(timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            index = Path(directory) / "nav.jsonl"
            index.write_text(json.dumps({"organisation_number": "923609016", "ads": []}) + "\n", encoding="utf-8")
            meta = Path(str(index) + ".meta.json")
            meta.write_text(json.dumps({"complete": True, "built_at": (now - timedelta(days=8)).isoformat()}), encoding="utf-8")
            loaded, metadata = _fresh_nav_index(str(index))
        self.assertIn("923609016", loaded)
        self.assertGreater(metadata["age_days"], 7)
        self.assertTrue(metadata["freshness_warning"])
        self.assertFalse(metadata["stale"])

    def test_blocked_report_names_the_policy_url(self) -> None:
        rows = [{
            "organisation_number": "923609016",
            "name": "Example AS",
            "evidence": {"website": {"status": "blocked", "source_url": "https://example.no/"}},
            "discovery": {"state": "blocked", "candidates": [{"requested_url": "https://example.no/", "state": "blocked", "block_reason": "robots.txt disallows this user agent"}]},
        }]
        result = build_report(rows)
        self.assertIn("robots URL: https://example.no/robots.txt", result[0]["reason"])

    def test_data_defaults_are_tracked(self) -> None:
        tracked = set(subprocess.check_output(["git", "ls-files", "--cached"], cwd=ROOT, text=True).splitlines())
        pattern = re.compile(r"(?:Path\([\"']|--nav-index\s+)data/([A-Za-z0-9_.-]+)")
        literals: list[str] = []
        for directory in (ROOT / "src", ROOT / "scripts" / "run"):
            for path in directory.rglob("*"):
                if path.suffix not in {".py", ".sh"}:
                    continue
                for match in pattern.finditer(path.read_text(encoding="utf-8")):
                    literals.append("data/" + match.group(1))
        self.assertTrue(literals)
        self.assertTrue(set(literals).issubset(tracked), sorted(set(literals) - tracked))

    def test_search_is_key_gated_and_has_an_explicit_off_switch(self) -> None:
        source = (ROOT / "scripts" / "run" / "run_competition_batch.py").read_text(encoding="utf-8")
        self.assertRegex(source, r"if args\.search_fill and args\.search_budget > 0")
        self.assertIn("--no-search-fill", source)
        self.assertIn("resolve_search_fill_enabled", source)
        self.assertIn('default_off', source)


if __name__ == "__main__":
    unittest.main()


class LatestAccountsOrderTests(unittest.TestCase):
    def test_latest_is_the_newest_period_and_older_years_become_history(self) -> None:
        records = [
            {"record_id": 1, "period": {"fraDato": "2023-01-01", "tilDato": "2023-12-31"}, "revenue": 1},
            {"record_id": 2, "period": {"fraDato": "2024-01-01", "tilDato": "2024-12-31"}, "revenue": 2},
            {"record_id": 3, "period": {"fraDato": "2025-01-01", "tilDato": "2025-12-31"}, "revenue": 3},
        ]
        profile = {
            "organisation_number": "923609016",
            "evidence": {
                "registry": {"status": "available", "source_url": "https://registry.test", "source_class": "official", "retrieved_at": "2026-01-01T00:00:00Z", "value": {"organisation_number": "923609016"}},
                "financials": {"status": "available", "source_url": "https://accounts.test", "source_class": "official", "retrieved_at": "2026-01-01T00:00:00Z", "value": {"records": records}},
            },
        }
        envelope = terminal_envelope(profile, run_id="order", modules=["registry", "financials"], started_at="2026-01-01T00:00:00Z", completed_at="2026-01-01T00:00:01Z")
        by_field = {claim["field"]: claim for claim in envelope["claims"]}
        self.assertEqual(by_field["latest_annual_accounts"]["value"]["revenue"], 3)
        self.assertEqual([item["revenue"] for item in by_field["accounts_history"]["value"]], [2, 1])
        self.assertEqual(by_field["accounts_history"]["availability"], "available")


class OddProfileTests(unittest.TestCase):
    def test_none_keys_and_sets_do_not_crash_envelope_construction(self) -> None:
        profile = {
            "organisation_number": "923609016",
            "evidence": {
                "registry": {"status": "available", "source_url": "https://registry.test", "source_class": "official", "retrieved_at": "2026-01-01T00:00:00Z", "value": {"organisation_number": "923609016", None: "odd", "tags": {"b", "a"}}},
            },
        }
        envelope = terminal_envelope(profile, run_id="odd", modules=["registry"], started_at="2026-01-01T00:00:00Z", completed_at="2026-01-01T00:00:01Z")
        self.assertEqual(envelope["organisation_number"], "923609016")
        self.assertTrue(envelope["claims"])
        self.assertTrue(envelope["evidence"][0]["claim_span"])
