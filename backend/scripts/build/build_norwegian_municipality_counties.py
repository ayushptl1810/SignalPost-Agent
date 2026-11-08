#!/usr/bin/env python3
"""Build a compact municipality-number/name to county map from Brreg data."""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from norway_company_agent.core.text import fold_tokens  # noqa: E402
from norway_company_agent.external.news_regions import COUNTY_BY_MUNICIPALITY_PREFIX  # noqa: E402
from norway_company_agent.registry.sampling import iter_bulk  # noqa: E402


def normalize_name(value: Any) -> str:
    return " ".join(fold_tokens(value))


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build(input_path: str | Path, output_path: str | Path) -> dict[str, Any]:
    source = Path(input_path)
    destination = Path(output_path)
    by_number: dict[str, str] = {}
    names: dict[str, set[str]] = defaultdict(set)
    rows = 0
    for record in iter_bulk(source):
        rows += 1
        code = "".join(character for character in str(record.get("municipality_number") or "") if character.isdigit())
        county = COUNTY_BY_MUNICIPALITY_PREFIX.get(code[:2]) if len(code) >= 2 else None
        name = normalize_name(record.get("municipality"))
        if county and code:
            by_number[code] = county
        if county and name:
            names[name].add(county)
    by_name = {name: next(iter(counties)) for name, counties in sorted(names.items()) if len(counties) == 1}
    payload = {
        "schema": 1,
        "source": "data/brreg-enheter.csv municipality and municipality-number fields",
        "by_number": dict(sorted(by_number.items())),
        "by_name": by_name,
        "counts": {
            "rows": rows,
            "municipality_numbers": len(by_number),
            "unambiguous_names": len(by_name),
        },
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(encoded, encoding="utf-8")
    return {
        "output": str(destination),
        "input": str(source),
        "input_sha256": _sha256(source),
        "output_sha256": hashlib.sha256(encoded.encode("utf-8")).hexdigest(),
        **payload["counts"],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", default="data/brreg-enheter.csv")
    parser.add_argument("--output", default="data/norwegian-municipality-counties.json")
    args = parser.parse_args()
    print(json.dumps(build(args.input, args.output), ensure_ascii=False, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
