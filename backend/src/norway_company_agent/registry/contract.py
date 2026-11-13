"""Published envelope sections derived from the existing profile evidence."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import unicodedata
import urllib.parse
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ..core.evidence import evidence, infer_extraction_method, utc_now
from ..core.evidence_archive import quote_for
from ..web.website import normalize_social_url, registered_domain

ALLOWED_AVAILABILITY = {"available", "not_available", "blocked", "not_applicable", "ambiguous", "failed", "not_checked"}
SCORED_EXTERNAL_FIELDS = frozenset({"official_website", "social_profile", "hiring_signal", "dated_news", "dated_activity"})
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


def _claim_value_format_enabled() -> bool:
    """Enable the score-pool claim shapes unless the compatibility switch is off."""
    return str(os.environ.get("SIGNALPOST_CLAIM_VALUE_FORMAT", "1")).strip() != "0"


def _role_level_hiring_enabled() -> bool:
    return str(os.environ.get("SIGNALPOST_ROLE_LEVEL_HIRING", "1")).strip() != "0"


def _normalised_title(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").casefold()).strip(" .:-|/")


def _homepage_title_values(website_value: dict[str, Any]) -> set[str]:
    values: set[str] = set()
    for key in ("title", "og:site_name", "site_name"):
        candidate = website_value.get(key)
        if candidate:
            values.add(_normalised_title(candidate))
    opengraph = website_value.get("opengraph") or website_value.get("meta") or {}
    if isinstance(opengraph, dict):
        for key in ("title", "og:title", "og:site_name", "site_name"):
            candidate = opengraph.get(key)
            if candidate:
                values.add(_normalised_title(candidate))
    homepage_url = str(website_value.get("final_url") or website_value.get("url") or "")
    for page in website_value.get("pages") or []:
        if not isinstance(page, dict):
            continue
        page_url = str(page.get("url") or "")
        if homepage_url and page_url and registered_domain(page_url) != registered_domain(homepage_url):
            continue
        page_path = urllib.parse.urlparse(page_url).path.rstrip("/")
        if page_path not in {"", "/"}:
            continue
        for key in ("title", "og:site_name", "site_name"):
            candidate = page.get(key)
            if candidate:
                values.add(_normalised_title(candidate))
        page_og = page.get("opengraph") or page.get("meta") or {}
        if isinstance(page_og, dict):
            for key in ("title", "og:title", "og:site_name", "site_name"):
                candidate = page_og.get(key)
                if candidate:
                    values.add(_normalised_title(candidate))
    return {value for value in values if value}


def _has_article_path(item_url: str, website_value: dict[str, Any]) -> bool:
    parsed = urllib.parse.urlparse(item_url)
    path = parsed.path.rstrip("/")
    if not path:
        return False
    homepage_url = str(website_value.get("final_url") or website_value.get("url") or "")
    homepage_path = urllib.parse.urlparse(homepage_url).path.rstrip("/")
    if path == homepage_path:
        return False
    return path.casefold() not in {"/index.html", "/index.htm", "/index.php", "/home"}


def _is_homepage_title_item(item: dict[str, Any], website_value: dict[str, Any]) -> bool:
    title = _normalised_title(item.get("title"))
    if not title or _has_article_path(str(item.get("article_url") or item.get("url") or ""), website_value):
        return False
    return any(title == homepage or title in homepage or homepage in title for homepage in _homepage_title_values(website_value))


def official_website_claim_domain(value: Any) -> str | None:
    """Return a registrable official-site domain from either supported claim shape."""
    text = str(value or "").strip()
    if not text:
        return None
    parsed = urllib.parse.urlparse(text)
    if parsed.scheme:
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return None
        return registered_domain(text) or parsed.hostname.rstrip(".").casefold() or None
    if any(character in text for character in "/?#@: "):
        return None
    candidate = "https://" + text
    parsed = urllib.parse.urlparse(candidate)
    if not parsed.hostname or parsed.netloc.casefold() != text.rstrip(".").casefold():
        return None
    return registered_domain(candidate) or parsed.hostname.rstrip(".").casefold() or None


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
        result_statement = f"The latest {scope or 'account'} filing reports a {result_kind} of {currency} {_synthesis_amount(result_value)}."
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


def _synthesis_v2_enabled() -> bool:
    return str(os.environ.get("SIGNALPOST_SYNTHESIS_V2", "1")).strip() != "0"


def synthesis_evidence_citations_enabled(env: dict[str, str] | None = None) -> bool:
    """Restrict synthesis citations to evidence for the sentence's claims."""
    values = os.environ if env is None else env
    return str(values.get("SIGNALPOST_SYNTHESIS_EVIDENCE_CITATIONS", "1")).strip() != "0"


def synthesis_number_format_enabled(env: dict[str, str] | None = None) -> bool:
    """Use human-readable monetary amounts in published synthesis text."""
    values = os.environ if env is None else env
    return str(values.get("SIGNALPOST_SYNTHESIS_NUMBER_FORMAT", "1")).strip() != "0"


def synthesis_wording_enabled(env: dict[str, str] | None = None) -> bool:
    """Use the precision wording fixes in the sourced synthesis block."""
    values = os.environ if env is None else env
    return str(values.get("SIGNALPOST_SYNTHESIS_WORDING", "1")).strip() != "0"


def _dated_activity_enabled() -> bool:
    return str(os.environ.get("SIGNALPOST_DATED_ACTIVITY", "1")).strip() != "0"


