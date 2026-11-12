"""Load the optional streamed registry name/domain index used by S52.

The runtime never reads the registry CSV.  The build script creates a small,
deterministic gzip JSON artifact and this module fails open when that artifact
is absent or malformed.
"""
from __future__ import annotations

import gzip
import json
import os
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from ..core.identity import LEGAL_AND_GENERIC, NAME_DOMAIN_GENERIC
from ..core.orgnumber import digits_only
from ..core.text import fold_tokens
from .website import normalize_homepage, registered_domain


UNIQUE_NAME_PROOF_ENV = "SIGNALPOST_UNIQUE_NAME_PROOF"
REGISTRY_NAME_INDEX_ENV = "SIGNALPOST_REGISTRY_NAME_INDEX"
DEFAULT_REGISTRY_NAME_INDEX = "data/registry-name-index.json.gz"
# S61: v2 counts name owners without each company's own same-name sub-units.
DEFAULT_REGISTRY_NAME_INDEX_V2 = "data/registry-name-index-v2.json.gz"
NAME_INDEX_OWN_BRANCHES_ENV = "SIGNALPOST_NAME_INDEX_OWN_BRANCHES"
REGISTRY_NAME_ADDRESSES_ENV = "SIGNALPOST_REGISTRY_NAME_ADDRESSES"
DEFAULT_REGISTRY_NAME_ADDRESSES = "data/registry-name-addresses.json.gz"
G4_ADDRESS_TIEBREAK_ENV = "SIGNALPOST_G4_ADDRESS_TIEBREAK"
G4_TRUNCATED_NAME_ENV = "SIGNALPOST_G4_TRUNCATED_NAME"

# Keep this list local to avoid importing web.candidates while first_party.py
# imports this module. It intentionally covers the same consumer mailboxes
# used by candidate generation plus the common Norwegian providers.
WEBMAIL_DOMAINS = frozenset({
    "gmail.com", "googlemail.com", "hotmail.com", "hotmail.no", "outlook.com", "outlook.no",
    "live.com", "live.no", "msn.com", "yahoo.com", "yahoo.no", "icloud.com", "me.com", "mac.com",
    "aol.com", "proton.me", "protonmail.com", "online.no", "getmail.no", "broadpark.no", "c2i.net",
    "start.no", "altibox.no", "lyse.net", "tele2.no", "telenor.net", "frisurf.no", "powertech.no",
    "bbnett.no", "chello.no", "combell.no", "sensewave.com", "gmx.com", "yandex.com", "mail.com",
})

_INDEX_CACHE: dict[tuple[str, int, int], dict[str, Any]] = {}
_ADDRESS_INDEX_CACHE: dict[tuple[str, int, int], dict[str, Any]] = {}
_NAME_COUNT_CACHE: dict[tuple[str, int, int, str], int] = {}

G4_OPERATING_SUFFIXES = frozenset({
    "drift", "driftselskap", "service", "norge", "norway",
    "trampolinepark", "restaurant", "barnehage",
})

def _json_value_end(data: bytes, start: int) -> int:
    """Find one JSON value's end without decoding the complete document."""
    opening = data[start:start + 1]
    if opening not in {b"{", b"["}:
        end = start
        while end < len(data) and data[end] not in b",}":
            end += 1
        return end
    closing = b"}" if opening == b"{" else b"]"
    depth = 0
    in_string = False
    escaped = False
    for offset in range(start, len(data)):
        byte = data[offset:offset + 1]
        if in_string:
            if escaped:
                escaped = False
            elif byte == b"\\":
                escaped = True
            elif byte == b'"':
                in_string = False
            continue
        if byte == b'"':
            in_string = True
        elif byte == opening:
            depth += 1
        elif byte == closing:
            depth -= 1
            if depth == 0:
                return offset + 1
    raise ValueError("unterminated registry name index section")


