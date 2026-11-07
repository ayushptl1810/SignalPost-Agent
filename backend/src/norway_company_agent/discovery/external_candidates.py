"""Fail-open, candidate-only website sources used by the batch runner.

These helpers deliberately return URLs and counters only.  The shared discovery
engine remains responsible for DNS, SSRF, robots, identity, first-party and
domain-uniqueness decisions.
"""
from __future__ import annotations

import csv
import gzip
import hashlib
from html.parser import HTMLParser
import io
import json
import os
import re
import time
import unicodedata
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Callable, Iterable

from ..core.orgnumber import digits_only, is_valid_org_number
from ..core.evidence_archive import quote_for
from ..web.discovery import load_blocked_discovery_hosts
from ..web.website import SAFE_OPENER, normalize_homepage, normalize_social_url, registered_domain

WIKIDATA_ENDPOINT = "https://query.wikidata.org/sparql"
WIKIDATA_TIMEOUT_SECONDS = 20.0
WIKIDATA_WALL_CAP_SECONDS = 30.0
WIKIDATA_CHUNK_SIZE = 200
USER_AGENT = "SignalPost-Agent/1.0 (public company research; contact via Builderr)"
CANDIDATE_SEED_ENV = "SIGNALPOST_CANDIDATE_SEEDS"
CANDIDATE_SEED_FILENAME = "website-candidate-seeds.json.gz"
CANDIDATE_SEED_META_FILENAME = "website-candidate-seeds.meta.json"
DEFAULT_CANDIDATE_SEED_PATH = Path(__file__).resolve().parents[3] / "data" / CANDIDATE_SEED_FILENAME
# S47's fill-only resolver is enabled by default; the explicit environment
# value ``0`` or an empty value remains the kill switch.
CANDIDATE_SEEDS_DEFAULT_ENABLED = True
OVERTURE_SEED_ENV = "SIGNALPOST_OVERTURE_SEEDS"
OVERTURE_SEED_FILENAME = "overture-website-seeds.json.gz"
DEFAULT_OVERTURE_SEED_PATH = Path(__file__).resolve().parents[3] / "data" / OVERTURE_SEED_FILENAME
OVERTURE_SEEDS_DEFAULT_ENABLED = True
WIKIDATA_CACHE_ENV = "SIGNALPOST_WIKIDATA_CACHE"
WIKIDATA_CACHE_PATH = Path("data/wikidata-no-websites.tsv")
WIKIDATA_CACHE_SOURCE = "wikidata_cache"

SEED_SOURCE_PRIORITY = {
    "crawl_orgnr": 0,
    "commoncrawl": 0,
    "crawl_phone_email": 1,
    "crawl_signals": 2,
    "subunit": 3,
    "nav": 3,
    "wikidata": 3,
    "commoncrawl_domain": 4,
}
_SEED_PATH_UNSET = object()


def overture_seeds_enabled(env: dict[str, str] | None = None) -> bool:
    """Return whether the optional Overture seed artifact may be consulted."""
    values = env if env is not None else os.environ
    return str(values.get(OVERTURE_SEED_ENV, "1")).strip() != "0"


def candidate_seed_file_enabled_by_env(env: dict[str, str] | None = None) -> bool:
    """Honor S46/S47's all-seed kill switch before any additional seed source."""
    values = env if env is not None else os.environ
    if CANDIDATE_SEED_ENV not in values:
        return True
    return str(values.get(CANDIDATE_SEED_ENV) or "").strip() not in {"", "0"}


def _response_body(response: Any) -> bytes:
    body = response.read()
    return body if isinstance(body, bytes) else str(body).encode("utf-8")


def _org_variants(org: str) -> list[str]:
    value = digits_only(org)
    if not value:
        return []
    return [value, f"{value[:3]} {value[3:6]} {value[6:]}" if len(value) == 9 else value]


def _sparql_query(orgs: Iterable[str]) -> str:
    values = []
    for org in orgs:
        values.extend(json.dumps(item) for item in _org_variants(org))
    return (
        "SELECT ?orgnr ?item ?website WHERE { "
        f"VALUES ?orgnr {{{' '.join(dict.fromkeys(values))}}} "
        "?item wdt:P2333 ?orgnr . OPTIONAL { ?item wdt:P856 ?website } "
        "}"
    )


