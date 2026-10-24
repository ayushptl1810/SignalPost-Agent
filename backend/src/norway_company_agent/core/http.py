from __future__ import annotations

import json
import hashlib
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .evidence_archive import archive_bytes


@dataclass
class FetchResult:
    url: str
    status: int
    elapsed_ms: int
    bytes_received: int
    body: Any = None
    error: str | None = None
    content_sha256: str | None = None
    retrieved_at: str | None = None
    effective_at: str | None = None
    raw_body: str | None = None
    final_url: str | None = None
    http_status: int | None = None
    content_type: str | None = None
    archive_path: str | None = None
    hash_basis: str = "raw_bytes"


def fetch_result_text(result: FetchResult) -> str | None:
    """Read a fetched body only when a caller needs a quote.

    Live fetches archive bytes before returning and deliberately do not keep a
    decoded copy on the result.  Snapshot and fixture fetchers may still carry
    ``raw_body`` for backwards-compatible tests, so it remains the fallback.
    """
    if result.archive_path:
        try:
            return Path(result.archive_path).read_bytes().decode("utf-8", errors="replace")
        except (OSError, ValueError):
            pass
    return result.raw_body


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def fetch_json(url: str, *, timeout: float = 20.0, attempts: int = 3) -> FetchResult:
    last_error = "request failed"
    for attempt in range(attempts):
        started = time.monotonic()
        request = urllib.request.Request(
            url,
            headers={"Accept": "application/json", "User-Agent": "builderr-signalpost-poc/0.1 (+https://builderr.ai)"},
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read()
                elapsed = int((time.monotonic() - started) * 1000)
                archive = archive_bytes(raw)
                return FetchResult(
                    url,
                    response.status,
                    elapsed,
                    len(raw),
                    json.loads(raw),
                    content_sha256=archive["content_sha256"],
                    retrieved_at=_utc_now(),
                    final_url=response.geturl(),
                    http_status=response.status,
                    content_type=response.headers.get("content-type"),
                    archive_path=archive.get("archive_path"),
                )
        except urllib.error.HTTPError as exc:
            elapsed = int((time.monotonic() - started) * 1000)
            raw = exc.read()
            if exc.code in {404, 410}:
                # An empty error body is absence of content, not a source hash.
                content_sha256 = hashlib.sha256(raw).hexdigest() if raw else None
                archive = archive_bytes(raw)
                return FetchResult(
                    url,
                    exc.code,
                    elapsed,
                    len(raw),
                    error=f"HTTP {exc.code}",
                    content_sha256=archive["content_sha256"] if raw else content_sha256,
                    retrieved_at=_utc_now(),
                    final_url=url,
                    http_status=exc.code,
                    content_type=exc.headers.get("content-type") if exc.headers else None,
                    archive_path=archive.get("archive_path"),
                )
            last_error = f"HTTP {exc.code}"
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            last_error = type(exc).__name__
        if attempt + 1 < attempts:
            time.sleep(0.4 * (2**attempt))
    return FetchResult(url, 0, 0, 0, error=last_error, retrieved_at=_utc_now())
