#!/usr/bin/env python3
"""Report S54 G4 address-tiebreak publications from a discovery JSONL run.

The default path is completely offline and uses the bounded G4 evidence span
already stored in each candidate.  ``--refetch`` is an explicit planner-audit
option: the existing safe website opener may fetch one homepage plus at most
two secondary pages per candidate, with its normal robots and SSRF checks.
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import sys
from pathlib import Path
from typing import Any, Callable
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from norway_company_agent.web import first_party  # noqa: E402
from norway_company_agent.web.website import HostRequestPolicy, fetch_website  # noqa: E402
from norway_company_agent.core.identity import apply_website_identity_gate  # noqa: E402


ADDRESS_SWITCH = "SIGNALPOST_G4_ADDRESS_TIEBREAK"
TRUNCATED_SWITCH = "SIGNALPOST_G4_TRUNCATED_NAME"
REFETCH_MAX_SECONDARY_PAGES = 2


def _iter_profiles(path: str | Path):
    with Path(path).open("r", encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                value = json.loads(line)
                if isinstance(value, dict):
                    yield value


def _profile(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "organisation_number": row.get("organisation_number"),
        "name": row.get("name"),
        "website": row.get("website") or "",
        "municipality": row.get("municipality"),
        "raw": row.get("raw") if isinstance(row.get("raw"), dict) else {},
        "evidence": row.get("evidence") if isinstance(row.get("evidence"), dict) else {},
    }


def _page_text(candidate: dict[str, Any]) -> str:
    g4 = candidate.get("g4") or {}
    span = g4.get("evidence_span")
    if isinstance(span, str) and span.strip():
        return span
    return ""


def _website(candidate: dict[str, Any], text: str) -> dict[str, Any]:
    requested_url = str(candidate.get("requested_url") or "")
    final_url = str(candidate.get("final_url") or requested_url)
    identity = candidate.get("identity") if isinstance(candidate.get("identity"), dict) else {}
    return {
        "status": "available",
        "source_url": requested_url or final_url,
        "value": {
            "requested_url": requested_url or final_url,
            "final_url": final_url,
            "registered_domain": candidate.get("domain") or "",
            "title": candidate.get("page_title") or "",
            "main_text_excerpt": text,
            "identity_text_excerpt": text,
            "identity_assessment": copy.deepcopy(identity),
            "pages": [],
        },
    }


def _candidate_is_a_gap(candidate: dict[str, Any]) -> bool:
    proof = ((candidate.get("g4") or {}).get("g4_signals") or {}).get("unique_name_proof") or {}
    return proof.get("reason") in {"name_key_not_unique", "not_name_derived"}


def _candidate_currently_published(candidate: dict[str, Any]) -> bool:
    return bool(
        ((candidate.get("g4") or {}).get("publishable"))
        or ((candidate.get("final_publish_gate") or {}).get("publishable"))
    )


def _refetch(
    profile: dict[str, Any],
    candidate: dict[str, Any],
    *,
    request_policy: HostRequestPolicy,
    fetcher: Callable[..., tuple[dict[str, Any], dict[str, Any]]] = fetch_website,
) -> tuple[dict[str, Any] | None, int]:
    url = str(candidate.get("requested_url") or candidate.get("final_url") or "")
    if not url.startswith(("https://", "http://")):
        return None, 0
    website, _metrics = fetcher(
        url,
        request_policy=request_policy,
        max_secondary_pages=REFETCH_MAX_SECONDARY_PAGES,
        max_total_seconds=8.0,
    )
    gated = apply_website_identity_gate(profile, website)
    return gated.get("website") if isinstance(gated.get("website"), dict) else None, 1


def _evaluate(
    profile: dict[str, Any],
    candidate: dict[str, Any],
    website: dict[str, Any],
    *,
    task: int,
) -> dict[str, Any]:
    switches = {
        ADDRESS_SWITCH: "1" if task == 1 else "0",
        TRUNCATED_SWITCH: "1" if task == 2 else "0",
    }
    base = candidate.get("first_party") if isinstance(candidate.get("first_party"), dict) else None
    with patch.dict(os.environ, switches, clear=False):
        g4 = first_party.assess_g4_ownership(
            profile,
            copy.deepcopy(website),
            candidate_source=str(candidate.get("source") or ""),
            g3_assessment=copy.deepcopy(base) if base else None,
        )
        final = first_party.final_website_publish_gate(
            profile,
            copy.deepcopy(website),
            candidate_source=str(candidate.get("source") or ""),
            first_party=copy.deepcopy(base) if base else None,
            g4=g4,
        )
    if not (g4.get("publishable") and final.get("publishable")):
        return {"publishable": False, "g4": g4, "final": final}
    signal_key = "address_tiebreak" if task == 1 else "truncated_name_tiebreak"
    signal = (g4.get("g4_signals") or {}).get(signal_key) or {}
    return {"publishable": True, "rule": g4.get("rule"), "signal": signal, "g4": g4, "final": final}


def build_report(
    profiles_path: str | Path,
    *,
    refetch: bool = False,
    fetcher: Callable[..., tuple[dict[str, Any], dict[str, Any]]] = fetch_website,
) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    refetched = 0
    request_policy = HostRequestPolicy(min_interval=1.0, max_inflight=1)
    for record in _iter_profiles(profiles_path):
        discovery = record.get("discovery") or {}
        if discovery.get("state") == "available":
            continue
        profile = _profile(record)
        seen: set[tuple[str, str, int]] = set()
        for candidate in discovery.get("candidates") or []:
            if not isinstance(candidate, dict) or not _candidate_is_a_gap(candidate) or _candidate_currently_published(candidate):
                continue
            text = _page_text(candidate)
            evidence_source = "stored"
            website = _website(candidate, text) if text else None
            if website is None and refetch:
                website, used = _refetch(profile, candidate, request_policy=request_policy, fetcher=fetcher)
                refetched += used
                evidence_source = "refetch"
            if website is None:
                continue
            for task in (1, 2):
                result = _evaluate(profile, candidate, website, task=task)
                if not result.get("publishable"):
                    continue
                signal = result.get("signal") or {}
                domain = str(candidate.get("domain") or "")
                key = (str(record.get("organisation_number") or ""), domain, task)
                if key in seen:
                    continue
                seen.add(key)
                rows.append({
                    "organisation_number": str(record.get("organisation_number") or ""),
                    "name": record.get("name"),
                    "domain": domain,
                    "source": candidate.get("source"),
                    "task": task,
                    "rule": result.get("rule"),
                    "matched_postcode": signal.get("matched_postcode") or "",
                    "matched_street": signal.get("matched_street") or "",
                    "evidence_source": evidence_source,
                })
    rows.sort(key=lambda item: (item["organisation_number"], item["domain"], item["task"], item["source"] or ""))
    return {
        "rows": rows,
        "summary": {
            "profiles": str(profiles_path),
            "new_task_1": sum(row["task"] == 1 for row in rows),
            "new_task_2": sum(row["task"] == 2 for row in rows),
            "refetched_candidates": refetched,
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profiles", default="out/s55-999-default/profiles.jsonl")
    parser.add_argument("--output")
    parser.add_argument("--refetch", action="store_true", help="Use the safe opener for candidates without stored page text (one home + two secondary pages max).")
    args = parser.parse_args()
    report = build_report(args.profiles, refetch=args.refetch)
    text = "".join(json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n" for row in report["rows"])
    if args.output:
        destination = Path(args.output)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(text, encoding="utf-8")
    else:
        print(text, end="")
    print(json.dumps(report["summary"], ensure_ascii=False, sort_keys=True), file=sys.stderr)


if __name__ == "__main__":
    main()
