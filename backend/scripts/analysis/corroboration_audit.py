#!/usr/bin/env python3
"""Audit published website envelopes for independent registry corroboration.

The default mode is offline: it reads JSON/JSONL envelopes and optional saved
snapshot JSON/JSONL files.  ``--live`` is an explicit planner-only convenience
for rows that carry a complete ``profile``; it uses the existing safe website
fetcher and never bypasses robots, SSRF or byte limits.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from norway_company_agent.web.website import fetch_website  # noqa: E402


ORG_NUMBER_RE = re.compile(r"(?<!\d)(\d{3}[ .]?\d{3}[ .]?\d{3})(?!\d)")
FAMILY_FIELDS = ("official_website", "official_website_g4")


def _read_rows(path: Path) -> list[dict[str, Any]]:
    raw = path.read_text(encoding="utf-8")
    if path.suffix.casefold() == ".json":
        payload = json.loads(raw)
        if isinstance(payload, dict):
            return [payload]
        return [item for item in payload if isinstance(item, dict)] if isinstance(payload, list) else []
    rows: list[dict[str, Any]] = []
    for line in raw.splitlines():
        if not line.strip():
            continue
        value = json.loads(line)
        if isinstance(value, dict):
            rows.append(value)
    return rows


def _claim_rows(row: dict[str, Any]) -> list[dict[str, Any]]:
    claims = row.get("claims") or []
    if isinstance(claims, dict):
        return [
            {"field": field, "availability": "available" if value else "not_available", "value": value}
            for field, value in claims.items()
            if field in FAMILY_FIELDS
        ]
    return [item for item in claims if isinstance(item, dict) and item.get("field") in FAMILY_FIELDS]


def _evidence_for_claim(row: dict[str, Any], field: str) -> dict[str, Any]:
    evidence = row.get("evidence") or {}
    if not isinstance(evidence, dict):
        return {}
    if field in evidence and isinstance(evidence[field], dict):
        return evidence[field]
    if field == "official_website_g4" and isinstance(evidence.get("website_g4"), dict):
        return evidence["website_g4"]
    if isinstance(evidence.get("website"), dict):
        return evidence["website"]
    return {}


def _value_url(value: Any, evidence: dict[str, Any]) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return str(value.get("final_url") or value.get("url") or value.get("source_url") or "")
    website_value = evidence.get("value") or {}
    return str(website_value.get("final_url") or evidence.get("source_url") or "") if isinstance(website_value, dict) else ""


def _walk_text(node: Any) -> Iterable[str]:
    if isinstance(node, dict):
        for value in node.values():
            yield from _walk_text(value)
    elif isinstance(node, list):
        for value in node:
            yield from _walk_text(value)
    elif isinstance(node, str):
        yield node


def _candidate_for_url(row: dict[str, Any], url: str) -> dict[str, Any]:
    discovery = row.get("discovery") or {}
    for candidate in discovery.get("candidates") or []:
        if not isinstance(candidate, dict) or candidate.get("state") != "available":
            continue
        candidate_url = str(candidate.get("final_url") or candidate.get("requested_url") or candidate.get("url") or "")
        if candidate_url and (candidate_url == url or candidate_url.split("/", 3)[-1].split("/", 1)[0] in url):
            return candidate
    return {}


def _proof_for(row: dict[str, Any], evidence: dict[str, Any], url: str) -> tuple[str, list[str]]:
    value = evidence.get("value") or {}
    identity = value.get("identity_assessment") if isinstance(value, dict) else {}
    identity = identity if isinstance(identity, dict) else {}
    candidate = _candidate_for_url(row, url)
    candidate_identity = candidate.get("identity") if isinstance(candidate.get("identity"), dict) else {}
    gate = evidence.get("first_party_gate") or evidence.get("g4_gate") or {}
    if not isinstance(gate, dict):
        gate = {}
    candidate_gate = candidate.get("g4") if isinstance(candidate.get("g4"), dict) else candidate.get("first_party") or {}
    if not isinstance(candidate_gate, dict):
        candidate_gate = {}
    proof: list[str] = []
    own_org = str(row.get("organisation_number") or "")
    numbers = {re.sub(r"\D", "", str(number)) for number in identity.get("page_organisation_numbers") or []}
    numbers.update(re.sub(r"\D", "", str(number)) for number in candidate_identity.get("page_organisation_numbers") or [])
    if own_org and re.sub(r"\D", "", own_org) in numbers:
        proof.append("org_number")
    for source in (gate, candidate_gate):
        signals = source.get("signals") if isinstance(source.get("signals"), dict) else {}
        precision = source.get("precision_guard") if isinstance(source.get("precision_guard"), dict) else {}
        corroboration = precision.get("corroboration") if isinstance(precision.get("corroboration"), dict) else signals.get("precision_corroboration")
        if isinstance(corroboration, dict):
            for key, present in corroboration.items():
                if present and key not in proof:
                    proof.append(str(key))
        for key, label in (
            ("address_match", "registry_address"),
            ("phone_match", "registry_phone"),
            ("registry_email_domain_match", "registry_email"),
        ):
            if signals.get(key) and label not in proof:
                proof.append(label)
    if not proof:
        text = " ".join(_walk_text(value))
        if own_org and own_org in {re.sub(r"\D", "", match.group(1)) for match in ORG_NUMBER_RE.finditer(text)}:
            proof.append("org_number")
    return ("org_number" if "org_number" in proof else proof[0] if proof else "none"), sorted(set(proof))


def audit_rows(rows: list[dict[str, Any]], *, snapshots: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Return deterministic proof rows and zero-corroboration findings."""
    snapshot_by_org = {str(row.get("organisation_number")): row for row in snapshots or [] if row.get("organisation_number")}
    published: list[dict[str, Any]] = []
    zero: list[dict[str, Any]] = []
    for row in rows:
        merged = {**snapshot_by_org.get(str(row.get("organisation_number") or ""), {}), **row}
        for claim in _claim_rows(merged):
            if str(claim.get("availability") or "").casefold() != "available":
                continue
            field = str(claim.get("field") or "")
            evidence = _evidence_for_claim(merged, field)
            url = _value_url(claim.get("value"), evidence)
            if not url:
                continue
            proof_type, proof = _proof_for(merged, evidence, url)
            item = {
                "organisation_number": str(merged.get("organisation_number") or ""),
                "field": field,
                "url": url,
                "proof_type": proof_type,
                "corroboration": proof,
            }
            published.append(item)
            if proof_type == "none":
                zero.append({key: item[key] for key in ("organisation_number", "url", "proof_type")})
    published.sort(key=lambda item: (item["organisation_number"], item["field"], item["url"]))
    zero.sort(key=lambda item: (item["organisation_number"], item["url"]))
    return {"published": published, "zero_corroboration": zero, "published_count": len(published), "zero_corroboration_count": len(zero)}


