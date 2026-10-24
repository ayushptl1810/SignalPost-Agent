"""Validate hashes and literal quotes in rich or primary evidence rows."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

HASH_RE = re.compile(r"^[0-9a-f]{64}$", re.I)


def _iso(value: Any) -> bool:
    try:
        datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return True
    except (TypeError, ValueError):
        return False


def _archive_path(row: dict[str, Any], root: Path) -> Path | None:
    explicit = row.get("archive_path")
    path = Path(str(explicit)) if explicit else root / f"{row.get('content_sha256')}.bin"
    return path if path.exists() else None


def audit_rows(rows: Iterable[dict[str, Any]], archive_dir: str | Path = "out/evidence") -> dict[str, Any]:
    failures: list[dict[str, Any]] = []
    checked = 0
    root = Path(archive_dir)
    for row_index, envelope in enumerate(rows):
        evidence = {str(item.get("id")): item for item in envelope.get("evidence") or [] if isinstance(item, dict) and item.get("id")}
        for claim in envelope.get("claims") or []:
            if not isinstance(claim, dict):
                continue
            available = claim.get("availability") == "available"
            refs = claim.get("evidence_ids") or []
            if not available:
                if claim.get("availability") == "ambiguous":
                    # Ambiguous claims intentionally retain the last verified
                    # value while carrying a stale-vs-registry (or equivalent)
                    # note. They are not publishable evidence, but the value
                    # is useful to the reviewer and must not be treated as a
                    # malformed unavailable record.
                    continue
                if claim.get("value") is not None or refs:
                    failures.append({"row": row_index, "kind": "non_available_value_or_reference", "claim": claim.get("field")})
                continue
            for reference in refs:
                item = evidence.get(str(reference))
                if item is None:
                    failures.append({"row": row_index, "kind": "missing_evidence", "id": reference})
                    continue
                checked += 1
                source = str(item.get("source_url") or "")
                if not source.startswith(("http://", "https://")):
                    failures.append({"row": row_index, "kind": "source_url", "id": reference})
                if not _iso(item.get("retrieved_at")):
                    failures.append({"row": row_index, "kind": "retrieved_at", "id": reference})
                digest = str(item.get("content_sha256") or "")
                if not HASH_RE.fullmatch(digest):
                    failures.append({"row": row_index, "kind": "content_sha256", "id": reference})
                quote = item.get("quote") if isinstance(item.get("quote"), dict) else {}
                exact = str(quote.get("exact") or "")
                if not exact:
                    failures.append({"row": row_index, "kind": "quote_missing", "id": reference})
                    continue
                if len(exact) >= 1000:
                    try:
                        json.loads(exact)
                    except json.JSONDecodeError:
                        pass
                    else:
                        failures.append({"row": row_index, "kind": "synthetic_json_quote", "id": reference})
                path = _archive_path(item, root)
                if path is None:
                    failures.append({"row": row_index, "kind": "archive_missing", "id": reference})
                    continue
                raw = path.read_bytes()
                if item.get("hash_basis") != "replayed_json" and hashlib.sha256(raw).hexdigest() != digest:
                    failures.append({"row": row_index, "kind": "archive_hash", "id": reference})
                view_path = path
                if quote.get("text_view") == "extracted_v1":
                    text_path = item.get("text_archive_path") or root / f"{item.get('text_sha256')}.bin"
                    view_path = Path(str(text_path))
                    if not view_path.exists():
                        failures.append({"row": row_index, "kind": "text_archive_missing", "id": reference})
                        continue
                view = view_path.read_bytes().decode("utf-8", errors="replace")
                start, end = quote.get("start"), quote.get("end")
                if not isinstance(start, int) or not isinstance(end, int) or view[start:end] != exact:
                    failures.append({"row": row_index, "kind": "quote_offsets", "id": reference})
                prefix = str(quote.get("prefix") or "")
                start_value = int(start or 0)
                end_value = int(end or 0)
                if prefix != view[max(0, start_value - len(prefix)):start_value]:
                    failures.append({"row": row_index, "kind": "quote_prefix", "id": reference})
                suffix = str(quote.get("suffix") or "")
                if suffix != view[end_value:end_value + len(suffix)]:
                    failures.append({"row": row_index, "kind": "quote_suffix", "id": reference})
    return {"passed": not failures, "checked": checked, "failures": failures}
