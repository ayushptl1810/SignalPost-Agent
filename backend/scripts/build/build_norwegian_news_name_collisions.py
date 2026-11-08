#!/usr/bin/env python3
"""Build the deterministic active-name collision index for the news gate.

The Brreg snapshot is streamed one row at a time.  The output contains only
registered name phrases that are proper token-bounded sub-phrases of another
active registered name; non-colliding names therefore never need to be loaded
by the news runtime.  The compressed payload has a fixed gzip timestamp.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from norway_company_agent.core.orgnumber import digits_only  # noqa: E402
from norway_company_agent.core.text import fold_tokens  # noqa: E402
from norway_company_agent.registry.sampling import iter_bulk  # noqa: E402
from norway_company_agent.web.name_index import active_registry_row  # noqa: E402


SCHEMA = 1
DEFAULT_OUTPUT = "data/norwegian-news-name-collisions.json.gz"
LEGAL_SUFFIXES = frozenset({
    "as", "asa", "sa", "ans", "da", "enk", "iks", "sti", "nuf", "ba", "brl", "ks",
    "sam", "is", "se", "ab", "oy", "ltd", "limited", "inc", "llc", "plc", "gmbh",
    "bv", "sarl", "srl", "kf", "sf", "bbl", "bb", "v", "spa", "utla", "orgl",
})


def _meta_path(output: Path) -> Path:
    stem = output.name[:-len(".json.gz")] if output.name.endswith(".json.gz") else output.stem
    return output.with_name(stem + ".meta.json")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def normalize_registered_name(value: Any) -> str:
    """Fold a registry name and remove only trailing legal-form tokens."""
    tokens = fold_tokens(value)
    while tokens and tokens[-1] in LEGAL_SUFFIXES:
        tokens.pop()
    return " ".join(tokens)


def _row_values(record: dict[str, Any]) -> tuple[str, tuple[str, ...]] | None:
    raw = record.get("raw") if isinstance(record.get("raw"), dict) else record
    organisation_number = digits_only(
        raw.get("organisasjonsnummer") or record.get("organisation_number")
    )
    name = raw.get("navn") or record.get("name")
    if len(organisation_number) != 9 or not str(name or "").strip() or not active_registry_row(raw):
        return None
    normalized = normalize_registered_name(name)
    tokens = tuple(normalized.split())
    return (organisation_number, tokens) if tokens else None


def collect_active_names(records: Iterable[dict[str, Any]]) -> tuple[dict[tuple[str, ...], set[str]], dict[str, int]]:
    names: dict[tuple[str, ...], set[str]] = defaultdict(set)
    rows = 0
    active_rows = 0
    for record in records:
        rows += 1
        values = _row_values(record)
        if values is None:
            continue
        organisation_number, tokens = values
        active_rows += 1
        names[tokens].add(organisation_number)
    return names, {
        "rows": rows,
        "active_rows_with_names": active_rows,
        "active_name_count": len(names),
    }


def collision_map(names: dict[tuple[str, ...], set[str]]) -> dict[str, list[str]]:
    """Map a short phrase to active organisations with a longer super-name."""
    collisions: dict[str, set[str]] = defaultdict(set)
    for full_tokens in sorted(names):
        if len(full_tokens) < 2:
            continue
        full_owners = names[full_tokens]
        for start in range(len(full_tokens)):
            for end in range(start + 1, len(full_tokens) + 1):
                if end - start == len(full_tokens):
                    continue
                short_tokens = full_tokens[start:end]
                short_owners = names.get(short_tokens)
                if not short_owners:
                    continue
                short_name = " ".join(short_tokens)
                if any(short_org != full_org for short_org in short_owners for full_org in full_owners):
                    collisions[short_name].update(short_owners)
                    collisions[short_name].update(full_owners)
    return {name: sorted(owners) for name, owners in sorted(collisions.items())}


def build(input_path: str | Path, output_path: str | Path = DEFAULT_OUTPUT) -> dict[str, Any]:
    source = Path(input_path)
    destination = Path(output_path)
    names, counts = collect_active_names(iter_bulk(source))
    collisions = collision_map(names)
    payload = {
        "schema": SCHEMA,
        "normalization": "fold_tokens with trailing legal-form tokens removed",
        "active_names": sorted(" ".join(tokens) for tokens in names),
        "collisions": collisions,
        "counts": {
            **counts,
            "collision_name_count": len(collisions),
            "collision_owner_count": len({owner for owners in collisions.values() for owner in owners}),
        },
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8") + b"\n"
    compressed = gzip.compress(encoded, compresslevel=9, mtime=0)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(compressed)
    output_sha256 = hashlib.sha256(compressed).hexdigest()
    metadata = {
        "schema": SCHEMA,
        "input": str(source),
        "input_sha256": _sha256(source),
        "output": str(destination),
        "output_sha256": output_sha256,
        "built_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        **counts,
        "collision_name_count": len(collisions),
        "collision_owner_count": payload["counts"]["collision_owner_count"],
        "artifact": str(destination),
    }
    _meta_path(destination).write_text(
        json.dumps(metadata, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )
    return {**metadata, "collisions": collisions}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", default="data/brreg-enheter.csv")
    parser.add_argument("--output", default=DEFAULT_OUTPUT)
    args = parser.parse_args()
    result = build(args.input, args.output)
    result.pop("collisions", None)
    print(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
