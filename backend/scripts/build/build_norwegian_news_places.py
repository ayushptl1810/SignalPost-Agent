#!/usr/bin/env python3
"""Build the deterministic Norwegian place set used by the news gate.

The Brreg entity snapshot is streamed one row at a time.  Only the registered
municipality and postal-town columns are retained, and the compressed JSON
payload is sorted and written with a fixed gzip timestamp so identical input
bytes produce identical artifact bytes.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import re
import sys
import unicodedata
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from norway_company_agent.registry.sampling import iter_bulk  # noqa: E402


SCHEMA = 1
PLACE_FIELDS = (
    "forretningsadresse.kommune",
    "forretningsadresse.poststed",
    "postadresse.kommune",
    "postadresse.poststed",
)


def _meta_path(output: Path) -> Path:
    name = output.name[:-len(".json.gz")] if output.name.endswith(".json.gz") else output.stem
    return output.with_name(name + ".meta.json")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def normalize_place(value: Any) -> str:
    """Return the stable ASCII comparison form used by the news matcher."""
    text = str(value or "").translate(str.maketrans({"æ": "ae", "Æ": "Ae", "ø": "o", "Ø": "O", "å": "a", "Å": "A"}))
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().casefold()
    return " ".join(re.findall(r"[a-z0-9]+", text))


def collect_places(records: Iterable[dict[str, Any]]) -> tuple[list[str], dict[str, int]]:
    places: set[str] = set()
    rows = 0
    rows_with_places = 0
    values_seen = {field: 0 for field in PLACE_FIELDS}
    for record in records:
        rows += 1
        raw = record.get("raw") if isinstance(record.get("raw"), dict) else record
        row_had_place = False
        for field in PLACE_FIELDS:
            normalized = normalize_place(raw.get(field))
            if not normalized:
                continue
            values_seen[field] += 1
            places.add(normalized)
            row_had_place = True
        if row_had_place:
            rows_with_places += 1
    counts = {
        "rows": rows,
        "rows_with_places": rows_with_places,
        "place_count": len(places),
        **{f"{field}_rows": count for field, count in values_seen.items()},
    }
    return sorted(places), counts


def build(input_path: str | Path, output_path: str | Path) -> dict[str, Any]:
    source = Path(input_path)
    destination = Path(output_path)
    places, counts = collect_places(iter_bulk(source))
    payload = {
        "schema": SCHEMA,
        "normalization": "Norwegian letters transliterated before NFKD; lowercase ASCII words",
        "places": places,
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8") + b"\n"
    compressed = gzip.compress(encoded, compresslevel=9, mtime=0)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(compressed)
    output_hash = hashlib.sha256(compressed).hexdigest()
    metadata = {
        "schema": SCHEMA,
        "input": str(source),
        "input_sha256": _sha256(source),
        "output": str(destination),
        "output_sha256": output_hash,
        "fields": list(PLACE_FIELDS),
        **counts,
    }
    metadata_path = _meta_path(destination)
    metadata_path.write_text(json.dumps(metadata, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    return {"output": str(destination), "meta": str(metadata_path), **metadata}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", default="data/brreg-enheter.csv")
    parser.add_argument("--output", default="data/norwegian-news-places.json.gz")
    args = parser.parse_args()
    print(json.dumps(build(args.input, args.output), ensure_ascii=False, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