def _live_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    enriched: list[dict[str, Any]] = []
    for row in rows:
        profile = row.get("profile")
        if not isinstance(profile, dict):
            enriched.append(row)
            continue
        copy_row = dict(row)
        evidence = dict(copy_row.get("evidence") or {})
        for claim in _claim_rows(copy_row):
            field = str(claim.get("field") or "")
            url = _value_url(claim.get("value"), _evidence_for_claim(copy_row, field))
            if not url:
                continue
            fetched, _metrics = fetch_website(url, max_secondary_pages=3)
            evidence[field] = fetched
        copy_row["evidence"] = evidence
        enriched.append(copy_row)
    return enriched


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", "--envelopes", dest="input_path", required=True, type=Path)
    parser.add_argument("--snapshot", "--snapshots", dest="snapshot_paths", action="append", type=Path, default=[])
    parser.add_argument("--live", action="store_true", help="planner-only: fetch rows carrying a complete profile")
    args = parser.parse_args(argv)
    rows = _read_rows(args.input_path)
    snapshots = [item for path in args.snapshot_paths for item in _read_rows(path)]
    if args.live:
        rows = _live_rows(rows)
    report = audit_rows(rows, snapshots=snapshots)
    print(json.dumps(report, ensure_ascii=True, sort_keys=True, separators=(",", ":")))
    return 1 if report["zero_corroboration"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