class _LazyJsonMap(Mapping[str, Any]):
    """Exact-key lookup over one sorted JSON object kept in decompressed bytes."""

    def __init__(self, data: bytes, start: int, end: int, *, values_are_lists: bool) -> None:
        self._data = data
        self._start = start
        self._end = end
        self._values_are_lists = values_are_lists
        self._materialized: dict[str, Any] | None = None

    def _lookup(self, key: str) -> Any:
        marker = json.dumps(str(key), ensure_ascii=True, separators=(",", ":")).encode("ascii") + b":"
        position = self._data.find(marker, self._start, self._end)
        if position < 0:
            raise KeyError(key)
        value_start = position + len(marker)
        value_end = _json_value_end(self._data, value_start)
        raw = self._data[value_start:value_end]
        if self._values_are_lists:
            return json.loads(raw.decode("utf-8"))
        return int(raw)

    def __getitem__(self, key: str) -> Any:
        if self._materialized is not None:
            return self._materialized[key]
        return self._lookup(key)

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except (KeyError, ValueError, json.JSONDecodeError):
            return default

    def _all(self) -> dict[str, Any]:
        if self._materialized is None:
            self._materialized = json.loads(self._data[self._start:self._end].decode("utf-8"))
        return self._materialized

    def __iter__(self) -> Iterator[str]:
        return iter(self._all())

    def __len__(self) -> int:
        return len(self._all())


def _lazy_payload(data: bytes) -> dict[str, Any]:
    sections: dict[str, tuple[int, int]] = {}
    for key in ("domains", "name_keys"):
        marker = f'"{key}":'.encode("ascii")
        marker_start = data.find(marker)
        if marker_start < 0:
            raise ValueError(f"missing registry index section: {key}")
        value_start = marker_start + len(marker)
        value_end = _json_value_end(data, value_start)
        sections[key] = (value_start, value_end)
    counts: dict[str, Any] = {}
    counts_marker = b'"counts":'
    counts_start = data.find(counts_marker)
    if counts_start >= 0:
        value_start = counts_start + len(counts_marker)
        value_end = _json_value_end(data, value_start)
        try:
            parsed_counts = json.loads(data[value_start:value_end].decode("utf-8"))
            if isinstance(parsed_counts, dict):
                counts = parsed_counts
        except (ValueError, json.JSONDecodeError):
            counts = {}
    name_map = _LazyJsonMap(data, *sections["name_keys"], values_are_lists=False)
    domain_map = _LazyJsonMap(data, *sections["domains"], values_are_lists=True)
    # Domains are the small side of the index and are consulted for every
    # candidate by the reverse-owner guard. Materialize only this section; the
    # million-key name map remains exact-key/lazy.
    domain_map._all()
    return {"name_keys": name_map, "domains": domain_map, "counts": counts}


def _lazy_address_payload(data: bytes) -> dict[str, Any]:
    sections: dict[str, tuple[int, int]] = {}
    for key in ("name_key_addresses", "name_prefix_addresses"):
        marker = f'"{key}":'.encode("ascii")
        marker_start = data.find(marker)
        if marker_start < 0:
            continue
        value_start = marker_start + len(marker)
        value_end = _json_value_end(data, value_start)
        sections[key] = (value_start, value_end)
    if not sections:
        raise ValueError("missing registry address index sections")
    counts: dict[str, Any] = {}
    counts_marker = b'"counts":'
    counts_start = data.find(counts_marker)
    if counts_start >= 0:
        value_start = counts_start + len(counts_marker)
        value_end = _json_value_end(data, value_start)
        try:
            parsed_counts = json.loads(data[value_start:value_end].decode("utf-8"))
            if isinstance(parsed_counts, dict):
                counts = parsed_counts
        except (ValueError, json.JSONDecodeError):
            counts = {}
    return {
        key: _LazyJsonMap(data, *section, values_are_lists=True)
        for key, section in sections.items()
    } | {"counts": counts}


def unique_name_proof_enabled(env: dict[str, str] | None = None) -> bool:
    values = env if env is not None else os.environ
    return str(values.get(UNIQUE_NAME_PROOF_ENV, "1")).strip() != "0"