def _parse_wikidata_response(body: bytes | str, requested_orgs: Iterable[str]) -> dict[str, list[dict[str, str]]]:
    payload = json.loads(body.decode("utf-8") if isinstance(body, bytes) else body)
    bindings = (((payload.get("results") or {}).get("bindings")) if isinstance(payload, dict) else None) or []
    requested = {digits_only(org) for org in requested_orgs if digits_only(org)}
    items_by_org: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    for binding in bindings:
        if not isinstance(binding, dict):
            continue
        org = digits_only(((binding.get("orgnr") or {}).get("value")))
        item = str(((binding.get("item") or {}).get("value")) or "").strip()
        website = str(((binding.get("website") or {}).get("value")) or "").strip()
        if org not in requested or not item:
            continue
        items_by_org[org][item].add(website)
    candidates: dict[str, list[dict[str, str]]] = {}
    for org, item_map in items_by_org.items():
        # A duplicate Wikidata item or two competing items is not identity proof.
        if len(item_map) != 1:
            continue
        urls = sorted(url for url in next(iter(item_map.values())) if url.startswith(("https://", "http://")))
        if urls:
            candidates[org] = [{"url": url, "source": "wikidata_p856"} for url in urls]
    return candidates


def fetch_wikidata_candidates(
    records: Iterable[dict[str, Any]],
    *,
    opener: Callable[..., Any] = SAFE_OPENER.open,
    endpoint: str = WIKIDATA_ENDPOINT,
    timeout: float = WIKIDATA_TIMEOUT_SECONDS,
    wall_cap: float = WIKIDATA_WALL_CAP_SECONDS,
    chunk_size: int = WIKIDATA_CHUNK_SIZE,
) -> tuple[dict[str, list[dict[str, str]]], dict[str, Any]]:
    """Fetch P2333/P856 in bounded POST chunks; all failures are fail-open."""
    rows = [row for row in records if row.get("organisation_number") and not row.get("input_error")]
    result: dict[str, list[dict[str, str]]] = {}
    stats: dict[str, Any] = {"enabled": True, "requested": len(rows), "chunks": 0, "candidates": 0, "error": None}
    started = time.monotonic()
    try:
        for offset in range(0, len(rows), max(1, int(chunk_size))):
            if time.monotonic() - started >= wall_cap:
                stats["error"] = "wall_cap"
                break
            chunk = rows[offset : offset + max(1, int(chunk_size))]
            query = _sparql_query(str(row["organisation_number"]) for row in chunk)
            request = urllib.request.Request(
                endpoint,
                data=urllib.parse.urlencode({"query": query, "format": "json"}).encode("utf-8"),
                method="POST",
                headers={"Accept": "application/sparql-results+json", "Content-Type": "application/x-www-form-urlencoded", "User-Agent": USER_AGENT},
            )
            with opener(request, timeout=min(timeout, max(0.1, wall_cap - (time.monotonic() - started)))) as response:
                parsed = _parse_wikidata_response(_response_body(response), (str(row["organisation_number"]) for row in chunk))
            for org, candidates in parsed.items():
                result.setdefault(org, []).extend(candidates)
            stats["chunks"] += 1
    except Exception as exc:  # noqa: BLE001 - optional public source must fail open
        result = {}
        stats["error"] = type(exc).__name__
    stats["candidates"] = sum(len(items) for items in result.values())
    stats["elapsed_seconds"] = round(time.monotonic() - started, 3)
    return result, stats


def _wikidata_cache_social_urls(row: dict[str, str]) -> list[dict[str, str]]:
    links: list[dict[str, str]] = []
    property_platforms = (("p2013_url", "facebook"), ("p2003_url", "instagram"), ("p2002_url", "x"), ("p4264_url", "linkedin"))
    for field, expected_platform in property_platforms:
        for raw_url in str(row.get(field) or "").split("|"):
            normalized = normalize_social_url(raw_url.strip()) if raw_url.strip() else None
            if not normalized or normalized.get("platform") != expected_platform:
                continue
            if any(item.get("url") == normalized.get("url") for item in links):
                continue
            links.append({"platform": expected_platform, "url": str(normalized["url"])})
    return links


