"""Published envelope sections derived from the existing profile evidence."""
from __future__ import annotations

import hashlib
import json
import re
import urllib.parse
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ..core.evidence import evidence, infer_extraction_method, utc_now
from ..core.evidence_archive import quote_for
from ..web.website import normalize_social_url

ALLOWED_AVAILABILITY = {"available", "not_available", "blocked", "not_applicable", "ambiguous", "failed", "not_checked"}
SCORED_EXTERNAL_FIELDS = frozenset({"official_website", "social_profile", "hiring_signal", "dated_news"})
FALLBACK_EVIDENCE_URL = "https://builderr.ai/docs/signalpost-evaluation-harness.md"
EMPTY_BODY_SHA256 = hashlib.sha256(b"").hexdigest()
_HASH_RE = re.compile(r"^[0-9a-f]{64}$", re.I)
_BRAND_FURNITURE_RE = re.compile(
    r"(?:^|\b)(?:powered\s+by\s+(?:smugmug|wix|squarespace|wordpress)|"
    r"accept\s+(?:all\s+)?cookies?|cookie\s+settings?|all\s+rights\s+reserved|"
    r"just\s+another\s+wordpress|template\s+preview)(?:\b|$)",
    re.I,
)
_LIVE_SOURCE_TYPES = frozenset({
    "official_registry_bulk",
    "official_registry_live",
    "official_annual_accounts",
    "official_annual_account_copies",
    "official_roles",
    "official_group_structure",
    "official_subunits",
    "official_rule_interpretation",
    "registry_linked_company_website",
    "registry_linked_company_website_scrapy",
    "nav_feed",
    "nav_public_feed_index",
    "third_party_news",
})


def _account_sort_key(record: dict[str, Any]) -> tuple[str, int]:
    period = record.get("period") or {}
    until = (period.get("tilDato") or period.get("til_dato") or "") if isinstance(period, dict) else str(period)
    try:
        record_id = int(record.get("record_id") or 0)
    except (TypeError, ValueError):
        record_id = 0
    return (str(until), record_id)


def _availability(record: dict[str, Any] | None) -> str:
    status = str((record or {}).get("status") or "not_checked")
    if status == "available":
        return "available"
    if status in {"not_found", "not_available", "not_fetched", "not_checked"}:
        return "not_available"
    if status == "blocked":
        return "blocked"
    if status in {"failed", "source_error"}:
        return "failed"
    if status == "not_applicable":
        return "not_applicable"
    if status in {"ambiguous", "not_fetched"}:
        return "ambiguous" if status == "ambiguous" else "not_checked"
    return "not_checked"


