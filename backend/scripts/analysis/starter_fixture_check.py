#!/usr/bin/env python3
"""Check that primary envelopes contain the saved starter paths and types."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Iterable


def read_jsonl(path: str | Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]


def _organisation_number(row: dict[str, Any]) -> str:
    return str(row.get("organisation_number") or row.get("org_number") or "")


def _shape(value: Any, path: str = "", result: dict[str, str] | None = None) -> dict[str, str]:
    """Describe structure, treating list positions as one collection shape."""
    result = result if result is not None else {}
    if isinstance(value, dict):
        result[path] = "object"
        for key, child in value.items():
            child_path = f"{path}.{key}" if path else str(key)
            _shape(child, child_path, result)
    elif isinstance(value, list):
        result[path] = "array"
        for child in value:
            _shape(child, f"{path}[]", result)
    elif value is None:
        result[path] = "null"
    elif isinstance(value, bool):
        result[path] = "boolean"
    elif isinstance(value, int):
        result[path] = "integer"
    elif isinstance(value, float):
        result[path] = "number"
    elif isinstance(value, str):
        result[path] = "string"
    else:
        result[path] = type(value).__name__
    return result


def _compatible(expected: str, actual: str) -> bool:
    # The fixture is structural. A live run may legitimately have a concrete
    # value where the starter returned null, or null where it had a value.
    if expected == "null" or actual == "null":
        return True
    if {expected, actual} <= {"integer", "number"}:
        return True
    return expected == actual


def check_fixture(
    starter_rows: Iterable[dict[str, Any]],
    primary_rows: Iterable[dict[str, Any]],
    organisation_numbers: Iterable[str] | None = None,
) -> dict[str, Any]:
    starter_by_org = {_organisation_number(row): row for row in starter_rows if _organisation_number(row)}
    primary_by_org = {_organisation_number(row): row for row in primary_rows if _organisation_number(row)}
    selected = {str(value) for value in organisation_numbers or starter_by_org}
    missing_rows = sorted(selected - set(primary_by_org))
    missing_paths: list[dict[str, str]] = []
    type_mismatches: list[dict[str, str]] = []
    for org in sorted(selected & set(starter_by_org) & set(primary_by_org)):
        starter_shape = _shape(starter_by_org[org])
        primary_shape = _shape(primary_by_org[org])
        for path, expected in starter_shape.items():
            actual = primary_shape.get(path)
            if actual is None:
                missing_paths.append({"organisation_number": org, "path": path, "expected_type": expected})
            elif not _compatible(expected, actual):
                type_mismatches.append({"organisation_number": org, "path": path, "expected_type": expected, "actual_type": actual})
    return {
        "passed": not missing_rows and not missing_paths and not type_mismatches,
        "starter_companies": len(starter_by_org),
        "primary_companies_checked": len(selected & set(primary_by_org)),
        "missing_rows": missing_rows,
        "missing_paths": missing_paths,
        "type_mismatches": type_mismatches,
        "starter_paths_missing": len(missing_paths),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--starter", type=Path, required=True)
    parser.add_argument("--primary", type=Path, required=True)
    parser.add_argument("--organisations", type=Path)
    args = parser.parse_args()
    organisation_numbers = None
    if args.organisations:
        organisation_numbers = [_organisation_number(row) for row in read_jsonl(args.organisations)]
    result = check_fixture(read_jsonl(args.starter), read_jsonl(args.primary), organisation_numbers)
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
