#!/usr/bin/env python3
"""Compare two SignalPost envelope JSONL runs without making network calls."""
from __future__ import annotations

import argparse
import gzip
import json
from pathlib import Path
from typing import Any


FAMILIES = ("official_website", "social_profile", "hiring_signal", "dated_news")


def _rows(path: str | Path) -> list[dict[str, Any]]:
    location = Path(path)
    opener = gzip.open if location.suffix == ".gz" else open
    with opener(location, "rt", encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def _org(row: dict[str, Any]) -> str:
    return str(row.get("organisation_number") or row.get("org") or "")


def _profile(row: dict[str, Any]) -> dict[str, Any]:
    value = row.get("profile")
    return value if isinstance(value, dict) else row


def _available_claims(row: dict[str, Any], family: str) -> list[dict[str, Any]]:
    return [
        claim
        for claim in row.get("claims") or []
        if isinstance(claim, dict)
        and claim.get("field") == family
        and claim.get("availability") == "available"
        and claim.get("value") not in (None, "", [], {})
    ]


def _fallback_values(row: dict[str, Any], family: str) -> list[Any]:
    profile = _profile(row)
    evidence = profile.get("evidence") or row.get("evidence") or {}
    website = evidence.get("website") or {}
    website_value = website.get("value") if isinstance(website, dict) else {}
    if not isinstance(website_value, dict):
        website_value = {}
    if family == "official_website":
        if isinstance(website, dict) and website.get("status") == "available":
            return [website_value.get("final_url") or website.get("source_url")]
        return []
    if family == "social_profile":
        return list(website_value.get("social_links") or []) if isinstance(website_value, dict) else []
    if family == "hiring_signal":
        hiring = evidence.get("hiring") or {}
        value = hiring.get("value") if isinstance(hiring, dict) else {}
        if not isinstance(value, dict):
            return []
        return [value.get("careers_page_url"), *(value.get("postings") or [])]
    if family == "dated_news":
        activity = evidence.get("public_activity") or {}
        value = activity.get("value") if isinstance(activity, dict) else {}
        return list(value.get("items") or []) if isinstance(value, dict) else []
    return []


def _values(row: dict[str, Any], family: str) -> list[Any]:
    claims = _available_claims(row, family)
    if claims:
        return [claim.get("value") for claim in claims]
    return [value for value in _fallback_values(row, family) if value not in (None, "", [], {})]


def _url(value: Any, *, claim: dict[str, Any] | None = None) -> str | None:
    if isinstance(value, dict):
        value = value.get("url") or value.get("final_url") or value.get("source_url") or value.get("job_url")
    if not value and claim:
        details = claim.get("value_details") or {}
        if isinstance(details, dict):
            value = details.get("url") or details.get("source_url")
    text = str(value or "").strip()
    return text if text.startswith(("https://", "http://")) else None


def compare_runs(before_path: str | Path, after_path: str | Path) -> dict[str, Any]:
    before_rows = {_org(row): row for row in _rows(before_path) if _org(row)}
    after_rows = {_org(row): row for row in _rows(after_path) if _org(row)}
    families: dict[str, dict[str, int]] = {}
    newly_published: list[dict[str, str]] = []
    newly_published_websites: list[dict[str, str]] = []
    for family in FAMILIES:
        before_by_org = {org: _values(row, family) for org, row in before_rows.items()}
        after_by_org = {org: _values(row, family) for org, row in after_rows.items()}
        before_count = sum(bool(values) for values in before_by_org.values())
        after_count = sum(bool(values) for values in after_by_org.values())
        families[family] = {"before": before_count, "after": after_count, "delta": after_count - before_count}
        for org in sorted(set(after_by_org) - set(before_by_org) | {key for key in after_by_org if not before_by_org.get(key)}):
            if before_by_org.get(org) or not after_by_org.get(org):
                continue
            row = after_rows[org]
            claims = _available_claims(row, family)
            urls = []
            for index, value in enumerate(after_by_org[org]):
                claim = claims[index] if index < len(claims) else None
                url = _url(value, claim=claim)
                if url and url not in urls:
                    urls.append(url)
            for url in urls:
                item = {"organisation_number": org, "family": family, "url": url}
                newly_published.append(item)
                if family == "official_website":
                    newly_published_websites.append({"organisation_number": org, "url": url})
    newly_published.sort(key=lambda item: (item["family"], item["organisation_number"], item["url"]))
    newly_published_websites.sort(key=lambda item: (item["organisation_number"], item["url"]))
    return {
        "before": str(before_path),
        "after": str(after_path),
        "families": families,
        "newly_published": newly_published,
        "newly_published_websites": newly_published_websites,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--before", required=True, help="Baseline envelope JSONL (or .gz)")
    parser.add_argument("--after", required=True, help="Candidate-seed envelope JSONL (or .gz)")
    parser.add_argument("--output", help="Optional JSON report path")
    args = parser.parse_args()
    report = compare_runs(args.before, args.after)
    if args.output:
        destination = Path(args.output)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
