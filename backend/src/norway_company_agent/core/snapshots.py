from __future__ import annotations

import json
from typing import Any

from .http import FetchResult
from .evidence_archive import archive_bytes


class SnapshotFetcher:
    """Evaluator-owned byte snapshot adapter with the same FetchResult contract as live HTTP."""

    def __init__(self, snapshot: dict[str, Any]):
        self.snapshot = snapshot
        self.requests: list[str] = []

    def __call__(self, url: str) -> FetchResult:
        self.requests.append(url)
        item = self.snapshot.get("responses", {}).get(url)
        if item is None:
            return FetchResult(url, 0, 0, 0, error="snapshot response missing", retrieved_at=self.snapshot.get("retrieved_at"), effective_at=self.snapshot.get("effective_at"))
        status = int(item.get("status", 200))
        hash_basis = "raw_bytes"
        if "raw_bytes" in item:
            raw_value = item["raw_bytes"]
            raw = raw_value if isinstance(raw_value, bytes) else str(raw_value).encode("utf-8")
            body = json.loads(raw)
        elif "raw_json" in item:
            raw = str(item["raw_json"]).encode("utf-8")
            body = json.loads(raw)
        elif item.get("body") is not None:
            body = item.get("body")
            raw = json.dumps(body, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
            hash_basis = "replayed_json"
        else:
            body = None
            raw = b""
        archive = archive_bytes(raw)
        return FetchResult(
            url=url,
            status=status,
            elapsed_ms=int(item.get("elapsed_ms", 0)),
            bytes_received=len(raw),
            body=body if status == 200 else None,
            error=None if status == 200 else f"HTTP {status}",
            content_sha256=archive["content_sha256"],
            retrieved_at=item.get("retrieved_at") or self.snapshot.get("retrieved_at"),
            effective_at=item.get("effective_at") or self.snapshot.get("effective_at"),
            final_url=item.get("final_url") or url,
            http_status=status,
            content_type=item.get("content_type"),
            archive_path=archive.get("archive_path"),
            hash_basis=hash_basis,
        )