def load_wikidata_cache(
    path: str | Path | None = None,
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, Any]]:
    """Load the declared Wikidata TSV as an org-number keyed nomination source.

    Cache rows never bypass the shared discovery gates.  The cache bytes are
    retained as the checkable source body for any social URL that is promoted;
    the company website is still fetched and identity-proven first.
    """
    location = Path(path or os.environ.get("SIGNALPOST_WIKIDATA_CACHE_PATH", str(WIKIDATA_CACHE_PATH)))
    stats: dict[str, Any] = {
        "enabled": str(os.environ.get(WIKIDATA_CACHE_ENV, "1")).strip() != "0",
        "path": str(location),
        "organisations": 0,
        "candidates": 0,
        "social_links": 0,
        "rejected": 0,
        "error": None,
        "content_sha256": None,
    }
    if not stats["enabled"]:
        stats["error"] = "disabled"
        return {}, stats
    try:
        raw = location.read_bytes()
        text = raw.decode("utf-8")
        content_hash = hashlib.sha256(raw).hexdigest()
        stats["content_sha256"] = content_hash
        reader = csv.DictReader(io.StringIO(text), delimiter="\t")
        if not reader.fieldnames or "organisation_number" not in reader.fieldnames or "p856_url" not in reader.fieldnames:
            stats["error"] = "invalid_header"
            return {}, stats
    except Exception as exc:  # noqa: BLE001 - optional cache fails open
        stats["error"] = type(exc).__name__
        return {}, stats

    loaded: dict[str, list[dict[str, Any]]] = {}
    lines = text.splitlines()
    for row in reader:
        org = digits_only(row.get("organisation_number"))
        if not is_valid_org_number(org):
            stats["rejected"] += 1
            continue
        quote_exact = str(row.get("source_quote") or "").strip()
        row_line = next((line for line in lines if line.startswith(org + "\t")), "")
        quote = quote_for(quote_exact or row_line, text, text_view="cache_tsv") or quote_for(row_line, text, text_view="cache_tsv")
        if not quote:
            stats["rejected"] += 1
            continue
        retrieved_at = str(row.get("retrieved_at") or "") or None
        proof = {
            "organisation_number": org,
            "source_url": WIKIDATA_ENDPOINT,
            "source_class": WIKIDATA_CACHE_SOURCE,
            "retrieved_at": retrieved_at,
            "content_sha256": content_hash,
            "source_response_sha256": str(row.get("response_sha256") or "") or None,
            "archive_path": str(location),
            "quote": quote,
            "hash_basis": "cache_tsv_bytes",
        }
        social_links = _wikidata_cache_social_urls(row)
        for link in social_links:
            link.update({"source": "wikidata", "wikidata_proof": proof})
        website_values: list[dict[str, Any]] = []
        seen_websites: set[str] = set()
        for raw_url in str(row.get("p856_url") or "").split("|"):
            normalized = normalize_homepage(raw_url.strip()) if raw_url.strip() else None
            if not normalized or registered_domain(normalized) in seen_websites:
                if raw_url.strip() and not normalized:
                    stats["rejected"] += 1
                continue
            seen_websites.add(registered_domain(normalized))
            website_values.append({
                "url": normalized,
                "source": "wikidata_p856_cache",
                "wikidata_social_links": social_links,
                "wikidata_proof": proof,
            })
        if website_values:
            loaded.setdefault(org, []).extend(website_values)
            stats["candidates"] += len(website_values)
        if social_links:
            stats["social_links"] += len(social_links)
        if website_values or social_links:
            stats["organisations"] += 1
    return loaded, stats


def candidate_seed_source_rank(source: str) -> int:
    """Return the deterministic ordering rank for a Kilde source tag."""
    value = str(source or "")
    if value.startswith("osm_") or value.startswith("overture_"):
        return 3
    return SEED_SOURCE_PRIORITY.get(value, 5)


def normalize_candidate_seed_entry(raw_value: Any) -> tuple[str | None, list[str]]:
    """Normalize a legacy string or source-tagged seed entry exactly once."""
    if isinstance(raw_value, dict):
        value = raw_value.get("domain") or raw_value.get("url")
        raw_sources = raw_value.get("sources")
        raw_sources = [raw_sources] if isinstance(raw_sources, str) else raw_sources
    else:
        value = raw_value
        raw_sources = []
    normalized = normalize_homepage(str(value or ""))
    if not normalized:
        return None, []
    try:
        parsed = urllib.parse.urlparse(normalized)
        domain = registered_domain(normalized)
    except (TypeError, ValueError):
        return None, []
    if (
        not parsed.hostname
        or any(char.isspace() for char in parsed.hostname)
        or parsed.username
        or parsed.password
        or not domain
    ):
        return None, []
    sources = sorted(
        {str(source).strip() for source in (raw_sources or []) if str(source).strip()},
        key=lambda source: (candidate_seed_source_rank(source), source),
    )
    return normalized, sources


