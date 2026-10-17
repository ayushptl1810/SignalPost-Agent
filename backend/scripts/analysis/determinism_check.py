#!/usr/bin/env python3
"""Run a small batch twice and compare published values and source hashes."""
from __future__ import annotations

import argparse
import json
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
    left = {str(row.get("organisation_number") or ""): published_projection(row) for row in before if row.get("organisation_number")}
    right = {str(row.get("organisation_number") or ""): published_projection(row) for row in after if row.get("organisation_number")}
    differences = []
    for organisation_number in sorted(set(left) | set(right)):
        if left.get(organisation_number) != right.get(organisation_number):
            differences.append({
                "organisation_number": organisation_number,
                "before": left.get(organisation_number),
                "after": right.get(organisation_number),
            })
    return {
        "passed": not differences and set(left) == set(right),
        "companies": len(left),
        "differences": differences,
    }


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
