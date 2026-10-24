"""Small, deterministic archive and quote helpers for published evidence."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any


MAX_ARCHIVE_BYTES = 2_000_000


def archive_enabled(env: dict[str, str] | None = None) -> bool:
    values = os.environ if env is None else env
    return str(values.get("SIGNALPOST_EVIDENCE_ARCHIVE", "1")).strip() != "0"


def archive_root(env: dict[str, str] | None = None) -> Path:
    values = os.environ if env is None else env
    return Path(values.get("SIGNALPOST_EVIDENCE_DIR", "out/evidence"))


def digest_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def archive_bytes(raw: bytes | bytearray | memoryview, *, env: dict[str, str] | None = None) -> dict[str, Any]:
    """Archive original bytes once, unless disabled or larger than the size cap."""
    body = bytes(raw)
    digest = digest_bytes(body)
    result: dict[str, Any] = {
        "content_sha256": digest if body else None,
        "archive_path": None,
        "archived": False,
        "hash_basis": "raw_bytes",
    }
    if not body or len(body) > MAX_ARCHIVE_BYTES or not archive_enabled(env):
        return result
    path = archive_root(env) / f"{digest}.bin"
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_bytes(body)
    result.update({"archive_path": str(path), "archived": True})
    return result


def quote_for(
    exact: Any,
    view: Any,
    *,
    text_view: str = "raw",
    json_pointer: str | None = None,
    context: int = 80,
) -> dict[str, Any] | None:
    """Return an offset quote only when ``exact`` is literally in ``view``."""
    needle = str(exact or "")
    haystack = str(view or "")
    if not needle or not haystack:
        return None
    start = haystack.find(needle)
    if start < 0:
        return None
    end = start + len(needle)
    result: dict[str, Any] = {
        "exact": needle,
        "prefix": haystack[max(0, start - context):start],
        "suffix": haystack[end:min(len(haystack), end + context)],
        "start": start,
        "end": end,
        "text_view": text_view,
    }
    if json_pointer:
        result["json_pointer"] = json_pointer
    return result


def quote_from_raw(exact: Any, raw: bytes | str, *, json_pointer: str | None = None) -> dict[str, Any] | None:
    body = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw or "")
    return quote_for(exact, body, text_view="raw", json_pointer=json_pointer)


def quote_from_json(body: Any, raw: bytes | str) -> dict[str, Any] | None:
    """Find a compact key/value fragment in the exact JSON response bytes."""
    source = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw or "")

    def walk(value: Any, pointer: str = ""):
        if isinstance(value, dict):
            for key, child in value.items():
                yield from walk(child, pointer + "/" + str(key).replace("~", "~0").replace("/", "~1"))
        elif isinstance(value, list):
            for index, child in enumerate(value):
                yield from walk(child, pointer + "/" + str(index))
        elif value not in (None, ""):
            yield pointer, value

    for pointer, value in walk(body):
        token = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        quote = quote_for(token, source, text_view="raw", json_pointer=pointer)
        if quote:
            return quote
        quote = quote_for(str(value), source, text_view="raw", json_pointer=pointer)
        if quote:
            return quote
    return None