def candidate_seed_is_blocked(normalized: str, blocked_hosts: set[str] | None = None) -> bool:
    """Apply the repository discovery blocklist to a normalized seed URL."""
    blocked = blocked_hosts if blocked_hosts is not None else load_blocked_discovery_hosts()
    parsed = urllib.parse.urlparse(normalized)
    host = (parsed.hostname or "").casefold().removeprefix("www.")
    domain = registered_domain(normalized)
    return host in blocked or domain in blocked


def _candidate_seed_meta_path(path: str | Path) -> Path:
    location = Path(path)
    name = location.name
    if name.endswith(".json.gz"):
        name = name[:-len(".json.gz")]
    return location.with_name(name + ".meta.json")


def _empty_candidate_seed_stats(*, default_path: Path, default_enabled: bool) -> dict[str, Any]:
    return {
        "enabled": False,
        "default_enabled": default_enabled,
        "default_path": str(default_path),
        "path": None,
        "meta_path": None,
        "meta": None,
        "input_sha256": None,
        "output_sha256": None,
        "input_built_at": None,
        "organisations": 0,
        "candidates": 0,
        "rejected": 0,
        "source_counts": {},
        "error": None,
    }


def load_candidate_seed_file(
    path: str | Path | None | object = _SEED_PATH_UNSET,
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, Any]]:
    """Load an optional org-number keyed candidate file without fetching it.

    The file is deliberately only a nomination source.  The discovery engine
    still performs DNS, SSRF, robots, identity, first-party, and uniqueness
    checks before anything can be published.  A missing or malformed optional
    file fails open so the keyless default remains a no-op.

    Format::

        {"923609016": [{"domain": "https://company.example/", "sources": ["crawl_orgnr"]}]}

    Legacy string values and a single string for a one-domain entry are also
    accepted. Invalid org numbers, URLs, and blocklisted hosts are counted and
    ignored. With no environment override, the declared default path is used
    only when ``CANDIDATE_SEEDS_DEFAULT_ENABLED`` is true.
    """
    default_enabled = bool(CANDIDATE_SEEDS_DEFAULT_ENABLED)
    if path is None:
        # Preserve the historical explicit-disable result for callers that pass
        # None when website discovery is not requested.
        return {}, {"enabled": False, "path": None, "organisations": 0, "candidates": 0, "rejected": 0, "error": None}
    stats = _empty_candidate_seed_stats(default_path=DEFAULT_CANDIDATE_SEED_PATH, default_enabled=default_enabled)
    if path is _SEED_PATH_UNSET:
        env_value = os.environ.get(CANDIDATE_SEED_ENV)
        if env_value is None:
            location = str(DEFAULT_CANDIDATE_SEED_PATH) if default_enabled else ""
        else:
            location = env_value.strip()
            if not location or location == "0":
                stats["error"] = "disabled"
                return {}, stats
    else:
        location = str(path or "").strip()
        if not location or location == "0":
            return {}, stats
    stats["enabled"] = bool(location)
    stats["path"] = location or None
    if not location:
        return {}, stats

    location_path = Path(location)
    stats["meta_path"] = str(_candidate_seed_meta_path(location_path))
    try:
        raw_bytes = location_path.read_bytes()
        stats["output_sha256"] = hashlib.sha256(raw_bytes).hexdigest()
        meta_path = _candidate_seed_meta_path(location_path)
        if meta_path.exists():
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(meta, dict):
                stats["meta"] = meta
                stats["input_sha256"] = meta.get("input_sha256")
                stats["input_built_at"] = meta.get("input_built_at")
                stats["source_counts"] = dict(meta.get("source_counts") or {})
            else:
                stats["meta_error"] = "invalid_top_level"
        else:
            stats["meta_error"] = "FileNotFoundError"
    except Exception as exc:  # noqa: BLE001 - metadata is descriptive and fail-open
        stats["meta_error"] = type(exc).__name__

    try:
        with gzip.open(location_path, "rt", encoding="utf-8") as handle:
            payload = json.load(handle)
    except Exception as exc:  # noqa: BLE001 - optional source must fail open
        stats["error"] = type(exc).__name__
        return {}, stats

    if not isinstance(payload, dict):
        stats["error"] = "invalid_top_level"
        return {}, stats

    loaded: dict[str, list[dict[str, Any]]] = {}
    blocked_hosts = load_blocked_discovery_hosts()
    for raw_org, raw_values in payload.items():
        org = digits_only(raw_org)
        if not is_valid_org_number(org):
            stats["rejected"] += 1
            continue
        values = [raw_values] if isinstance(raw_values, str) else raw_values
        if not isinstance(values, list):
            stats["rejected"] += 1
            continue
        found: list[dict[str, Any]] = []
        seen: dict[str, dict[str, Any]] = {}
        for raw_value in values:
            normalized, sources = normalize_candidate_seed_entry(raw_value)
            valid = bool(normalized) and not candidate_seed_is_blocked(normalized, blocked_hosts)
            if not valid:
                if raw_value:
                    stats["rejected"] += 1
                continue
            if normalized in seen:
                existing = seen[normalized]
                existing_sources = set(existing.get("seed_sources") or [])
                existing_sources.update(sources)
                if existing_sources:
                    existing["seed_sources"] = sorted(existing_sources, key=lambda source: (candidate_seed_source_rank(source), source))
                continue
            candidate: dict[str, Any] = {"url": normalized, "source": "candidate_seed_file"}
            if sources:
                candidate["seed_sources"] = sources
            seen[normalized] = candidate
            found.append(candidate)
        if found:
            loaded[org] = found
            stats["organisations"] += 1
            stats["candidates"] += len(found)
    source_counts: Counter[str] = Counter()
    for candidates in loaded.values():
        for candidate in candidates:
            for source in candidate.get("seed_sources") or []:
                source_counts[str(source)] += 1
    stats["source_counts"] = dict(sorted(source_counts.items()))
    return loaded, stats


