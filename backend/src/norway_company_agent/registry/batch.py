from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from copy import deepcopy
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from ..core.evidence import evidence, infer_extraction_method, utc_now
from ..core.evidence_archive import archive_bytes, quote_for, quote_from_json
from .contract import ALLOWED_AVAILABILITY, SCORED_EXTERNAL_FIELDS, build_contract_sections, official_website_claim_domain
from .official import BRREG_ENTITY, accounting_obligation_assessment, normalize_entity
from ..core.http import FetchResult, fetch_json, fetch_result_text
from .sampling import file_sha256, iter_bulk
from ..site_facts import parse_date, parse_datetime, suppress_unverified_site_facts


TERMINAL_STATES = {
    "complete",
    "not_applicable",
    "not_found",
    "blocked_policy",
    "blocked_robots",
    "source_error",
    "budget_exhausted",
    "submission_error",
}

STARTER_MODULES = (
    "registry",
    "accounting_obligation",
    "registry_live",
    "financials",
    "roles",
    "group",
    "locations",
    "website",
)
PRIMARY_FAMILY_MODULES = ("social_profile", "dated_news", "hiring")
STARTER_ENVELOPE_KEYS = (
    "run_id",
    "organisation_number",
    "state",
    "started_at",
    "completed_at",
    "modules",
    "profile",
)
STARTER_MODULE_KEYS = ("state", "retry_count", "final_timestamp")
MISSING_REGISTRY_UNKNOWN_FIELDS = (
    "legal_identity",
    "company_brief",
    "latest_annual_accounts",
    "accounts_history",
    "leadership",
    "registered_workplaces",
    "group_links",
    "official_website",
    "company_profiles",
    "hiring",
    "public_activity",
    "public_brand",
)
STARTER_PROFILE_KEYS = (
    "organisation_number",
    "name",
    "legal_form",
    "employees",
    "bankrupt",
    "liquidating",
    "municipality",
    "municipality_number",
    "industry_code",
    "industry_label",
    "website",
    "latest_submitted_accounts",
    "evidence",
    "run_metrics",
)
STARTER_EVIDENCE_KEYS = (
    "field",
    "status",
    "source_type",
    "source_class",
    "source_url",
    "retrieved_at",
    "value",
    "as_of",
    "note",
    "content_sha256",
    "source_row_key",
    "effective_at",
)
PRIMARY_EVIDENCE_EXTRA_KEYS = (
    "quote",
    "claim_span",
    "archive_path",
    "text_sha256",
    "text_archive_path",
)
STARTER_WEBSITE_VALUE_KEYS = (
    "requested_url",
    "final_url",
    "registered_domain",
    "title",
    "description",
    "main_text_excerpt",
    "social_links",
    "structured_organisations",
    "content_sha256",
    "extraction_state",
    "pages",
    "crawl_errors",
    "identity_assessment",
    "discovered_social_links",
    "social_link_assessments",
)
STARTER_WEBSITE_PAGE_KEYS = (
    "url",
    "title",
    "main_text_excerpt",
    "identity_text_excerpt",
    "content_sha256",
)
HYBRID_ENVELOPE_KEYS = (
    # The two rich-contract blocks are retained because the existing rich
    # checker uses them as the run/operation envelope.  The remaining keys
    # are the additive public contract described by S37 M6.
    "run",
    "claims",
    "evidence",
    "source_snapshots",
    "errors",
    "changes",
    "availability",
    "legal_name",
    "operations",
    "synthesis",
)


def _starter_website_value(value: Any, fallback_content_sha256: Any = None) -> dict[str, Any]:
    source = value if isinstance(value, dict) else {}
    projected = {
        key: deepcopy(source.get(key))
        for key in STARTER_WEBSITE_VALUE_KEYS
        if key != "pages"
    }
    for key in ("social_links", "structured_organisations", "crawl_errors", "discovered_social_links", "social_link_assessments"):
        if projected[key] is None:
            projected[key] = []
    if projected["content_sha256"] is None:
        projected["content_sha256"] = fallback_content_sha256
    pages = source.get("pages")
    projected["pages"] = [
        {key: deepcopy(page.get(key)) for key in STARTER_WEBSITE_PAGE_KEYS}
        for page in pages
        if isinstance(page, dict)
    ] if isinstance(pages, list) else []
    return projected


def _primary_claims(envelope: dict[str, Any], field: str) -> list[dict[str, Any]]:
    return [
        claim
        for claim in envelope.get("claims") or []
        if isinstance(claim, dict) and claim.get("field") == field
    ]


def _primary_evidence_by_id(envelope: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        str(row.get("id")): row
        for row in envelope.get("evidence") or []
        if isinstance(row, dict) and row.get("id")
    }


