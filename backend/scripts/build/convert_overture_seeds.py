#!/usr/bin/env python3
"""Build deterministic, candidate-only website seeds from Overture places.

The Overture Parquet file is read in bounded batches and the Brreg bulk file is
streamed through the repository's existing iterator.  A place is retained only
when its normalized name and four-digit postcode identify exactly one active
registry organisation.  The output remains a nomination file: the normal
discovery loader and every website identity gate still run before publication.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Iterable, Iterator

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from norway_company_agent.core.identity import LEGAL_AND_GENERIC  # noqa: E402
from norway_company_agent.core.orgnumber import digits_only, is_valid_org_number  # noqa: E402
from norway_company_agent.core.text import fold_tokens  # noqa: E402
from norway_company_agent.discovery.external_candidates import (  # noqa: E402
    candidate_seed_is_blocked,
    normalize_candidate_seed_entry,
)
from norway_company_agent.registry.sampling import iter_bulk  # noqa: E402
from norway_company_agent.web.name_index import active_registry_row  # noqa: E402
from norway_company_agent.web.website import registered_domain  # noqa: E402


OVERTURE_RELEASE = "2026-10-21.0"
OVERTURE_LICENSE = "CDLA-Permissive-2.0"
MAX_DOMAINS_PER_ORGANISATION = 3
PARQUET_BATCH_SIZE = 8192
_POSTCODE_RE = re.compile(r"^\d{4}$")
_LEGAL_SUFFIXES = frozenset(LEGAL_AND_GENERIC) | frozenset({"ab", "ba", "kf", "ks", "v"})


def _meta_path(output: Path) -> Path:
    name = output.name[:-len(".json.gz")] if output.name.endswith(".json.gz") else output.stem
    return output.with_name(name + ".meta.json")


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def normalize_place_name(value: Any) -> str:
    """Normalize a place/company name and remove legal/conjunction tokens."""
    return " ".join(token for token in fold_tokens(value) if token not in _LEGAL_SUFFIXES)


def normalize_postcode(value: Any) -> str | None:
    postcode = "".join(char for char in str(value or "") if char.isdigit())
    return postcode if _POSTCODE_RE.fullmatch(postcode) else None


def place_key(name: Any, postcode: Any) -> tuple[str, str] | None:
    normalized_name = normalize_place_name(name)
    normalized_postcode = normalize_postcode(postcode)
    if not normalized_name or not normalized_postcode:
        return None
    return normalized_name, normalized_postcode


def _website_values(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [item for item in value if isinstance(item, str)]
    return []


def _normalized_place_websites(raw_values: Any, blocked_hosts: set[str] | None = None) -> dict[str, str]:
    found: dict[str, str] = {}
    for raw_url in _website_values(raw_values):
        normalized, _sources = normalize_candidate_seed_entry({
            "domain": raw_url,
            "sources": ["overture_website"],
        })
        if not normalized or candidate_seed_is_blocked(normalized, blocked_hosts):
            continue
        domain = registered_domain(normalized)
        if domain and (domain not in found or normalized < found[domain]):
            found[domain] = normalized
    return found


def _registry_value(record: dict[str, Any], key: str) -> Any:
    raw = record.get("raw") if isinstance(record.get("raw"), dict) else record
    return raw.get(key)


def _registry_key(record: dict[str, Any]) -> tuple[str, str] | None:
    name = record.get("name") or _registry_value(record, "navn")
    postcode = (
        _registry_value(record, "forretningsadresse.postnummer")
        or _registry_value(record, "postadresse.postnummer")
    )
    return place_key(name, postcode)


def build_seed_map(
    place_rows: Iterable[dict[str, Any]],
    registry_rows: Iterable[dict[str, Any]],
    *,
    blocked_hosts: set[str] | None = None,
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, Any]]:
    """Join bounded Overture rows to streamed registry rows deterministically."""
    places: dict[tuple[str, str], dict[str, str]] = {}
    place_rows_seen = 0
    place_rows_with_websites = 0
    rejected_place_rows = Counter()
    for row in place_rows:
        place_rows_seen += 1
        if not isinstance(row, dict):
            rejected_place_rows["invalid_row"] += 1
            continue
        key = place_key(row.get("name"), row.get("postcode"))
        websites = _normalized_place_websites(row.get("websites"), blocked_hosts)
        if key is None:
            rejected_place_rows["invalid_name_or_postcode"] += 1
            continue
        if not websites:
            rejected_place_rows["no_usable_website"] += 1
            continue
        place_rows_with_websites += 1
        places.setdefault(key, {}).update(websites)

    owners: dict[tuple[str, str], set[str]] = defaultdict(set)
    registry_rows_seen = 0
    active_registry_rows = 0
    matched_registry_rows = 0
    for record in registry_rows:
        registry_rows_seen += 1
        if not isinstance(record, dict):
            continue
        raw = record.get("raw") if isinstance(record.get("raw"), dict) else record
        org = digits_only(record.get("organisation_number") or raw.get("organisasjonsnummer"))
        if not is_valid_org_number(org) or not active_registry_row(raw):
            continue
        active_registry_rows += 1
        key = _registry_key(record)
        if key not in places:
            continue
        matched_registry_rows += 1
        owners[key].add(org)

    retained_by_org: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    ambiguous_keys = 0
    unmatched_keys = 0
    for key in sorted(places):
        orgs = sorted(owners.get(key, set()))
        if len(orgs) != 1:
            if len(orgs) > 1:
                ambiguous_keys += 1
            else:
                unmatched_keys += 1
            continue
        org = orgs[0]
        for domain, normalized in sorted(places[key].items()):
            retained_by_org[org][domain] = {
                "domain": normalized,
                "sources": ["overture_website"],
            }

    output: dict[str, list[dict[str, Any]]] = {}
    source_counts: Counter[str] = Counter()
    capped_domains = 0
    for org in sorted(retained_by_org):
        candidates = [retained_by_org[org][domain] for domain in sorted(retained_by_org[org])]
        if len(candidates) > MAX_DOMAINS_PER_ORGANISATION:
            capped_domains += len(candidates) - MAX_DOMAINS_PER_ORGANISATION
            candidates = candidates[:MAX_DOMAINS_PER_ORGANISATION]
        if not candidates:
            continue
        output[org] = candidates
        source_counts["overture_website"] += len(candidates)

    stats = {
        "release": OVERTURE_RELEASE,
        "license": OVERTURE_LICENSE,
        "place_rows": place_rows_seen,
        "place_rows_with_websites": place_rows_with_websites,
        "place_keys": len(places),
        "registry_rows": registry_rows_seen,
        "active_registry_rows": active_registry_rows,
        "matched_registry_rows": matched_registry_rows,
        "matched_keys": sum(1 for key in places if len(owners.get(key, set())) == 1),
        "ambiguous_keys": ambiguous_keys,
        "unmatched_keys": unmatched_keys,
        "organisation_count": len(output),
        "domain_count": sum(len(items) for items in output.values()),
        "max_domains_per_organisation": MAX_DOMAINS_PER_ORGANISATION,
        "capped_domains": capped_domains,
        "source_counts": dict(sorted(source_counts.items())),
        "rejected_place_rows": dict(sorted(rejected_place_rows.items())),
    }
    return output, stats


def encode_seed_map(seeds: dict[str, list[dict[str, Any]]]) -> bytes:
    encoded = json.dumps(seeds, ensure_ascii=False, sort_keys=True, separators=(",", ":"), indent=None).encode("utf-8") + b"\n"
    return gzip.compress(encoded, compresslevel=9, mtime=0)


def iter_overture_rows(path: str | Path) -> Iterator[dict[str, Any]]:
    """Yield only the Overture columns needed by this build, in small batches."""
    try:
        import pyarrow.parquet as parquet  # type: ignore[import-not-found]
    except ImportError as exc:  # pragma: no cover - exercised by the build environment
        raise RuntimeError("pyarrow is required only for convert_overture_seeds.py") from exc
    reader = parquet.ParquetFile(path)
    for batch in reader.iter_batches(
        columns=["name", "websites", "postcode"],
        batch_size=PARQUET_BATCH_SIZE,
    ):
        yield from batch.to_pylist()


def convert(
    input_path: str | Path,
    registry_path: str | Path,
    output_path: str | Path,
) -> dict[str, Any]:
    source = Path(input_path)
    registry = Path(registry_path)
    destination = Path(output_path)
    seeds, counts = build_seed_map(iter_overture_rows(source), iter_bulk(registry))
    compressed = encode_seed_map(seeds)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(compressed)
    metadata = {
        "schema": 1,
        "release": OVERTURE_RELEASE,
        "input_built_at": OVERTURE_RELEASE,
        "license": OVERTURE_LICENSE,
        "input": str(source),
        "input_sha256": _file_sha256(source),
        "registry_input": str(registry),
        "registry_input_sha256": _file_sha256(registry),
        "output": str(destination),
        "output_sha256": hashlib.sha256(compressed).hexdigest(),
        **counts,
    }
    metadata_path = _meta_path(destination)
    metadata_path.write_text(json.dumps(metadata, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    return {"output": str(destination), "meta": str(metadata_path), **metadata}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", default="data/overture-places-no.parquet")
    parser.add_argument("--registry", default="data/brreg-enheter.csv")
    parser.add_argument("--output", default="data/overture-website-seeds.json.gz")
    args = parser.parse_args()
    print(json.dumps(convert(args.input, args.registry, args.output), ensure_ascii=False, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
