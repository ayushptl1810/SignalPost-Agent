#!/usr/bin/env python3
"""Map each news name-collision phrase to its owners' municipality numbers.

Lets the news gate accept a local paper as proof only when no other owner of
the name sits in the company's county. Deterministic: sorted keys, fixed gzip mtime.
"""
from __future__ import annotations

import argparse
import gzip
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from norway_company_agent.core.orgnumber import digits_only  # noqa: E402
from norway_company_agent.registry.sampling import iter_bulk  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", default="data/brreg-enheter.csv")
    parser.add_argument("--collisions", default="data/norwegian-news-name-collisions.json.gz")
    parser.add_argument("--output", default="data/norwegian-news-collision-places.json.gz")
    args = parser.parse_args()
    with gzip.open(args.collisions, "rt", encoding="utf-8") as handle:
        collisions = json.load(handle)["collisions"]
    owners = {org for orgs in collisions.values() for org in orgs}
    municipality: dict[str, str] = {}
    for row in iter_bulk(Path(args.input)):
        org = digits_only(row.get("organisation_number") or "")
        if org in owners:
            municipality[org] = str(row.get("municipality_number") or "")
    # An owner without a known municipality is kept as "" so the gate fails closed.
    places = {phrase: sorted(municipality.get(org, "") for org in orgs) for phrase, orgs in sorted(collisions.items())}
    payload = json.dumps({"schema": 1, "places": places}, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()
    with open(args.output, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as handle:
        handle.write(payload)
    print(f"phrases={len(places)} owners={len(owners)} located={len(municipality)}")


if __name__ == "__main__":
    main()
