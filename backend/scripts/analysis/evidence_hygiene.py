#!/usr/bin/env python3
"""Audit the six S37 M1 evidence-hygiene failure patterns."""
from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

EMPTY_BODY_SHA256 = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
HASH_RE = re.compile(r"^[0-9a-f]{64}$", re.I)
FURNITURE_RE = re.compile(
    r"\b(?:powered\s+by|smugmug|accept\s+(?:all\s+)?cookies?|cookie\s+settings?|"
    r"all\s+rights\s+reserved|just\s+another\s+wordpress|template\s+preview)\b",
    re.I,
)
RAW_JSON_CLASSES = {
    "official_registry",
    "official_registry_live",
    "official_roles",
    "official_group_structure",
    "official_subunits",
    "official_annual_accounts",
    "official_annual_account_copies",
}


def _iter_dicts(value: Any) -> Iterable[dict[str, Any]]:
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _iter_dicts(child)
    elif isinstance(value, list):
        for child in value:
            yield from _iter_dicts(child)


def _http_url(value: Any) -> bool:
    parsed = urllib.parse.urlparse(str(value or ""))
    return parsed.scheme in {"http", "https"} and bool(parsed.hostname)


def _date(value: Any) -> bool:
    if not value:
        return False
    try:
        datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def _evidence_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for envelope in rows:
        result.extend(item for item in envelope.get("evidence") or [] if isinstance(item, dict))
    return result


def _page_titles(rows: list[dict[str, Any]]) -> dict[str, set[str]]:
    titles: dict[str, set[str]] = {}
    for envelope in rows:
        profile_evidence = (envelope.get("profile") or {}).get("evidence") or {}
        for item in _iter_dicts(profile_evidence):
            url = str(item.get("url") or item.get("final_url") or "")
            title = str(item.get("title") or "").strip()
            if url and title:
                titles.setdefault(url, set()).add(title)
        for item in _evidence_rows([envelope]):
            url = str(item.get("source_url") or "")
            title = str(item.get("claim_span") or "").strip()
            if url and title and " | " not in title:
                titles.setdefault(url, set()).add(title)
    return titles


def audit_evidence(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Return zero-hit lists for the six M1 patterns."""
    evidence_rows = _evidence_rows(rows)
    by_id = {str(item.get("id")): item for item in evidence_rows if item.get("id")}
    hits: dict[str, list[dict[str, Any]]] = {
        "empty_body_hash": [],
        "roles_wrong_source_url": [],
        "official_registry_company_url": [],
        "composed_or_synthetic_span": [],
        "boilerplate_brand_text": [],
        "available_unverifiable": [],
    }
    for row in evidence_rows:
        if row.get("content_sha256") == EMPTY_BODY_SHA256:
            hits["empty_body_hash"].append({"id": row.get("id"), "source_url": row.get("source_url")})
        source_class = str(row.get("source_class") or "")
        source_url = str(row.get("source_url") or "")
        if source_class == "official_roles" and not re.search(r"/roller(?:$|[/?])", source_url):
            hits["roles_wrong_source_url"].append({"id": row.get("id"), "source_url": source_url})
        if source_class == "official_registry":
            host = (urllib.parse.urlparse(source_url).hostname or "").casefold()
            if host and "brreg.no" not in host:
                hits["official_registry_company_url"].append({"id": row.get("id"), "source_url": source_url})

    titles = _page_titles(rows)
    for row in evidence_rows:
        span = str(row.get("claim_span") or "").strip()
        source_class = str(row.get("source_class") or "")
        source_url = str(row.get("source_url") or "")
        if " | " in span and span not in titles.get(source_url, set()):
            hits["composed_or_synthetic_span"].append({"id": row.get("id"), "kind": "joined_pipe", "claim_span": span})
        elif span.startswith(("{", "[")) and source_class not in RAW_JSON_CLASSES and source_class != "runtime_metadata":
            hits["composed_or_synthetic_span"].append({"id": row.get("id"), "kind": "synthetic_json", "claim_span": span[:200]})

    for envelope in rows:
        for claim in envelope.get("claims") or []:
            if not isinstance(claim, dict) or claim.get("field") != "public_brand":
                continue
            value = claim.get("value") or {}
            description = value.get("description") if isinstance(value, dict) else None
            if description and FURNITURE_RE.search(str(description)):
                hits["boilerplate_brand_text"].append({"organisation_number": envelope.get("organisation_number"), "description": description})
            if claim.get("availability") != "available":
                continue
            for reference in claim.get("evidence_ids") or []:
                row = by_id.get(str(reference)) or {}
                missing = []
                if not _http_url(row.get("source_url")):
                    missing.append("source_url")
                content_hash = str(row.get("content_sha256") or "")
                if not HASH_RE.fullmatch(content_hash) or content_hash.casefold() == EMPTY_BODY_SHA256:
                    missing.append("content_sha256")
                if not str(row.get("claim_span") or "").strip():
                    missing.append("claim_span")
                if not _date(row.get("retrieved_at")):
                    missing.append("retrieved_at")
                if missing:
                    hits["available_unverifiable"].append({
                        "organisation_number": envelope.get("organisation_number"),
                        "field": claim.get("field"),
                        "evidence_id": reference,
                        "missing": missing,
                    })
        for claim in envelope.get("claims") or []:
            if not isinstance(claim, dict) or claim.get("field") == "public_brand" or claim.get("availability") != "available":
                continue
            for reference in claim.get("evidence_ids") or []:
                row = by_id.get(str(reference)) or {}
                missing = []
                if not _http_url(row.get("source_url")):
                    missing.append("source_url")
                content_hash = str(row.get("content_sha256") or "")
                if not HASH_RE.fullmatch(content_hash) or content_hash.casefold() == EMPTY_BODY_SHA256:
                    missing.append("content_sha256")
                if not str(row.get("claim_span") or "").strip():
                    missing.append("claim_span")
                if not _date(row.get("retrieved_at")):
                    missing.append("retrieved_at")
                if missing:
                    hits["available_unverifiable"].append({
                        "organisation_number": envelope.get("organisation_number"),
                        "field": claim.get("field"),
                        "evidence_id": reference,
                        "missing": missing,
                    })
    # Keep output deterministic and avoid duplicate available-claim references.
    hits["available_unverifiable"] = list({
        json.dumps(item, ensure_ascii=False, sort_keys=True): item
        for item in hits["available_unverifiable"]
    }.values())
    return {
        "rows": len(rows),
        "evidence_rows": len(evidence_rows),
        "hits": hits,
        "hit_counts": {name: len(values) for name, values in hits.items()},
        "passed": all(not values for values in hits.values()),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--envelopes", required=True)
    args = parser.parse_args()
    rows = [json.loads(line) for line in Path(args.envelopes).read_text(encoding="utf-8").splitlines() if line.strip()]
    report = audit_evidence(rows)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
