from __future__ import annotations

import contextlib
import json
import resource
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from norway_company_agent.core.http import FetchResult, fetch_json  # noqa: E402
from norway_company_agent.core.evidence_archive import archive_bytes  # noqa: E402
from norway_company_agent.core.evidence import evidence  # noqa: E402
from norway_company_agent.registry.official import _classified  # noqa: E402
from norway_company_agent.site_facts import _fetch_fact_document  # noqa: E402
from norway_company_agent.web import website as website_module  # noqa: E402
from scripts.run.run_competition_batch import stream_output_snapshot  # noqa: E402


def _rss_mb() -> float:
    value = float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    # macOS reports bytes; Linux reports KiB.
    return value / (1024 * 1024) if sys.platform == "darwin" else value / 1024


def test_official_profiles_keep_quote_offsets_not_raw_response(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("SIGNALPOST_EVIDENCE_DIR", str(tmp_path))
    raw = b'{"name":"Printed value","amount":288000.00}'
    archived = archive_bytes(raw)
    result = FetchResult(
        "https://data.brreg.no/example",
        200,
        1,
        len(raw),
        {"name": "Printed value", "amount": 288000.0},
        content_sha256=archived["content_sha256"],
        retrieved_at="2026-10-11T00:00:00Z",
        archive_path=archived["archive_path"],
    )

    record = _classified("financials", "official_annual_accounts", result, value={"records": []})

    assert record["quote"]["exact"] == '"Printed value"'
    assert record["claim_span"] == record["quote"]["exact"]
    assert "raw_body" not in record
    assert len(record["claim_span"]) < len(raw)


def test_fetch_json_archives_and_releases_raw_body(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("SIGNALPOST_EVIDENCE_DIR", str(tmp_path))
    raw = json.dumps({"name": "Example AS", "payload": "x" * 1000}, separators=(",", ":")).encode()

    class Response:
        status = 200
        headers = {"content-type": "application/json"}

        def read(self) -> bytes:
            return raw

        def geturl(self) -> str:
            return "https://data.brreg.no/example"

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    with patch("urllib.request.urlopen", return_value=Response()):
        result = fetch_json("https://data.brreg.no/example", attempts=1)

    assert result.body["name"] == "Example AS"
    assert result.raw_body is None
    assert result.archive_path
    assert Path(result.archive_path).read_bytes() == raw


def test_fact_documents_do_not_retain_body_or_parser_objects(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("SIGNALPOST_EVIDENCE_DIR", str(tmp_path))
    html = b"<html><head><title>Example</title></head><body><h1>Example AS</h1></body></html>"

    class Response:
        headers = {"content-type": "text/html"}

        def geturl(self) -> str:
            return "https://example.no/"

        def getcode(self) -> int:
            return 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    @contextlib.contextmanager
    def opened(*_args, **_kwargs):
        yield Response()

    with (
        patch.object(website_module, "assert_public_url"),
        patch.object(website_module, "_robots_allowed", return_value=True),
        patch.object(website_module, "_open_response", opened),
        patch.object(website_module, "_read_response", return_value=html),
    ):
        page, _metrics = _fetch_fact_document(
            "https://example.no/",
            base_url="https://example.no/",
            timeout=1.0,
        )

    assert page is not None
    assert page["archive_path"]
    assert not any(key in page for key in ("raw", "html", "_soup"))


def test_two_hundred_one_megabyte_fetches_do_not_accumulate_rss(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("SIGNALPOST_EVIDENCE_DIR", str(tmp_path))
    raw = json.dumps({"payload": "x" * (1024 * 1024 - 20)}, separators=(",", ":")).encode()

    class Response:
        status = 200
        headers = {"content-type": "application/json"}

        def read(self) -> bytes:
            return raw

        def geturl(self) -> str:
            return "https://data.brreg.no/example"

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    before = _rss_mb()
    with patch("urllib.request.urlopen", side_effect=lambda *_args, **_kwargs: Response()):
        for _ in range(200):
            result = fetch_json("https://data.brreg.no/example", attempts=1)
            assert result.raw_body is None
    after = _rss_mb()

    assert after - before < 128.0


def test_snapshot_writer_streams_profiles_and_sidecars(tmp_path) -> None:
    profiles = {
        str(index): {
            "organisation_number": str(index),
            "name": f"Example {index} AS",
            "evidence": {
                "registry": evidence(
                    "registry",
                    "available",
                    "official_registry_bulk",
                    "https://registry.example/bulk",
                    value={"name": f"Example {index} AS"},
                    content_sha256="a" * 64,
                    retrieved_at="2026-10-24T00:00:00Z",
                )
            },
        }
        for index in range(200)
    }
    inputs = [{"organisation_number": str(index)} for index in range(200)]
    profiles_path = tmp_path / "profiles.jsonl"
    output_path = tmp_path / "envelopes.jsonl"

    full_path, validation, count = stream_output_snapshot(
        profiles_path,
        output_path,
        inputs,
        profiles,
        profiles,
        ["registry"],
        shape="starter",
        run_id="stream-test",
        started_at="2026-10-24T00:00:00Z",
        completed_at="2026-10-24T00:00:01Z",
        release_profiles=True,
    )

    assert count == 200
    assert validation["passed"], validation
    assert full_path == tmp_path / "envelopes.full.jsonl"
    assert len(profiles_path.read_text(encoding="utf-8").splitlines()) == 200
    assert len(output_path.read_text(encoding="utf-8").splitlines()) == 200
    assert len(full_path.read_text(encoding="utf-8").splitlines()) == 200
    assert all(not profile for profile in profiles.values())
