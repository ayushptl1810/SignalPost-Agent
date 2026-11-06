#!/usr/bin/env python3
"""Build the compact S52 registry name/domain proof index.

Both registry inputs are consumed one record at a time.  The artifact is
sorted before it is compressed, so repeating the build with the same inputs
produces the same bytes; build time belongs only in the sidecar metadata.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import json
import sys
from collections import defaultdict
from datetime import datetime, timezone
from json import JSONDecodeError, JSONDecoder
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from norway_company_agent.core.orgnumber import digits_only  # noqa: E402
from norway_company_agent.web.name_index import (  # noqa: E402
    active_registry_row,
    name_key,
    registry_domains_for_row,
)
from norway_company_agent.registry.sampling import iter_bulk  # noqa: E402


def _meta_path(output: Path) -> Path:
    name = output.name[:-len(".json.gz")] if output.name.endswith(".json.gz") else output.stem
    return output.with_name(name + ".meta.json")


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _iter_json_array(path: Path) -> Iterable[dict[str, Any]]:
    """Yield objects from a gzip-compressed JSON array without loading it."""
    decoder = JSONDecoder()
    buffer = ""
    eof = False
    started = False

    with gzip.open(path, "rt", encoding="utf-8") as handle:
        def read_more() -> bool:
            nonlocal buffer, eof
            if eof:
                return False
            chunk = handle.read(1 << 20)
            if not chunk:
                eof = True
                return False
            buffer += chunk
            return True

        read_more()
        while True:
            buffer = buffer.lstrip()
            if not started:
                if not buffer:
                    if not read_more():
                        raise ValueError("underenheter JSON is empty")
                    continue
                if buffer[0] != "[":
                    raise ValueError("underenheter JSON must be an array")
                buffer = buffer[1:]
                started = True
                continue
            buffer = buffer.lstrip()
            if buffer.startswith("]"):
                return
            if buffer.startswith(","):
                buffer = buffer[1:]
                continue
            if not buffer and eof:
                raise ValueError("unterminated underenheter JSON array")
            try:
                value, consumed = decoder.raw_decode(buffer)
            except JSONDecodeError:
                if not read_more():
                    raise ValueError("invalid underenheter JSON")
                continue
            buffer = buffer[consumed:]
            if isinstance(value, dict):
                yield value


def _row_values(row: dict[str, Any]) -> tuple[str, str, set[str]] | None:
    org = digits_only(row.get("organisasjonsnummer") or row.get("organisation_number"))
    name = str(row.get("navn") or row.get("name") or "").strip()
    if len(org) != 9 or not name or not active_registry_row(row):
        return None
    key = name_key(name)
    domains = registry_domains_for_row(row)
    return org, key, domains


def build_index(
    input_path: str | Path,
    output_path: str | Path,
    *,
    underunits_path: str | Path | None = None,
) -> dict[str, Any]:
    """Stream the local registry snapshots and write the proof index."""
    source = Path(input_path)
    destination = Path(output_path)
    underunits = Path(underunits_path) if underunits_path else None
    if underunits is not None and not underunits.exists():
        underunits = None

    name_owners: dict[str, set[str]] = defaultdict(set)
    domain_owners: dict[str, set[str]] = defaultdict(set)
    active_orgs: set[str] = set()
    input_rows = 0
    underunit_rows = 0
    skipped_rows = 0

    for row in iter_bulk(source):
        input_rows += 1
        values = _row_values(row.get("raw") if isinstance(row.get("raw"), dict) else row)
        if values is None:
            skipped_rows += 1
            continue
        org, key, domains = values
        active_orgs.add(org)
        if key:
            name_owners[key].add(org)
        for domain in domains:
            domain_owners[domain].add(org)

    if underunits is not None:
        for row in _iter_json_array(underunits):
            underunit_rows += 1
            values = _row_values(row)
            if values is None:
                skipped_rows += 1
                continue
            org, key, domains = values
            active_orgs.add(org)
            if key:
                name_owners[key].add(org)
            for domain in domains:
                domain_owners[domain].add(org)

    payload = {
        "schema": 1,
        "name_keys": {key: len(name_owners[key]) for key in sorted(name_owners)},
        "domains": {domain: sorted(domain_owners[domain]) for domain in sorted(domain_owners)},
        "counts": {
            "active_entity_count": len(active_orgs),
            "name_key_count": len(name_owners),
            "domain_count": len(domain_owners),
        },
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8") + b"\n"
    compressed = gzip.compress(encoded, compresslevel=9, mtime=0)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(compressed)
    output_sha256 = hashlib.sha256(compressed).hexdigest()
    metadata = {
        "schema": 1,
        "input": str(source),
        "input_sha256": _file_sha256(source),
        "underunits": str(underunits) if underunits else None,
        "underunits_sha256": _file_sha256(underunits) if underunits else None,
        "output_sha256": output_sha256,
        "built_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "input_rows": input_rows,
        "underenhet_rows": underunit_rows,
        "skipped_rows": skipped_rows,
        **payload["counts"],
        "organisation_count": len(active_orgs),
        "artifact": str(destination),
    }
    metadata_path = _meta_path(destination)
    metadata_path.write_text(json.dumps(metadata, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    return {"output": str(destination), "meta": str(metadata_path), **metadata}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", default="data/brreg-enheter.csv")
    parser.add_argument("--underenheter", default="data/brreg-underenheter.json.gz")
    parser.add_argument("--output", default="data/registry-name-index.json.gz")
    args = parser.parse_args()
    underunits = Path(args.underenheter)
    result = build_index(args.input, args.output, underunits_path=underunits if underunits.exists() else None)
    print(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
