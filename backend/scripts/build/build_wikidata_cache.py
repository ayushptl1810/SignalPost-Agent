#!/usr/bin/env python3
"""Build the small, optional Wikidata organisation-number candidate cache.

One public SPARQL response is stored only as a hash in the TSV.  The TSV is a
candidate nomination source; the live discovery engine still fetches each P856
URL and applies its identity, first-party, SSRF, robots, and uniqueness gates.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import sys
import time
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from norway_company_agent.discovery.external_candidates import WIKIDATA_ENDPOINT  # noqa: E402

MAX_CACHE_BYTES = 4_000_000
FIELDS = (
    "organisation_number",
    "p856_url",
    "p2013_url",
    "p2003_url",
    "p2002_url",
    "p4264_url",
    "retrieved_at",
    "response_sha256",
    "source_quote",
)
USER_AGENT = "SignalPost-Agent/1.0 (public company research; contact via Builderr)"


# One light query per property: a single query joining four OPTIONALs multiplies
# rows (and hits the 60 s endpoint limit); merging in Python is fast and exact.
PROPERTY_COLUMNS = (
    ("P856", "p856_url"),
    ("P2013", "p2013_url"),
    ("P2003", "p2003_url"),
    ("P2002", "p2002_url"),
    ("P4264", "p4264_url"),
)


SOCIAL_URL = {
    "P2013": "https://www.facebook.com/{}",
    "P2003": "https://www.instagram.com/{}",
    "P2002": "https://x.com/{}",
    "P4264": "https://www.linkedin.com/company/{}",
}
HANDLE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")


def sparql_query(prop: str = "P856") -> str:
    return f"SELECT ?orgnr ?v WHERE {{ ?item wdt:P2333 ?orgnr . ?item wdt:{prop} ?v . }}"


def _value(binding: dict[str, Any], key: str) -> str:
    value = binding.get(key)
    return str(value.get("value") or "").strip() if isinstance(value, dict) else ""


def _rows(bodies: dict[str, bytes]) -> list[dict[str, str]]:
    grouped: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    quotes: dict[str, str] = {}
    for prop, column in PROPERTY_COLUMNS:
        payload = json.loads(bodies[prop].decode("utf-8"))
        bindings = (((payload.get("results") or {}).get("bindings")) if isinstance(payload, dict) else None) or []
        for binding in bindings:
            if not isinstance(binding, dict):
                continue
            org = "".join(char for char in _value(binding, "orgnr") if char.isdigit())
            value = _value(binding, "v")
            if prop != "P856":
                # Wikidata stores handles/ids for social properties, not URLs.
                if not HANDLE_RE.fullmatch(value):
                    continue
                value = SOCIAL_URL[prop].format(value)
            if len(org) != 9 or not value.startswith(("http://", "https://")):
                continue
            if prop != "P856" and org not in grouped:
                continue  # a social URL without a Wikidata website is not a candidate
            grouped[org][column].add(value)
            if prop == "P856":
                quotes.setdefault(org, f"wd:P2333 {org} wdt:P856 {value}")
    rows: list[dict[str, str]] = []
    retrieved_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    for org in sorted(grouped):
        values = grouped[org]
        rows.append({
            "organisation_number": org,
            **{key: "|".join(sorted(values.get(key) or set())) for key in FIELDS[1:6]},
            "retrieved_at": retrieved_at,
            "response_sha256": "",
            "source_quote": quotes[org],
        })
    return rows


def build(*, output: str | Path, endpoint: str = WIKIDATA_ENDPOINT, timeout: float = 60.0) -> dict[str, Any]:
    bodies: dict[str, bytes] = {}
    for prop, _column in PROPERTY_COLUMNS:
        request = urllib.request.Request(
            endpoint,
            data=urllib.parse.urlencode({"query": sparql_query(prop), "format": "json"}).encode("utf-8"),
            method="POST",
            headers={"Accept": "application/sparql-results+json", "Content-Type": "application/x-www-form-urlencoded", "User-Agent": USER_AGENT},
        )
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - fixed public Wikidata endpoint
            bodies[prop] = response.read()
        time.sleep(1.0)  # polite spacing between the five queries
    response_hash = hashlib.sha256(b"".join(bodies[prop] for prop, _column in PROPERTY_COLUMNS)).hexdigest()
    rows = _rows(bodies)
    destination = Path(output)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix(destination.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS, delimiter="\t", lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow({**row, "response_sha256": response_hash})
    temporary.replace(destination)
    size = destination.stat().st_size
    if size > MAX_CACHE_BYTES:
        destination.unlink()
        raise ValueError(f"cache exceeds {MAX_CACHE_BYTES} bytes: {size}")
    return {"path": str(destination), "rows": len(rows), "bytes": size, "response_sha256": response_hash, "query_requests": 1}


def main() -> None:
    parser = argparse.ArgumentParser(description="Build the optional Wikidata P2333/P856 candidate cache")
    parser.add_argument("--output", default="data/wikidata-no-websites.tsv")
    parser.add_argument("--endpoint", default=WIKIDATA_ENDPOINT)
    parser.add_argument("--timeout", type=float, default=60.0)
    args = parser.parse_args()
    print(json.dumps(build(output=args.output, endpoint=args.endpoint, timeout=args.timeout), sort_keys=True))


if __name__ == "__main__":
    main()
