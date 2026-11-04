#!/usr/bin/env python3
"""Compare two SignalPost envelope JSONL runs without making network calls."""
from __future__ import annotations

import argparse
import gzip
import json
import sys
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


def _available_entries(row: dict[str, Any], family: str) -> list[tuple[Any, dict[str, Any] | None]]:
    claims = _available_claims(row, family)
    if claims:
        return [(claim.get("value"), claim) for claim in claims]
    return [(value, None) for value in _fallback_values(row, family) if value not in (None, "", [], {})]


def _values(row: dict[str, Any], family: str) -> list[Any]:
    return [value for value, _claim in _available_entries(row, family)]


def _url(value: Any, *, claim: dict[str, Any] | None = None) -> str | None:
    if isinstance(value, dict):
        value = value.get("url") or value.get("final_url") or value.get("source_url") or value.get("job_url")
    if not value and claim:
        details = claim.get("value_details") or {}
        if isinstance(details, dict):
            value = details.get("url") or details.get("source_url")
    text = str(value or "").strip()
    return text if text.startswith(("https://", "http://")) else None


def _official_website_urls(row: dict[str, Any]) -> list[str]:
    urls: list[str] = []
    for value, claim in _available_entries(row, "official_website"):
        url = _url(value, claim=claim)
        if url and url not in urls:
            urls.append(url)
    return urls


def _identity_assessment(claim: dict[str, Any] | None, organisation_number: str) -> dict[str, Any] | None:
    if not claim:
        return None
    details = claim.get("value_details") or {}
    pages = details.get("pages") if isinstance(details, dict) else None
    first_page = pages[0] if isinstance(pages, list) and pages and isinstance(pages[0], dict) else {}
    assessment = first_page.get("identity_assessment")
    if not isinstance(assessment, dict):
        return None
    target = "".join(char for char in str(organisation_number) if char.isdigit())
    page_numbers = assessment.get("page_organisation_numbers") or assessment.get("page_org_numbers") or []
    page_numbers = page_numbers if isinstance(page_numbers, list) else [page_numbers]
    explicit_on_page = assessment.get("organisation_number_on_page")
    if explicit_on_page is None:
        explicit_on_page = assessment.get("org_number_on_page")
    on_page = explicit_on_page
    if on_page is None:
        on_page = any("".join(char for char in str(value) if char.isdigit()) == target for value in page_numbers)
    matched_tokens = assessment.get("matched_tokens") or []
    matched_tokens = list(matched_tokens) if isinstance(matched_tokens, list) else [str(matched_tokens)]
    return {
        "status": assessment.get("status"),
        "score": assessment.get("score"),
        "organisation_number_on_page": bool(on_page),
        "matched_tokens": matched_tokens,
    }


def _presence_flips(
    before_rows: dict[str, dict[str, Any]],
    after_rows: dict[str, dict[str, Any]],
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, int]]:
    flips: dict[str, list[dict[str, Any]]] = {}
    counts: dict[str, int] = {}
    for family in FAMILIES:
        rows: list[dict[str, Any]] = []
        for org in sorted(set(before_rows) | set(after_rows)):
            before_present = bool(_values(before_rows.get(org, {}), family))
            after_present = bool(_values(after_rows.get(org, {}), family))
            if before_present == after_present:
                continue
            rows.append({
                "organisation_number": org,
                "before": before_present,
                "after": after_present,
            })
        flips[family] = rows
        counts[family] = len(rows)
    return flips, counts


def compare_runs(before_path: str | Path, after_path: str | Path, *, mode: str = "default") -> dict[str, Any]:
    if mode not in {"default", "stability"}:
        raise ValueError("mode must be default or stability")
    before_rows = {_org(row): row for row in _rows(before_path) if _org(row)}
    after_rows = {_org(row): row for row in _rows(after_path) if _org(row)}
    families: dict[str, dict[str, int]] = {}
    newly_published: list[dict[str, Any]] = []
    newly_published_websites: list[dict[str, Any]] = []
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
            urls = []
            for value, claim in _available_entries(row, family):
                url = _url(value, claim=claim)
                if url and url not in urls:
                    urls.append(url)
            for url in urls:
                item = {"organisation_number": org, "family": family, "url": url}
                newly_published.append(item)
                if family == "official_website":
                    website_item: dict[str, Any] = {"organisation_number": org, "url": url}
                    for value, claim in _available_entries(row, family):
                        if _url(value, claim=claim) == url:
                            assessment = _identity_assessment(claim, org)
                            if assessment is not None:
                                website_item["identity_assessment"] = assessment
                            break
                    newly_published_websites.append(website_item)
    official_website_regressions: list[dict[str, Any]] = []
    for org in sorted(set(before_rows) | set(after_rows)):
        before_urls = _official_website_urls(before_rows.get(org, {}))
        after_urls = _official_website_urls(after_rows.get(org, {}))
        if before_urls and before_urls != after_urls:
            official_website_regressions.append({
                "organisation_number": org,
                "kind": "lost" if not after_urls else "changed",
                "before": before_urls,
                "after": after_urls,
            })
    official_website_regression_counts = {
        kind: sum(1 for item in official_website_regressions if item["kind"] == kind)
        for kind in ("lost", "changed")
    }
    newly_published.sort(key=lambda item: (item["family"], item["organisation_number"], item["url"]))
    newly_published_websites.sort(key=lambda item: (item["organisation_number"], item["url"]))
    report = {
        "before": str(before_path),
        "after": str(after_path),
        "mode": mode,
        "families": families,
        "newly_published": newly_published,
        "newly_published_websites": newly_published_websites,
        "official_website_regressions": official_website_regressions,
        "official_website_regression_counts": official_website_regression_counts,
    }
    if mode == "stability":
        presence_flips, presence_flip_counts = _presence_flips(before_rows, after_rows)
        report["presence_flips"] = presence_flips
        report["presence_flip_counts"] = presence_flip_counts
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--before", required=True, help="Baseline envelope JSONL (or .gz)")
    parser.add_argument("--after", required=True, help="Candidate-seed envelope JSONL (or .gz)")
    parser.add_argument("--output", help="Optional JSON report path")
    parser.add_argument("--mode", choices=("default", "stability"), default="default", help="Default compares URLs; stability compares family presence flips")
    parser.add_argument("--max-website-flips", type=int, default=2, help="Stability-mode website flip threshold (default: 2)")
    args = parser.parse_args()
    if args.max_website_flips < 0:
        parser.error("--max-website-flips must be non-negative")
    report = compare_runs(args.before, args.after, mode=args.mode)
    if args.output:
        destination = Path(args.output)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.mode == "stability":
        for family in FAMILIES:
            print(f"{family} presence flips: {report['presence_flip_counts'][family]}", file=sys.stderr)
        if report["presence_flip_counts"]["official_website"] > args.max_website_flips:
            print(
                f"official_website presence flips exceed threshold: {report['presence_flip_counts']['official_website']} > {args.max_website_flips}",
                file=sys.stderr,
            )
            raise SystemExit(1)
        return
    for kind in ("lost", "changed"):
        print(
            f"official_website {kind}: {report['official_website_regression_counts'][kind]}",
            file=sys.stderr,
        )
    if report["official_website_regressions"]:
        print("official_website changed/lost for organisations:", file=sys.stderr)
        for item in report["official_website_regressions"]:
            print(f"- {item['organisation_number']}: {item['kind']}", file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