def dated_activity_labels_enabled(env: dict[str, str] | None = None) -> bool:
    """Use the explicit English Brreg event-label map by default."""
    values = os.environ if env is None else env
    return str(values.get("SIGNALPOST_DATED_ACTIVITY_LABELS", "1")).strip() != "0"


def activity_org_citation_enabled(env: dict[str, str] | None = None) -> bool:
    """Prefer same-date per-organisation registry evidence over the bulk CSV."""
    values = os.environ if env is None else env
    return str(values.get("SIGNALPOST_ACTIVITY_ORG_CITATION", "1")).strip() != "0"


def _synthesis_claims(claims: list[dict[str, Any]], *fields: str) -> list[dict[str, Any]]:
    wanted = set(fields)
    return [item for item in claims if isinstance(item, dict) and item.get("field") in wanted]


def _synthesis_refs(claims: list[dict[str, Any]], evidence_by_id: dict[str, dict[str, Any]], *fields: str) -> list[str]:
    result: list[str] = []
    for claim in _synthesis_claims(claims, *fields):
        for reference in claim.get("evidence_ids") or []:
            reference = str(reference)
            if reference in evidence_by_id and reference not in result:
                result.append(reference)
    return result


def _synthesis_date(value: Any) -> str | None:
    parsed = _date_value(value)
    if parsed:
        return parsed.date().isoformat()
    text = str(value or "").strip()
    return text[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", text) else None


def _synthesis_amount(value: Any) -> str:
    number = _as_number(value)
    if number is None:
        return str(value)
    if not synthesis_number_format_enabled() or not math.isfinite(number):
        return f"{number:g}"
    if abs(number) >= 10_000_000:
        return f"{number / 1_000_000:.1f} million"
    return f"{int(round(number)):,}"


def _clean_synthesis_site_text(value: Any) -> str:
    text = str(value or "")
    cleaned: list[str] = []
    for character in text.replace("\ufffd", ""):
        if unicodedata.category(character).startswith("C"):
            if character in "\t\r\n":
                cleaned.append(" ")
            continue
        cleaned.append(character)
    return re.sub(r"\s+", " ", "".join(cleaned)).strip()


def _synthesis_sentence(
    statement: str,
    refs: list[str],
    evidence_by_id: dict[str, dict[str, Any]],
    completed_at: str,
    *,
    fallback_refs: list[str] | None = None,
) -> dict[str, Any]:
    references: list[str] = []
    candidate_references = [*refs, *(fallback_refs or [])]
    if not synthesis_evidence_citations_enabled():
        candidate_references.extend(sorted(evidence_by_id))
    for reference in candidate_references:
        if reference in evidence_by_id and reference not in references:
            references.append(reference)
    references = references[:4]
    rows = [evidence_by_id[reference] for reference in references]
    source_urls: list[str] = []
    for row in rows:
        url = str(row.get("source_url") or "")
        if url and url not in source_urls:
            source_urls.append(url)
    if not source_urls and not synthesis_evidence_citations_enabled():
        source_urls = [FALLBACK_EVIDENCE_URL]
    retrieved_at = str((rows[0] if rows else {}).get("retrieved_at") or completed_at or "1970-01-01T00:00:00Z")
    clean = re.sub(r"\s+", " ", str(statement).strip())
    if clean and clean[-1] not in ".!?":
        clean += "."
    rendered = clean + (f" [Source: {source_urls[0]}]" if source_urls else "")
    return {
        "statement": clean,
        "text": rendered,
        "source_url": source_urls[0] if source_urls else "",
        "source_urls": source_urls,
        "retrieved_at": retrieved_at,
        "evidence_ids": references,
    }


def _synthesis_role_name(role: dict[str, Any]) -> str:
    name = role.get("name") or role.get("person_name")
    person = role.get("person")
    if not name and isinstance(person, dict):
        name = person.get("name")
        nested = person.get("navn")
        if not name and isinstance(nested, dict):
            name = " ".join(str(nested.get(key) or "").strip() for key in ("fornavn", "mellomnavn", "etternavn") if nested.get(key)).strip()
    return str(name or "").strip()


def _synthesis_role_label(role: dict[str, Any]) -> str:
    values = [role.get(key) for key in ("role", "role_code", "type", "description", "beskrivelse")]
    role_type = role.get("rolle")
    if isinstance(role_type, dict):
        values.extend(role_type.get(key) for key in ("kode", "beskrivelse", "description"))
    return " ".join(str(value or "") for value in values).casefold()


def _synthesis_financial_sentence(
    profile: dict[str, Any],
    claims: list[dict[str, Any]],
    evidence_by_id: dict[str, dict[str, Any]],
    field_evidence_ids: dict[str, str],
    completed_at: str,
    *,
    fallback_refs: list[str] | None = None,
) -> tuple[dict[str, Any], bool]:
    financial = (profile.get("evidence") or {}).get("financials") or {}
    value = financial.get("value") if isinstance(financial, dict) else {}
    records = value.get("records") if isinstance(value, dict) else []
    ordered = sorted((item for item in records or [] if isinstance(item, dict)), key=_account_sort_key, reverse=True)
    refs = _synthesis_refs(claims, evidence_by_id, "latest_annual_accounts", "accounts_history")
    if not refs and field_evidence_ids.get("financials"):
        refs = [field_evidence_ids["financials"]]
    if len(ordered) < 2:
        if len(ordered) == 1:
            period = _period_end(ordered[0]) or "an undated period"
            statement = f"Revenue trend is unknown because only one retained filing covers {period}."
        else:
            statement = "Revenue trend is unknown because no retained annual filing was available."
        return _synthesis_sentence(statement, refs, evidence_by_id, completed_at, fallback_refs=fallback_refs), False

    newest = ordered[0]
    newest_scope = _account_scope(newest)
    newest_currency = _account_currency(newest)
    comparable = [
        item for item in ordered[1:]
        if newest_scope and newest_currency and _account_scope(item) == newest_scope and _account_currency(item) == newest_currency
    ]
    if not comparable:
        scope = newest_scope or "the latest account scope"
        return _synthesis_sentence(f"Revenue trend is unknown because no earlier filing matches the latest {scope} scope and currency.", refs, evidence_by_id, completed_at, fallback_refs=fallback_refs), False
    previous = comparable[0]
    current_revenue = _as_number(newest.get("revenue"))
    previous_revenue = _as_number(previous.get("revenue"))
    if current_revenue is None or previous_revenue is None or current_revenue <= 0 or previous_revenue <= 0:
        return _synthesis_sentence("Revenue trend is unknown because the two comparable filings do not contain two positive revenue values.", refs, evidence_by_id, completed_at, fallback_refs=fallback_refs), False
    change = current_revenue - previous_revenue
    percent = round(change / abs(previous_revenue) * 100, 1)
    if change > 0:
        direction = f"increased {percent:g}%"
        growing = True
    elif change < 0:
        direction = f"decreased {abs(percent):g}%"
        growing = False
    else:
        direction = "was unchanged at 0%"
        growing = False
    currency = newest_currency.upper()
    from_period = _period_end(previous)
    to_period = _period_end(newest)
    from_year = from_period[:4] if from_period else "the earlier period"
    to_year = to_period[:4] if to_period else "the latest period"
    if change == 0 and synthesis_wording_enabled():
        statement = f"Revenue was unchanged at {currency} {_synthesis_amount(current_revenue)} ({from_year} to {to_year})"
    else:
        statement = f"Revenue {direction} from {currency} {_synthesis_amount(previous_revenue)} to {currency} {_synthesis_amount(current_revenue)}, {from_year} to {to_year}"
    previous_result = _as_number(previous.get("annual_result"))
    current_result = _as_number(newest.get("annual_result"))
    if previous_result is None:
        previous_result = _as_number(previous.get("operating_result"))
    if current_result is None:
        current_result = _as_number(newest.get("operating_result"))
    if previous_result is not None and current_result is not None:
        if previous_result < 0 < current_result:
            statement += "; result turned from a loss to a profit"
        elif current_result > previous_result:
            statement += f"; result increased from {currency} {_synthesis_amount(previous_result)} to {currency} {_synthesis_amount(current_result)}"
        elif current_result < previous_result:
            statement += f"; result decreased from {currency} {_synthesis_amount(previous_result)} to {currency} {_synthesis_amount(current_result)}"
        else:
            statement += f"; result was unchanged at {currency} {_synthesis_amount(current_result)}"
    statement += "."
    return _synthesis_sentence(statement, refs, evidence_by_id, completed_at, fallback_refs=fallback_refs), growing


def _dated_activity_label(key: Any) -> str | None:
    normalized = re.sub(r"([a-zæøå])([A-ZÆØÅ])", r"\1 \2", str(key or "")).replace("_", " ").casefold()
    normalized = re.sub(r"\s+", " ", normalized).strip()
    if not dated_activity_labels_enabled():
        return normalized or "registry event"
    labels = {
        "stiftelsesdato": "company founded",
        "registreringsdatoenhetsregisteret": "registered in the Entity Register",
        "registreringsdato": "registered",
        "registreringsdatoforetaksregisteret": "registered in the Register of Business Enterprises",
        "registreringsdatomerverdiavgiftsregisteret": "VAT registered",
        "registreringsdatomva": "VAT registered",
        "registreringsdatostiftelsesregisteret": "registered in the Register of Foundations",
        "vedtektsdato": "articles of association dated",
        "kapital.innfortdato": "share capital paid in",
        "innfortdato": "share capital paid in",
        "fravalgrevisjonbeslutningsdato": "audit exemption chosen",
        "fravalgrevisjondato": "audit exemption effective",
        "oppstartsdato": "business started",
        "avviklingsdato": "liquidation started",
        "tvangsavviklingsdato": "compulsory liquidation started",
        "konkursdato": "bankruptcy date",
        "sistendret": "registry record last changed",
        "sistoppdatert": "registry record last updated",
        "vatregistrationdate": "VAT registered",
    }
    return labels.get(normalized.replace(" ", ""))


def _dated_activity_walk(value: Any, path: tuple[str, ...] = ()) -> list[tuple[str, str, str]]:
    found: list[tuple[str, str, str]] = []
    if isinstance(value, dict):
        for key in sorted(value, key=lambda item: str(item).casefold()):
            child = value.get(key)
            date = _synthesis_date(child)
            key_text = str(key)
            key_normalized = key_text.casefold().replace("_", "")
            if date and ("dato" in key_normalized or key_normalized in {"date", "timestamp", "tidspunkt"}):
                label = _dated_activity_label(key_text)
                if label:
                    found.append((label, date, str(child)))
            elif isinstance(child, (dict, list)):
                found.extend(_dated_activity_walk(child, (*path, key_text)))
    elif isinstance(value, list):
        for child in value:
            found.extend(_dated_activity_walk(child, path))
    return found


def _is_per_organisation_registry_record(record: Any) -> bool:
    if not isinstance(record, dict) or record.get("status") != "available":
        return False
    source_url = str(record.get("source_url") or "")
    try:
        path = urllib.parse.urlparse(source_url).path
    except (TypeError, ValueError):
        return False
    return bool(re.search(r"/enhetsregisteret/api/enheter/\d+/?$", path))


def _dated_activity_events(profile: dict[str, Any]) -> list[dict[str, Any]]:
    records = profile.get("evidence") or {}
    registry_record_name = "registry" if isinstance(records.get("registry"), dict) else "registry_live"
    registry_record = records.get(registry_record_name) if isinstance(records.get(registry_record_name), dict) else {}
    organisation_record = records.get("registry_live") if isinstance(records.get("registry_live"), dict) else None
    organisation_record_name = "registry_live" if activity_org_citation_enabled() and _is_per_organisation_registry_record(organisation_record) else None
    organisation_activity_keys = {
        (label, date)
        for label, date, _raw_value in _dated_activity_walk((organisation_record or {}).get("value"))
    } if organisation_record_name else set()
    registry_value = registry_record.get("value") if isinstance(registry_record, dict) else {}
    raw = profile.get("raw") if isinstance(profile.get("raw"), dict) and registry_record.get("status") == "available" else registry_value if registry_record.get("status") == "available" else {}
    if not isinstance(raw, dict):
        raw = {}
    event_rows: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    def add(label: str, date: str, raw_value: str, source_name: str, display: str | None = None) -> None:
        key = (label, date)
        if key in seen:
            return
        seen.add(key)
        event_rows.append({"label": label, "date": date, "raw_value": raw_value, "source_name": source_name, "display": display})

    for label, date, raw_value in _dated_activity_walk(raw):
        source_name = organisation_record_name if (label, date) in organisation_activity_keys else registry_record_name
        add(label, date, raw_value, source_name)

    updates = records.get("brreg_updates") if isinstance(records.get("brreg_updates"), dict) else None
    if updates and updates.get("status") == "available":
        update_value = updates.get("value")
        for label, date, raw_value in _dated_activity_walk(update_value):
            add(f"registry update: {label}", date, raw_value, "brreg_updates")

    financial = records.get("financials") if isinstance(records.get("financials"), dict) else {}
    financial_value = financial.get("value") if isinstance(financial.get("value"), dict) else {}
    financial_records = [item for item in financial_value.get("records") or [] if isinstance(item, dict)] if financial.get("status") == "available" else []
    if financial_records:
        latest = sorted(financial_records, key=_account_sort_key, reverse=True)[0]
        period = _period_end(latest)
        date = _synthesis_date(period)
        if date:
            if dated_activity_labels_enabled():
                year = date[:4]
                add(f"annual accounts for {year}", date, date, "financials", f"annual accounts for {year} (period ended {date})")
            else:
                year = str(profile.get("latest_submitted_accounts") or date[:4])
                add(f"annual accounts filed for {year}", date, date, "financials")
    def priority(item: dict[str, Any]) -> tuple[int, str, str]:
        label = str(item["label"])
        rank = 4
        if label == "company founded":
            rank = 0
        elif label == "registered in the Entity Register" or label == "registered":
            rank = 1
        elif label == "VAT registration":
            rank = 2
        elif label.startswith("annual accounts filed") or label.startswith("annual accounts for"):
            rank = 4
        else:
            rank = 3
        return rank, label, str(item["date"])
    return sorted(event_rows, key=priority)


_NACE_EN: dict[str, str] | None = None
_LEGAL_FORM_EN = {
    "AS": "limited company",
    "ASA": "public limited company",
    "ENK": "sole proprietorship",
    "NUF": "Norwegian branch of a foreign company",
    "DA": "general partnership",
    "ANS": "general partnership",
    "KS": "limited partnership",
    "SA": "cooperative",
    "BRL": "housing cooperative",
    "ESEK": "jointly owned property (sameie)",
    "STI": "foundation",
    "FLI": "association",
    "SF": "state enterprise",
    "KF": "municipal enterprise",
    "IKS": "inter-municipal company",
    "PRE": "shipping partnership",
}


_STATE_EN = {
    "not_available": "checked, none found",
    "blocked": "not verified (a candidate site refused our request)",
    "failed": "not checked (the request failed)",
    "not_checked": "not checked",
    "ambiguous": "uncertain match, withheld",
    "not_applicable": "not applicable",
}
_FAMILY_EN = {
    "official_website": "official website",
    "social_profile": "company social profile",
    "hiring_signal": "hiring signal",
    "dated_news": "dated news",
}


def _quote_body(text: str) -> str:
    """Quote text without trailing punctuation so the sentence ends once."""
    body = str(text or "")[:400].strip()
    if len(body) > 1 and body[0] in '"\u201c' and body[-1] in '"\u201d':
        body = body[1:-1].strip()
    return body.replace('"', "'").replace("\u201c", "'").replace("\u201d", "'").rstrip(" .;:,!")


def synthesis_english_enabled() -> bool:
    """S61: deterministic English overview and SSB English industry titles."""
    return str(os.environ.get("SIGNALPOST_SYNTHESIS_ENGLISH", "1")).strip() != "0" and synthesis_wording_enabled()


def _nace_english(code: str) -> str:
    """Official SSB English SN2025 title for a NACE code; '' when unknown."""
    global _NACE_EN
    if _NACE_EN is None:
        path = Path(__file__).resolve().parents[3] / "data" / "nace-sn2025-en.json"
        try:
            loaded = json.loads(path.read_text(encoding="utf-8")).get("codes")
            _NACE_EN = loaded if isinstance(loaded, dict) else {}
        except (OSError, ValueError, AttributeError):
            _NACE_EN = {}
    code = str(code or "").strip()
    return "" if not code or code == "00.000" else str(_NACE_EN.get(code) or "")


def _place_title(value: Any) -> str:
    """OSLO -> Oslo, NORD-AURDAL -> Nord-Aurdal, SØR-VARANGER -> Sør-Varanger."""
    text = str(value or "").strip()
    return "-".join(" ".join(word.capitalize() for word in part.split()) for part in text.split("-")) if text else ""


def _synthesis_overview_statement(profile: dict[str, Any]) -> str:
    raw = profile.get("raw") or {}
    name = str(profile.get("name") or raw.get("navn") or "This company").strip()
    form_code = str(profile.get("legal_form") or raw.get("organisasjonsform.kode") or "").strip().upper()
    form = _LEGAL_FORM_EN.get(form_code)
    form_text = f"a {form} ({form_code})" if form else (f"a registered {form_code} entity" if form_code else "a registered entity")
    if form_text.startswith("a a") or (form and form[0] in "aeiou"):
        form_text = "an" + form_text[1:]
    place = _place_title(profile.get("municipality") or raw.get("forretningsadresse.kommune") or raw.get("postadresse.kommune"))
    code = str(profile.get("industry_code") or raw.get("naeringskode1.kode") or "").strip()
    industry = _nace_english(code)
    parts = [f"{name} is {form_text}" + (f" registered in {place}" if place else "")]
    if industry:
        parts[0] += f", working in {industry[0].lower() + industry[1:]} (NACE {code})"
    founded = _synthesis_date(raw.get("stiftelsesdato")) or _synthesis_date(raw.get("registreringsdatoenhetsregisteret"))
    details = []
    if founded:
        details.append(f"founded {founded}")
    employees = profile.get("employees")
    try:
        employees = int(employees) if employees not in (None, "") else None
    except (TypeError, ValueError):
        employees = None
    if employees:
        details.append(f"{employees} registered employee{'s' if employees != 1 else ''}")
    else:
        details.append("employees not reported")
    return parts[0] + "; " + ", ".join(details) + "."


def _synthesis_family_state(claims: list[dict[str, Any]], rows: list[dict[str, Any]], label: str) -> str:
    """State of an unavailable family, matching the hybrid projection's fallback source."""
    state = next((str(item.get("availability")) for item in rows if item.get("availability")), "")
    if not state and label == "news" and os.environ.get("SIGNALPOST_SYNTHESIS_NEWS_STATE", "1") != "0":
        # batch.py projects dated_news from public_activity when no news item exists.
        activity = next((item for item in _synthesis_claims(claims, "public_activity") if item.get("availability")), {})
        fallback = "" if activity.get("detail_state") == "not_fetched" else str(activity.get("availability") or "")
        state = "not_available" if fallback == "available" else fallback
    return state or "not_checked"


def _synthesis_v2(
    profile: dict[str, Any],
    claims: list[dict[str, Any]],
    evidence_rows: list[dict[str, Any]],
    completed_at: str,
    *,
    field_evidence_ids: dict[str, str],
    changes: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    evidence_by_id = {str(item.get("id")): item for item in evidence_rows if isinstance(item, dict) and item.get("id")}
    fallback_refs = []
    for field in ("registry_live", "registry"):
        reference = str(field_evidence_ids.get(field) or "")
        if reference in evidence_by_id and reference not in fallback_refs:
            fallback_refs.append(reference)
    if not fallback_refs:
        fallback_refs = [
            str(item.get("id"))
            for item in evidence_rows
            if item.get("id") and "/enhetsregisteret/api/enheter/" in str(item.get("source_url") or "")
        ][:1]
    sentences: list[dict[str, Any]] = []

    website_value = ((profile.get("evidence") or {}).get("website") or {}).get("value") or {}
    website_description = str(website_value.get("description") or "").strip() if isinstance(website_value, dict) else ""
    if synthesis_wording_enabled():
        website_description = _clean_synthesis_site_text(website_description)
    legal_identity = next((item for item in _synthesis_claims(claims, "legal_identity") if item.get("availability") == "available"), {})
    identity_value = legal_identity.get("value") if isinstance(legal_identity.get("value"), dict) else {}
    raw = profile.get("raw") or {}
    activity = raw.get("aktivitet") or raw.get("activity") or identity_value.get("aktivitet") or identity_value.get("activity")
    if isinstance(activity, list):
        activity = "; ".join(str(item).strip() for item in activity if str(item).strip())
    activity = str(activity or "").strip()
    if synthesis_wording_enabled():
        activity = _clean_synthesis_site_text(activity)
    industry = str(profile.get("industry_label") or raw.get("naeringskode1.beskrivelse") or identity_value.get("industry_label") or "").strip()
    nace = str(profile.get("industry_code") or raw.get("naeringskode1.kode") or "").strip()
    description = website_description or activity or industry or "No verified business description was retained"
    description_clause = f'"{description[:400]}"'
    reported_nace = "" if synthesis_wording_enabled() and nace == "00.000" else nace
    if not (synthesis_wording_enabled() and nace == "00.000"):
        if industry and industry.casefold() not in description.casefold():
            description_clause += f"; NACE {reported_nace or 'not reported'}: {industry}"
        elif reported_nace:
            description_clause += f"; NACE {reported_nace}"
    description_refs = _synthesis_refs(claims, evidence_by_id, "official_website", "public_brand") if website_description else _synthesis_refs(claims, evidence_by_id, "legal_identity")
    if not description_refs:
        description_refs = [field_evidence_ids.get("website") or field_evidence_ids.get("registry")] if field_evidence_ids.get("website") or field_evidence_ids.get("registry") else fallback_refs
    if synthesis_english_enabled():
        industry_en = _nace_english(nace)
        industry_part = f"{industry_en} (NACE {nace})" if industry_en else (f"{industry} (NACE {reported_nace})" if industry and reported_nace else (industry or "industry not reported"))
        # The overview already names the English industry; this sentence carries the company's own words.
        if website_description:
            what_statement = f'What it does, in its own words (website): "{_quote_body(website_description)}".'
        elif activity:
            what_statement = f'What it does, as registered (Norwegian): "{_quote_body(activity)}".'
        else:
            what_statement = f"What it does: {industry_part}."
    else:
        what_statement = f"What it does: {description_clause}."
    what_it_does = _synthesis_sentence(what_statement, description_refs, evidence_by_id, completed_at, fallback_refs=fallback_refs)
    overview = None
    if synthesis_english_enabled():
        overview = _synthesis_sentence(_synthesis_overview_statement(profile), _synthesis_refs(claims, evidence_by_id, "legal_identity") or fallback_refs, evidence_by_id, completed_at, fallback_refs=fallback_refs)
        sentences.append(overview)
    sentences.append(what_it_does)

    size_and_trend, revenue_grew = _synthesis_financial_sentence(profile, claims, evidence_by_id, field_evidence_ids, completed_at, fallback_refs=fallback_refs)
    sentences.append(size_and_trend)

    roles_record = (profile.get("evidence") or {}).get("roles") or {}
    roles_value = roles_record.get("value") if isinstance(roles_record, dict) else {}
    roles = roles_value.get("roles") if isinstance(roles_value, dict) else roles_value
    roles = roles if isinstance(roles, list) else []
    ceo = next((_synthesis_role_name(role) for role in roles if isinstance(role, dict) and any(token in _synthesis_role_label(role) for token in ("daglig leder", "chief executive", "ceo", "managing director"))), "")
    chair = next((_synthesis_role_name(role) for role in roles if isinstance(role, dict) and any(token in _synthesis_role_label(role) for token in ("styrets leder", "board chair", "chairperson", "chair"))), "")
    leader_refs = _synthesis_refs(claims, evidence_by_id, "leadership") or ([field_evidence_ids["roles"]] if field_evidence_ids.get("roles") else fallback_refs)
    if synthesis_english_enabled() and ceo and ceo == chair:
        who_statement = f"Who runs it: {ceo} is both CEO and board chair."
    else:
        who_statement = f"Who runs it: CEO {ceo or 'not found'}; board chair {chair or 'not found'}."
    who_runs_it = _synthesis_sentence(who_statement, leader_refs, evidence_by_id, completed_at, fallback_refs=fallback_refs)
    sentences.append(who_runs_it)

    footprint_parts: list[str] = []
    footprint_refs: list[str] = []
    family_specs = (
        ("website", ("official_website",), "website verified"),
        ("social", ("social_profile", "company_profiles"), "social profile found"),
        ("hiring", ("hiring_signal", "hiring"), "hiring found"),
        ("news", ("dated_news",), "dated news found"),
    )
    for label, fields, found_text in family_specs:
        rows = _synthesis_claims(claims, *fields)
        available = any(item.get("availability") == "available" and item.get("value") not in (None, "", [], {}) for item in rows)
        if available:
            footprint_parts.append(found_text)
            footprint_refs.extend(_synthesis_refs(claims, evidence_by_id, *fields))
        else:
            state = _synthesis_family_state(claims, rows, label)
            if synthesis_wording_enabled() and state.casefold() == "not_checked":
                footprint_parts.append(f"{label} not checked")
            else:
                footprint_parts.append(f"{label} {_STATE_EN.get(state, 'not found')}" if synthesis_english_enabled() else f"{label} not found ({state})")
            footprint_refs.extend(_synthesis_refs(claims, evidence_by_id, *fields))
    if synthesis_english_enabled():
        grouped: dict[str, list[str]] = {}
        for part in footprint_parts:
            label, _, phrase = part.partition(" ")
            grouped.setdefault(phrase, []).append(label)
        footprint_parts = [
            (" and ".join(labels) if len(labels) < 3 else ", ".join(labels[:-1]) + " and " + labels[-1]) + " " + phrase
            for phrase, labels in grouped.items()
        ]
    footprint = _synthesis_sentence("Footprint: " + "; ".join(footprint_parts) + ".", footprint_refs, evidence_by_id, completed_at, fallback_refs=fallback_refs)
    sentences.append(footprint)

    changed_parts: list[str] = []
    changed_refs: list[str] = []
    dated_activity = _synthesis_claims(claims, "dated_activity")
    for item in dated_activity[:3]:
        if item.get("availability") != "available" or not item.get("value"):
            continue
        changed_parts.append(str(item["value"]).rstrip("."))
        changed_refs.extend(str(ref) for ref in item.get("evidence_ids") or [])
    financial = (profile.get("evidence") or {}).get("financials") or {}
    financial_records = ((financial.get("value") or {}).get("records") or []) if isinstance(financial, dict) else []
    if financial_records:
        latest_period = _period_end(sorted((record for record in financial_records if isinstance(record, dict)), key=_account_sort_key, reverse=True)[0])
        if latest_period:
            changed_parts.append(f"latest accounts cover {latest_period}")
            changed_refs.extend(_synthesis_refs(claims, evidence_by_id, "latest_annual_accounts", "accounts_history") or ([field_evidence_ids.get("financials")] if field_evidence_ids.get("financials") else []))
    news_claims = [item for item in _synthesis_claims(claims, "dated_news") if item.get("availability") == "available"]
    if news_claims:
        latest_news = max(news_claims, key=lambda item: str((item.get("value_details") or {}).get("published_at") or ""))
        details = latest_news.get("value_details") or {}
        changed_parts.append(f"news: {details.get('title') or latest_news.get('value')} ({details.get('published_at') or 'date not reported'})")
        changed_refs.extend(str(ref) for ref in latest_news.get("evidence_ids") or [])
    for change in (changes or [])[:3]:
        if not isinstance(change, dict):
            continue
        date = _synthesis_date(change.get("retrieved_at") or change.get("effective_at") or change.get("date")) or "date not reported"
        field = str(change.get("field") or "record")
        changed_parts.append(f"refresh changed {field} ({date})")
        changed_refs.extend(_synthesis_refs(claims, evidence_by_id, field, "refresh_metadata"))
    if not changed_parts:
        changed_parts.append("no dated change was retained")
    what_changed = _synthesis_sentence("What changed: " + "; ".join(changed_parts[:5]) + ".", changed_refs, evidence_by_id, completed_at, fallback_refs=fallback_refs)
    sentences.append(what_changed)

    missing_families: list[dict[str, Any]] = []
    unknown_specs = (
        ("official_website", ("official_website",), "No verified official website was retained."),
        ("social_profile", ("social_profile", "company_profiles"), "No company-owned social profile was verified."),
        ("hiring_signal", ("hiring_signal", "hiring"), "No verified hiring signal was returned."),
        ("dated_news", ("dated_news",), "No dated company-owned news item was verified."),
    )
    unknown_refs: list[str] = []
    unknown_labels: list[str] = []
    for family, fields, default_reason in unknown_specs:
        rows = _synthesis_claims(claims, *fields)
        if any(item.get("availability") == "available" and item.get("value") not in (None, "", [], {}) for item in rows):
            continue
        source = next((item for item in rows if item.get("availability")), {})
        state = _synthesis_family_state(claims, rows, "news" if family == "dated_news" else family)
        refs = _synthesis_refs(claims, evidence_by_id, *fields)
        missing_families.append({
            "family": family,
            "state": state,
            "reason": str(source.get("note") or default_reason),
            **_synthesis_sentence(str(source.get("note") or default_reason), refs, evidence_by_id, completed_at, fallback_refs=fallback_refs),
        })
        unknown_refs.extend(refs)
        unknown_labels.append(_FAMILY_EN.get(family, family) if synthesis_english_enabled() else f"{family} ({state})")
    if synthesis_english_enabled():
        unknown_statement = "Not established from the checked sources: " + (", ".join(unknown_labels) if unknown_labels else "nothing; every scored family was found") + "."
    else:
        unknown_statement = "Unknowns: " + ("; ".join(unknown_labels) if unknown_labels else "none reported") + "."
    unknown_sentence = _synthesis_sentence(unknown_statement, unknown_refs, evidence_by_id, completed_at, fallback_refs=fallback_refs)
    sentences.append(unknown_sentence)

    inferences: list[dict[str, Any]] = []
    hiring_refs = _synthesis_refs(claims, evidence_by_id, "hiring_signal", "hiring")
    if revenue_grew and hiring_refs:
        inference_refs = [*size_and_trend["evidence_ids"], *hiring_refs]
        inference = _synthesis_sentence("Inference: the retained evidence supports a growing company, based on increased revenue and verified hiring.", inference_refs, evidence_by_id, completed_at, fallback_refs=fallback_refs)
        inference["label"] = "inference"
        inference["facts"] = [{"field": "revenue", "evidence_ids": size_and_trend["evidence_ids"]}, {"field": "hiring_signal", "evidence_ids": hiring_refs}]
        inferences.append(inference)
        sentences.append(inference)

    method_sentence = _synthesis_sentence("This summary uses retained, dated registry and verified first-party evidence; unverified details remain unknown.", _synthesis_refs(claims, evidence_by_id, "legal_identity", "refresh_metadata"), evidence_by_id, completed_at, fallback_refs=fallback_refs)
    if not synthesis_english_enabled():
        # S61: the overview sentence replaces this boilerplate within the length budget.
        sentences.append(method_sentence)
    text = " ".join(item["text"] for item in sentences)
    return {
        "version": 2,
        **({"overview": [overview]} if overview else {}),
        "what_it_does": [what_it_does],
        "size_and_trend": [size_and_trend],
        "who_runs_it": [who_runs_it],
        "footprint": [footprint],
        "what_changed": [what_changed],
        "unknowns": missing_families,
        "inference": inferences,
        "sentences": sentences,
        "text": text,
    }


def build_contract_sections(
    profile: dict[str, Any],
    *,
    run_id: str,
    started_at: str,
    completed_at: str,
    changes: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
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
        for key in ("quote", "quote_fields", "text_sha256", "archive_path", "text_archive_path", "hash_basis"):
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
        quote_fields: dict[str, Any] | None = None,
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
        if quote_fields:
            row["quote_fields"] = deepcopy(quote_fields)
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
        key = f"{(parsed.hostname or '').casefold().removeprefix('www.')}{parsed.path.casefold()}"
        # A facebook page id lives in the query; without it every profile.php link would share one key.
        return key + (f"?{parsed.query}" if key.endswith("/profile.php") and parsed.query else "")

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
            official_url = str(first_evidence.get("source_url") or (official_value or {}).get("final_url") or "")
            official_claim["url"] = official_url
            official_domain = official_website_claim_domain(official_url)
            official_claim["value"] = official_url if not _claim_value_format_enabled() else (official_domain or official_url)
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
            role_claim_count = 0
            for posting in postings:
                if not isinstance(posting, dict) or not posting.get("url"):
                    continue
                role_level = posting.get("role_level") is True
                if role_level and not _role_level_hiring_enabled():
                    continue
                if role_level and role_claim_count >= 10:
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
                posting_title = str(posting.get("title") or "").strip()
                posting_value = f"{posting_title} - {posting_url}" if role_level and posting_title else posting_url
                claims.append(repeated_claim("hiring_signal", posting_value, posting_id, value_details={"kind": "posting", "title": posting_title, "url": posting_url}, url=posting_url if role_level else None))
                if role_level:
                    role_claim_count += 1

        activity_source = activity if isinstance(activity, dict) else None
        if activity_source:
            activity_value = activity_source.get("value") if isinstance(activity_source.get("value"), dict) else {}
            for item in activity_value.get("items") or []:
                if not isinstance(item, dict) or not item.get("url") or not (item.get("published_at") or item.get("date")):
                    continue
                if _claim_value_format_enabled() and _is_homepage_title_item(item, website_value if isinstance(website_value, dict) else {}):
                    continue
                published_at = str(item.get("published_at") or item.get("date"))
                article_url = str(item.get("article_url") if item.get("article_verified") and item.get("article_url") else item.get("url"))
                evidence_url = str(item.get("source_url") or article_url) if item.get("feed_bytes") else article_url if item.get("article_verified") else str(item.get("url") or item.get("source_url") or article_url)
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
                    quote_fields=item.get("feed_quotes") if item.get("feed_bytes") else None,
                    text_sha256=item.get("article_text_sha256") if item.get("article_verified") else item.get("text_sha256"),
                    archive_path=item.get("article_archive_path") if item.get("article_verified") else item.get("archive_path"),
                    text_archive_path=item.get("article_text_archive_path") if item.get("article_verified") else item.get("text_archive_path"),
                )
                news_details = {"title": item.get("title"), "published_at": published_at, "url": article_url}
                if item.get("publisher"):
                    news_details["outlet"] = item.get("publisher")
                if item.get("publisher_url"):
                    news_details["source_url"] = item.get("publisher_url")
                if item.get("feed_link"):
                    news_details["feed_link"] = item.get("feed_link")
                claims.append(repeated_claim("dated_news", f"{item.get('title')} ({published_at})", article_id, value_details=news_details))

        if _dated_activity_enabled():
            for event in _dated_activity_events(profile):
                event_record = records.get(event["source_name"]) if isinstance(records.get(event["source_name"]), dict) else {}
                if event_record.get("status") != "available":
                    continue
                source_url = str(event_record.get("source_url") or FALLBACK_EVIDENCE_URL)
                raw_value = str(event.get("raw_value") or event["date"])
                quote = event_record.get("quote") if isinstance(event_record.get("quote"), dict) else None
                if quote and raw_value not in str(quote.get("exact") or ""):
                    quote = None
                archive_path = str(event_record.get("archive_path") or "") or None
                if archive_path:
                    try:
                        quote = quote or quote_for(raw_value, Path(archive_path).read_bytes(), text_view="raw")
                    except OSError:
                        pass
                activity_id = repeated_evidence(
                    "dated_activity",
                    source_url=source_url,
                    source_class=str(event_record.get("source_class") or event_record.get("source_type") or "official_registry"),
                    retrieved_at=str(event_record.get("retrieved_at") or completed_at),
                    content_sha256=repeated_hash(source_url, str(event_record.get("source_class") or event_record.get("source_type") or "official_registry"), event, event_record.get("content_sha256")),
                    claim_span=raw_value,
                    extraction_method=str(event_record.get("extraction_method") or "registry_json"),
                    effective_at=event["date"],
                    quote=quote,
                    archive_path=archive_path,
                    text_sha256=event_record.get("text_sha256"),
                    text_archive_path=event_record.get("text_archive_path"),
                )
                activity_value = str(event.get("display") or f"{event['label']} ({event['date']})")
                claims.append(repeated_claim("dated_activity", activity_value, activity_id, value_details={"event": event["label"], "date": event["date"]}))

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

    synthesis_v2 = None
    if _synthesis_v2_enabled():
        synthesis_v2 = _synthesis_v2(
            profile,
            claims,
            output_evidence,
            completed_at,
            field_evidence_ids=evidence_ids,
            changes=changes,
        )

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
                external_jobs.append({"title": details.get("title") or str(repeated.get("value") or ""), "url": details.get("url") or repeated.get("value"), "posted": proof.get("effective_at"), "source": proof.get("source_url"), "retrievedAt": proof.get("retrieved_at"), "hash": proof.get("content_sha256")})
    external: dict[str, Any] = {"handles": external_handles, "company_site": {"posts": external_posts, "jobs": external_jobs}}
    if external_careers:
        external["company_site"]["careers_page"] = external_careers
    terminal_status = "completed" if profile.get("_missing_registry") is not True and not profile.get("input_error") else "source_error"
    result = {
        "run": {"run_id": run_id, "started_at": started_at, "completed_at": completed_at, "terminal_status": terminal_status},
        "claims": claims,
        "evidence": output_evidence,
        "errors": errors,
        "operations": operations,
        "external": external,
    }
    if synthesis_v2 is not None:
        result["synthesis"] = synthesis_v2
    return result


__all__ = ["ALLOWED_AVAILABILITY", "SCORED_EXTERNAL_FIELDS", "activity_org_citation_enabled", "build_contract_sections", "dated_activity_labels_enabled", "official_website_claim_domain", "synthesis_evidence_citations_enabled", "synthesis_number_format_enabled", "synthesis_wording_enabled"]