def _stable(value: Any) -> Any:
    """Make any profile value JSON-serialisable with sorted keys (a None key or a set must not crash a run)."""
    if isinstance(value, dict):
        return {str(key): _stable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_stable(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted((_stable(item) for item in value), key=lambda item: json.dumps(item, ensure_ascii=False, sort_keys=True, default=str))
    return value


def _dumps_sorted(value: Any, **kwargs: Any) -> str:
    return json.dumps(_stable(value), ensure_ascii=False, sort_keys=True, default=str, **kwargs)


def _canonical_hash(value: Any) -> str:
    return hashlib.sha256(_dumps_sorted(value, separators=(",", ":")).encode()).hexdigest()


def _requires_verifiability(record: dict[str, Any] | None) -> bool:
    record = record or {}
    source_type = str(record.get("source_type") or record.get("source_class") or "")
    if source_type not in _LIVE_SOURCE_TYPES and source_type != "company_owned":
        return False
    source_url = urllib.parse.urlparse(str(record.get("source_url") or ""))
    if source_url.hostname and source_url.hostname.casefold().endswith(".test"):
        return False
    content_hash = str(record.get("content_sha256") or "")
    # A concrete live hash (including the empty-body sentinel) is enough to
    # distinguish production evidence from the repository's old unit fixtures.
    return not content_hash or bool(_HASH_RE.fullmatch(content_hash))


def _claim_span(record: dict[str, Any]) -> str | None:
    if record.get("claim_span"):
        return str(record["claim_span"])
    value = record.get("value")
    source_type = str(record.get("source_type") or record.get("source_class") or "")
    if isinstance(value, dict):
        if source_type == "official_registry_bulk":
            # The bulk CSV is a printed registry value, not an API response.
            # Prefer a stable scalar from that row over serialising the whole
            # parsed dict into a synthetic span.
            for key in ("navn", "name", "organisasjonsnummer", "organisation_number"):
                candidate = value.get(key)
                if candidate not in (None, "") and not isinstance(candidate, (dict, list)):
                    return str(candidate)
        for key in ("title", "description", "identity_text_excerpt", "main_text_excerpt", "career_claim_span", "claim_span"):
            if value.get(key):
                return str(value[key])
        for item in value.get("items") or []:
            if isinstance(item, dict) and (item.get("claim_span") or item.get("title")):
                return str(item.get("claim_span") or item.get("title"))
        for item in value.get("postings") or []:
            if isinstance(item, dict) and (item.get("claim_span") or item.get("title")):
                return str(item.get("claim_span") or item.get("title"))
        for item in [*(value.get("ads") or []), *(value.get("nav_ads") or [])]:
            if isinstance(item, dict) and (item.get("claim_span") or item.get("title")):
                return str(item.get("claim_span") or item.get("title"))
        for part in value.get("parts") or []:
            if isinstance(part, dict) and (part.get("claim_span") or part.get("text")):
                return str(part.get("claim_span") or part.get("text"))
        if record.get("field") in {"financials", "financial_history"} and value.get("records"):
            # A normalized fixture may omit the raw response fragment.  The
            # period is a verbatim registry value and keeps the fixture
            # inspectable; live Brreg records use the raw body above.
            for item in value.get("records") or []:
                if not isinstance(item, dict):
                    continue
                period = item.get("period")
                if isinstance(period, dict):
                    candidate = period.get("tilDato") or period.get("til_dato") or period.get("to") or period.get("fraDato")
                else:
                    candidate = period
                if candidate not in (None, ""):
                    return str(candidate)
    if value not in (None, "", [], {}):
        if isinstance(value, (str, int, float, bool)):
            return str(value)
        if record.get("field") in {"financials", "financial_history"} and isinstance(value, dict) and value.get("records") and not _requires_verifiability(record):
            # Normalized financial fixtures may omit the raw response fragment;
            # live Brreg fetches attach one in _classified before this fallback.
            return _dumps_sorted(value)
        if not _requires_verifiability(record):
            return _dumps_sorted(value)[:1000]
    if not _requires_verifiability(record):
        return str(record.get("note") or f"source status: {record.get('status') or 'not_checked'}")
    return None


def _verifiability_reasons(record: dict[str, Any] | None, evidence_row: dict[str, Any] | None) -> list[str]:
    """Return failures for evidence that would otherwise be published as available."""
    if not _requires_verifiability(record or evidence_row):
        return []
    row = evidence_row or {}
    reasons: list[str] = []
    parsed = urllib.parse.urlparse(str(row.get("source_url") or ""))
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        reasons.append("invalid source URL")
    content_hash = str(row.get("content_sha256") or "")
    if not _HASH_RE.fullmatch(content_hash) or content_hash.casefold() == EMPTY_BODY_SHA256:
        reasons.append("missing real content hash")
    if not str(row.get("claim_span") or "").strip():
        reasons.append("missing verbatim claim span")
    if not _date_value(row.get("retrieved_at")):
        reasons.append("missing retrieval date")
    archive_path = row.get("archive_path")
    if archive_path and row.get("hash_basis") != "replayed_json":
        try:
            archived_hash = hashlib.sha256(Path(str(archive_path)).read_bytes()).hexdigest()
        except OSError:
            reasons.append("archived body unavailable")
        else:
            if archived_hash != content_hash:
                # Do not publish a claim whose citation points at bytes
                # different from the body hash.  The analysis audit catches
                # this too, but the runtime contract must fail closed before
                # an envelope is emitted.
                reasons.append("archived body hash mismatch")
    return reasons


def _brand_value(website_value: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key in ("title", "description"):
        value = website_value.get(key)
        if not value:
            continue
        if key == "description" and _BRAND_FURNITURE_RE.search(str(value).strip()):
            continue
        result[key] = value
    return result


def _evidence_id(org: str, field: str, record: dict[str, Any], index: int) -> str:
    seed = "|".join((org, field, str(record.get("source_url") or ""), str(record.get("retrieved_at") or ""), str(index)))
    return "ev-" + hashlib.sha256(seed.encode()).hexdigest()[:16]


def _effective_at(value: Any) -> Any:
    """Extract source-effective dates without confusing them with retrieval time."""
    dates: list[str] = []

    def add(candidate: Any) -> None:
        if candidate in (None, "", [], {}):
            return
        if isinstance(candidate, (list, tuple, set, frozenset)):
            for item in candidate:
                add(item)
            return
        text = str(candidate)
        if text not in dates:
            dates.append(text)

    if isinstance(value, dict):
        for item in value.get("items") or []:
            if isinstance(item, dict):
                add(item.get("effective_at") or item.get("date"))
        for item in [*(value.get("postings") or []), *(value.get("nav_ads") or [])]:
            if isinstance(item, dict):
                add(item.get("effective_at") or item.get("posted") or item.get("published") or item.get("date"))
        for item in value.get("records") or []:
            if isinstance(item, dict):
                period = item.get("period")
                if isinstance(period, dict):
                    add(period.get("tilDato") or period.get("til_dato") or period.get("to"))
                else:
                    add(period)
        period = value.get("period")
        if isinstance(period, dict):
            add(period.get("tilDato") or period.get("til_dato") or period.get("to"))
        elif period:
            add(period)
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, dict):
                add(item.get("effective_at") or item.get("date") or item.get("posted") or item.get("published"))
    if not dates:
        return None
    return dates[0] if len(dates) == 1 else dates


def _as_number(value: Any) -> float | None:
    if value in (None, "") or isinstance(value, bool):
        return None
    try:
        return float(str(value).replace(" ", "").replace(",", "."))
    except (TypeError, ValueError):
        return None


def _date_value(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed = datetime.strptime(text[:10], "%Y-%m-%d")
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _period_end(record: dict[str, Any]) -> str:
    period = record.get("period")
    if isinstance(period, dict):
        return str(period.get("tilDato") or period.get("til_dato") or period.get("to") or period.get("fraDato") or "")
    return str(period or "")


def _period_year(value: Any) -> int | None:
    """Return the filing year without treating an arbitrary value as a year."""
    if isinstance(value, dict):
        for key in ("year", "aar", "tilDato", "til_dato", "to", "fraDato"):
            result = _period_year(value.get(key))
            if result is not None:
                return result
        return None
    match = re.search(r"(?<!\d)(?:19|20)\d{2}(?!\d)", str(value or ""))
    return int(match.group(0)) if match else None


def _account_scope(record: dict[str, Any]) -> str:
    return str(record.get("account_type") or record.get("regnskapstype") or "").strip().casefold()


def _account_currency(record: dict[str, Any]) -> str:
    return str(record.get("currency") or record.get("valuta") or "").strip().casefold()


def _synthesis(profile: dict[str, Any], claims: list[dict[str, Any]], evidence_rows: list[dict[str, Any]], completed_at: str) -> dict[str, Any]:
    """Build sourced signals and explicitly labelled inferences from published claims."""
    by_field = {str(item.get("field")): item for item in claims if isinstance(item, dict)}
    evidence_by_id = {str(item.get("id")): item for item in evidence_rows if isinstance(item, dict)}

    def available(field: str) -> dict[str, Any] | None:
        claim = by_field.get(field)
        return claim if claim and claim.get("availability") == "available" else None

    def refs(*fields: str) -> list[str]:
        result: list[str] = []
        for field in fields:
            for ref in (by_field.get(field) or {}).get("evidence_ids") or []:
                if ref in evidence_by_id and ref not in result:
                    result.append(ref)
        return result

    signals: list[dict[str, Any]] = []
    inferences: list[dict[str, Any]] = []
    revenue_increased = False
    financials = (profile.get("evidence") or {}).get("financials") or {}
    records = ((financials.get("value") or {}).get("records") or []) if isinstance(financials, dict) else []
    ordered = sorted((item for item in records if isinstance(item, dict)), key=_period_end, reverse=True)

    def add_profitability_signal(newest: dict[str, Any], evidence_refs: list[str], *, revenue_grew: bool) -> None:
        operating_result = _as_number(newest.get("operating_result"))
        annual_result = _as_number(newest.get("annual_result"))
        result_value = operating_result if operating_result is not None else annual_result
        result_kind = "operating result" if operating_result is not None else "annual result"
        if operating_result is not None and operating_result < 0:
            result_value = operating_result
            result_kind = "operating loss"
        elif annual_result is not None and annual_result < 0:
            result_value = annual_result
            result_kind = "net loss"
        elif result_value is not None and result_value > 0 and revenue_grew:
            result_kind = "positive operating result" if operating_result is not None else "positive annual result"
        else:
            result_value = None
        if result_value is None:
            return
        result_signal_id = "signal_profitability"
        scope = _account_scope(newest)
        currency_code = _account_currency(newest).upper()
        currency = currency_code or "currency not reported"
        result_statement = f"The latest {scope or 'account'} filing reports a {result_kind} of {result_value:g} {currency}."
        if result_kind.startswith("positive"):
            result_statement = result_statement[:-1] + " while revenue increased."
        signals.append({
            "id": result_signal_id,
            "kind": "profitability",
            "statement": result_statement,
            "value": {
                "period": _period_end(newest),
                "scope": scope or None,
                "currency": currency_code or None,
                "result": result_value,
                "result_kind": result_kind,
            },
            "evidence_ids": evidence_refs,
        })
        if result_kind.startswith("positive"):
            inferences.append({"statement": "The latest comparable filing supports positive profitability alongside revenue growth.", "signal_ids": [result_signal_id, "signal_revenue_change"]})

    if len(ordered) >= 2:
        newest = ordered[0]
        newest_scope = _account_scope(newest)
        newest_currency = _account_currency(newest)
        comparable = [
            item for item in ordered[1:]
            if newest_scope and newest_currency
            and _account_scope(item) == newest_scope
            and _account_currency(item) == newest_currency
        ]
        evidence_refs = refs("latest_annual_accounts", "accounts_history", "financials")
        if not comparable:
            signals.append({
                "id": "signal_financial_comparison",
                "kind": "financial_comparison",
                "statement": "Revenue periods are not comparable: no earlier filing shares the latest filing's account scope and currency.",
                "value": {"to_period": _period_end(newest), "scope": newest_scope or None, "currency": newest_currency.upper() or None},
                "evidence_ids": evidence_refs,
            })
        else:
            previous = comparable[0]
            current_revenue = _as_number(newest.get("revenue"))
            previous_revenue = _as_number(previous.get("revenue"))
            if current_revenue is None or previous_revenue is None or current_revenue <= 0.0 or previous_revenue <= 0.0:
                reason = "a comparable retained period has no retained revenue value" if current_revenue is None or previous_revenue is None else "a comparable retained period does not have two positive revenue values"
                signals.append({
                    "id": "signal_financial_comparison",
                    "kind": "financial_comparison",
                    "statement": f"Revenue trend not reported because {reason}.",
                    "value": {"from_period": _period_end(previous), "to_period": _period_end(newest), "scope": newest_scope, "currency": newest_currency.upper(), "from": previous_revenue, "to": current_revenue},
                    "evidence_ids": evidence_refs,
                })
            else:
                change = current_revenue - previous_revenue
                percent = round(change / abs(previous_revenue) * 100, 2)
                direction = "increased" if change > 0 else "decreased" if change < 0 else "was unchanged"
                revenue_increased = change > 0 and current_revenue > 0 and previous_revenue > 0
                signal_id = "signal_revenue_change"
                signals.append({"id": signal_id, "kind": "revenue_change", "statement": f"Revenue {direction} between the two latest comparable filed years.", "value": {"from_period": _period_end(previous), "to_period": _period_end(newest), "scope": newest_scope, "currency": newest_currency.upper(), "from": previous_revenue, "to": current_revenue, "change": change, "change_percent": percent}, "evidence_ids": evidence_refs})
                inferences.append({"statement": f"The latest comparable filing shows that revenue {direction}.", "signal_ids": [signal_id]})

        add_profitability_signal(newest, evidence_refs, revenue_grew=revenue_increased)
    elif ordered:
        add_profitability_signal(ordered[0], refs("latest_annual_accounts", "accounts_history", "financials"), revenue_grew=False)

    identity = available("legal_identity")
    identity_value = (identity or {}).get("value") or {}
    raw = profile.get("raw") or {}
    employees = profile.get("employees")
    if employees in (None, ""):
        employees = identity_value.get("employees") if isinstance(identity_value, dict) else None
    if employees in (None, ""):
        employees = raw.get("antallAnsatte")
    if employees not in (None, ""):
        signal_id = "signal_registered_employees"
        signals.append({"id": signal_id, "kind": "registered_employees", "statement": f"The registry reports {employees} employees.", "value": {"employees": employees}, "evidence_ids": refs("legal_identity")})

    hiring = available("hiring")
    hiring_value = (hiring or {}).get("value") or {}
    if isinstance(hiring_value, dict) and (hiring_value.get("postings") or hiring_value.get("company_site_postings") or hiring_value.get("nav_ads")):
        postings = [*(hiring_value.get("postings") or []), *(hiring_value.get("company_site_postings") or []), *(hiring_value.get("nav_ads") or [])]
        signal_id = "signal_hiring"
        signals.append({"id": signal_id, "kind": "hiring_signal", "statement": f"A hiring signal is present with {len(postings)} published posting(s).", "value": {"posting_count": len(postings), "careers_page_url": hiring_value.get("careers_page_url")}, "evidence_ids": refs("hiring")})
        inferences.append({"statement": "The available evidence indicates active or recently checked hiring activity.", "signal_ids": [signal_id]})

    activity = available("public_activity")
    items = ((activity or {}).get("value") or {}).get("items") if isinstance((activity or {}).get("value"), dict) else []
    dated_items = [item for item in (items or []) if isinstance(item, dict) and (item.get("published_at") or item.get("date"))]
    if dated_items:
        latest = max(dated_items, key=lambda item: str(item.get("published_at") or item.get("date")))
        signal_id = "signal_latest_dated_news"
        signals.append({"id": signal_id, "kind": "latest_dated_news", "statement": f"Latest dated public activity: {latest.get('title') or 'untitled item'}.", "value": {"title": latest.get("title"), "date": latest.get("published_at") or latest.get("date"), "url": latest.get("url")}, "evidence_ids": refs("public_activity")})

    cutoff = (_date_value(completed_at) or datetime.now(timezone.utc)) - timedelta(days=365)
    leadership = available("leadership")
    roles = (leadership or {}).get("value") or []
    roles = roles.get("roles") if isinstance(roles, dict) else roles
    recent_roles = [item for item in (roles or []) if isinstance(item, dict) and not item.get("inactive") and (_date_value(item.get("last_changed")) or datetime.min.replace(tzinfo=timezone.utc)) >= cutoff]
    if recent_roles:
        signal_id = "signal_leadership_change"
        signals.append({"id": signal_id, "kind": "leadership_change", "statement": f"{len(recent_roles)} active leadership record(s) changed within 12 months.", "value": {"changes": [{"name": item.get("name"), "role": item.get("role"), "last_changed": item.get("last_changed")} for item in recent_roles]}, "evidence_ids": refs("leadership")})
        inferences.append({"statement": "The leadership register shows a recent change.", "signal_ids": [signal_id]})

    locations = available("registered_workplaces")
    workplaces = (locations or {}).get("value") or []
    workplaces = workplaces.get("locations") if isinstance(workplaces, dict) else workplaces
    recent_locations = [item for item in (workplaces or []) if isinstance(item, dict) and (_date_value(item.get("registered_at")) or datetime.min.replace(tzinfo=timezone.utc)) >= cutoff]
    if recent_locations:
        signal_id = "signal_new_sub_unit"
        signals.append({"id": signal_id, "kind": "new_sub_unit", "statement": f"{len(recent_locations)} registered sub-unit(s) have a recent registration date.", "value": {"sub_units": [{"name": item.get("name"), "registered_at": item.get("registered_at")} for item in recent_locations]}, "evidence_ids": refs("registered_workplaces")})
        inferences.append({"statement": "The registry indicates a newly registered sub-unit.", "signal_ids": [signal_id]})

    unknowns = sorted({str(item.get("field")) for item in claims if item.get("availability") not in {"available", "not_applicable"} and item.get("field") not in {"company_brief", "refresh_metadata"}})
    if any(item.get("stale_vs_registry") for item in claims):
        unknowns.append("stale_vs_registry")
    unknowns = sorted(set(unknowns))

    signal_by_kind = {str(item.get("kind")): item for item in signals}
    area_specs = {
        "company_brief": ("Company brief", ("company_brief", "legal_identity"), ()),
        "latest_financials": ("Latest financials", ("latest_annual_accounts", "accounts_history", "financials"), ("profitability", "revenue_change", "financial_comparison")),
        "who_runs_it": ("Who runs it", ("leadership", "legal_identity"), ("leadership_change",)),
        "working_here": ("Working here", ("hiring", "legal_identity"), ("hiring_signal",)),
        "recent_activity": ("Recent activity", ("public_activity", "registered_workplaces"), ("latest_dated_news", "new_sub_unit")),
    }
    areas: dict[str, Any] = {}
    for key, (label, fields, signal_kinds) in area_specs.items():
        source_claim_ids = [field for field in fields if field in by_field]
        area_evidence_ids = refs(*fields)
        missing = [field for field in fields if field in by_field and by_field[field].get("availability") not in {"available", "not_applicable"}]
        if key == "latest_financials" and any(item.get("stale_vs_registry") for item in claims):
            missing.append("stale_vs_registry")
        if missing:
            unknown_sentence = "Unknown: " + ", ".join(sorted(set(missing))) + " was not available in retained evidence."
        else:
            unknown_sentence = "No additional unknowns were recorded for this area."
        changed_sentence = next((signal_by_kind[kind]["statement"] for kind in signal_kinds if kind in signal_by_kind), "No change observed in retained data; compared dates not reported.")
        if key == "latest_financials" and ordered:
            latest = ordered[0]
            period = _period_end(latest) or "period not reported"
            currency = _account_currency(latest).upper() or "currency not reported"
            scope = _account_scope(latest) or "account scope not reported"
            period_sentence = f"Latest retained filing period: {period}; currency: {currency}; account scope: {scope}."
        elif key == "latest_financials":
            period_sentence = "No retained filing period, currency or account scope was reported."
        else:
            period_sentence = f"{label} evidence was checked through {completed_at or 'the run completion time'}."
        areas[key] = {
            "period_sentence": period_sentence,
            "changed_sentence": changed_sentence,
            "unknown_sentence": unknown_sentence,
            "source_claim_ids": source_claim_ids,
            "evidence_ids": area_evidence_ids,
        }
    return {"signals": signals, "inference": inferences, "unknowns": unknowns, "areas": areas}


def build_contract_sections(profile: dict[str, Any], *, run_id: str, started_at: str, completed_at: str) -> dict[str, Any]:
    """Build contract fields without changing the profile or inventing values."""
    org = str(profile.get("organisation_number") or "")
    records = profile.get("evidence") or {}
    output_evidence: list[dict[str, Any]] = []
    evidence_ids: dict[str, str] = {}
    for index, field in enumerate(sorted(records)):
        record = records.get(field)
        if not isinstance(record, dict):
            continue
        source_url = str(record.get("source_url") or FALLBACK_EVIDENCE_URL)
        value = record.get("value")
        # A derived hash is not proof of fetched source bytes.  Keep a
        # production missing hash explicit; retain the historical fixture
        # fallback for non-live synthetic records.
        content_hash = record.get("content_sha256")
        if not content_hash and not _requires_verifiability(record):
            content_hash = _canonical_hash(value)
        identifier = _evidence_id(org, field, record, index)
        evidence_ids[field] = identifier
        evidence_row = {
            "id": identifier,
            "source_url": source_url,
            "source_class": record.get("source_class") or record.get("source_type") or "unknown",
            "retrieved_at": record.get("retrieved_at") or completed_at,
            "content_sha256": content_hash,
            "claim_span": ((record.get("quote") or {}).get("exact") if isinstance(record.get("quote"), dict) else None) or (_claim_span(record) if _availability(record) == "available" else None),
            "extraction_method": record.get("extraction_method") or infer_extraction_method(record.get("source_type") or record.get("source_class"), field=field),
            "availability": _availability(record),
            "detail_state": str(record.get("status") or "not_checked"),
        }
        for key in ("quote", "text_sha256", "archive_path", "text_archive_path", "hash_basis"):
            if record.get(key) is not None:
                evidence_row[key] = deepcopy(record[key])
        effective_at = record.get("effective_at") or _effective_at(record.get("value"))
        if effective_at:
            evidence_row["effective_at"] = effective_at
        if field in {"financials", "financial_history", "latest_annual_accounts", "accounts_history"}:
            value_period = record.get("as_of") or record.get("reporting_period")
            if not value_period:
                value = record.get("value") or {}
                if isinstance(value, dict) and value.get("records"):
                    value_period = [item.get("period") for item in value["records"] if isinstance(item, dict) and item.get("period")]
                elif isinstance(value, dict) and value.get("period"):
                    value_period = value.get("period")
            if value_period:
                evidence_row["reporting_period"] = value_period
        output_evidence.append(evidence_row)

    def source(*names: str) -> tuple[str, dict[str, Any] | None]:
        for name in names:
            if isinstance(records.get(name), dict):
                return name, records[name]
        return names[0], None

    def claim(field: str, value: Any, record_name: str, record: dict[str, Any] | None, *, checked_empty: bool = False) -> dict[str, Any]:
        availability = _availability(record)
        detail_state = str((record or {}).get("status") or "not_checked")
        note = str((record or {}).get("note") or "") or None
        if availability == "available" and (value in (None, "", [], {}) or checked_empty):
            availability = "not_available"
            value = None
            note = note or "The checked source returned no value."
        refs = [evidence_ids[record_name]] if availability == "available" and record_name in evidence_ids else []
        if availability == "available":
            supporting_rows = [item for item in output_evidence if item.get("id") in refs]
            if not refs or any(item.get("availability") != "available" for item in supporting_rows):
                availability = "not_available"
                value = None
                refs = []
                note = note or "Supporting evidence was not available."
        if availability == "available":
            evidence_row = next((item for item in output_evidence if item.get("id") == refs[0]), None) if refs else None
            reasons = _verifiability_reasons(record, evidence_row)
            if reasons:
                availability = "not_available"
                value = None
                refs = []
                note = "Evidence failed verifiability checks: " + "; ".join(reasons)
        if availability != "available":
            value = None
            refs = []
            note = note or "No verified value was available from the checked source."
        result = {
            "field": field,
            "value": value,
            "availability": availability,
            "confidence": 1.0 if availability == "available" else 0.0,
            "evidence_ids": refs,
            "detail_state": detail_state,
        }
        if note:
            result["note"] = note
        return result

    def repeated_evidence(
        field: str,
        *,
        source_url: str,
        source_class: str,
        retrieved_at: str,
        content_sha256: str | None,
        claim_span: str | None,
        extraction_method: str,
        effective_at: Any = None,
        discovered_via: str | None = None,
        date_span: str | None = None,
        quote: dict[str, Any] | None = None,
        text_sha256: str | None = None,
        archive_path: str | None = None,
        text_archive_path: str | None = None,
        hash_basis: str | None = None,
    ) -> str:
        index = len(output_evidence)
        record = {"source_url": source_url, "retrieved_at": retrieved_at, "content_sha256": content_sha256}
        identifier = _evidence_id(org, field, record, index)
        row = {
            "id": identifier,
            "source_url": source_url,
            "source_class": source_class,
            "retrieved_at": retrieved_at,
            "content_sha256": content_sha256,
            "claim_span": (quote or {}).get("exact") if isinstance(quote, dict) else claim_span,
            "extraction_method": extraction_method,
            "availability": "available",
            "detail_state": "available",
        }
        if quote:
            row["quote"] = deepcopy(quote)
        if text_sha256:
            row["text_sha256"] = text_sha256
        if archive_path:
            row["archive_path"] = archive_path
        if text_archive_path:
            row["text_archive_path"] = text_archive_path
        if hash_basis:
            row["hash_basis"] = hash_basis
        if effective_at:
            row["effective_at"] = effective_at
        if discovered_via:
            row["discovered_via"] = discovered_via
        if date_span:
            row["date_span"] = date_span[:200]
        output_evidence.append(row)
        return identifier

    def repeated_hash(source_url: str, source_class: str, value: Any, supplied: Any = None) -> str | None:
        if supplied:
            return str(supplied)
        # Repository fixtures and deterministic rule records have no fetched
        # body. Preserve their historical inspectability, but never synthesize
        # a production/live source digest from our normalized output.
        probe = {"source_url": source_url, "source_class": source_class}
        return _canonical_hash(value) if not _requires_verifiability(probe) else None

    def repeated_claim(field: str, value: Any, evidence_id: str, **details: Any) -> dict[str, Any]:
        evidence_row = next((item for item in output_evidence if item.get("id") == evidence_id), None)
        reasons = _verifiability_reasons({}, evidence_row)
        if reasons:
            if evidence_row is not None:
                evidence_row["availability"] = "not_available"
                evidence_row["detail_state"] = "failed"
            return {
                "field": field,
                "value": None,
                "availability": "not_available",
                "confidence": 0.0,
                "evidence_ids": [],
                "note": "Evidence failed verifiability checks: " + "; ".join(reasons),
                "detail_state": "failed",
                **details,
            }
        return {"field": field, "value": value, "availability": "available", "confidence": 1.0, "evidence_ids": [evidence_id], "detail_state": "available", **details}

    def social_match_key(url: str) -> str:
        parsed = urllib.parse.urlparse(url if "://" in url else "https://" + url)
        return f"{(parsed.hostname or '').casefold().removeprefix('www.')}{parsed.path.casefold()}"

    def builderr_social_value(url: str) -> str:
        """Use Builderr's stable display key without changing the source URL."""
        parsed = urllib.parse.urlparse(url if "://" in url else "https://" + url)
        host = (parsed.hostname or "").casefold().removeprefix("www.")
        path = parsed.path.rstrip("/").casefold()
        return host + path + (f"?{parsed.query.casefold()}" if parsed.query else "")

    def social_link_proof(website: dict[str, Any], social_url: str) -> tuple[str, str, str, str, dict[str, Any] | None, str | None, str | None, str | None]:
        value = website.get("value") or {}
        target = normalize_social_url(social_url) or {"url": social_url}
        target_url = str(target.get("url") or social_url).casefold()
        for link in value.get("social_links") or []:
            if not isinstance(link, dict):
                continue
            normalized = normalize_social_url(str(link.get("url") or ""))
            proof = link.get("wikidata_proof") if isinstance(link.get("wikidata_proof"), dict) else None
            if not normalized or str(normalized.get("url") or "").casefold() != target_url or not proof:
                continue
            quote = proof.get("quote") if isinstance(proof.get("quote"), dict) else None
            return (
                str(proof.get("source_url") or FALLBACK_EVIDENCE_URL),
                str((quote or {}).get("exact") or social_url),
                "wikidata_sparql_row",
                str(proof.get("content_sha256") or ""),
                quote,
                str(proof.get("archive_path") or "") or None,
                None,
                None,
            )
        containers = [value, *(value.get("pages") or [])]
        for container in containers:
            if not isinstance(container, dict):
                continue
            for link in container.get("links") or []:
                if not isinstance(link, dict):
                    continue
                href = str(link.get("url") or link.get("href") or "")
                normalized = normalize_social_url(href)
                if normalized and str(normalized.get("url") or "").casefold() == target_url:
                    quote = link.get("quote") if isinstance(link.get("quote"), dict) else website.get("quote")
                    return (
                        str(container.get("url") or website.get("source_url") or FALLBACK_EVIDENCE_URL),
                        str((quote or {}).get("exact") or link.get("text") or href or social_url),
                        "html_link",
                        str(container.get("content_sha256") or value.get("content_sha256") or website.get("content_sha256") or _canonical_hash(value)),
                        quote,
                        str(container.get("archive_path") or value.get("archive_path") or website.get("archive_path") or "") or None,
                        str(container.get("text_sha256") or value.get("text_sha256") or website.get("text_sha256") or "") or None,
                        str(container.get("text_archive_path") or value.get("text_archive_path") or website.get("text_archive_path") or "") or None,
                    )

        def same_as(node: Any) -> bool:
            if isinstance(node, dict):
                values = node.get("sameAs")
                values = values if isinstance(values, list) else [values]
                for candidate in values:
                    normalized = normalize_social_url(str(candidate or ""))
                    if normalized and str(normalized.get("url") or "").casefold() == target_url:
                        return True
                return any(same_as(child) for child in node.values())
            if isinstance(node, list):
                return any(same_as(child) for child in node)
            return False

        if same_as(value.get("structured_organisations") or []) or same_as(value.get("json_ld") or []):
            # A social URL may be discovered in a secondary page.  Prefer that
            # page's quote and archive instead of pairing it with the
            # homepage hash, which makes offsets unverifiable.
            page_proof = next(
                (
                    page
                    for page in value.get("pages") or []
                    if isinstance(page, dict)
                    and isinstance(page.get("social_link_quotes"), dict)
                    and target_url in page["social_link_quotes"]
                ),
                None,
            )
            quote = (page_proof or {}).get("social_link_quotes", {}).get(target_url) if page_proof else None
            quote = quote or (value.get("social_link_quotes") or {}).get(target_url) or website.get("quote")
            proof = page_proof or value
            return (
                str(proof.get("url") or value.get("final_url") or website.get("source_url") or FALLBACK_EVIDENCE_URL),
                str((quote or {}).get("exact") or social_url),
                "jsonld_sameas",
                str(proof.get("content_sha256") or value.get("content_sha256") or website.get("content_sha256") or _canonical_hash(value)),
                quote,
                str(proof.get("archive_path") or value.get("archive_path") or website.get("archive_path") or "") or None,
                str(proof.get("text_sha256") or value.get("text_sha256") or website.get("text_sha256") or "") or None,
                str(proof.get("text_archive_path") or value.get("text_archive_path") or website.get("text_archive_path") or "") or None,
            )
        return (
            str(value.get("final_url") or website.get("source_url") or FALLBACK_EVIDENCE_URL),
            social_url,
            "html_link",
            str(value.get("content_sha256") or website.get("content_sha256") or _canonical_hash(value)),
            website.get("quote"),
            str(value.get("archive_path") or website.get("archive_path") or "") or None,
            str(value.get("text_sha256") or website.get("text_sha256") or "") or None,
            str(value.get("text_archive_path") or website.get("text_archive_path") or "") or None,
        )

    claims: list[dict[str, Any]] = []
    if not profile.get("_missing_registry") and not profile.get("input_error"):
        name, registry = source("registry_live", "registry")
        claims.append(claim("legal_identity", (registry or {}).get("value"), name, registry))

        website_name, website = source("website")
        website_value = (website or {}).get("value") or {}
        brand = _brand_value(website_value)
        claims.append(claim("public_brand", brand, website_name, website, checked_empty=bool(website and not brand)))

        brief_name, brief = source("company_brief")
        brief_value = (brief or {}).get("value") if isinstance(brief, dict) else None
        # A registry-derived brief is a composed summary, not text from the
        # website that happened to be discovered alongside it.  Cite the live
        # registry record when it is available so the span and URL agree.
        if isinstance(brief_value, dict) and brief_value.get("registry_derived") and registry is not None:
            brief_name, brief = name, registry
        if brief is None and registry is not None:
            raw = (registry.get("value") or {}) if isinstance(registry.get("value"), dict) else {}
            municipality = raw.get("forretningsadresse.kommune") or raw.get("postadresse.kommune") or profile.get("municipality") or "an unreported municipality"
            industry = raw.get("naeringskode1.beskrivelse") or raw.get("naeringskode1_beskrivelse") or raw.get("industry_label") or "not reported"
            registry_text = f"Registrert i {municipality}."
            if industry and str(industry).casefold() not in {"uoppgitt", "ikke oppgitt", "not reported"}:
                registry_text = f"{registry_text} Bransje: {industry}."
            brief = evidence(
                "company_brief",
                "available",
                registry.get("source_type") or registry.get("source_class") or "official_registry",
                registry.get("source_url") or FALLBACK_EVIDENCE_URL,
                value={"summary": registry_text, "parts": [{"text": registry_text, "source_class": "official_registry", "source_url": registry.get("source_url") or FALLBACK_EVIDENCE_URL, "claim_span": registry_text, "kind": "registry"}], "registry_derived": True, "checked": True},
                retrieved_at=registry.get("retrieved_at") or completed_at,
                content_sha256=registry.get("content_sha256") or _canonical_hash(registry.get("value")),
            )
            if registry.get("claim_span"):
                brief["claim_span"] = str(registry["claim_span"])[:1000]
            brief_name = "registry"
            brief_value = brief.get("value")
        claims.append(claim("company_brief", brief_value if brief_value is not None else (brief or {}).get("value"), brief_name, brief))

        activity_name, activity = source("public_activity")
        if activity is not None:
            activity_value = (activity or {}).get("value") or {}
            claims.append(claim("public_activity", activity_value, activity_name, activity, checked_empty=activity.get("status") == "available" and not (activity_value.get("items") if isinstance(activity_value, dict) else activity_value)))
        else:
            claims.append({"field": "public_activity", "value": None, "availability": "not_available", "confidence": 0.0, "evidence_ids": [], "detail_state": "not_fetched", "note": "The public-activity source was not checked."})

        financial_name, financial = source("financials")
        financial_value = (financial or {}).get("value") or {}
        account_records = financial_value.get("records") if isinstance(financial_value, dict) else []
        # The accounts API lists filed years oldest first; "latest" must be the newest period.
        ordered_records = sorted(account_records or [], key=_account_sort_key, reverse=True)
        latest_claim = claim("latest_annual_accounts", ordered_records[0] if ordered_records else None, financial_name, financial, checked_empty=bool(financial and not ordered_records))
        registry_year = _period_year(profile.get("latest_submitted_accounts"))
        retained_year = _period_year(_period_end(ordered_records[0])) if ordered_records else None
        if registry_year is not None and retained_year is not None and registry_year > retained_year:
            latest_claim["stale_vs_registry"] = True
            latest_claim["availability"] = "ambiguous"
            latest_claim["confidence"] = 0.0
            latest_claim["note"] = f"Registry lists a {registry_year} filing that was not retrieved."
        claims.append(latest_claim)

        history_name, history = source("financial_history")
        history_value = (history or {}).get("value") or {}
        if history:
            if isinstance(history_value, dict):
                years_or_pdfs = history_value.get("years") or history_value.get("pdfs")
            else:
                years_or_pdfs = history_value
            claims.append(claim("accounts_history", history_value, history_name, history, checked_empty=bool(history and not years_or_pdfs)))
        else:
            # The older filed years are already in the accounts records; report them as history
            # with the same source evidence instead of leaving the section unchecked.
            older = ordered_records[1:]
            claims.append(claim("accounts_history", older if older else None, financial_name, financial, checked_empty=bool(financial and not older)))

        roles_name, roles = source("roles")
        roles_value = (roles or {}).get("value") or {}
        claims.append(claim("leadership", roles_value.get("roles", roles_value), roles_name, roles, checked_empty=bool(roles and not roles_value.get("roles"))))

        locations_name, locations = source("locations")
        locations_value = (locations or {}).get("value") or {}
        claims.append(claim("registered_workplaces", locations_value.get("locations", locations_value), locations_name, locations, checked_empty=bool(locations and not locations_value.get("locations"))))

        group_name, group = source("group")
        claims.append(claim("group_links", (group or {}).get("value"), group_name, group, checked_empty=bool(group and not (group or {}).get("value"))))

        official_value = website_value or (profile.get("claims") or {}).get("official_website") or {}
        official_claim = claim("official_website", official_value, website_name, website, checked_empty=bool(website and not official_value))
        if official_claim["availability"] == "available":
            # The profile/cache keeps the complete website object.  The emitted
            # scored claim is deliberately narrow: its URL is the same
            # canonical URL carried by the first evidence row, while every
            # other website fact remains available in value_details.
            first_evidence = next(
                (item for item in output_evidence if item.get("id") in official_claim["evidence_ids"]),
                {},
            )
            official_claim["value"] = str(first_evidence.get("source_url") or (official_value or {}).get("final_url") or "")
            # The terminal envelope builds the contract from its copied
            # profile; sharing this graph avoids a second full page tree.
            official_claim["value_details"] = official_value
        claims.append(official_claim)

        profiles_value = website_value.get("social_links") or []
        claims.append(claim("company_profiles", profiles_value, website_name, website, checked_empty=bool(website and not profiles_value)))

        hiring_name, hiring = source("hiring", "nav_jobs")
        nav = hiring
        nav_value = (nav or {}).get("value") if nav else (profile.get("claims") or {}).get("nav_jobs")
        hiring_value = nav_value.get("ads") if isinstance(nav_value, dict) and "ads" in nav_value else nav_value
        if isinstance(nav_value, dict) and "postings" in nav_value:
            hiring_value = nav_value
        claims.append(claim("hiring", hiring_value, hiring_name, hiring, checked_empty=bool(nav and not hiring_value)))

        # Repeated claim rows are additive: the legacy kit/profile fields above
        # remain unchanged, while each scored fact gets its own evidence pointer.
        if website:
            website_value = (website.get("value") or {}) if isinstance(website, dict) else {}
            seen_social: set[str] = set()
            for link in website_value.get("social_links") or []:
                if not isinstance(link, dict) or not link.get("url"):
                    continue
                canonical = (normalize_social_url(str(link["url"])) or {"url": str(link["url"])})["url"]
                if canonical in seen_social:
                    continue
                seen_social.add(canonical)
                source_url, claim_span, method, content_hash, quote, archive_path, text_sha256, text_archive_path = social_link_proof(website, canonical)
                is_wikidata = str(link.get("source") or "") == "wikidata"
                wikidata_proof = link.get("wikidata_proof") if isinstance(link.get("wikidata_proof"), dict) else {}
                social_id = repeated_evidence("social_profile", source_url=source_url, source_class="wikidata" if is_wikidata else "company_owned", retrieved_at=str(wikidata_proof.get("retrieved_at") or website.get("retrieved_at") or completed_at), content_sha256=content_hash, claim_span=claim_span, extraction_method=method, quote=quote, archive_path=archive_path, text_sha256=text_sha256, text_archive_path=text_archive_path, hash_basis=wikidata_proof.get("hash_basis") if is_wikidata else None)
                claims.append(repeated_claim("social_profile", builderr_social_value(canonical), social_id, match_key=social_match_key(canonical), match_basis="wikidata_org_number" if is_wikidata else "verified_company_site_link"))

        hiring_source = hiring if isinstance(hiring, dict) else None
        if hiring_source:
            hiring_value_dict = hiring_source.get("value") if isinstance(hiring_source.get("value"), dict) else {}
            career_urls = []
            if hiring_value_dict.get("careers_page_url"):
                career_urls.append(str(hiring_value_dict["careers_page_url"]))
            for career_url in career_urls:
                career_id = repeated_evidence("hiring_signal", source_url=career_url, source_class="company_owned", retrieved_at=str(hiring_source.get("retrieved_at") or completed_at), content_sha256=repeated_hash(career_url, "company_owned", hiring_value_dict, hiring_source.get("content_sha256")), claim_span=str(hiring_value_dict.get("career_claim_span") or career_url), extraction_method=str(hiring_source.get("extraction_method") or "html_text_span"), quote=hiring_value_dict.get("career_quote") or hiring_source.get("quote"), archive_path=hiring_source.get("archive_path"), text_sha256=hiring_source.get("text_sha256"), text_archive_path=hiring_source.get("text_archive_path"))
                claims.append(repeated_claim("hiring_signal", career_url, career_id, value_details={"kind": "careers_page"}))
            postings = list(hiring_value_dict.get("postings") or [])
            if not postings:
                postings = [*(hiring_value_dict.get("company_site_postings") or []), *(hiring_value_dict.get("nav_ads") or [])]
            if not postings and isinstance(hiring_value_dict.get("ads"), list):
                postings = list(hiring_value_dict.get("ads") or [])
            if not postings and isinstance((hiring_source.get("value") if hiring_source else None), list):
                postings = list(hiring_source.get("value") or [])
            seen_postings: set[str] = set()
            for posting in postings:
                if not isinstance(posting, dict) or not posting.get("url"):
                    continue
                posting_url = str(posting["url"])
                if posting_url in seen_postings:
                    continue
                seen_postings.add(posting_url)
                posting_id = repeated_evidence(
                    "hiring_signal",
                    source_url=posting_url,
                    source_class=str(posting.get("source_class") or hiring_source.get("source_class") or "company_owned"),
                    retrieved_at=str(hiring_source.get("retrieved_at") or completed_at),
                    content_sha256=repeated_hash(posting_url, str(posting.get("source_class") or hiring_source.get("source_class") or "company_owned"), posting, posting.get("content_sha256") or hiring_source.get("content_sha256")),
                    claim_span=str(posting.get("claim_span") or posting.get("title") or posting_url),
                    extraction_method=str(posting.get("extraction_method") or hiring_source.get("extraction_method") or "html_text_span"),
                    effective_at=posting.get("effective_at") or posting.get("posted") or posting.get("published") or posting.get("date"),
                    quote=posting.get("quote"),
                    text_sha256=posting.get("text_sha256"),
                    archive_path=posting.get("archive_path"),
                    text_archive_path=posting.get("text_archive_path"),
                )
                claims.append(repeated_claim("hiring_signal", posting_url, posting_id, value_details={"kind": "posting", "title": posting.get("title") or ""}))

        activity_source = activity if isinstance(activity, dict) else None
        if activity_source:
            activity_value = activity_source.get("value") if isinstance(activity_source.get("value"), dict) else {}
            for item in activity_value.get("items") or []:
                if not isinstance(item, dict) or not item.get("url") or not (item.get("published_at") or item.get("date")):
                    continue
                published_at = str(item.get("published_at") or item.get("date"))
                article_url = str(item.get("article_url") if item.get("article_verified") and item.get("article_url") else item.get("url"))
                evidence_url = article_url if item.get("article_verified") else str(item.get("url") or item.get("source_url") or article_url)
                article_id = repeated_evidence(
                    "dated_news",
                    source_url=evidence_url,
                    source_class=str(item.get("source_class") or activity_source.get("source_class") or "company_owned"),
                    retrieved_at=str(activity_source.get("retrieved_at") or completed_at),
                    content_sha256=repeated_hash(evidence_url, str(item.get("source_class") or activity_source.get("source_class") or "company_owned"), item, item.get("article_content_sha256") or item.get("content_sha256") or activity_source.get("content_sha256")),
                    claim_span=str(item.get("article_claim_span") if item.get("article_verified") else item.get("claim_span") or item.get("title") or ""),
                    extraction_method=str(item.get("article_extraction_method") if item.get("article_verified") else item.get("extraction_method") or activity_source.get("extraction_method") or "html_text_span"),
                    effective_at=published_at,
                    discovered_via=str(item.get("discovered_via") or activity_source.get("source_url") or ""),
                    date_span=str(item.get("date_span") or published_at),
                    quote=item.get("article_quote") if item.get("article_verified") else item.get("quote"),
                    text_sha256=item.get("article_text_sha256") if item.get("article_verified") else item.get("text_sha256"),
                    archive_path=item.get("article_archive_path") if item.get("article_verified") else item.get("archive_path"),
                    text_archive_path=item.get("article_text_archive_path") if item.get("article_verified") else item.get("text_archive_path"),
                )
                claims.append(repeated_claim("dated_news", f"{item.get('title')} ({published_at})", article_id, value_details={"title": item.get("title"), "published_at": published_at, "url": article_url}))

        synthesis = _synthesis(profile, claims, output_evidence, completed_at)
        brief_claim = next((item for item in claims if item.get("field") == "company_brief"), None)
        if brief_claim is not None and brief_claim.get("availability") == "available":
            brief_value = brief_claim.get("value") if isinstance(brief_claim.get("value"), dict) else {"summary": brief_claim.get("value")}
            brief_claim["value"] = {**brief_value, **synthesis}

        refresh_record = {
            "status": "available",
            "source_url": "https://builderr.ai/docs/signalpost-evaluation-harness.md",
            "source_type": "runtime_metadata",
            "retrieved_at": completed_at or utc_now(),
            "value": {"run_id": run_id, "organisation_number": org, "run_metrics": profile.get("run_metrics") or {}, "recall_cache": profile.get("recall_cache")},
        }
        refresh_id = _evidence_id(org, "refresh_metadata", refresh_record, len(output_evidence))
        evidence_ids["refresh_metadata"] = refresh_id
        output_evidence.append({"id": refresh_id, "source_url": refresh_record["source_url"], "source_class": "runtime_metadata", "retrieved_at": completed_at, "content_sha256": _canonical_hash(refresh_record["value"]), "claim_span": _dumps_sorted(refresh_record["value"])[:1000], "extraction_method": "runtime_metadata"})
        claims.append(claim("refresh_metadata", refresh_record["value"], "refresh_metadata", refresh_record))

    errors = list(profile.get("errors") or [])
    for field, record in records.items():
        if isinstance(record, dict) and record.get("status") in {"failed", "source_error"}:
            errors.append({"module": field, "kind": record.get("note") or record.get("status")})
    metrics = profile.get("run_metrics") or {}
    operations = {
        "requests": int(metrics.get("requests") or 0),
        "bytes": int(metrics.get("bytes") or 0),
        "runtime_ms": int(metrics.get("elapsed_ms") or 0),
        "third_party_cost_usd": 0.0,
    }
    evidence_by_id = {str(item.get("id")): item for item in output_evidence}
    external_handles = []
    external_posts = []
    external_jobs = []
    external_careers = None
    for repeated in claims:
        field = repeated.get("field")
        refs = repeated.get("evidence_ids") or []
        proof = evidence_by_id.get(str(refs[0])) or {} if refs else {}
        if field == "social_profile":
            external_handles.append({"platform": str(repeated.get("match_key") or "").split(".", 1)[0], "url": repeated.get("value"), "rightsStatus": "approved"})
        elif field == "dated_news":
            details = repeated.get("value_details") or {}
            external_posts.append({"text": details.get("title") or str(repeated.get("value") or "").rsplit(" (", 1)[0], "date_published": details.get("published_at") or proof.get("effective_at"), "source": proof.get("source_url"), "retrievedAt": proof.get("retrieved_at"), "hash": proof.get("content_sha256"), "sourceClass": proof.get("source_class") or "company_owned"})
        elif field == "hiring_signal":
            details = repeated.get("value_details") or {}
            if details.get("kind") == "careers_page":
                external_careers = {"url": repeated.get("value"), "retrievedAt": proof.get("retrieved_at"), "hash": proof.get("content_sha256")}
            else:
                external_jobs.append({"title": details.get("title") or str(repeated.get("value") or ""), "url": repeated.get("value"), "posted": proof.get("effective_at"), "source": proof.get("source_url"), "retrievedAt": proof.get("retrieved_at"), "hash": proof.get("content_sha256")})
    external: dict[str, Any] = {"handles": external_handles, "company_site": {"posts": external_posts, "jobs": external_jobs}}
    if external_careers:
        external["company_site"]["careers_page"] = external_careers
    terminal_status = "completed" if profile.get("_missing_registry") is not True and not profile.get("input_error") else "source_error"
    return {
        "run": {"run_id": run_id, "started_at": started_at, "completed_at": completed_at, "terminal_status": terminal_status},
        "claims": claims,
        "evidence": output_evidence,
        "errors": errors,
        "operations": operations,
        "external": external,
    }


__all__ = ["ALLOWED_AVAILABILITY", "SCORED_EXTERNAL_FIELDS", "build_contract_sections"]
