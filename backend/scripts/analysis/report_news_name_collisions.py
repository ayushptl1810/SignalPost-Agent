#!/usr/bin/env python3
"""Report registry-name collisions and affected published news items offline."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from norway_company_agent.external import third_party_news  # noqa: E402


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _news_profile(row: dict[str, Any]) -> dict[str, Any]:
    profile = dict(row.get("profile") or {})
    evidence = profile.get("evidence") if isinstance(profile.get("evidence"), dict) else {}
    registry = evidence.get("registry") if isinstance(evidence, dict) else {}
    registry_value = registry.get("value") if isinstance(registry, dict) else {}
    if isinstance(registry_value, dict):
        raw = dict(profile.get("raw") or {})
        raw.update(registry_value)
        profile["raw"] = raw
    return profile


def _baseline_identity_allowed(profile: dict[str, Any], title: str, description: str) -> bool:
    key = third_party_news.NEWS_NAME_COLLISION_ENV
    previous = os.environ.get(key)
    os.environ[key] = "0"
    try:
        return third_party_news._feed_identity_allowed(profile, title, description, "")
    finally:
        if previous is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = previous


def build_report(envelopes_path: str | Path, artifact_path: str | Path) -> dict[str, Any]:
    envelopes = Path(envelopes_path)
    artifact = Path(artifact_path)
    third_party_news.NORWEGIAN_NAME_COLLISION_PATH = artifact
    third_party_news._NEWS_NAME_COLLISION_CACHE.clear()
    rows = 0
    colliding_orgs: set[str] = set()
    published_items = 0
    dropped_items: list[dict[str, str]] = []
    for line in envelopes.open(encoding="utf-8"):
        if not line.strip():
            continue
        row = json.loads(line)
        if not isinstance(row, dict):
            continue
        rows += 1
        profile = _news_profile(row)
        org = str(row.get("organisation_number") or profile.get("organisation_number") or "")
        if third_party_news._feed_name_collision(profile):
            colliding_orgs.add(org)
        for claim in row.get("claims") or []:
            if not isinstance(claim, dict) or claim.get("field") != "dated_news" or claim.get("availability") != "available":
                continue
            details = claim.get("value_details") if isinstance(claim.get("value_details"), dict) else {}
            title = str(details.get("title") or "").strip()
            if not title:
                continue
            published_items += 1
            description = str(details.get("description") or "")
            if (
                third_party_news._feed_name_collision(profile)
                and not third_party_news._feed_collision_proof(profile, title, description)
                and _baseline_identity_allowed(profile, title, description)
                and not third_party_news._feed_identity_allowed(profile, title, description, "")
            ):
                dropped_items.append({
                    "organisation_number": org,
                    "title": title,
                    "url": str(details.get("url") or details.get("source_url") or ""),
                })
    dropped_items.sort(key=lambda item: (item["organisation_number"], item["title"], item["url"]))
    return {
        "schema": 1,
        "envelopes": str(envelopes),
        "envelopes_sha256": _sha256(envelopes),
        "artifact": str(artifact),
        "artifact_sha256": _sha256(artifact),
        "company_count": rows,
        "collision_company_count": len(colliding_orgs),
        "collision_organisation_numbers": sorted(colliding_orgs),
        "published_item_count": published_items,
        "would_drop_item_count": len(dropped_items),
        "would_drop_items": dropped_items,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--envelopes", default="out/s54e-999-news/envelopes.jsonl")
    parser.add_argument("--artifact", default="data/norwegian-news-name-collisions.json.gz")
    parser.add_argument("--output")
    args = parser.parse_args()
    result = build_report(args.envelopes, args.artifact)
    encoded = json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    if args.output:
        Path(args.output).write_text(encoded, encoding="utf-8")
    print(encoded, end="")


if __name__ == "__main__":
    main()
