#!/usr/bin/env python3
"""Convert Kilde's declared website nominations to SignalPost's seed format.

The converted artifact contains candidates only.  The live discovery engine
must fetch and identity-check every nominated site before publication.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from norway_company_agent.core.orgnumber import digits_only, is_valid_org_number  # noqa: E402
from norway_company_agent.discovery.external_candidates import (  # noqa: E402
    candidate_seed_is_blocked,
    candidate_seed_source_rank,
    normalize_candidate_seed_entry,
)
from norway_company_agent.web.discovery import load_blocked_discovery_hosts  # noqa: E402
from norway_company_agent.web.website import registered_domain  # noqa: E402


MAX_DOMAINS_PER_ORGANISATION = 3


def _meta_path(output: Path) -> Path:
    name = output.name
    if name.endswith(".json.gz"):
        name = name[:-len(".json.gz")]
    return output.with_name(name + ".meta.json")


def _read_input(path: Path) -> tuple[bytes, dict[str, Any]]:
    raw = path.read_bytes()
    with gzip.GzipFile(fileobj=io.BytesIO(raw), mode="rb") as handle:
        payload = json.loads(handle.read().decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("input must be a JSON object")
    return raw, payload


def _seed_map(payload: dict[str, Any]) -> tuple[Any, str | None]:
    if "seeds" in payload:
        seeds = payload.get("seeds")
        built_at = str(payload.get("built_at") or "") or None
    else:
        seeds = payload
        built_at = None
    if not isinstance(seeds, dict):
        raise ValueError("input seeds must be an object")
    return seeds, built_at


def convert(input_path: str | Path, output_path: str | Path) -> dict[str, Any]:
    """Convert one gzip JSON source into a deterministic gzip JSON artifact."""
    source = Path(input_path)
    destination = Path(output_path)
    input_bytes, payload = _read_input(source)
    seeds, built_at = _seed_map(payload)
    blocked_hosts = load_blocked_discovery_hosts()
    retained: dict[str, dict[str, dict[str, Any]]] = {}
    rejected = Counter()
    input_domain_count = 0

    for raw_org, raw_values in seeds.items():
        org = digits_only(raw_org)
        if not is_valid_org_number(org):
            rejected["invalid_organisation_number"] += 1
            continue
        values = [raw_values] if isinstance(raw_values, str) else raw_values
        if not isinstance(values, list):
            rejected["invalid_values"] += 1
            continue
        for raw_value in values:
            input_domain_count += 1
            normalized, sources = normalize_candidate_seed_entry(raw_value)
            if not normalized:
                rejected["invalid_url"] += 1
                continue
            if candidate_seed_is_blocked(normalized, blocked_hosts):
                rejected["blocklisted_domain"] += 1
                continue
            domain = registered_domain(normalized)
            if not domain:
                rejected["invalid_domain"] += 1
                continue
            by_domain = retained.setdefault(org, {})
            existing = by_domain.get(domain)
            if existing is None:
                by_domain[domain] = {"domain": normalized, "sources": list(sources)}
                continue
            existing_sources = set(existing.get("sources") or [])
            existing_sources.update(sources)
            existing["sources"] = sorted(
                existing_sources,
                key=lambda source: (candidate_seed_source_rank(source), source),
            )
            existing["domain"] = min(str(existing["domain"]), normalized)

    output: dict[str, list[dict[str, Any]]] = {}
    source_counts: Counter[str] = Counter()
    capped = 0
    for org in sorted(retained):
        candidates = sorted(
            retained[org].values(),
            key=lambda item: (
                min((candidate_seed_source_rank(source) for source in item.get("sources") or []), default=5),
                str(item.get("domain") or ""),
                tuple(item.get("sources") or []),
            ),
        )
        if len(candidates) > MAX_DOMAINS_PER_ORGANISATION:
            capped += len(candidates) - MAX_DOMAINS_PER_ORGANISATION
            candidates = candidates[:MAX_DOMAINS_PER_ORGANISATION]
        if not candidates:
            continue
        output[org] = candidates
        for candidate in candidates:
            for source in candidate.get("sources") or []:
                source_counts[str(source)] += 1

    encoded = json.dumps(output, ensure_ascii=False, sort_keys=True, separators=(",", ":"), indent=None).encode("utf-8") + b"\n"
    compressed = gzip.compress(encoded, compresslevel=9, mtime=0)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(compressed)
    output_sha256 = hashlib.sha256(compressed).hexdigest()
    meta = {
        "schema": 1,
        "input_sha256": hashlib.sha256(input_bytes).hexdigest(),
        "output_sha256": output_sha256,
        "input_built_at": built_at,
        "organisation_count": len(output),
        "domain_count": sum(len(items) for items in output.values()),
        "source_counts": dict(sorted(source_counts.items())),
        "max_domains_per_organisation": MAX_DOMAINS_PER_ORGANISATION,
        "input_domain_count": input_domain_count,
        "rejected_counts": dict(sorted(rejected.items())),
        "capped_domains": capped,
        "license_file": "data/website-candidate-seeds.LICENSE.md",
    }
    metadata_path = _meta_path(destination)
    metadata_path.write_text(json.dumps(meta, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    return {"output": str(destination), "meta": str(metadata_path), **meta}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, help="Kilde website_seeds.json.gz")
    parser.add_argument("--output", required=True, help="Converted SignalPost seed JSON.gz")
    args = parser.parse_args()
    print(json.dumps(convert(args.input, args.output), ensure_ascii=False, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