def _primary_social_url(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if "://" not in text:
        text = "https://" + text
    return text


def _primary_family_source(profile: dict[str, Any], field: str) -> dict[str, Any]:
    evidence = profile.get("evidence") if isinstance(profile.get("evidence"), dict) else {}
    source_field = {"social_profile": "website", "dated_news": "public_activity", "hiring": "hiring"}.get(field, field)
    value = evidence.get(source_field)
    return value if isinstance(value, dict) else {}


_PROFILE_EVIDENCE_FOR_SCORED_FIELD = {
    "official_website": "website",
    "social_profile": "social_profile",
    "hiring_signal": "hiring",
    "dated_news": "public_activity",
}


def profile_claim_alignment_enabled() -> bool:
    """Return whether final claim/profile availability alignment is enabled."""
    return str(os.environ.get("SIGNALPOST_PROFILE_CLAIM_ALIGNMENT", "1")).strip() != "0"


def _align_profile_evidence_with_claims(profile: dict[str, Any], claims: list[dict[str, Any]]) -> None:
    """Keep a published profile family from claiming more than its scored claim."""
    if not profile_claim_alignment_enabled():
        return
    records = profile.get("evidence") if isinstance(profile.get("evidence"), dict) else {}
    for field, module in _PROFILE_EVIDENCE_FOR_SCORED_FIELD.items():
        record = records.get(module)
        if not isinstance(record, dict) or record.get("status") != "available":
            continue
        family_claims = [claim for claim in claims if isinstance(claim, dict) and claim.get("field") == field]
        if not family_claims or any(claim.get("availability") == "available" for claim in family_claims):
            continue
        claim = family_claims[0]
        availability = str(claim.get("availability") or "not_available")
        original_value = record.get("value")
        if original_value not in (None, "", {}, []):
            record["withheld_value"] = deepcopy(original_value)
        record["value"] = None
        record["status"] = availability
        if "state" in record:
            record["state"] = availability
        if "detail_state" in record:
            record["detail_state"] = availability
        record["note"] = str(claim.get("note") or record.get("note") or "Claim withheld by the final publication gate.")


def _primary_family_projection(envelope: dict[str, Any]) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Project rich family claims into additive starter-profile blocks."""
    profile = envelope.get("profile") if isinstance(envelope.get("profile"), dict) else {}
    evidence_by_id = _primary_evidence_by_id(envelope)
    blocks: dict[str, dict[str, Any]] = {}

    def proof_for(claim: dict[str, Any]) -> dict[str, Any]:
        for reference in claim.get("evidence_ids") or []:
            row = evidence_by_id.get(str(reference))
            if row:
                return row
        return {}

    def base_block(field: str, value: Any) -> dict[str, Any]:
        claim_field = {"hiring": "hiring_signal"}.get(field, field)
        claims = _primary_claims(envelope, claim_field)
        available = [claim for claim in claims if claim.get("availability") == "available" and claim.get("value") not in (None, "")]
        source = _primary_family_source(profile, field)
        empty_verified_social = field == "social_profile" and not (
            isinstance(value, dict) and isinstance(value.get("profiles"), list) and value["profiles"]
        )
        if empty_verified_social:
            # The social-family row is derived from website evidence, but an
            # available website is not evidence of a verified social profile.
            # Keep the primary row aligned with the scored claim instead of
            # relabelling an empty projection as available.
            available = []
        proof = proof_for(available[0]) if available else {}
        status = "available" if available else str(source.get("status") or "not_available")
        if empty_verified_social:
            status = "not_available"
        if status == "not_found":
            status = "not_available"
        if status in {"source_error", "failed"}:
            status = "failed"
        if status in {"blocked_robots", "blocked_policy", "blocked"}:
            status = "blocked"
        evidence_ids: list[str] = []
        for claim in available:
            for reference in claim.get("evidence_ids") or []:
                if reference not in evidence_ids:
                    evidence_ids.append(reference)
        source_row = proof or source
        result = {
            "field": field,
            "state": status,
            "status": status,
            "source_type": source_row.get("source_type") or source_row.get("source_class") or "company_owned",
            "source_class": source_row.get("source_class") or source_row.get("source_type") or "company_owned",
            "source_url": source_row.get("source_url") or None,
            "retrieved_at": source_row.get("retrieved_at") or None,
            "value": value if available else None,
            "content_sha256": source_row.get("content_sha256") or None,
            "evidence_ids": evidence_ids,
            "detail_state": (available[0].get("detail_state") if available else "not_available" if empty_verified_social else source.get("status")) or status,
        }
        if field == "hiring" and status == "available":
            result["extraction_method"] = source_row.get("extraction_method") or infer_extraction_method(
                str(source_row.get("source_type") or source_row.get("source_class") or ""), field="hiring"
            )
        if source_row.get("quote") is not None:
            result["quote"] = deepcopy(source_row["quote"])
        if isinstance(source_row.get("quote"), dict) and source_row["quote"].get("exact"):
            # A primary claim span is the same literal receipt as its quote;
            # do not carry a legacy/fallback span without the receipt that
            # makes it checkable.
            result["claim_span"] = source_row["quote"]["exact"]
        for key in ("text_sha256", "archive_path", "text_archive_path", "hash_basis"):
            if source_row.get(key) is not None:
                result[key] = source_row[key]
        if not available:
            note = next((str(claim.get("note")) for claim in claims if claim.get("note")), None) or source.get("note")
            if empty_verified_social:
                note = "No company-owned social profile was verified."
            if note:
                result["note"] = note
        return result

    social_profiles: list[dict[str, Any]] = []
    for claim in _primary_claims(envelope, "social_profile"):
        if claim.get("availability") != "available" or claim.get("value") in (None, ""):
            continue
        url = _primary_social_url(claim.get("value"))
        if not url or any(item["url"].casefold() == url.casefold() for item in social_profiles):
            continue
        proof = proof_for(claim)
        parsed = urllib.parse.urlparse(url)
        host = (parsed.hostname or "").casefold().removeprefix("www.")
        platform = str(claim.get("match_key") or host).split(".", 1)[0]
        social_profiles.append({
            "platform": platform,
            "url": url,
            "found_on_url": proof.get("source_url") or None,
            "match_basis": claim.get("match_basis") or "verified_company_site_link",
        })

    news_items: list[dict[str, Any]] = []
    for claim in _primary_claims(envelope, "dated_news"):
        if claim.get("availability") != "available":
            continue
        details = claim.get("value_details") if isinstance(claim.get("value_details"), dict) else {}
        proof = proof_for(claim)
        title = details.get("title") or str(claim.get("value") or "").rsplit(" (", 1)[0]
        url = details.get("url") or proof.get("source_url")
        published_at = details.get("published_at") or proof.get("effective_at")
        if not title or not url or not published_at:
            continue
        news_items.append({
            "title": title,
            "url": url,
            "published_at": published_at,
            "source_url": proof.get("source_url") or url,
        })
    news_items.sort(key=lambda item: str(item.get("published_at") or ""), reverse=True)
    news_items = news_items[:20]

    careers_url: str | None = None
    postings: list[dict[str, Any]] = []
    nav_ads: list[dict[str, Any]] = []
    for claim in _primary_claims(envelope, "hiring_signal"):
        if claim.get("availability") != "available":
            continue
        details = claim.get("value_details") if isinstance(claim.get("value_details"), dict) else {}
        proof = proof_for(claim)
        if details.get("kind") == "careers_page":
            careers_url = careers_url or str(claim.get("value") or "")
            continue
        item = {
            "title": details.get("title") or str(claim.get("value") or ""),
            "url": claim.get("value"),
            "published_at": proof.get("effective_at") or None,
        }
        source_class = str(proof.get("source_class") or "").casefold()
        (nav_ads if "nav" in source_class else postings).append(item)

    hiring_value = {"careers_url": careers_url, "postings": postings, "nav_ads": nav_ads}
    blocks["social_profile"] = base_block("social_profile", {"profiles": social_profiles})
    blocks["dated_news"] = base_block("dated_news", {"items": news_items})
    blocks["hiring"] = base_block("hiring", hiring_value)

    website = _primary_family_source(profile, "social_profile")
    website_value = website.get("value") if isinstance(website.get("value"), dict) else {}
    website_url = website_value.get("final_url") if website.get("status") == "available" else None
    signals = {
        "website_url": website_url,
        "social_urls": [item["url"] for item in social_profiles],
        "news_items": news_items,
        "hiring_url": careers_url,
    }
    return blocks, signals


def _merge_primary_social_links(website_value: Any, profiles: list[dict[str, Any]]) -> None:
    if not isinstance(website_value, dict):
        return
    for key in ("social_links", "discovered_social_links"):
        values = website_value.get(key)
        if not isinstance(values, list):
            values = []
            website_value[key] = values
        existing = {str(item.get("url") or "").casefold() for item in values if isinstance(item, dict)}
        for profile in profiles:
            url = str(profile.get("url") or "")
            if not url or url.casefold() in existing:
                continue
            values.append({"platform": profile.get("platform"), "url": url})
            existing.add(url.casefold())


def _starter_evidence_record(
    module: str,
    record: dict[str, Any] | None,
    *,
    completed_at: str,
    proof: dict[str, Any] | None = None,
    primary_quotes: bool = True,
) -> dict[str, Any]:
    source = record if isinstance(record, dict) else {}
    projected = {
        key: deepcopy(source.get(key))
        for key in STARTER_EVIDENCE_KEYS
    }
    projected["field"] = projected["field"] or module
    projected["retrieved_at"] = projected["retrieved_at"] or completed_at
    if str(projected.get("status") or "") != "available":
        # The starter uses null for an unavailable evidence value. Keep its
        # historical status vocabulary unchanged. A C5-withheld diagnostic is
        # retained under the same value slot while the status is unavailable.
        withheld = source.get("withheld_value")
        if withheld is None:
            projected["value"] = None
        elif module == "website":
            projected["value"] = _starter_website_value(withheld, projected["content_sha256"])
        else:
            projected["value"] = deepcopy(withheld)
    elif module == "website":
        projected["value"] = _starter_website_value(projected["value"], projected["content_sha256"])
        # The starter does not require this receipt field, but SignalPost's
        # primary output does for every published website row. Keep it as an
        # additive path so the original starter fields remain byte-compatible.
        if primary_quotes:
            projected["extraction_method"] = source.get("extraction_method") or infer_extraction_method(
                str(projected.get("source_type") or ""), field=str(projected.get("field") or module)
            )
    if str(projected.get("status") or "") == "available" and primary_quotes:
        # The starter key set remains unchanged. These additive receipt fields
        # mirror the rich sidecar's row so primary consumers can check the same
        # archived body rather than a second, synthetic citation.
        for key in PRIMARY_EVIDENCE_EXTRA_KEYS:
            value = (proof or {}).get(key)
            if value is None:
                value = source.get(key)
            if value is not None:
                projected[key] = deepcopy(value)
        quote = projected.get("quote")
        if isinstance(quote, dict) and quote.get("exact"):
            projected["claim_span"] = str(quote["exact"])
    return projected


def _primary_switch_enabled(name: str, default: bool = True) -> bool:
    return str(os.environ.get(name, "1" if default else "0")).strip() != "0"


_PRIMARY_MODULE_CLAIM_FIELDS = {
    "registry": ("legal_identity",),
    "registry_live": ("legal_identity",),
    "financials": ("latest_annual_accounts", "accounts_history"),
    "roles": ("leadership",),
    "group": ("group_links",),
    "locations": ("registered_workplaces",),
    "website": ("official_website", "public_brand", "company_profiles"),
}


def _primary_module_proof(envelope: dict[str, Any], module: str, record: dict[str, Any] | None) -> dict[str, Any]:
    """Find a sidecar receipt for a primary module without changing its value."""
    source = record if isinstance(record, dict) else {}
    rows = _primary_evidence_by_id(envelope)
    candidates: list[dict[str, Any]] = []
    for field in _PRIMARY_MODULE_CLAIM_FIELDS.get(module, ()):
        for claim in _primary_claims(envelope, field):
            for reference in claim.get("evidence_ids") or []:
                row = rows.get(str(reference))
                if row:
                    candidates.append(row)
    if not candidates:
        return {}

    source_url = str(source.get("source_url") or "")
    source_hash = str(source.get("content_sha256") or "")

    def score(row: dict[str, Any]) -> tuple[int, int, int, int]:
        return (
            int(bool(row.get("quote"))) * 8,
            int(str(row.get("source_url") or "") == source_url) * 4,
            int(str(row.get("content_sha256") or "") == source_hash) * 2,
            int(bool(row.get("archive_path") or row.get("text_archive_path"))),
        )

    return max(candidates, key=score)


def to_starter_envelope(
    envelope: dict[str, Any],
    *,
    primary_families: bool = True,
    primary_quotes: bool = True,
) -> dict[str, Any]:
    """Project a rich terminal envelope to the starter kit's exact public shape."""
    source = envelope if isinstance(envelope, dict) else {}
    profile_source = source.get("profile") if isinstance(source.get("profile"), dict) else {}
    evidence_source = profile_source.get("evidence") if isinstance(profile_source.get("evidence"), dict) else {}
    completed_at = str(source.get("completed_at") or "")

    modules_source = source.get("modules") if isinstance(source.get("modules"), dict) else {}
    modules: dict[str, dict[str, Any]] = {}
    for module in STARTER_MODULES:
        module_source = modules_source.get(module) if isinstance(modules_source.get(module), dict) else {}
        record = evidence_source.get(module) if isinstance(evidence_source.get(module), dict) else None
        modules[module] = {
            "state": module_source.get("state") or evidence_terminal_state(record),
            "retry_count": int(module_source.get("retry_count") or (record or {}).get("retry_count") or 0),
            "final_timestamp": module_source.get("final_timestamp") or (record or {}).get("retrieved_at") or completed_at,
        }

    profile = {
        key: deepcopy(profile_source.get(key))
        for key in STARTER_PROFILE_KEYS
        if key != "evidence"
    }
    profile["evidence"] = {
        module: _starter_evidence_record(
            module,
            evidence_source.get(module),
            completed_at=completed_at,
            proof=_primary_module_proof(source, module, evidence_source.get(module)),
            primary_quotes=primary_quotes,
        )
        for module in STARTER_MODULES
    }
    if primary_families:
        family_blocks, signals = _primary_family_projection(source)
        website_record = profile["evidence"].get("website") or {}
        website_value = website_record.get("value")
        social_value = family_blocks["social_profile"].get("value") or {}
        _merge_primary_social_links(website_value, social_value.get("profiles") or [])
        profile["evidence"].update(family_blocks)
        profile["signals"] = signals
    return {
        "run_id": deepcopy(source.get("run_id")),
        "organisation_number": deepcopy(source.get("organisation_number")),
        "state": deepcopy(source.get("state")),
        "started_at": deepcopy(source.get("started_at")),
        "completed_at": deepcopy(source.get("completed_at")),
        "modules": modules,
        "profile": profile,
    }


def _mapped_availability(record: dict[str, Any] | None) -> str:
    """Map internal evidence states without changing starter state fields."""
    status = str((record or {}).get("status") or "")
    if status == "available":
        return "available"
    if status in {"not_found", "not_available", "not_fetched", "not_checked"}:
        return "not_available"
    if status == "blocked" or status in {"blocked_robots", "blocked_policy"}:
        return "blocked"
    if status == "not_applicable":
        return "not_applicable"
    if status == "ambiguous":
        return "ambiguous"
    return "failed"


_HYBRID_EVIDENCE_KEYS = (
    "source_url",
    "retrieved_at",
    "content_sha256",
    "claim_span",
    "effective_at",
    "source_class",
    "extraction_method",
)


def _hybrid_evidence_valid(row: dict[str, Any]) -> bool:
    """Return whether an available hybrid claim has publishable proof."""
    parsed = urllib.parse.urlparse(str(row.get("source_url") or ""))
    content_hash = str(row.get("content_sha256") or "")
    return (
        parsed.scheme in {"http", "https"}
        and bool(parsed.hostname)
        and len(content_hash) == 64
        and content_hash.casefold() != hashlib.sha256(b"").hexdigest()
        and all(character in "0123456789abcdefABCDEF" for character in content_hash)
        and bool(str(row.get("claim_span") or "").strip())
        and bool(str(row.get("retrieved_at") or "").strip())
    )


def _hybrid_evidence_rows(envelope: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Deduplicate rich evidence while retaining every old-id reference."""
    rows: list[dict[str, Any]] = []
    aliases: dict[str, str] = {}
    seen: dict[str, str] = {}
    for item in envelope.get("evidence") or []:
        if not isinstance(item, dict):
            continue
        row = deepcopy(item)
        row.setdefault("id", "")
        for key in _HYBRID_EVIDENCE_KEYS:
            row.setdefault(key, None)
        fingerprint = json.dumps(
            {key: row.get(key) for key in _HYBRID_EVIDENCE_KEYS},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
        prior_id = seen.get(fingerprint)
        if prior_id:
            if row.get("id"):
                aliases[str(row["id"])] = prior_id
            continue
        identifier = str(row.get("id") or "ev-hybrid-" + hashlib.sha256(fingerprint.encode()).hexdigest()[:16])
        row["id"] = identifier
        archive_path = row.get("archive_path") or row.get("text_archive_path")
        if archive_path and not row.get("snapshot_path"):
            archive = Path(str(archive_path))
            evidence_root = Path(os.environ.get("SIGNALPOST_EVIDENCE_DIR", "out/evidence"))
            try:
                snapshot_path = archive.relative_to(evidence_root)
            except ValueError:
                parts = archive.parts
                if "evidence" in parts:
                    snapshot_path = Path(*parts[parts.index("evidence") + 1:])
                else:
                    snapshot_path = archive
            row["snapshot_path"] = snapshot_path.as_posix()
        seen[fingerprint] = identifier
        if item.get("id"):
            aliases[str(item["id"])] = identifier
        rows.append(row)
    return rows, aliases


def _hybrid_claim_index(envelope: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    indexed: dict[str, list[dict[str, Any]]] = {}
    for item in envelope.get("claims") or []:
        if isinstance(item, dict):
            indexed.setdefault(str(item.get("field") or ""), []).append(item)
    return indexed


def _hybrid_atomic_claim(
    *,
    field: str,
    value: Any,
    source_claim: dict[str, Any] | None,
    aliases: dict[str, str],
    evidence_by_id: dict[str, dict[str, Any]],
    details: dict[str, Any] | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    """Build one atomic claim and enforce the null/availability invariant."""
    source = source_claim if isinstance(source_claim, dict) else {}
    availability = str(source.get("availability") or "not_checked")
    if availability not in ALLOWED_AVAILABILITY:
        availability = "not_checked"
    references = []
    for reference in source.get("evidence_ids") or []:
        mapped = aliases.get(str(reference), str(reference))
        if mapped in evidence_by_id and mapped not in references:
            references.append(mapped)
    reason = note or str(source.get("note") or "")
    if availability == "available":
        scored_string = field not in SCORED_EXTERNAL_FIELDS or (isinstance(value, str) and bool(value.strip()))
        if value is None or not scored_string or not references or not all(_hybrid_evidence_valid(evidence_by_id[reference]) for reference in references):
            availability = "not_available"
            value = None
            references = []
            reason = reason or "Evidence failed hybrid verifiability checks."
    elif availability != "ambiguous":
        value = None
    claim = {
        "field": field,
        "value": value,
        "availability": availability,
        "confidence": 1.0 if availability == "available" else 0.0,
        "evidence_ids": references,
    }
    if "url" in source:
        claim["url"] = deepcopy(source["url"])
    if reason:
        claim["note"] = reason
    if details:
        claim.update(deepcopy(details))
    return claim


def _hybrid_first(index: dict[str, list[dict[str, Any]]], *fields: str) -> dict[str, Any] | None:
    for field in fields:
        values = index.get(field) or []
        if values:
            return values[0]
    return None


def _hybrid_record_value(record: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in record and record.get(key) not in (None, ""):
            return record.get(key)
    return None


def _hybrid_period(record: dict[str, Any]) -> dict[str, Any]:
    period = record.get("period") or record.get("reporting_period") or {}
    if not isinstance(period, dict):
        return {"start": None, "end": period}
    return {
        "start": period.get("fraDato") or period.get("fra_dato") or period.get("start"),
        "end": period.get("tilDato") or period.get("til_dato") or period.get("end"),
    }


def _hybrid_atomic_claims(
    envelope: dict[str, Any],
    evidence_rows: list[dict[str, Any]],
    aliases: dict[str, str],
) -> list[dict[str, Any]]:
    """Project the rich contract into stable, one-fact claim rows."""
    profile = envelope.get("profile") if isinstance(envelope.get("profile"), dict) else {}
    profile_evidence = profile.get("evidence") if isinstance(profile.get("evidence"), dict) else {}
    index = _hybrid_claim_index(envelope)
    evidence_by_id = {str(row.get("id")): row for row in evidence_rows if row.get("id")}
    claims: list[dict[str, Any]] = []

    identity_claim = _hybrid_first(index, "legal_identity")
    identity_value = (identity_claim or {}).get("value") if identity_claim else {}
    identity_value = identity_value if isinstance(identity_value, dict) else {}
    identity_values = {
        "legal_name": _hybrid_record_value(identity_value, "name") or profile.get("name"),
        "legal_form": _hybrid_record_value(identity_value, "legal_form") or profile.get("legal_form"),
        "industry_code": _hybrid_record_value(identity_value.get("industry") if isinstance(identity_value.get("industry"), dict) else {}, "kode", "code") or profile.get("industry_code"),
        "registered_employees": _hybrid_record_value(identity_value, "employees") if "employees" in identity_value else profile.get("employees"),
        "bankrupt": identity_value["bankrupt"] if "bankrupt" in identity_value else profile.get("bankrupt"),
        "liquidating": identity_value["liquidating"] if "liquidating" in identity_value else profile.get("liquidating"),
    }
    for field, value in identity_values.items():
        claims.append(_hybrid_atomic_claim(field=field, value=value, source_claim=identity_claim, aliases=aliases, evidence_by_id=evidence_by_id))

    brand_claim = _hybrid_first(index, "public_brand")
    brand_value = (brand_claim or {}).get("value") if brand_claim else {}
    if isinstance(brand_value, dict):
        for field, key in (("public_brand_title", "title"), ("public_brand_description", "description")):
            if brand_value.get(key) not in (None, ""):
                claims.append(_hybrid_atomic_claim(field=field, value=brand_value.get(key), source_claim=brand_claim, aliases=aliases, evidence_by_id=evidence_by_id))

    brief_claim = _hybrid_first(index, "company_brief")
    if brief_claim:
        claims.append(_hybrid_atomic_claim(field="company_brief", value=brief_claim.get("value"), source_claim=brief_claim, aliases=aliases, evidence_by_id=evidence_by_id))

    financial_source = profile_evidence.get("financials") if isinstance(profile_evidence.get("financials"), dict) else {}
    financial_value = financial_source.get("value") if isinstance(financial_source.get("value"), dict) else {}
    financial_records = financial_value.get("records") if isinstance(financial_value.get("records"), list) else []
    financial_claim = _hybrid_first(index, "latest_annual_accounts", "accounts_history")
    metrics = ("revenue", "operating_result", "profit_before_tax", "annual_result", "assets", "equity", "debt")
    for record in financial_records:
        if not isinstance(record, dict):
            continue
        for metric in metrics:
            if metric not in record or record.get(metric) is None:
                continue
            period = _hybrid_period(record)
            claims.append(_hybrid_atomic_claim(
                field="financial_figure",
                value=record.get(metric),
                source_claim=financial_claim,
                aliases=aliases,
                evidence_by_id=evidence_by_id,
                details={"value_details": {"metric": metric, "reporting_period": period, "account_type": record.get("account_type"), "record_id": record.get("record_id")}},
            ))
    if not financial_records and financial_claim:
        claims.append(_hybrid_atomic_claim(field="financial_figure", value=None, source_claim=financial_claim, aliases=aliases, evidence_by_id=evidence_by_id, note="No financial records were returned by the checked source."))
    if financial_claim and financial_claim.get("availability") == "ambiguous":
        # Preserve stale-vs-registry financials and their explanatory note so
        # an ambiguous claim is distinguishable from an unavailable one.
        claims.append(_hybrid_atomic_claim(
            field="latest_annual_accounts",
            value=financial_claim.get("value"),
            source_claim=financial_claim,
            aliases=aliases,
            evidence_by_id=evidence_by_id,
        ))

    roles_claim = _hybrid_first(index, "leadership")
    roles_source = profile_evidence.get("roles") if isinstance(profile_evidence.get("roles"), dict) else {}
    roles_value = roles_source.get("value") if isinstance(roles_source.get("value"), dict) else {}
    roles = roles_value.get("roles") if isinstance(roles_value.get("roles"), list) else []
    seen_roles: set[tuple[str, str]] = set()
    for role in roles:
        if not isinstance(role, dict):
            continue
        key = (str(role.get("role_code") or "").casefold(), str(role.get("name") or "").casefold())
        if key in seen_roles:
            continue
        seen_roles.add(key)
        claims.append(_hybrid_atomic_claim(field="role", value=role, source_claim=roles_claim, aliases=aliases, evidence_by_id=evidence_by_id, details={"value_details": {"role_code": role.get("role_code"), "name": role.get("name")}}))
    if not roles and roles_claim:
        claims.append(_hybrid_atomic_claim(field="role", value=None, source_claim=roles_claim, aliases=aliases, evidence_by_id=evidence_by_id, note="No roles were returned by the checked source."))

    locations_claim = _hybrid_first(index, "registered_workplaces")
    locations_source = profile_evidence.get("locations") if isinstance(profile_evidence.get("locations"), dict) else {}
    locations_value = locations_source.get("value") if isinstance(locations_source.get("value"), dict) else {}
    locations = locations_value.get("locations") if isinstance(locations_value.get("locations"), list) else []
    seen_locations: set[str] = set()
    for location in locations:
        if not isinstance(location, dict):
            continue
        key = str(location.get("organisation_number") or location.get("orgnr") or "")
        if key and key in seen_locations:
            continue
        if key:
            seen_locations.add(key)
        claims.append(_hybrid_atomic_claim(field="registered_workplace", value=location, source_claim=locations_claim, aliases=aliases, evidence_by_id=evidence_by_id, details={"value_details": {"organisation_number": key}}))
    if not locations and locations_claim:
        claims.append(_hybrid_atomic_claim(field="registered_workplace", value=None, source_claim=locations_claim, aliases=aliases, evidence_by_id=evidence_by_id, note="No registered workplaces were returned by the checked source."))

    website_claim = _hybrid_first(index, "official_website")
    if website_claim:
        claims.append(_hybrid_atomic_claim(field="official_website", value=website_claim.get("value"), source_claim=website_claim, aliases=aliases, evidence_by_id=evidence_by_id, details={"value_details": website_claim.get("value_details")} if website_claim.get("value_details") is not None else None))

    social_claims = [item for item in index.get("social_profile") or [] if isinstance(item, dict)]
    for social_claim in social_claims:
        claims.append(_hybrid_atomic_claim(field="social_profile", value=social_claim.get("value"), source_claim=social_claim, aliases=aliases, evidence_by_id=evidence_by_id, details={"match_key": social_claim.get("match_key")} if social_claim.get("match_key") else None))
    if not social_claims:
        source = _hybrid_first(index, "company_profiles")
        if source:
            claims.append(_hybrid_atomic_claim(field="social_profile", value=None, source_claim=source, aliases=aliases, evidence_by_id=evidence_by_id, note="No company-owned social profile link was verified."))

    hiring_claims = [item for item in index.get("hiring_signal") or [] if isinstance(item, dict)]
    for hiring_claim in hiring_claims:
        details = hiring_claim.get("value_details") if isinstance(hiring_claim.get("value_details"), dict) else {}
        claims.append(_hybrid_atomic_claim(field="hiring_signal", value=hiring_claim.get("value"), source_claim=hiring_claim, aliases=aliases, evidence_by_id=evidence_by_id, details={"value_details": details}))
    if not hiring_claims:
        source = _hybrid_first(index, "hiring", "nav_jobs")
        if source:
            claims.append(_hybrid_atomic_claim(field="hiring_signal", value=None, source_claim=source, aliases=aliases, evidence_by_id=evidence_by_id, note="No verified careers page or posting was returned by the checked sources."))

    news_claims = [item for item in index.get("dated_news") or [] if isinstance(item, dict)]
    for news_claim in news_claims:
        details = news_claim.get("value_details") if isinstance(news_claim.get("value_details"), dict) else {}
        published_at = details.get("published_at")
        title = details.get("title")
        value = news_claim.get("value")
        if title and published_at:
            value = f"{title} ({published_at})"
        claims.append(_hybrid_atomic_claim(field="dated_news", value=value, source_claim=news_claim, aliases=aliases, evidence_by_id=evidence_by_id, details={"value_details": details}))
    if not news_claims:
        source = _hybrid_first(index, "public_activity")
        if source:
            claims.append(_hybrid_atomic_claim(field="dated_news", value=None, source_claim=source, aliases=aliases, evidence_by_id=evidence_by_id, note="No dated company-owned news item was verified."))

    activity_claims = [item for item in index.get("dated_activity") or [] if isinstance(item, dict)]
    for activity_claim in activity_claims:
        details = activity_claim.get("value_details") if isinstance(activity_claim.get("value_details"), dict) else {}
        claims.append(_hybrid_atomic_claim(field="dated_activity", value=activity_claim.get("value"), source_claim=activity_claim, aliases=aliases, evidence_by_id=evidence_by_id, details={"value_details": details}))

    refresh_claim = _hybrid_first(index, "refresh_metadata")
    if refresh_claim:
        claims.append(_hybrid_atomic_claim(field="refresh_metadata", value=refresh_claim.get("value"), source_claim=refresh_claim, aliases=aliases, evidence_by_id=evidence_by_id))
    return claims


def _hybrid_snapshots(evidence_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    snapshots: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in evidence_rows:
        fingerprint = json.dumps(
            {key: row.get(key) for key in ("source_url", "retrieved_at", "content_sha256")},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
        if fingerprint in seen:
            continue
        seen.add(fingerprint)
        snapshot_id = "snapshot-" + hashlib.sha256(fingerprint.encode()).hexdigest()[:16]
        snapshots.append({
            "id": snapshot_id,
            "source_url": row.get("source_url"),
            "retrieved_at": row.get("retrieved_at"),
            "content_sha256": row.get("content_sha256"),
            "effective_at": row.get("effective_at"),
            "source_class": row.get("source_class"),
            "extraction_method": row.get("extraction_method"),
        })
    return snapshots


def to_hybrid_envelope(envelope: dict[str, Any]) -> dict[str, Any]:
    """Add the S37 atomic contract without changing the starter projection."""
    source = envelope if isinstance(envelope, dict) else {}
    result = to_starter_envelope(
        source,
        primary_families=_primary_switch_enabled("SIGNALPOST_PRIMARY_FAMILIES"),
        primary_quotes=_primary_switch_enabled("SIGNALPOST_PRIMARY_QUOTES"),
    )
    evidence_rows, aliases = _hybrid_evidence_rows(source)
    claims = _hybrid_atomic_claims(source, evidence_rows, aliases)
    availability_counts: Counter[str] = Counter(str(item.get("availability") or "not_checked") for item in claims)
    availability_by_field: dict[str, Any] = {}
    for item in claims:
        field = str(item.get("field") or "")
        value = item.get("availability")
        if field not in availability_by_field:
            availability_by_field[field] = value
        elif isinstance(availability_by_field[field], list):
            availability_by_field[field].append(value)
        else:
            availability_by_field[field] = [availability_by_field[field], value]
    result.update({
        "run": deepcopy(source.get("run") or {}),
        "claims": claims,
        "evidence": evidence_rows,
        "source_snapshots": _hybrid_snapshots(evidence_rows),
        "errors": deepcopy(source.get("errors") or []),
        "changes": deepcopy(source.get("changes") or []),
        "availability": {"by_field": availability_by_field, "counts": dict(sorted(availability_counts.items()))},
        "legal_name": deepcopy((source.get("profile") or {}).get("name")),
        "operations": deepcopy(source.get("operations") or {}),
    })
    if "synthesis" in source:
        result["synthesis"] = deepcopy(source["synthesis"])
    return result


def _value_has_reporting_period(value: Any) -> bool:
    if isinstance(value, dict):
        if value.get("period") or value.get("reporting_period"):
            return True
        records = value.get("records")
        if isinstance(records, list):
            return any(isinstance(item, dict) and (item.get("period") or item.get("reporting_period")) for item in records)
    if isinstance(value, list):
        return any(_value_has_reporting_period(item) for item in value)
    return False


def _comparable_datetime(value: Any) -> datetime | None:
    parsed = parse_datetime(value)
    if not parsed:
        return None
    try:
        if len(parsed) == 10:
            return datetime.fromisoformat(parsed).replace(tzinfo=timezone.utc)
        result = datetime.fromisoformat(parsed)
        if result.tzinfo is None:
            result = result.replace(tzinfo=timezone.utc)
        return result.astimezone(timezone.utc)
    except ValueError:
        return None


INPUT_ORGANISATION_KEYS = {
    "organisationnumber",
    "organisasjonsnummer",
    "orgnr",
    "orgnumber",
    "organizationnumber",
    "organisationnumber",
    "id",
}
INPUT_LIST_KEYS = {
    "organisationnumbers",
    "organisasjonsnumre",
    "organisations",
    "organizations",
    "companies",
    "items",
    "rows",
    "data",
}


def _input_key(value: Any) -> str:
    return "".join(character for character in str(value or "").casefold() if character.isalnum())


def _json_input_values(body: Any) -> list[Any] | None:
    if isinstance(body, list):
        return body
    if not isinstance(body, dict):
        return None
    if any(_input_key(key) in INPUT_ORGANISATION_KEYS for key in body):
        return [body]
    for key, value in body.items():
        if _input_key(key) in INPUT_LIST_KEYS and isinstance(value, list):
            return value
    return None


def _sniff_input_values(text: str, *, tolerant: bool) -> list[Any]:
    clean_text = text.lstrip("\ufeff")
    stripped = clean_text.strip()
    if stripped:
        try:
            body = json.loads(stripped)
        except json.JSONDecodeError:
            body = None
        else:
            values = _json_input_values(body)
            if values is not None:
                return values
            error = TypeError("JSON organisation input must be a list, an organisation object, or an object containing a list")
            if not tolerant:
                raise error
            return [{"_input_error": {"kind": "malformed_json", "detail": str(error)}}]

    lines = clean_text.splitlines()
    json_lines: list[Any] = []
    json_line_errors: list[dict[str, Any]] = []
    for line_number, line in enumerate(lines, 1):
        if not line.strip():
            if tolerant:
                json_line_errors.append({"_input_error": {"kind": "empty_line", "line": line_number}})
            continue
        try:
            json_lines.append(json.loads(line))
        except json.JSONDecodeError as exc:
            json_line_errors.append({"_input_error": {"kind": "malformed_json", "line": line_number, "detail": str(exc)}})
    if json_lines and not json_line_errors:
        return json_lines
    if json_line_errors and json_lines and all(isinstance(value, (dict, list, str, int)) for value in json_lines):
        # A JSONL file with a malformed row remains one row per input in tolerant mode.
        if tolerant:
            output: list[Any] = []
            for line_number, line in enumerate(lines, 1):
                if not line.strip():
                    output.append({"_input_error": {"kind": "empty_line", "line": line_number}})
                else:
                    try:
                        output.append(json.loads(line))
                    except json.JSONDecodeError as exc:
                        output.append({"_input_error": {"kind": "malformed_json", "line": line_number, "detail": str(exc)}})
            return output

    if stripped:
        try:
            sample = "\n".join(lines[:10])
            dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
            rows = list(csv.DictReader(io.StringIO(clean_text), dialect=dialect))
        except (csv.Error, TypeError):
            rows = []
        if rows and any(_input_key(key) in INPUT_ORGANISATION_KEYS for key in (rows[0] or {})):
            return rows

    if not tolerant and json_line_errors:
        raise ValueError(str(json_line_errors[0]["_input_error"]))
    return [{"value": line.strip(), "_line": line_number} if tolerant else line.strip() for line_number, line in enumerate(lines, 1) if line.strip() or tolerant]


def _raw_input_organisation_number(value: Any) -> Any:
    if not isinstance(value, dict):
        return value
    for key, candidate in value.items():
        if _input_key(key) in INPUT_ORGANISATION_KEYS and candidate not in (None, ""):
            return candidate
    if "value" in value:
        return value.get("value")
    return ""


def _normalise_input_organisation_number(raw_value: Any) -> tuple[str, bool]:
    raw_org = str(raw_value or "").strip()
    normalized_org = "".join(character for character in raw_org if character.isdigit())
    formatting_only = bool(raw_org) and all(character.isdigit() or character.isspace() or character in {"-", "."} for character in raw_org)
    if formatting_only and len(normalized_org) in {8, 9}:
        return normalized_org.zfill(9), True
    return "", False


def read_organisation_inputs(path: str | Path, *, tolerant: bool = False) -> list[dict[str, Any]]:
    source = Path(path)
    text = source.read_text(encoding="utf-8")
    values = _sniff_input_values(text, tolerant=tolerant)
    records = []
    seen: set[str] = set()
    for value in values:
        metadata = value if isinstance(value, dict) else {}
        if metadata.get("_input_error"):
            if not tolerant:
                raise ValueError(str(metadata["_input_error"]))
            records.append({"organisation_number": "", "input_error": metadata["_input_error"]})
            continue
        raw_org = _raw_input_organisation_number(value)
        raw_org_text = str(raw_org or "").strip()
        org, valid = _normalise_input_organisation_number(raw_org)
        if not org:
            if not tolerant:
                raise ValueError(f"Invalid Norwegian organisation number: {value!r}")
            records.append({"organisation_number": "", "input_error": {"kind": "invalid_organisation_number", "value": raw_org_text}})
            continue
        record = {"organisation_number": org}
        if org in seen:
            if not tolerant:
                raise ValueError(f"Duplicate organisation number: {org}")
            record["input_error"] = {"kind": "duplicate_input", "organisation_number": org}
        seen.add(org)
        if isinstance(value, dict):
            for key in ("evaluation_split", "sample_slice"):
                if value.get(key) is not None:
                    record[key] = value[key]
        records.append(record)
    orgs = [record["organisation_number"] for record in records if record.get("organisation_number") and not record.get("input_error")]
    if not tolerant and len(orgs) != len(set(orgs)):
        raise ValueError("Organisation-number input contains duplicates")
    return records


def _missing_registry_profile(org: str, *, note: str) -> dict[str, Any]:
    return {
        "organisation_number": org,
        "name": None,
        "raw": {},
        "_missing_registry": True,
        "evidence": {
            "registry": evidence("registry", "not_found", "official_registry_live", BRREG_ENTITY.format(org=org), note=note, source_row_key=org),
            "accounting_obligation": evidence("accounting_obligation", "not_found", "official_registry_live", BRREG_ENTITY.format(org=org), note=note, source_row_key=org),
        },
    }


def _profile_from_live_registry_result(org: str, result: FetchResult) -> dict[str, Any]:
    if result.status != 200 or not isinstance(result.body, dict):
        return _missing_registry_profile(org, note=result.error or f"Brreg live lookup HTTP {result.status}")
    normalized = normalize_entity(result.body)
    if str(normalized.get("organisation_number") or "") != org:
        return _missing_registry_profile(org, note="Brreg live lookup returned a different organisation number")
    address = normalized.get("business_address") or {}
    industry = normalized.get("industry") or {}
    raw = dict(result.body)
    raw.update({
        "organisasjonsnummer": org,
        "navn": normalized.get("name") or "",
        "organisasjonsform.kode": normalized.get("legal_form") or "",
        "antallAnsatte": normalized.get("employees"),
        "hjemmeside": normalized.get("website") or "",
        "forretningsadresse.kommune": address.get("kommune") if isinstance(address, dict) else "",
        "forretningsadresse.kommunenummer": address.get("kommunenummer") if isinstance(address, dict) else "",
        "naeringskode1.kode": industry.get("kode") if isinstance(industry, dict) else "",
        "naeringskode1.beskrivelse": industry.get("beskrivelse") if isinstance(industry, dict) else "",
        "sisteInnsendteAarsregnskap": normalized.get("latest_submitted_accounts") or "",
    })
    profile = {
        "organisation_number": org,
        "name": normalized.get("name"),
        "legal_form": normalized.get("legal_form"),
        "employees": normalized.get("employees"),
        "bankrupt": bool(normalized.get("bankrupt")),
        "liquidating": bool(normalized.get("liquidating")),
        "municipality": address.get("kommune") if isinstance(address, dict) else None,
        "municipality_number": address.get("kommunenummer") if isinstance(address, dict) else None,
        "industry_code": industry.get("kode") if isinstance(industry, dict) else None,
        "industry_label": industry.get("beskrivelse") if isinstance(industry, dict) else None,
        "website": normalized.get("website"),
        "latest_submitted_accounts": normalized.get("latest_submitted_accounts"),
        "raw": raw,
    }
    registry = evidence(
        "registry",
        "available",
        "official_registry_live",
        result.url,
        value=raw,
        retrieved_at=result.retrieved_at,
        content_sha256=result.content_sha256,
        source_row_key=org,
    )
    raw_body = fetch_result_text(result)
    if raw_body:
        registry["quote"] = quote_from_json(result.body, raw_body)
        if registry["quote"]:
            registry["claim_span"] = registry["quote"]["exact"]
    profile["evidence"] = {"registry": registry, "accounting_obligation": accounting_obligation_assessment(profile)}
    return profile


def profiles_from_live_registry(
    organisation_numbers: Iterable[str],
    *,
    timeout: float = 3.0,
    total_timeout: float = 60.0,
    workers: int = 8,
    fetcher: Any = fetch_json,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Best-effort per-organisation fallback when the bulk snapshot is unavailable."""
    requested = [str(item) for item in organisation_numbers]
    started = __import__("time").monotonic()
    results: dict[str, FetchResult] = {}

    def lookup(org: str) -> tuple[str, FetchResult]:
        return org, fetcher(BRREG_ENTITY.format(org=org), timeout=timeout, attempts=1)

    pool = ThreadPoolExecutor(max_workers=max(1, min(int(workers), len(requested) or 1)))
    futures = {pool.submit(lookup, org): org for org in requested}
    timed_out = False
    try:
        completed = as_completed(futures, timeout=max(0.1, total_timeout))
        for future in completed:
            org = futures[future]
            try:
                key, result = future.result()
            except Exception as exc:  # noqa: BLE001 - fallback must remain fail-open
                key = org
                result = FetchResult(BRREG_ENTITY.format(org=org), 0, 0, 0, error=type(exc).__name__)
            results[key] = result
    except TimeoutError:
        # A blocked network must not hold the fallback beyond its total cap.
        timed_out = True
        for future in futures:
            future.cancel()
    finally:
        pool.shutdown(wait=not timed_out, cancel_futures=timed_out)

    profiles = [
        _profile_from_live_registry_result(org, results[org]) if org in results else _missing_registry_profile(org, note="live registry fallback deadline exceeded")
        for org in requested
    ]
    available = sum(1 for profile in profiles if not profile.get("_missing_registry"))
    return profiles, {
        "mode": "live_api_fallback",
        "requested": len(requested),
        "selected": len(profiles),
        "available": available,
        "missing": len(profiles) - available,
        "elapsed_seconds": round(__import__("time").monotonic() - started, 3),
        "registry_snapshot_sha256": None,
    }


def read_organisation_numbers(path: str | Path) -> list[str]:
    return [record["organisation_number"] for record in read_organisation_inputs(path)]


def profiles_from_bulk(path: str | Path, organisation_numbers: Iterable[str], *, allow_missing: bool = False) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    requested = list(organisation_numbers)
    wanted = set(requested)
    snapshot_sha256 = file_sha256(path)
    retrieved_at = utc_now()
    found: dict[str, dict[str, Any]] = {}
    scanned = 0
    for profile in iter_bulk(
        path,
        include_source_bytes=True,
        requested_organisation_numbers=wanted,
    ):
        scanned += 1
        org = profile["organisation_number"]
        if org not in wanted:
            continue
        raw = profile.get("raw", {})
        profile["raw"] = raw
        row_bytes = profile.pop("_source_row_bytes", None)
        row_archive = archive_bytes(row_bytes) if row_bytes else {}
        row_quote = quote_for(profile.get("name"), row_bytes.decode("utf-8", errors="replace"), text_view="raw") if row_bytes else None
        profile["evidence"] = {
            "registry": evidence(
                "registry",
                "available",
                "official_registry_bulk",
                "https://data.brreg.no/enhetsregisteret/api/enheter/lastned/csv",
                value=raw,
                retrieved_at=retrieved_at,
                content_sha256=row_archive.get("content_sha256") or snapshot_sha256,
                source_row_key=org,
            ),
            "accounting_obligation": accounting_obligation_assessment(profile),
        }
        if row_quote:
            profile["evidence"]["registry"].update({
                "quote": row_quote,
                "claim_span": row_quote["exact"],
                "archive_path": row_archive.get("archive_path"),
            })
        found[org] = profile
        if len(found) == len(wanted):
            break
    missing = [org for org in requested if org not in found]
    if missing and not allow_missing:
        raise ValueError(f"Organisation numbers absent from registry snapshot: {missing[:10]}")
    for org in missing:
        found[org] = {
            "organisation_number": org,
            "name": None,
            "raw": {},
            "_missing_registry": True,
            "evidence": {
                "registry": evidence("registry", "not_found", "official_registry_bulk", "https://data.brreg.no/enhetsregisteret/api/enheter/lastned/csv", note="absent from registry snapshot", source_row_key=org),
                "accounting_obligation": evidence("accounting_obligation", "not_found", "official_registry_bulk", "https://data.brreg.no/enhetsregisteret/api/enheter/lastned/csv", note="absent from registry snapshot", source_row_key=org),
            },
        }
    return [found[org] for org in requested], {
        "registry_snapshot_sha256": snapshot_sha256,
        "registry_rows_scanned": scanned,
        "requested": len(requested),
        "selected": len(found),
    }


def evidence_terminal_state(record: dict[str, Any] | None) -> str:
    if not record:
        return "submission_error"
    status = record.get("status")
    if status == "available":
        return "complete"
    if status == "not_applicable":
        return "not_applicable"
    if status == "not_found":
        return "not_found"
    if status == "blocked":
        note = str(record.get("note") or "").casefold()
        return "blocked_robots" if "robot" in note else "blocked_policy"
    if status in {"source_error", "failed"}:
        # A dead or unresolvable source (for example a registry-listed site whose host no
        # longer resolves) is a source problem, not a failed submission for the company.
        return "source_error"
    return "submission_error"


def empty_available_guard_enabled(env: dict[str, str] | None = None) -> bool:
    values = os.environ if env is None else env
    return str(values.get("SIGNALPOST_EMPTY_AVAILABLE_GUARD", "1")).strip() != "0"


def apply_empty_available_guard(profile: dict[str, Any], *, enabled: bool | None = None) -> int:
    """Fail closed on profile evidence that claims availability without a value."""
    if enabled is None:
        enabled = empty_available_guard_enabled()
    if not enabled:
        return 0
    records = profile.get("evidence") if isinstance(profile.get("evidence"), dict) else {}
    corrected = 0
    for record in records.values():
        if not isinstance(record, dict) or record.get("status") != "available":
            continue
        value = record.get("value")
        empty = value is None or (isinstance(value, str) and not value.strip()) or value in ({}, [])
        if not empty:
            continue
        record["status"] = "not_available"
        if "state" in record:
            record["state"] = "not_available"
        if "detail_state" in record:
            record["detail_state"] = "not_available"
        record["value"] = None
        record["note"] = "no_verified_value"
        corrected += 1
    return corrected


def terminal_envelope(
    profile: dict[str, Any],
    *,
    run_id: str,
    modules: Iterable[str],
    started_at: str,
    completed_at: str,
    changes: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    # A resumed profile may contain site facts fetched before a later identity
    # assessment was recorded.  Re-apply the boundary at snapshot time so a
    # related/uncertain registry-floor page cannot publish its activity, jobs, or
    # brief while the official-website candidate itself remains visible.
    suppress_unverified_site_facts(profile)
    module_states = {}
    for module in modules:
        record = profile.get("evidence", {}).get(module)
        detail_state = evidence_terminal_state(record)
        module_states[module] = {
            # `state` is part of the starter contract and intentionally keeps
            # its historical values. Rich output carries the mapped state
            # beside it for consumers using the harness vocabulary.
            "state": detail_state,
            "retry_count": int((record or {}).get("retry_count") or 0),
            "final_timestamp": (record or {}).get("retrieved_at") or completed_at,
            "availability": _mapped_availability(record),
            "detail_state": detail_state,
        }
    if profile.get("input_error"):
        entity_state = "submission_error"
    elif profile.get("_missing_registry"):
        entity_state = "source_error"
    else:
        entity_state = "submission_error" if any(item["state"] == "submission_error" for item in module_states.values()) else "complete"
    output_profile = deepcopy(profile)
    try:
        contract = build_contract_sections(output_profile, run_id=run_id, started_at=started_at, completed_at=completed_at, changes=changes)
    except Exception as exc:  # noqa: BLE001 - one odd profile must never lose the batch
        contract = {
            "run": {"run_id": run_id, "started_at": started_at, "completed_at": completed_at, "terminal_status": "source_error"},
            "claims": [],
            "evidence": [],
            "changes": [],
            "errors": [{"module": "contract", "kind": type(exc).__name__, "detail": str(exc)[:300]}],
            "operations": {"requests": 0, "runtime_ms": 0, "third_party_cost_usd": 0.0},
        }
        entity_state = "source_error"
    _align_profile_evidence_with_claims(output_profile, contract.get("claims") or [])
    unknown_areas = [
        str(item.get("field"))
        for item in contract.get("claims") or []
        if item.get("availability") not in {"available", "not_applicable"}
    ]
    brief_claim = next((item for item in contract.get("claims") or [] if item.get("field") == "company_brief"), None)
    brief_value = brief_claim.get("value") if isinstance(brief_claim, dict) else None
    if isinstance(brief_value, dict):
        unknown_areas.extend(str(item) for item in brief_value.get("unknowns") or [])
    if profile.get("_missing_registry"):
        unknown_areas.extend(MISSING_REGISTRY_UNKNOWN_FIELDS)
    contract["unknown_areas"] = sorted(set(unknown_areas))
    for record in (output_profile.get("evidence") or {}).values():
        if isinstance(record, dict) and str(record.get("status") or "") != "available":
            record["value"] = None
    return {
        "run_id": run_id,
        "organisation_number": profile["organisation_number"],
        "state": entity_state,
        "started_at": started_at,
        "completed_at": completed_at,
        "modules": module_states,
        "profile": output_profile,
        **contract,
    }


def validate_envelopes(envelopes: list[dict[str, Any]], expected_count: int) -> dict[str, Any]:
    orgs = [item.get("organisation_number") for item in envelopes]
    counted_orgs = [item.get("organisation_number") for item in envelopes if not (item.get("profile") or {}).get("input_error")]
    invalid_states = [
        {"organisation_number": item.get("organisation_number"), "state": state.get("state")}
        for item in envelopes
        for state in item.get("modules", {}).values()
        if state.get("state") not in TERMINAL_STATES
    ]
    contract_errors: list[dict[str, Any]] = []
    for envelope in envelopes:
        if not any(key in envelope for key in ("run", "claims", "evidence", "errors", "operations")):
            continue
        evidence_rows = envelope.get("evidence") or []
        evidence_by_id = {row.get("id"): row for row in evidence_rows if isinstance(row, dict)}
        if not {"run", "claims", "evidence", "errors", "operations"}.issubset(envelope):
            contract_errors.append({"organisation_number": envelope.get("organisation_number"), "kind": "missing_contract_blocks"})
            continue
        for claim in envelope.get("claims") or []:
            field = claim.get("field")
            refs = claim.get("evidence_ids") or []
            if claim.get("availability") not in ALLOWED_AVAILABILITY:
                contract_errors.append({"organisation_number": envelope.get("organisation_number"), "field": claim.get("field"), "kind": "invalid_availability"})
            if claim.get("availability") not in {"available", "ambiguous"}:
                if claim.get("value") is not None:
                    contract_errors.append({"organisation_number": envelope.get("organisation_number"), "field": claim.get("field"), "kind": "non_available_value_not_null"})
                if claim.get("evidence_ids"):
                    contract_errors.append({"organisation_number": envelope.get("organisation_number"), "field": claim.get("field"), "kind": "non_available_evidence_refs"})
            if any(ref not in evidence_by_id for ref in refs):
                contract_errors.append({"organisation_number": envelope.get("organisation_number"), "field": claim.get("field"), "kind": "unknown_evidence_id"})
            if claim.get("availability") == "available" and not refs:
                contract_errors.append({"organisation_number": envelope.get("organisation_number"), "field": claim.get("field"), "kind": "available_without_evidence"})
            if claim.get("availability") == "available" and field in SCORED_EXTERNAL_FIELDS:
                value = claim.get("value")
                if not isinstance(value, str) or not value.strip():
                    contract_errors.append({"organisation_number": envelope.get("organisation_number"), "field": field, "kind": "scored_value_not_string"})
                elif field == "official_website":
                    value_domain = official_website_claim_domain(value)
                    claim_url = str(claim.get("url") or "").strip()
                    claim_url_domain = official_website_claim_domain(claim_url) if claim_url else value_domain
                    if value_domain is None or claim_url_domain is None:
                        contract_errors.append({"organisation_number": envelope.get("organisation_number"), "field": field, "kind": "official_website_invalid_url"})
                    elif refs and refs[0] in evidence_by_id:
                        source_url = str(evidence_by_id[refs[0]].get("source_url") or "")
                        source_domain = official_website_claim_domain(source_url)
                        if not source_domain or value_domain != source_domain or claim_url_domain != source_domain:
                            contract_errors.append({"organisation_number": envelope.get("organisation_number"), "field": field, "kind": "official_website_domain_mismatch", "value_domain": value_domain, "source_domain": source_domain})
            if claim.get("availability") == "available" and claim.get("field") in {"latest_annual_accounts", "accounts_history"} and _value_has_reporting_period(claim.get("value")):
                for ref in refs:
                    if ref in evidence_by_id and not evidence_by_id[ref].get("reporting_period"):
                        contract_errors.append({"organisation_number": envelope.get("organisation_number"), "field": claim.get("field"), "kind": "missing_reporting_period", "evidence_id": ref})
            if claim.get("field") == "dated_news" and claim.get("availability") == "available":
                details = claim.get("value_details") or {}
                published_at = details.get("published_at")
                if not details.get("url") or not details.get("title") or not published_at:
                    contract_errors.append({"organisation_number": envelope.get("organisation_number"), "field": "dated_news", "kind": "incomplete_value_details"})
                retrieved_instants = [_comparable_datetime((evidence_by_id.get(ref) or {}).get("retrieved_at")) for ref in refs]
                retrieved_instants = [item for item in retrieved_instants if item is not None]
                source_instant = _comparable_datetime(published_at)
                if source_instant and retrieved_instants and source_instant > max(retrieved_instants):
                    contract_errors.append({"organisation_number": envelope.get("organisation_number"), "field": "dated_news", "kind": "dated_news_after_retrieval", "value": published_at})
            if claim.get("field") in {"public_activity", "hiring"}:
                value = claim.get("value")
                if claim.get("field") == "public_activity":
                    dated_items = (value or {}).get("items", []) if isinstance(value, dict) else []
                elif isinstance(value, dict):
                    dated_items = [*(value.get("postings") or []), *(value.get("nav_ads") or [])]
                else:
                    dated_items = value if isinstance(value, list) else []
                if field == "hiring" and claim.get("availability") == "available" and isinstance(value, dict):
                    has_postings = bool(value.get("postings") or value.get("nav_ads"))
                    has_verified_career = bool(value.get("careers_page_url"))
                    if not has_postings and not has_verified_career:
                        contract_errors.append({"organisation_number": envelope.get("organisation_number"), "field": field, "kind": "available_hiring_without_postings_or_verified_careers_page"})
                retrieved_dates = []
                for ref in refs:
                    retrieved = (evidence_by_id.get(ref) or {}).get("retrieved_at")
                    if retrieved:
                        try:
                            retrieved_dates.append(datetime.fromisoformat(str(retrieved).replace("Z", "+00:00")).astimezone(timezone.utc).date())
                        except ValueError:
                            pass
                for item in dated_items:
                    if not isinstance(item, dict):
                        contract_errors.append({"organisation_number": envelope.get("organisation_number"), "field": claim.get("field"), "kind": "dated_item_not_object"})
                        continue
                    date_value = item.get("published_at") or item.get("date") or item.get("posted") or item.get("published")
                    parsed_date = parse_datetime(date_value) if date_value else None
                    if date_value and not parsed_date:
                        contract_errors.append({"organisation_number": envelope.get("organisation_number"), "field": claim.get("field"), "kind": "invalid_item_date", "value": date_value})
                    retrieved_instants = [_comparable_datetime((evidence_by_id.get(ref) or {}).get("retrieved_at")) for ref in refs]
                    retrieved_instants = [item for item in retrieved_instants if item is not None]
                    source_instant = _comparable_datetime(date_value)
                    if source_instant and retrieved_instants and source_instant > max(retrieved_instants):
                        contract_errors.append({"organisation_number": envelope.get("organisation_number"), "field": claim.get("field"), "kind": "activity_date_after_retrieval", "value": date_value})
                    if not (item.get("url") or item.get("source_url") or item.get("link")):
                        contract_errors.append({"organisation_number": envelope.get("organisation_number"), "field": claim.get("field"), "kind": "dated_item_without_source_url"})
        available_evidence_ids = {
            str(reference)
            for claim in envelope.get("claims") or []
            if claim.get("availability") == "available"
            for reference in claim.get("evidence_ids") or []
        }
        for row in evidence_rows:
            required_fields = ["id", "source_url", "source_class", "retrieved_at"]
            if str(row.get("id")) in available_evidence_ids:
                required_fields.extend(["content_sha256", "claim_span"])
            missing_fields = [key for key in required_fields if not row.get(key)]
            if missing_fields:
                contract_errors.append({"organisation_number": envelope.get("organisation_number"), "kind": "incomplete_evidence", "fields": missing_fields})
    checks = {
        "exact_expected_count": len(envelopes) == expected_count,
        "unique_organisation_numbers": len(counted_orgs) == len(set(counted_orgs)),
        "all_entity_states_terminal": all(item.get("state") in TERMINAL_STATES for item in envelopes),
        "all_module_states_terminal": not invalid_states,
        "zero_silent_drops": len(envelopes) == expected_count and len(counted_orgs) == len(set(counted_orgs)),
        "contract_blocks_valid": not contract_errors,
    }
    return {"passed": all(checks.values()), "checks": checks, "invalid_states": invalid_states, "contract_errors": contract_errors}


def profile_complete_for_modules(profile: dict[str, Any], modules: Iterable[str]) -> bool:
    records = profile.get("evidence", {})
    return all(module in records and records[module].get("status") != "not_fetched" for module in modules)
