#!/usr/bin/env python3
"""Check receipt completeness for available primary evidence rows."""
from __future__ import annotations

import argparse
import json
import re
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable


HASH_RE = re.compile(r"^[0-9a-fA-F]{64}$")
EXTRACTION_FIELDS = {"website", "company_brief", "public_activity", "hiring"}


def read_jsonl(path: str | Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]


def _non_empty(value: Any) -> bool:
    # Zero and False are real published values; only absent/empty containers
    # are rejected.
    return value is not None and value != "" and value != {} and value != []


def _http_url(value: Any) -> bool:
    parsed = urllib.parse.urlparse(str(value or ""))
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _iso_datetime(value: Any) -> bool:
    text = str(value or "")
    if not text:
        return False
    try:
        datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return False
    return "T" in text or "t" in text


def check_receipts(rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    failures: list[dict[str, Any]] = []
    available = 0
    counts = {
        "available": 0,
        "source_url_http": 0,
        "retrieved_at_iso": 0,
        "content_sha256_64_hex": 0,
        "non_empty_value": 0,
        "extraction_method_required": 0,
        "extraction_method_present": 0,
    }
    for row in rows:
        org = str(row.get("organisation_number") or "")
        evidence = ((row.get("profile") or {}).get("evidence") or {})
        if not isinstance(evidence, dict):
            continue
        for module, item in evidence.items():
            if not isinstance(item, dict) or item.get("status") != "available":
                continue
            available += 1
            counts["available"] += 1
            checks = {
                "source_url": _http_url(item.get("source_url")),
                "retrieved_at": _iso_datetime(item.get("retrieved_at")),
                "content_sha256": bool(HASH_RE.fullmatch(str(item.get("content_sha256") or ""))),
                "value": _non_empty(item.get("value")),
            }
            if checks["source_url"]:
                counts["source_url_http"] += 1
            if checks["retrieved_at"]:
                counts["retrieved_at_iso"] += 1
            if checks["content_sha256"]:
                counts["content_sha256_64_hex"] += 1
            if checks["value"]:
                counts["non_empty_value"] += 1
            field = str(item.get("field") or module)
            if field in EXTRACTION_FIELDS or module in EXTRACTION_FIELDS:
                counts["extraction_method_required"] += 1
                method_ok = bool(str(item.get("extraction_method") or "").strip())
                if method_ok:
                    counts["extraction_method_present"] += 1
                checks["extraction_method"] = method_ok
            for check, passed in checks.items():
                if not passed:
                    failures.append({"organisation_number": org, "module": module, "field": field, "missing": check})
    return {"passed": not failures, "counts": counts, "failures": failures, "available_rows": available}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("primary", type=Path)
    args = parser.parse_args()
    result = check_receipts(read_jsonl(args.primary))
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
