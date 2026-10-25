#!/usr/bin/env python3
"""Validate the public citation contract of hybrid envelope JSONL."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import urllib.parse
from datetime import datetime
from pathlib import Path, PureWindowsPath
from typing import Any, Iterable, Iterator


HASH_RE = re.compile(r"^[0-9a-fA-F]{64}$")
MAX_SNAPSHOT_BYTES = 20 * 1024 * 1024
VALIDATOR_NAME = "signalpost_public_citation_v1"


def _report(*, valid: bool, envelopes_checked: int, citations_checked: int, findings: list[dict[str, Any]]) -> dict[str, Any]:
    findings.sort(key=lambda item: (int(item["line"]), int(item["claim_index"]), str(item["evidence_id"]), str(item["code"])))
    return {
        "validator": VALIDATOR_NAME,
        "valid": bool(valid and not findings),
        "envelopes_checked": envelopes_checked,
        "citations_checked": citations_checked,
        "factual_support_verified": False,
        "entity_binding_verified": False,
        "findings": findings,
    }


def _finding(
    findings: list[dict[str, Any]],
    *,
    line: int,
    organisation_number: Any,
    claim_index: int,
    evidence_id: Any,
    code: str,
    message: str,
) -> None:
    findings.append({
        "line": line,
        "organisation_number": str(organisation_number or ""),
        "claim_index": claim_index,
        "evidence_id": str(evidence_id or ""),
        "code": code,
        "message": message,
    })


def _http_without_credentials(value: Any) -> bool:
    try:
        parsed = urllib.parse.urlparse(str(value or ""))
    except ValueError:
        return False
    return (
        parsed.scheme in {"http", "https"}
        and bool(parsed.hostname)
        and parsed.username is None
        and parsed.password is None
    )


def _iso_with_timezone(value: Any) -> bool:
    text = str(value or "")
    if not text:
        return False
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return False
    return parsed.tzinfo is not None and parsed.utcoffset() is not None


def _safe_relative_path(value: Any) -> Path | None:
    text = str(value or "")
    if not text:
        return None
    path = Path(text)
    windows = PureWindowsPath(text)
    if path.is_absolute() or windows.is_absolute() or bool(windows.drive) or ".." in path.parts or ".." in windows.parts:
        return None
    return path


def _check_snapshot(
    evidence: dict[str, Any],
    *,
    root: Path,
    line: int,
    organisation_number: Any,
    claim_index: int,
    evidence_id: str,
    findings: list[dict[str, Any]],
) -> None:
    digest = str(evidence.get("content_sha256") or "")
    if not HASH_RE.fullmatch(digest):
        return

    relative_value = evidence.get("snapshot_path") or evidence.get("archive_path") or f"{digest}.bin"
    relative = _safe_relative_path(relative_value)
    if relative is None:
        _finding(
            findings,
            line=line,
            organisation_number=organisation_number,
            claim_index=claim_index,
            evidence_id=evidence_id,
            code="invalid_snapshot_path",
            message="snapshot_path must be a relative path without parent traversal",
        )
        return

    root_resolved = root.resolve()
    snapshot = (root / relative).resolve()
    if snapshot != root_resolved and root_resolved not in snapshot.parents:
        _finding(
            findings,
            line=line,
            organisation_number=organisation_number,
            claim_index=claim_index,
            evidence_id=evidence_id,
            code="invalid_snapshot_path",
            message="snapshot_path resolves outside the snapshot directory",
        )
        return
    if not snapshot.exists():
        _finding(
            findings,
            line=line,
            organisation_number=organisation_number,
            claim_index=claim_index,
            evidence_id=evidence_id,
            code="snapshot_missing",
            message="cited snapshot file does not exist",
        )
        return
    if not snapshot.is_file():
        _finding(
            findings,
            line=line,
            organisation_number=organisation_number,
            claim_index=claim_index,
            evidence_id=evidence_id,
            code="snapshot_not_regular_file",
            message="cited snapshot is not a regular file",
        )
        return
    if snapshot.stat().st_size > MAX_SNAPSHOT_BYTES:
        _finding(
            findings,
            line=line,
            organisation_number=organisation_number,
            claim_index=claim_index,
            evidence_id=evidence_id,
            code="snapshot_too_large",
            message="cited snapshot exceeds the 20 MiB limit",
        )
        return
    actual = hashlib.sha256(snapshot.read_bytes()).hexdigest()
    if actual.casefold() != digest.casefold():
        _finding(
            findings,
            line=line,
            organisation_number=organisation_number,
            claim_index=claim_index,
            evidence_id=evidence_id,
            code="snapshot_hash_mismatch",
            message="sha256 of the cited snapshot does not equal content_sha256",
        )


def _check_citation(
    evidence: dict[str, Any],
    *,
    root: Path,
    line: int,
    organisation_number: Any,
    claim_index: int,
    evidence_id: str,
    findings: list[dict[str, Any]],
) -> None:
    if not _http_without_credentials(evidence.get("source_url")):
        _finding(
            findings,
            line=line,
            organisation_number=organisation_number,
            claim_index=claim_index,
            evidence_id=evidence_id,
            code="invalid_source_url",
            message="source_url must be an http(s) URL without credentials",
        )
    if not _iso_with_timezone(evidence.get("retrieved_at")):
        _finding(
            findings,
            line=line,
            organisation_number=organisation_number,
            claim_index=claim_index,
            evidence_id=evidence_id,
            code="invalid_retrieved_at",
            message="retrieved_at must be ISO 8601 with a timezone",
        )
    digest = str(evidence.get("content_sha256") or "")
    if not HASH_RE.fullmatch(digest):
        _finding(
            findings,
            line=line,
            organisation_number=organisation_number,
            claim_index=claim_index,
            evidence_id=evidence_id,
            code="invalid_content_sha256",
            message="content_sha256 must be a 64-character hexadecimal digest",
        )
    _check_snapshot(
        evidence,
        root=root,
        line=line,
        organisation_number=organisation_number,
        claim_index=claim_index,
        evidence_id=evidence_id,
        findings=findings,
    )


def _normalise_evidence_id(value: Any) -> str:
    return value if isinstance(value, str) else str(value or "")


def _check_envelope(
    row: Any,
    *,
    root: Path,
    line: int,
    findings: list[dict[str, Any]],
) -> int:
    if not isinstance(row, dict):
        _finding(
            findings,
            line=line,
            organisation_number="",
            claim_index=-1,
            evidence_id="",
            code="envelope_not_object",
            message="envelope must be a JSON object",
        )
        return 0
    organisation_number = row.get("organisation_number")
    evidence_rows = row.get("evidence")
    evidence_by_id: dict[str, dict[str, Any]] = {}
    if not isinstance(evidence_rows, list):
        _finding(
            findings,
            line=line,
            organisation_number=organisation_number,
            claim_index=-1,
            evidence_id="",
            code="evidence_not_array",
            message="evidence must be an array",
        )
        evidence_rows = []
    for evidence_row in evidence_rows:
        if not isinstance(evidence_row, dict):
            _finding(
                findings,
                line=line,
                organisation_number=organisation_number,
                claim_index=-1,
                evidence_id="",
                code="evidence_not_object",
                message="each evidence row must be an object",
            )
            continue
        evidence_id = _normalise_evidence_id(evidence_row.get("id"))
        if not evidence_id:
            _finding(
                findings,
                line=line,
                organisation_number=organisation_number,
                claim_index=-1,
                evidence_id="",
                code="missing_evidence_id",
                message="each evidence row must have a non-empty id",
            )
            continue
        if evidence_id in evidence_by_id:
            _finding(
                findings,
                line=line,
                organisation_number=organisation_number,
                claim_index=-1,
                evidence_id=evidence_id,
                code="duplicate_evidence_id",
                message="evidence ids must be unique within an envelope",
            )
            continue
        evidence_by_id[evidence_id] = evidence_row

    claims = row.get("claims")
    if not isinstance(claims, list):
        _finding(
            findings,
            line=line,
            organisation_number=organisation_number,
            claim_index=-1,
            evidence_id="",
            code="claims_not_array",
            message="claims must be an array",
        )
        return 0

    cited_ids: set[str] = set()
    for claim_index, claim in enumerate(claims):
        if not isinstance(claim, dict):
            _finding(
                findings,
                line=line,
                organisation_number=organisation_number,
                claim_index=claim_index,
                evidence_id="",
                code="claim_not_object",
                message="each claim must be an object",
            )
            continue
        raw_refs = claim.get("evidence_ids")
        references = raw_refs if isinstance(raw_refs, list) else []
        if claim.get("availability") == "available" and not references:
            _finding(
                findings,
                line=line,
                organisation_number=organisation_number,
                claim_index=claim_index,
                evidence_id="",
                code="missing_evidence_id",
                message="every available claim must cite at least one evidence id",
            )
        seen_refs: set[str] = set()
        for raw_reference in references:
            evidence_id = _normalise_evidence_id(raw_reference)
            cited_ids.add(evidence_id)
            if evidence_id in seen_refs:
                continue
            seen_refs.add(evidence_id)
            evidence = evidence_by_id.get(evidence_id)
            if evidence is None:
                _finding(
                    findings,
                    line=line,
                    organisation_number=organisation_number,
                    claim_index=claim_index,
                    evidence_id=evidence_id,
                    code="unknown_evidence_id",
                    message="claim cites an evidence id not present in the envelope",
                )
                continue
            _check_citation(
                evidence,
                root=root,
                line=line,
                organisation_number=organisation_number,
                claim_index=claim_index,
                evidence_id=evidence_id,
                findings=findings,
            )
    return len(cited_ids)


def check_rows(rows: Iterable[Any], snapshot_dir: str | Path = "out/evidence") -> dict[str, Any]:
    """Check already-decoded envelope rows and return the public report."""
    root = Path(snapshot_dir)
    findings: list[dict[str, Any]] = []
    envelopes_checked = 0
    citations_checked = 0
    for line, row in enumerate(rows, 1):
        envelopes_checked += 1
        citations_checked += _check_envelope(row, root=root, line=line, findings=findings)
    return _report(valid=True, envelopes_checked=envelopes_checked, citations_checked=citations_checked, findings=findings)


def _jsonl_rows(path: Path, findings: list[dict[str, Any]]) -> Iterator[tuple[int, Any]]:
    with path.open("r", encoding="utf-8") as handle:
        for line_number, text in enumerate(handle, 1):
            if not text.strip():
                continue
            try:
                yield line_number, json.loads(text)
            except json.JSONDecodeError as exc:
                _finding(
                    findings,
                    line=line_number,
                    organisation_number="",
                    claim_index=-1,
                    evidence_id="",
                    code="invalid_json",
                    message=f"invalid JSON: {exc.msg}",
                )


def check_file(path: str | Path, snapshot_dir: str | Path = "out/evidence") -> dict[str, Any]:
    """Check an envelope JSONL file without retaining all rows in memory."""
    root = Path(snapshot_dir)
    findings: list[dict[str, Any]] = []
    envelopes_checked = 0
    citations_checked = 0
    for line, row in _jsonl_rows(Path(path), findings):
        envelopes_checked += 1
        citations_checked += _check_envelope(row, root=root, line=line, findings=findings)
    return _report(valid=True, envelopes_checked=envelopes_checked, citations_checked=citations_checked, findings=findings)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--envelopes", required=True, type=Path)
    parser.add_argument("--snapshot-dir", type=Path, default=Path("out/evidence"))
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = check_file(args.envelopes, args.snapshot_dir)
    text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text, encoding="utf-8")
    print(text, end="")
    return 0 if report["valid"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
