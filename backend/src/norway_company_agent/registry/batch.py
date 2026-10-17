from __future__ import annotations

import hashlib
import json
import urllib.parse
from copy import deepcopy
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from ..core.evidence import evidence, utc_now
from .contract import ALLOWED_AVAILABILITY, SCORED_EXTERNAL_FIELDS, build_contract_sections
from .official import accounting_obligation_assessment
from .sampling import iter_bulk
from ..site_facts import parse_date, parse_datetime, suppress_unverified_site_facts
from ..web.website import registered_domain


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


def _starter_evidence_record(
    module: str,
    record: dict[str, Any] | None,
    *,
    completed_at: str,
) -> dict[str, Any]:
    source = record if isinstance(record, dict) else {}
    projected = {
        key: deepcopy(source.get(key))
        for key in STARTER_EVIDENCE_KEYS
    }
    projected["field"] = projected["field"] or module
    projected["retrieved_at"] = projected["retrieved_at"] or completed_at
    if module == "website":
        projected["value"] = _starter_website_value(projected["value"], projected["content_sha256"])
    return projected


def to_starter_envelope(envelope: dict[str, Any]) -> dict[str, Any]:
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
        module: _starter_evidence_record(module, evidence_source.get(module), completed_at=completed_at)
        for module in STARTER_MODULES
    }
    return {
        "run_id": deepcopy(source.get("run_id")),
        "organisation_number": deepcopy(source.get("organisation_number")),
        "state": deepcopy(source.get("state")),
        "started_at": deepcopy(source.get("started_at")),
        "completed_at": deepcopy(source.get("completed_at")),
        "modules": modules,
        "profile": profile,
    }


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
        if value is None or not references or not all(_hybrid_evidence_valid(evidence_by_id[reference]) for reference in references):
            availability = "not_available"
            value = None
            reason = reason or "Evidence failed hybrid verifiability checks."
    else:
        value = None
    claim = {
        "field": field,
        "value": value,
        "availability": availability,
        "confidence": 1.0 if availability == "available" else 0.0,
        "evidence_ids": references,
    }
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
    result = to_starter_envelope(source)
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


def read_organisation_inputs(path: str | Path, *, tolerant: bool = False) -> list[dict[str, Any]]:
    source = Path(path)
    text = source.read_text(encoding="utf-8")
    values: list[Any]
    if source.suffix == ".json":
        try:
            body = json.loads(text)
            if isinstance(body, list):
                values = body
            elif isinstance(body, dict):
                values = body.get("organisation_numbers", [])
            else:
                raise TypeError("JSON organisation input must be a list or object")
        except (json.JSONDecodeError, TypeError) as exc:
            if not tolerant:
                raise
            values = [{"_input_error": {"kind": "malformed_json", "detail": str(exc)}}]
    elif source.suffix == ".jsonl":
        values = []
        for line_number, line in enumerate(text.splitlines(), 1):
            if not line.strip():
                if tolerant:
                    values.append({"_input_error": {"kind": "empty_line", "line": line_number}})
                continue
            try:
                values.append(json.loads(line))
            except json.JSONDecodeError as exc:
                if not tolerant:
                    raise
                values.append({"_input_error": {"kind": "malformed_json", "line": line_number, "detail": str(exc)}})
    else:
        values = []
        for line_number, line in enumerate(text.splitlines(), 1):
            if line.strip() or tolerant:
                values.append({"value": line.strip(), "_line": line_number} if tolerant else line.strip())
    records = []
    seen: set[str] = set()
    for value in values:
        metadata = value if isinstance(value, dict) else {}
        if metadata.get("_input_error"):
            if not tolerant:
                raise ValueError(str(metadata["_input_error"]))
            records.append({"organisation_number": "", "input_error": metadata["_input_error"]})
            continue
        raw_org = value.get("organisation_number") if isinstance(value, dict) and "value" not in value else (value.get("value") if isinstance(value, dict) else value)
        raw_org = str(raw_org or "").strip()
        normalized_org = "".join(character for character in raw_org if character.isdigit())
        formatting_only = bool(raw_org) and all(character.isdigit() or character.isspace() or character in {"-", "."} for character in raw_org)
        org = normalized_org if formatting_only and len(normalized_org) == 9 else ""
        if not org:
            if not tolerant:
                raise ValueError(f"Invalid Norwegian organisation number: {value!r}")
            records.append({"organisation_number": "", "input_error": {"kind": "invalid_organisation_number", "value": raw_org}})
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


