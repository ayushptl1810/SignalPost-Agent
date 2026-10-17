#!/usr/bin/env python3
"""Run a small batch twice and compare published values and source hashes."""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from norway_company_agent.registry.batch import read_organisation_inputs  # noqa: E402

RUN_SCOPED_KEYS = {"retrieved_at"}
PROFILE_FIELDS = (
    "organisation_number",
    "name",
    "legal_form",
    "employees",
    "bankrupt",
    "liquidating",
    "municipality",
    "municipality_number",
    "industry_code",
    "industry_label",
    "website",
    "latest_submitted_accounts",
)


def _canonical(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _canonical(item) for key, item in sorted(value.items()) if key not in RUN_SCOPED_KEYS}
    if isinstance(value, list):
        return [_canonical(item) for item in value]
    return value


def published_projection(profile: dict[str, Any]) -> dict[str, Any]:
    """Keep terminal profile values and available evidence; omit run telemetry."""
    projection: dict[str, Any] = {key: profile.get(key) for key in PROFILE_FIELDS}
    evidence_projection: dict[str, Any] = {}
    for field, record in (profile.get("evidence") or {}).items():
        if not isinstance(record, dict) or record.get("status") != "available":
            continue
        evidence_projection[str(field)] = {
            key: record.get(key)
            for key in (
                "field",
                "status",
                "source_type",
                "source_class",
                "source_url",
                "value",
                "as_of",
                "note",
                "content_sha256",
                "source_row_key",
                "effective_at",
                "extraction_method",
                "claim_span",
            )
            if key in record
        }
    projection["evidence"] = evidence_projection
    projection["claims"] = profile.get("claims") or {}
    return _canonical(projection)


def load_profiles(path: str | Path) -> dict[str, dict[str, Any]]:
    rows = [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]
    return {str(row.get("organisation_number") or ""): row for row in rows if row.get("organisation_number")}


def compare_published_runs(
    before: Iterable[dict[str, Any]],
    after: Iterable[dict[str, Any]],
) -> dict[str, Any]:
    before_rows = list(before)
    after_rows = list(after)
    left = {str(row.get("organisation_number") or ""): published_projection(row) for row in before_rows if row.get("organisation_number")}
    right = {str(row.get("organisation_number") or ""): published_projection(row) for row in after_rows if row.get("organisation_number")}
    differences = []
    source_drift = []
    for organisation_number in sorted(set(left) | set(right)):
        if left.get(organisation_number) != right.get(organisation_number):
            before_row = next((row for row in before_rows if str(row.get("organisation_number") or "") == organisation_number), None)
            after_row = next((row for row in after_rows if str(row.get("organisation_number") or "") == organisation_number), None)
            if before_row and after_row and _only_source_byte_drift(before_row, after_row):
                source_drift.append({
                    "organisation_number": organisation_number,
                    "reason": "same publisher URL with changed content_sha256",
                })
            else:
                differences.append({
                    "organisation_number": organisation_number,
                    "before": left.get(organisation_number),
                    "after": right.get(organisation_number),
                })
    return {
        "passed": not differences and set(left) == set(right),
        "companies": len(left),
        "differences": differences,
        "source_drift": source_drift,
    }


def _only_source_byte_drift(before: dict[str, Any], after: dict[str, Any]) -> bool:
    """Treat a live page changing between clean-machine passes as informational.

    A drift is safe to ignore only when the same available evidence field points to
    the same URL and both fetched hashes changed.  A value change with the same
    hash, a source URL change, or a status/profile change remains a hard failure.
    """
    for field in PROFILE_FIELDS:
        if before.get(field) != after.get(field):
            return False
    before_evidence = before.get("evidence") or {}
    after_evidence = after.get("evidence") or {}
    drifted_fields: set[str] = set()
    for field in set(before_evidence) | set(after_evidence):
        left = before_evidence.get(field)
        right = after_evidence.get(field)
        if left is None or right is None:
            return False
        if left.get("status") != right.get("status"):
            return False
        left_hashes = _content_hashes(left)
        right_hashes = _content_hashes(right)
        if left.get("status") == "available" and left_hashes and right_hashes and left_hashes != right_hashes:
            if left.get("source_url") != right.get("source_url"):
                return False
            drifted_fields.add(str(field))
            continue
        if _canonical(left) != _canonical(right):
            return False
    if not drifted_fields:
        return False

    before_claims = before.get("claims") or {}
    after_claims = after.get("claims") or {}
    if _canonical(before_claims) == _canonical(after_claims):
        return True
    for key in set(before_claims) | set(after_claims):
        if _canonical(before_claims.get(key)) == _canonical(after_claims.get(key)):
            continue
        mapped_field = "website" if str(key).startswith("official_website") or str(key) == "social_profiles" else str(key)
        if mapped_field not in drifted_fields:
            return False
    return True


