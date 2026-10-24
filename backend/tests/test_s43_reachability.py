from __future__ import annotations

import csv
import gzip
import io
import json
import os
import sys
from contextlib import redirect_stderr
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from norway_company_agent.web.website import network_preflight  # noqa: E402
from scripts.run import run_competition_batch as batch  # noqa: E402


def test_reachability_probe_records_false_without_aborting_on_blocked_network() -> None:
    public_dns = [("", [], [""], "", ("93.184.216.34", 443))]
    with patch("norway_company_agent.web.website.socket.getaddrinfo", return_value=public_dns) as getaddrinfo, patch(
        "norway_company_agent.web.website.SAFE_OPENER.open", side_effect=OSError("egress blocked")
    ):
        result = network_preflight(
            ("data.brreg.no", "example.com"),
            reachability_hosts=("nrk.no", "norge.no", "regjeringen.no"),
        )
    assert result["passed"] is False
    assert result["company_site_reachable"] is False
    assert result["reachability_probe"]["successful_homepages"] == 0
    assert getaddrinfo.call_count == 5
    assert [item["host"] for item in result["reachability_probe"]["dns_results"]] == ["nrk.no", "norge.no", "regjeringen.no"]


def test_reachability_probe_kill_switch_is_warn_only() -> None:
    public_dns = [("", [], [""], "", ("93.184.216.34", 443))]
    with patch.dict(os.environ, {"SIGNALPOST_REACHABILITY_PROBE": "0"}, clear=False), patch(
        "norway_company_agent.web.website.socket.getaddrinfo", return_value=public_dns
    ):
        result = network_preflight(
            ("data.brreg.no", "example.com"),
            reachability_hosts=("nrk.no", "norge.no", "regjeringen.no"),
        )
    assert result["passed"] is True
    assert result["company_site_reachable"] is None
    assert result["reachability_probe"]["reason"] == "disabled"


def _write_batch_fixture(root: Path, count: int) -> tuple[Path, Path, list[str]]:
    organisations = [str(923609000 + index) for index in range(count)]
    input_path = root / "organisations.jsonl"
    input_path.write_text("".join(json.dumps({"organisation_number": org}) + "\n" for org in organisations), encoding="utf-8")
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=["organisasjonsnummer", "navn", "organisasjonsform.kode", "hjemmeside"])
    writer.writeheader()
    for index, org in enumerate(organisations):
        writer.writerow({"organisasjonsnummer": org, "navn": f"Example {index} AS", "organisasjonsform.kode": "AS", "hjemmeside": f"https://example-{index}.no"})
    bulk_path = root / "snapshot.csv.gz"
    with gzip.open(bulk_path, "wt", encoding="utf-8", newline="") as handle:
        handle.write(output.getvalue())
    return input_path, bulk_path, organisations


