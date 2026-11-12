#!/usr/bin/env python3
"""Build a postcode -> (postal town, municipality number) table from the local Brreg snapshot.

S61: used by the unique-name website proof to recognise a real Norwegian
address on a page ("2900 Fagernes") and compare its municipality with the
registered one. Deterministic for the same input file.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import json
from collections import Counter, defaultdict
from pathlib import Path


def build(source: Path, output: Path) -> dict:
    towns: dict[str, Counter] = defaultdict(Counter)
    municipalities: dict[str, Counter] = defaultdict(Counter)
    with gzip.open(source, "rt", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            for prefix in ("forretningsadresse", "postadresse"):
                code = (row.get(f"{prefix}.postnummer") or "").strip()
                town = (row.get(f"{prefix}.poststed") or "").strip().upper()
                municipality = (row.get(f"{prefix}.kommunenummer") or "").strip()
                if len(code) == 4 and code.isdigit() and town:
                    towns[code][town] += 1
                    if municipality:
                        municipalities[code][municipality] += 1
    table = {
        code: [towns[code].most_common(1)[0][0], (municipalities[code].most_common(1) or [("", 0)])[0][0]]
        for code in sorted(towns)
    }
    encoded = json.dumps(table, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    compressed = gzip.compress(encoded, compresslevel=9, mtime=0)
    output.write_bytes(compressed)
    meta = {
        "input": str(source),
        "input_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "output_sha256": hashlib.sha256(compressed).hexdigest(),
        "postcodes": len(table),
    }
    output.with_name(output.name.replace(".json.gz", ".meta.json")).write_text(json.dumps(meta, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return meta


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", default="data/brreg-enheter.csv")
    parser.add_argument("--output", default="data/norwegian-postcodes.json.gz")
    args = parser.parse_args()
    print(json.dumps(build(Path(args.input), Path(args.output)), indent=2))


if __name__ == "__main__":
    main()