def read_organisation_numbers(path: str | Path) -> list[str]:
    return [record["organisation_number"] for record in read_organisation_inputs(path)]


def profiles_from_bulk(path: str | Path, organisation_numbers: Iterable[str], *, allow_missing: bool = False) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    requested = list(organisation_numbers)
    wanted = set(requested)
    snapshot_sha256 = hashlib.sha256(Path(path).read_bytes()).hexdigest()
    retrieved_at = utc_now()
    found: dict[str, dict[str, Any]] = {}
    scanned = 0
    for profile in iter_bulk(path):
        scanned += 1
        org = profile["organisation_number"]
        if org not in wanted:
            continue
        raw = profile.get("raw", {})
        profile["raw"] = raw
        profile["evidence"] = {
            "registry": evidence(
                "registry",
                "available",
                "official_registry_bulk",
                "https://data.brreg.no/enhetsregisteret/api/enheter/lastned/csv",
                value=raw,
                retrieved_at=retrieved_at,
                content_sha256=snapshot_sha256,
                source_row_key=org,
            ),
            "accounting_obligation": accounting_obligation_assessment(profile),
        }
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


def terminal_envelope(
    profile: dict[str, Any],
    *,
    run_id: str,
    modules: Iterable[str],
    started_at: str,
    completed_at: str,
) -> dict[str, Any]:
    # A resumed profile may contain site facts fetched before a later identity
    # assessment was recorded.  Re-apply the boundary at snapshot time so a
    # related/uncertain registry-floor page cannot publish its activity, jobs, or
    # brief while the official-website candidate itself remains visible.
    suppress_unverified_site_facts(profile)
    module_states = {}
    for module in modules:
        record = profile.get("evidence", {}).get(module)
        module_states[module] = {
            "state": evidence_terminal_state(record),
            "retry_count": int((record or {}).get("retry_count") or 0),
            "final_timestamp": (record or {}).get("retrieved_at") or completed_at,
        }
    if profile.get("input_error"):
        entity_state = "submission_error"
    elif profile.get("_missing_registry"):
        entity_state = "source_error"
    else:
        entity_state = "submission_error" if any(item["state"] == "submission_error" for item in module_states.values()) else "complete"
    try:
        contract = build_contract_sections(profile, run_id=run_id, started_at=started_at, completed_at=completed_at)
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
    contract["unknown_areas"] = [
        str(item.get("field"))
        for item in contract.get("claims") or []
        if item.get("availability") not in {"available", "not_applicable"}
    ]
    return {
        "run_id": run_id,
        "organisation_number": profile["organisation_number"],
        "state": entity_state,
        "started_at": started_at,
        "completed_at": completed_at,
        "modules": module_states,
        "profile": profile,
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
            if any(ref not in evidence_by_id for ref in refs):
                contract_errors.append({"organisation_number": envelope.get("organisation_number"), "field": claim.get("field"), "kind": "unknown_evidence_id"})
            if claim.get("availability") == "available" and not refs:
                contract_errors.append({"organisation_number": envelope.get("organisation_number"), "field": claim.get("field"), "kind": "available_without_evidence"})
            if claim.get("availability") == "available" and field in SCORED_EXTERNAL_FIELDS:
                value = claim.get("value")
                if not isinstance(value, str) or not value.strip():
                    contract_errors.append({"organisation_number": envelope.get("organisation_number"), "field": field, "kind": "scored_value_not_string"})
                elif field == "official_website":
                    parsed = urllib.parse.urlparse(value.strip())
                    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                        contract_errors.append({"organisation_number": envelope.get("organisation_number"), "field": field, "kind": "official_website_invalid_url"})
                    elif refs and refs[0] in evidence_by_id:
                        source_url = str(evidence_by_id[refs[0]].get("source_url") or "")
                        if not source_url or registered_domain(value) != registered_domain(source_url):
                            contract_errors.append({"organisation_number": envelope.get("organisation_number"), "field": field, "kind": "official_website_domain_mismatch", "value_domain": registered_domain(value), "source_domain": registered_domain(source_url)})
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