class _JsonLdParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._script = False
        self._chunks: list[str] = []
        self.documents: list[Any] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.casefold() != "script":
            return
        attributes = {key.casefold(): value or "" for key, value in attrs}
        self._script = "ld+json" in attributes.get("type", "").casefold()
        self._chunks = []

    def handle_data(self, data: str) -> None:
        if self._script:
            self._chunks.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.casefold() != "script" or not self._script:
            return
        try:
            self.documents.append(json.loads("".join(self._chunks)))
        except (TypeError, ValueError, json.JSONDecodeError):
            pass
        self._script = False
        self._chunks = []


def _walk_json(value: Any) -> Iterable[dict[str, Any]]:
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _walk_json(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_json(child)


def parse_fagfolkguiden_jsonld(body: bytes | str) -> list[str]:
    parser = _JsonLdParser()
    parser.feed(body.decode("utf-8", errors="replace") if isinstance(body, bytes) else body)
    urls: list[str] = []
    for document in parser.documents:
        for node in _walk_json(document):
            for key in ("sameAs", "url"):
                values = node.get(key)
                values = values if isinstance(values, list) else [values]
                for value in values:
                    if isinstance(value, str) and value.startswith(("https://", "http://")) and "fagfolkguiden.no" not in value.casefold():
                        urls.append(value.strip())
    return list(dict.fromkeys(urls))


def fagfolkguiden_slug(name: Any) -> str:
    raw = str(name or "").translate(str.maketrans({"Æ": "Ae", "æ": "ae", "Ø": "O", "ø": "o", "Å": "A", "å": "a"}))
    text = unicodedata.normalize("NFKD", raw).encode("ascii", "ignore").decode("ascii").casefold()
    text = re.sub(r"\b(?:as|asa|enk|da|ans|ks|nuf|sa)\b", " ", text)
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")


def fetch_fagfolkguiden_candidate(
    profile: dict[str, Any],
    *,
    opener: Callable[..., Any] = SAFE_OPENER.open,
    timeout: float = 20.0,
) -> tuple[list[dict[str, str]], dict[str, Any]]:
    org = digits_only(profile.get("organisation_number"))
    slug = fagfolkguiden_slug(profile.get("name"))
    if not org or not slug:
        return [], {"requested": False, "candidates": 0, "error": "missing_slug_or_org"}
    url = f"https://www.fagfolkguiden.no/bedrift/{slug}-{org}"
    try:
        request = urllib.request.Request(url, headers={"Accept": "text/html", "User-Agent": USER_AGENT})
        with opener(request, timeout=timeout) as response:
            urls = parse_fagfolkguiden_jsonld(_response_body(response))
        return [{"url": item, "source": "fagfolkguiden_sameas"} for item in urls], {"requested": True, "candidates": len(urls), "url": url}
    except Exception as exc:  # noqa: BLE001 - optional public source must fail open
        return [], {"requested": True, "candidates": 0, "url": url, "error": type(exc).__name__}