def distinctive_name_tokens(name: Any) -> list[str]:
    """Return the distinctive tokens shared by the name index and proof."""
    stopwords = LEGAL_AND_GENERIC | NAME_DOMAIN_GENERIC
    return [token for token in fold_tokens(name) if token not in stopwords and len(token) > 1]


def name_key(name: Any) -> str:
    """Return an order-free, deterministic key for distinctive name tokens."""
    return " ".join(sorted(set(distinctive_name_tokens(name))))


def _default_index_path() -> Path:
    root = Path(__file__).resolve().parents[3]
    if str(os.environ.get(NAME_INDEX_OWN_BRANCHES_ENV, "1")).strip() != "0":
        candidate = root / DEFAULT_REGISTRY_NAME_INDEX_V2
        # v2 is only safe with the S61 page-address guard, which needs the postcode table.
        if candidate.exists() and (root / "data" / "norwegian-postcodes.json.gz").exists():
            return candidate
    return root / DEFAULT_REGISTRY_NAME_INDEX


def registry_name_index_path() -> Path:
    configured = str(os.environ.get(REGISTRY_NAME_INDEX_ENV, "")).strip()
    return Path(configured) if configured else _default_index_path()


def load_registry_name_index() -> dict[str, Any]:
    """Load the optional index once per artifact version; malformed files fail open."""
    if not unique_name_proof_enabled():
        return {}
    path = registry_name_index_path()
    try:
        stat = path.stat()
        cache_key = (str(path), int(stat.st_mtime_ns), int(stat.st_size))
        cached = _INDEX_CACHE.get(cache_key)
        if cached is not None:
            return cached
        with gzip.open(path, "rb") as handle:
            raw = handle.read()
        # Materialize tiny test/fixture indexes for convenient introspection.
        # The real artifact is intentionally queried in-place: turning 1M JSON
        # keys into Python objects costs both deadline time and peak RSS.
        if len(raw) <= 1_000_000:
            payload = json.loads(raw.decode("utf-8"))
            if not isinstance(payload, dict):
                return {}
            name_keys = payload.get("name_keys")
            domains = payload.get("domains")
            if not isinstance(name_keys, dict) or not isinstance(domains, dict):
                return {}
            normalized = {
                "name_keys": {str(key): int(value) for key, value in name_keys.items() if str(key).strip()},
                "domains": {
                    str(domain): sorted({digits_only(org) for org in owners if digits_only(org)})
                    for domain, owners in domains.items()
                    if isinstance(owners, list)
                },
                "counts": payload.get("counts") if isinstance(payload.get("counts"), dict) else {},
            }
        else:
            normalized = _lazy_payload(raw)
        _INDEX_CACHE[cache_key] = normalized
        return normalized
    except (OSError, ValueError, TypeError, json.JSONDecodeError, gzip.BadGzipFile):
        return {}


def address_index_enabled(env: dict[str, str] | None = None) -> bool:
    values = env if env is not None else os.environ
    return (
        str(values.get(G4_ADDRESS_TIEBREAK_ENV, "1")).strip() == "1"
        or str(values.get(G4_TRUNCATED_NAME_ENV, "0")).strip() == "1"
    )


def _default_address_index_path() -> Path:
    return Path(__file__).resolve().parents[3] / DEFAULT_REGISTRY_NAME_ADDRESSES


def registry_name_addresses_path() -> Path:
    configured = str(os.environ.get(REGISTRY_NAME_ADDRESSES_ENV, "")).strip()
    return Path(configured) if configured else _default_address_index_path()


