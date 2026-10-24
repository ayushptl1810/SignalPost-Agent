"""Replay careers detection against the archived bytes from a batch output.

The live mode uses the same safe, bounded site fetcher as the runner.  Offline
mode is the useful default in this repository: it reopens the captured
homepage/career bytes and records which candidates were actually available in
the replay cache, without pretending that an absent archive was a live 404.
"""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import sys
from typing import Any, Iterable
import urllib.parse
import warnings

from bs4 import MarkupResemblesLocatorWarning

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from norway_company_agent.site_facts import (  # noqa: E402
    _career_anchor_label,
    _career_page_candidate,
    _career_subdomain_candidates,
    _is_career_link,
    _job_page_is_career_url,
    _job_url_allowed,
    _same_site,
    parse_html_metadata,
)

warnings.filterwarnings("ignore", category=MarkupResemblesLocatorWarning)


CAREER_PATHS = ("/careers", "/karriere", "/jobb", "/ledige-stillinger", "/ledige-stillingar", "/jobs")
CAREER_SOFT_404_TERMS = ("404", "page not found", "not found", "siden finnes ikke", "finner ikke siden")


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _candidate_key(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    return urllib.parse.urlunparse(parsed._replace(fragment="")).rstrip("/").casefold()


def _resolve_archive(value: Any, *, archive_root: Path, content_sha256: Any = None) -> Path | None:
    if value:
        path = Path(str(value))
        candidates = [path] if path.is_absolute() else [path, ROOT / path]
    else:
        candidates = []
    if content_sha256:
        candidates.append(archive_root / f"{content_sha256}.bin")
    for path in candidates:
        if path.exists() and path.is_file():
            return path
    return None


def _archived_document(record: dict[str, Any], *, url: str, archive_root: Path) -> dict[str, Any] | None:
    path = _resolve_archive(record.get("archive_path"), archive_root=archive_root, content_sha256=record.get("content_sha256"))
    if path is None:
        return None
    raw = path.read_bytes()
    text = raw.decode("utf-8", errors="replace")
    digest = hashlib.sha256(raw).hexdigest()
    document = {
        "url": url,
        "final_url": str(record.get("final_url") or record.get("url") or url),
        "requested_url": str(record.get("requested_url") or url),
        "status_code": int(record.get("status_code") or record.get("http_status") or 200),
        "content_sha256": digest,
        "archive_path": str(path),
        **parse_html_metadata(text, str(record.get("final_url") or record.get("url") or url)),
    }
    return document


def _record_index(envelope: dict[str, Any], *, archive_root: Path) -> dict[str, list[dict[str, Any]]]:
    """Index archived website/evidence records by URL without retaining bodies."""
    website = ((envelope.get("profile") or {}).get("evidence") or {}).get("website") or {}
    value = website.get("value") if isinstance(website.get("value"), dict) else {}
    records: list[dict[str, Any]] = [value, *(value.get("pages") or [])]
    records.extend(item for item in (envelope.get("evidence") or []) if isinstance(item, dict))
    records.extend(
        item for item in ((envelope.get("profile") or {}).get("evidence") or {}).values()
        if isinstance(item, dict)
    )
    indexed: dict[str, list[dict[str, Any]]] = {}
    for record in records:
        url = str(record.get("final_url") or record.get("url") or record.get("source_url") or "")
        if not url:
            continue
        indexed.setdefault(_candidate_key(url), []).append(record)
    return indexed


def _homepage_record(envelope: dict[str, Any], homepage: str) -> dict[str, Any]:
    website = ((envelope.get("profile") or {}).get("evidence") or {}).get("website") or {}
    value = website.get("value") if isinstance(website.get("value"), dict) else {}
    return {
        **value,
        "url": homepage,
        "final_url": str(value.get("final_url") or homepage),
        "content_sha256": value.get("content_sha256") or website.get("content_sha256"),
        "archive_path": value.get("archive_path") or website.get("archive_path"),
    }


def _career_probe_urls(homepage: str) -> list[str]:
    subdomains = _career_subdomain_candidates(homepage)
    result: list[str] = []
    if subdomains:
        result.append(subdomains[0])
        karriere = next((item for item in subdomains if ".karriere." in item), None)
        if karriere and karriere not in result:
            result.append(karriere)
    result.extend(urllib.parse.urljoin(homepage, path) for path in CAREER_PATHS[:5])
    result.extend(item for item in subdomains if item not in result)
    return list(dict.fromkeys(result))


def _anchor_score(homepage: str, url: str, label: str) -> int:
    score = 0
    if _same_site(homepage, url):
        score += 100
    elif _job_url_allowed(homepage, url):
        score += 60
    if _job_page_is_career_url(url):
        score += 30
    if _career_anchor_label(label):
        score += 20
    return score


def _soft_404(document: dict[str, Any], *, homepage_hash: str | None) -> tuple[bool, str | None]:
    if homepage_hash and document.get("content_sha256") == homepage_hash:
        return True, "same_body_hash_as_homepage"
    visible = " ".join(str(document.get(key) or "") for key in ("title", "h1", "visible_text")).casefold()
    if any(term in visible for term in CAREER_SOFT_404_TERMS):
        return True, "not_found_text"
    return False, None


def _rejection_reason(document: dict[str, Any] | None, *, requested_url: str, homepage: str, homepage_hash: str | None, company_name: str, missing_reason: str = "offline_no_archive") -> tuple[str, dict[str, Any]]:
    if document is None:
        return missing_reason, {"soft_404": None}
    status = int(document.get("status_code") or 200)
    if not 200 <= status < 300:
        return "http_status", {"status_code": status, "soft_404": None}
    soft, soft_reason = _soft_404(document, homepage_hash=homepage_hash)
    if soft:
        return "soft_404", {"status_code": status, "soft_404": soft_reason}
    final_url = str(document.get("final_url") or document.get("url") or requested_url)
    parsed_requested = urllib.parse.urlparse(requested_url)
    parsed_final = urllib.parse.urlparse(final_url)
    if parsed_requested.path.rstrip("/") not in {"", "/"} and parsed_final.path.rstrip("/") in {"", "/"}:
        return "redirected_to_homepage", {"status_code": status, "final_url": final_url, "soft_404": False}
    if not _job_url_allowed(homepage, final_url):
        return "domain_or_ats_rejected", {"status_code": status, "final_url": final_url, "soft_404": False}
    detected = _career_page_candidate(
        {**document, "_career_candidate": True},
        base_url=homepage,
        company_name=company_name,
    )
    if detected is None:
        return "career_content_gate", {"status_code": status, "final_url": final_url, "soft_404": False}
    return "accepted", {"status_code": status, "final_url": final_url, "soft_404": False, "claim_span": detected.get("claim_span"), "content_sha256": detected.get("content_sha256")}


def replay_site(envelope: dict[str, Any], *, archive_root: Path = Path("out/evidence"), mode: str = "offline") -> dict[str, Any] | None:
    claims = envelope.get("claims") or []
    official = next((claim for claim in claims if claim.get("field") == "official_website" and claim.get("availability") == "available" and claim.get("value")), None)
    if official is None:
        return None
    homepage = str(official["value"])
    profile = envelope.get("profile") or {}
    company_name = str(profile.get("name") or "")
    index = _record_index(envelope, archive_root=archive_root)
    homepage_record = _homepage_record(envelope, homepage)
    homepage_document: dict[str, Any] | None
    homepage_operation: dict[str, Any] = {"mode": mode}
    if mode == "live":
        from norway_company_agent.site_facts import _fetch_fact_document

        homepage_document, homepage_operation = _fetch_fact_document(homepage, base_url=homepage, timeout=6.0)
    else:
        homepage_document = _archived_document(homepage_record, url=homepage, archive_root=archive_root)
        homepage_operation = {"mode": "offline", "status": "archived" if homepage_document else "missing_archive"}
    if homepage_document is None:
        return {
            "organisation_number": envelope.get("organisation_number"),
            "name": company_name,
            "homepage": homepage,
            "mode": mode,
            "homepage_fetch": homepage_operation,
            "anchor_candidates": [],
            "probes_tried": [],
            "accepted": None,
            "rejection_reason": "homepage_fetch_failed",
        }
    homepage_hash = str(homepage_document.get("content_sha256") or "") or None
    links = homepage_document.get("links") or []
    anchor_candidates: list[dict[str, Any]] = []
    eligible_urls: list[tuple[str, str, str]] = []
    for link in links:
        url = urllib.parse.urljoin(homepage, str(link.get("url") or link.get("href") or ""))
        label = " ".join(str(link.get("text") or "").split())
        if not url or not _is_career_link(url, label):
            continue
        allowed = _job_url_allowed(homepage, url)
        score = _anchor_score(homepage, url, label)
        entry = {"url": url, "label": label, "score": score, "same_site": _same_site(homepage, url), "allowed": allowed}
        anchor_candidates.append(entry)
        if allowed:
            eligible_urls.append((url, "anchor", label))
    anchor_candidates.sort(key=lambda item: (-int(item["score"]), str(item["url"]), str(item["label"])))
    eligible_urls = list(dict.fromkeys(eligible_urls))
    candidates = eligible_urls[:4] if eligible_urls else [(url, "probe", "") for url in _career_probe_urls(homepage)]
    probes: list[dict[str, Any]] = []
    accepted: dict[str, Any] | None = None
    for url, kind, label in candidates:
        record = next(iter(index.get(_candidate_key(url), [])), None)
        if mode == "live":
            from norway_company_agent.site_facts import _fetch_fact_document

            document, operation = _fetch_fact_document(url, base_url=homepage, timeout=6.0, allow_ats=True)
        else:
            document = _archived_document(record or {}, url=url, archive_root=archive_root) if record else None
            operation = {"mode": "offline", "status": "archived" if document else "missing_archive"}
        reason, details = _rejection_reason(
            document,
            requested_url=url,
            homepage=homepage,
            homepage_hash=homepage_hash,
            company_name=company_name,
            missing_reason="live_fetch_failed" if mode == "live" else "offline_no_archive",
        )
        probe = {"url": url, "kind": kind, "label": label, "operation": operation, "rejection_reason": reason, **details}
        probes.append(probe)
        if reason == "accepted":
            accepted = {"url": url, "kind": kind, "label": label, **details}
            break
    return {
        "organisation_number": envelope.get("organisation_number"),
        "name": company_name,
        "homepage": homepage,
        "mode": mode,
        "homepage_fetch": homepage_operation,
        "anchor_candidates": anchor_candidates,
        "probes_tried": probes,
        "soft_404_result": {
            "checked": [item.get("url") for item in probes],
            "rejections": [item.get("soft_404") for item in probes if item.get("soft_404")],
        },
        "accepted": accepted,
        "rejection_reason": "accepted" if accepted else (probes[-1]["rejection_reason"] if probes else "no_candidates"),
    }


def run_replay(envelopes: Iterable[dict[str, Any]], *, archive_root: Path, mode: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    debug_rows = [result for envelope in envelopes if (result := replay_site(envelope, archive_root=archive_root, mode=mode)) is not None]
    reasons = Counter(str(row.get("rejection_reason") or "unknown") for row in debug_rows)
    summary = {
        "mode": mode,
        "sites": len(debug_rows),
        "accepted": reasons.get("accepted", 0),
        "rejection_reasons": dict(sorted(reasons.items())),
        "anchor_sites": sum(bool(row.get("anchor_candidates")) for row in debug_rows),
        "probe_sites": sum(any(item.get("kind") == "probe" for item in row.get("probes_tried") or []) for row in debug_rows),
    }
    return debug_rows, summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=Path("out/s43-live1000/envelopes.full.jsonl"))
    parser.add_argument("--output", type=Path, default=None, help="JSONL debug output; summary is written beside it")
    parser.add_argument("--archive-root", type=Path, default=Path("out/evidence"))
    parser.add_argument("--mode", choices=("offline", "live"), default="offline")
    args = parser.parse_args()
    rows, summary = run_replay(_read_jsonl(args.input), archive_root=args.archive_root, mode=args.mode)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text("".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in rows), encoding="utf-8")
        args.output.with_suffix(args.output.suffix + ".summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