def _run_batch_fixture(root: Path, input_path: Path, bulk_path: Path, *, discovery_result, network_result):
    primary_path = root / "envelopes.jsonl"
    report_path = root / "run-report.json"
    argv = [
        "run_competition_batch.py", "--organisations", str(input_path), "--bulk", str(bulk_path),
        "--output", str(primary_path), "--profiles-output", str(root / "profiles.jsonl"),
        "--report", str(report_path), "--modules", "registry,website", "--discovery", "g4",
        "--run-budget-seconds", "0", "--checkpoint-every", "1", "--workers", "1",
        "--discovery-processes", "1",
    ]
    calls: list[str] = []

    def fake_discovery(profile, **_kwargs):
        calls.append(str(profile["organisation_number"]))
        result = discovery_result(profile, len(calls) - 1) if callable(discovery_result) else discovery_result
        return json.loads(json.dumps(result)), {"elapsed_seconds": 0.0}

    with patch.object(sys, "argv", argv), patch.object(batch, "network_preflight", return_value=network_result), patch.object(
        batch, "_run_discovery_bounded", side_effect=fake_discovery
    ), patch.object(batch, "_second_chance_unpublished_orgs", return_value=[]), redirect_stderr(io.StringIO()):
        try:
            batch.main()
        except SystemExit as exc:
            assert exc.code == 0
    return calls, json.loads(report_path.read_text(encoding="utf-8")), [
        json.loads(line) for line in (root / "profiles.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()
    ]


def test_probe_failure_does_not_skip_discovery_or_site_work() -> None:
    with TemporaryDirectory() as directory:
        root = Path(directory)
        input_path, bulk_path, organisations = _write_batch_fixture(root, 2)
        calls, report, profiles = _run_batch_fixture(
            root,
            input_path,
            bulk_path,
            discovery_result={
                "states": {"official_website": "not_available", "official_website_g4": "not_available"},
                "candidates": [],
                "metrics": {"site_fetch_attempts": [{"outcome": "success"}]},
            },
            network_result={"passed": False, "company_site_reachable": False, "reachability_probe": {"enabled": True}},
        )
        assert calls == organisations
        assert report["network_preflight"]["company_site_reachable"] is False
        breaker = report["company_site_egress_breaker"]
        assert breaker["attempts"] == 2
        assert breaker["successes"] == 2
        assert breaker["breaker_tripped"] is False
        assert all(profile["evidence"]["website"]["note"].startswith("live discovery state=") for profile in profiles)


def test_thirty_connection_failures_trip_breaker_and_terminalize_remaining_rows() -> None:
    with TemporaryDirectory() as directory:
        root = Path(directory)
        input_path, bulk_path, organisations = _write_batch_fixture(root, 32)
        calls, report, profiles = _run_batch_fixture(
            root,
            input_path,
            bulk_path,
            discovery_result={
                "states": {"official_website": "not_available", "official_website_g4": "not_available"},
                "candidates": [],
                "metrics": {"site_fetch_attempts": [{"outcome": "connect", "error": "connection refused"}]},
            },
            network_result={"passed": True, "company_site_reachable": True, "reachability_probe": {"enabled": True}},
        )
        assert len(calls) == 30
        breaker = report["company_site_egress_breaker"]
        assert breaker["breaker_tripped"] is True
        assert breaker["attempts"] == 30
        assert breaker["errors"] == [{"kind": "connect", "count": 30}]
        by_org = {profile["organisation_number"]: profile for profile in profiles}
        for org in organisations[29:]:
            website = by_org[org]["evidence"]["website"]
            assert website["status"] == "not_available"
            assert website["value"] is None
            assert website["reason"] == "egress_blocked"
            assert website["note"].startswith("egress_blocked:")


def test_one_success_among_first_thirty_prevents_breaker() -> None:
    with TemporaryDirectory() as directory:
        root = Path(directory)
        input_path, bulk_path, organisations = _write_batch_fixture(root, 30)
        def discovery_for_index(_profile, index):
            outcome = "success" if index == 0 else "connect"
            return {
                "states": {"official_website": "not_available", "official_website_g4": "not_available"},
                "candidates": [],
                "metrics": {"site_fetch_attempts": [{"outcome": outcome}]},
            }

        calls, report, profiles = _run_batch_fixture(
            root,
            input_path,
            bulk_path,
            discovery_result=discovery_for_index,
            network_result={"passed": True, "company_site_reachable": True, "reachability_probe": {"enabled": True}},
        )
        assert calls == organisations
        breaker = report["company_site_egress_breaker"]
        assert breaker["breaker_tripped"] is False
        assert breaker["attempts"] == 30
        assert breaker["successes"] == 1
        assert breaker["errors"] == [{"kind": "connect", "count": 29}]
        assert all(profile["evidence"]["website"].get("reason") != "egress_blocked" for profile in profiles)


def test_shipped_nav_index_fixture_is_reported_stale_and_expired_ads_are_removed(tmp_path: Path) -> None:
    index = tmp_path / "nav-employer-index.jsonl"
    index.write_text(
        json.dumps({
            "organisation_number": "912345678",
            "ads": [{"uuid": "old", "expires": "2020-01-01T00:00:00Z"}],
        }) + "\n",
        encoding="utf-8",
    )
    (tmp_path / "nav-employer-index.jsonl.meta.json").write_text(
        json.dumps({"complete": True, "built_at": "2020-01-01T00:00:00Z"}), encoding="utf-8"
    )
    loaded, metadata = batch._fresh_nav_index(str(index))
    assert metadata["freshness_warning"] is True
    assert metadata["stale"] is True
    assert loaded["912345678"]["ads"] == []