def load_registry_name_addresses() -> dict[str, Any]:
    """Load the S54 address index only when one of its gates is enabled."""
    if not unique_name_proof_enabled() or not address_index_enabled():
        return {}
    path = registry_name_addresses_path()
    try:
        stat = path.stat()
        cache_key = (str(path), int(stat.st_mtime_ns), int(stat.st_size))
        cached = _ADDRESS_INDEX_CACHE.get(cache_key)
        if cached is not None:
            return cached
        with gzip.open(path, "rb") as handle:
            raw = handle.read()
        if len(raw) <= 1_000_000:
            payload = json.loads(raw.decode("utf-8"))
            if not isinstance(payload, dict):
                return {}
            normalized = {
                key: payload[key]
                for key in ("name_key_addresses", "name_prefix_addresses")
                if isinstance(payload.get(key), dict)
            }
            normalized["counts"] = payload.get("counts") if isinstance(payload.get("counts"), dict) else {}
        else:
            normalized = _lazy_address_payload(raw)
        _ADDRESS_INDEX_CACHE[cache_key] = normalized
        return normalized
    except (OSError, ValueError, TypeError, json.JSONDecodeError, gzip.BadGzipFile):
        return {}


def _domain_from_value(value: Any, *, email: bool = False) -> str:
    text = str(value or "").strip().casefold()
    if not text:
        return ""
    if email:
        if "@" not in text:
            return ""
        text = text.rsplit("@", 1)[-1].strip().rstrip(".")
        if not text or text in WEBMAIL_DOMAINS:
            return ""
        text = "https://" + text + "/"
    try:
        normalized = normalize_homepage(text)
    except ValueError:
        return ""
    return registered_domain(normalized or "") if normalized else ""


def registry_domains_for_row(row: dict[str, Any]) -> set[str]:
    """Return declared website and non-webmail e-mail registrable domains."""
    domains: set[str] = set()
    for key in ("hjemmeside", "Hjemmeside", "website"):
        domain = _domain_from_value(row.get(key))
        if domain:
            domains.add(domain)
    for key in ("epostadresse", "Epostadresse", "epost", "email"):
        domain = _domain_from_value(row.get(key), email=True)
        if domain:
            domains.add(domain)
    return domains


def registry_name_key_count(name: Any) -> int:
    """Return one name-key count, caching the exact lookup for a batch."""
    key = name_key(name)
    if not key or not unique_name_proof_enabled():
        return 0
    path = registry_name_index_path()
    try:
        stat = path.stat()
        cache_key = (str(path), int(stat.st_mtime_ns), int(stat.st_size), key)
    except OSError:
        return 0
    if cache_key in _NAME_COUNT_CACHE:
        return _NAME_COUNT_CACHE[cache_key]
    index = load_registry_name_index()
    try:
        value = int((index.get("name_keys") or {}).get(key, 0))
    except (TypeError, ValueError):
        value = 0
    _NAME_COUNT_CACHE[cache_key] = value
    return value


def registry_name_key_addresses(name: Any) -> list[dict[str, Any]]:
    """Return address records for active entities sharing the exact name key."""
    if not unique_name_proof_enabled() or not address_index_enabled():
        return []
    records = (load_registry_name_addresses().get("name_key_addresses") or {}).get(name_key(name), [])
    return _decode_address_records(records)


def registry_name_prefix_key(name: Any) -> str:
    """Return the ordered folded key before one supported operating suffix."""
    tokens = fold_tokens(name)
    while tokens and tokens[-1] in LEGAL_AND_GENERIC:
        tokens.pop()
    if not tokens or tokens[-1] not in G4_OPERATING_SUFFIXES:
        return ""
    return " ".join(tokens[:-1])


def registry_name_prefix_addresses(prefix: Any) -> list[dict[str, Any]]:
    """Return active address records whose registered name starts with prefix."""
    if not unique_name_proof_enabled() or not address_index_enabled():
        return []
    key = " ".join(fold_tokens(prefix))
    records = (load_registry_name_addresses().get("name_prefix_addresses") or {}).get(key, [])
    return _decode_address_records(records)