def _content_hashes(value: Any) -> set[str]:
    """Collect root and nested fetch hashes from an evidence record."""
    hashes: set[str] = set()
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "content_sha256" and isinstance(item, str) and re.fullmatch(r"[0-9a-f]{64}", item):
                hashes.add(item)
            else:
                hashes.update(_content_hashes(item))
    elif isinstance(value, list):
        for item in value:
            hashes.update(_content_hashes(item))
    return hashes


def _limited_input(path: str | Path, limit: int, directory: Path) -> tuple[Path, int]:
    rows = read_organisation_inputs(path, tolerant=True)
    if limit > 0:
        rows = rows[:limit]
    target = directory / "organisations.jsonl"
    target.write_text(
        "".join(json.dumps({"organisation_number": row.get("organisation_number")}, ensure_ascii=False) + "\n" for row in rows),
        encoding="utf-8",
    )
    return target, len(rows)


def _run_once(
    *,
    runner: Path,
    organisations: Path,
    bulk: Path,
    output_dir: Path,
    run_id: str,
    expected_count: int,
    nav_index: str | None,
    discovery: str,
    workers: int,
    discovery_processes: int,
) -> dict[str, dict[str, Any]]:
    command = [
        sys.executable,
        str(runner),
        "--organisations",
        str(organisations),
        "--bulk",
        str(bulk),
        "--profiles-output",
        str(output_dir / "profiles.jsonl"),
        "--output",
        str(output_dir / "envelopes.jsonl"),
        "--report",
        str(output_dir / "report.json"),
        "--run-id",
        run_id,
        "--expected-count",
        str(expected_count),
        "--discovery",
        discovery,
        "--workers",
        str(workers),
        "--discovery-processes",
        str(discovery_processes),
    ]
    if nav_index:
        command.extend(("--nav-index", nav_index))
    result = subprocess.run(command, cwd=ROOT, text=True, capture_output=True, check=False)
    if result.returncode:
        raise RuntimeError(f"batch run {run_id} failed ({result.returncode}): {result.stderr[-4000:]}")
    return load_profiles(output_dir / "profiles.jsonl")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--organisations", required=True)
    parser.add_argument("--bulk", required=True)
    parser.add_argument("--nav-index")
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--discovery", choices=("off", "g3", "g4"), default="g4")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--discovery-processes", type=int, default=2)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="signalpost-determinism-") as temporary:
        temporary_path = Path(temporary)
        organisations, expected_count = _limited_input(args.organisations, args.limit, temporary_path)
        if expected_count < 1:
            raise SystemExit("determinism input is empty")
        first = _run_once(
            runner=ROOT / "scripts/run/run_competition_batch.py",
            organisations=organisations,
            bulk=Path(args.bulk),
            output_dir=temporary_path / "first",
            run_id="determinism-first",
            expected_count=expected_count,
            nav_index=args.nav_index,
            discovery=args.discovery,
            workers=args.workers,
            discovery_processes=args.discovery_processes,
        )
        second = _run_once(
            runner=ROOT / "scripts/run/run_competition_batch.py",
            organisations=organisations,
            bulk=Path(args.bulk),
            output_dir=temporary_path / "second",
            run_id="determinism-second",
            expected_count=expected_count,
            nav_index=args.nav_index,
            discovery=args.discovery,
            workers=args.workers,
            discovery_processes=args.discovery_processes,
        )
    result = compare_published_runs(first.values(), second.values())
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1)
