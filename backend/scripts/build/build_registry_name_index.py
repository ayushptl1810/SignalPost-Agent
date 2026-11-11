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
from norway_company_agent.core.identity import LEGAL_AND_GENERIC  # noqa: E402
from norway_company_agent.core.text import fold_tokens  # noqa: E402
from norway_company_agent.web.name_index import (  # noqa: E402
    G4_OPERATING_SUFFIXES,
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


def _text_value(value: Any) -> str:
    if isinstance(value, list):
        return " ".join(str(item).strip() for item in value if str(item).strip())
    return str(value or "").strip()


def _row_values(row: dict[str, Any]) -> tuple[str, str, set[str], str, dict[str, Any]] | None:
    org = digits_only(row.get("organisasjonsnummer") or row.get("organisation_number"))
    name = str(row.get("navn") or row.get("name") or "").strip()
    if len(org) != 9 or not name or not active_registry_row(row):
        return None
    key = name_key(name)
    domains = registry_domains_for_row(row)
    return org, key, domains, name, row


def _address_record(row: dict[str, Any], *, organisation_number: str, name: str) -> dict[str, str] | None:
    nested = row.get("forretningsadresse") or row.get("beliggenhetsadresse") or {}
    if not isinstance(nested, dict):
        nested = {}
    street = _text_value(
        row.get("forretningsadresse.adresse")
        or row.get("Forretningsadresse.adresse")
        or nested.get("adresse")
    )
    postcode = digits_only(
        row.get("forretningsadresse.postnummer")
        or row.get("Forretningsadresse.postnummer")
        or nested.get("postnummer")
    )
    if not street or len(postcode) != 4:
        return None
    return {
        "organisation_number": organisation_number,
        "name": name,
        "street": street,
        "postcode": postcode,
    }


def _compact_address_record(record: dict[str, str]) -> str:
    """Keep the large address section compact without changing its API."""
    street = record["street"].replace("\t", " ").replace("\r", " ").replace("\n", " ")
    return "\t".join((record["organisation_number"], record["postcode"], street))


def _name_without_legal_form(name: str) -> list[str]:
    tokens = fold_tokens(name)
    while tokens and tokens[-1] in LEGAL_AND_GENERIC:
        tokens.pop()
    return tokens


def _truncated_prefix(name: str) -> str:
    tokens = _name_without_legal_form(name)
    if len(tokens) < 2 or tokens[-1] not in G4_OPERATING_SUFFIXES:
        return ""
    return " ".join(tokens[:-1])


def _iter_registry_rows(source: Path, underunits: Path | None) -> Iterable[tuple[dict[str, Any], bool]]:
    for row in iter_bulk(source):
        yield row.get("raw") if isinstance(row.get("raw"), dict) else row, False
    if underunits is not None:
        for row in _iter_json_array(underunits):
            yield row, True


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
    truncated_prefixes: set[str] = set()
    active_orgs: set[str] = set()
    input_rows = 0
    underunit_rows = 0
    skipped_rows = 0

    for row, is_underunit in _iter_registry_rows(source, underunits):
        if is_underunit:
            underunit_rows += 1
        else:
            input_rows += 1
        values = _row_values(row)
        if values is None:
            skipped_rows += 1
            continue
        org, key, domains, name, _raw = values
        active_orgs.add(org)
        if key:
            name_owners[key].add(org)
        prefix = _truncated_prefix(name)
        if prefix:
            truncated_prefixes.add(prefix)
        for domain in domains:
            domain_owners[domain].add(org)

    # Address records are additive exact-key/prefix lookup sections. Keep them
    # separate from the existing owner maps and retain only tied keys plus
    # rows matching a candidate truncated prefix.
    name_key_addresses: dict[str, list[str]] = defaultdict(list)
    name_prefix_addresses: dict[str, list[str]] = defaultdict(list)
    duplicate_name_keys = {key for key, owners in name_owners.items() if len(owners) > 1}
    for row, _is_underunit in _iter_registry_rows(source, underunits):
        values = _row_values(row)
        if values is None:
            continue
        org, key, _domains, name, _raw = values
        address = _address_record(row, organisation_number=org, name=name)
        if address is None:
            continue
        if key in duplicate_name_keys:
            name_key_addresses[key].append(_compact_address_record(address))
        tokens = _name_without_legal_form(name)
        for index in range(1, len(tokens) + 1):
            prefix = " ".join(tokens[:index])
            if prefix in truncated_prefixes:
                name_prefix_addresses[prefix].append(_compact_address_record(address))

    payload = {
        "schema": 1,
        "name_keys": {key: len(name_owners[key]) for key in sorted(name_owners)},
        "domains": {domain: sorted(domain_owners[domain]) for domain in sorted(domain_owners)},
        "name_key_addresses": {key: sorted(records, key=lambda item: tuple(item.split("\t", 2))) for key, records in sorted(name_key_addresses.items())},
        "name_prefix_addresses": {key: sorted(records, key=lambda item: tuple(item.split("\t", 2))) for key, records in sorted(name_prefix_addresses.items())},
        "counts": {
            "active_entity_count": len(active_orgs),
            "name_key_count": len(name_owners),
            "domain_count": len(domain_owners),
            "name_key_address_count": len(name_key_addresses),
            "name_prefix_address_count": len(name_prefix_addresses),
            "address_record_count": sum(len(records) for records in name_key_addresses.values()),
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