def _decode_address_records(records: Any) -> list[dict[str, Any]]:
    if not isinstance(records, list):
        return []
    decoded: list[dict[str, Any]] = []
    for record in records:
        if isinstance(record, dict):
            decoded.append(record)
            continue
        parent_organisation_number = ""
        if isinstance(record, (list, tuple)) and len(record) in {3, 4}:
            organisation_number, postcode, street = record[:3]
            if len(record) == 4:
                parent_organisation_number = str(record[3] or "")
        elif isinstance(record, str):
            parts = record.split("\t", 3)
            if len(parts) not in {3, 4}:
                continue
            organisation_number, postcode, street = parts
            if len(parts) == 4:
                organisation_number, postcode, street, parent_organisation_number = parts
        else:
            continue
        decoded_record = {
            "organisation_number": str(organisation_number),
            "postcode": str(postcode),
            "street": str(street),
        }
        if parent_organisation_number:
            decoded_record["parent_organisation_number"] = parent_organisation_number
        decoded.append(decoded_record)
    return decoded


def active_registry_row(row: dict[str, Any]) -> bool:
    """Conservatively retain rows not marked as dissolved or under liquidation."""
    false_when_active = (
        "konkurs", "Konkurs", "underAvvikling", "Under avvikling", "underTvangsavviklingEllerTvangsopplosning",
        "tvangsavvikletPgaManglendeSlettingDato", "erSlettet", "deleted",
    )
    if any(str(row.get(key) or "").strip().casefold() in {"true", "1", "yes", "ja"} for key in false_when_active):
        return False
    return not any(
        str(row.get(key) or "").strip()
        for key in ("slettedato", "Slettedato", "sletteDato", "deleted_at", "deletedAt")
    )


def related_registry_numbers(profile: dict[str, Any]) -> set[str]:
    """Collect parent, subunit, and group numbers allowed by existing evidence."""
    found: set[str] = {digits_only(profile.get("organisation_number"))}

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                key_text = str(key).casefold()
                if key_text in {
                    "organisasjonsnummer", "parentorganisasjonsnummer", "overordnetenhet", "organisation_number",
                }:
                    number = digits_only(value)
                    if number:
                        found.add(number)
                walk(value)
        elif isinstance(node, list):
            for child in node:
                walk(child)

    walk(((profile.get("evidence") or {}).get("group") or {}).get("value"))
    walk(((profile.get("evidence") or {}).get("locations") or {}).get("value"))
    walk(profile.get("raw") or {})
    return {number for number in found if number}


def domain_owner_guard(profile: dict[str, Any], domain: str, page_numbers: set[str]) -> dict[str, Any]:
    """Explain whether the index declares this domain for an unrelated entity."""
    index = load_registry_name_index()
    owners = set((index.get("domains") or {}).get(str(domain).casefold()) or [])
    own = digits_only(profile.get("organisation_number"))
    allowed = related_registry_numbers(profile)
    other = sorted(owner for owner in owners if owner not in allowed)
    own_on_page = bool(own and own in page_numbers)
    blocked = bool(other and not own_on_page)
    return {
        "enabled": bool(index),
        "domain": str(domain),
        "owners": sorted(owners),
        "other_owners": other,
        "allowed_related_owners": sorted(owners & allowed),
        "own_org_number_on_page": own_on_page,
        "blocked": blocked,
        "reason": "registry_domain_declared_by_different_entity" if blocked else None,
    }


__all__ = [
    "DEFAULT_REGISTRY_NAME_ADDRESSES",
    "DEFAULT_REGISTRY_NAME_INDEX",
    "DEFAULT_REGISTRY_NAME_INDEX_V2",
    "NAME_INDEX_OWN_BRANCHES_ENV",
    "REGISTRY_NAME_ADDRESSES_ENV",
    "REGISTRY_NAME_INDEX_ENV",
    "UNIQUE_NAME_PROOF_ENV",
    "address_index_enabled",
    "active_registry_row",
    "distinctive_name_tokens",
    "domain_owner_guard",
    "load_registry_name_addresses",
    "load_registry_name_index",
    "name_key",
    "registry_domains_for_row",
    "registry_name_addresses_path",
    "registry_name_key_count",
    "registry_name_key_addresses",
    "registry_name_index_path",
    "registry_name_prefix_addresses",
    "registry_name_prefix_key",
    "related_registry_numbers",
    "unique_name_proof_enabled",
]
