#!/usr/bin/env python3
"""Build the deterministic, self-contained SignalPost company viewer."""
from __future__ import annotations

import argparse
import hashlib
import io
import json
from pathlib import Path
from collections.abc import Iterable
from typing import Any


AREA_DEFS = (
    ("company_brief", "Company brief", ("company_brief", "legal_identity")),
    ("latest_financials", "Latest financials", ("latest_annual_accounts", "accounts_history", "financials")),
    ("who_runs_it", "Who runs it", ("leadership", "legal_identity")),
    ("working_here", "Working here", ("hiring", "legal_identity")),
    ("recent_activity", "Recent activity", ("public_activity", "registered_workplaces")),
)
_MAX_LIST_ITEMS = 24
_MAX_DICT_ITEMS = 40
_MAX_TEXT = 1600


FOUND_ONLINE_FIELDS = ("official_website", "social_profile", "hiring_signal", "dated_news", "dated_activity")


def _rows(path: str | Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]


def _compact(value: Any, *, depth: int = 0) -> Any:
    """Keep the viewer useful without embedding raw fetch responses."""
    if depth > 4:
        return str(value)[:_MAX_TEXT]
    if isinstance(value, str):
        return value[:_MAX_TEXT]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    if isinstance(value, list):
        return [_compact(item, depth=depth + 1) for item in value[:_MAX_LIST_ITEMS]]
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key in sorted(value, key=str):
            if str(key).casefold() in {"raw", "html", "body", "response", "source_snapshots"}:
                continue
            result[str(key)] = _compact(value[key], depth=depth + 1)
            if len(result) >= _MAX_DICT_ITEMS:
                break
        return result
    return str(value)[:_MAX_TEXT]


def _period_year(value: Any) -> str:
    if isinstance(value, dict):
        for key in ("year", "aar", "tilDato", "til_dato", "to", "fraDato"):
            result = _period_year(value.get(key))
            if result:
                return result
        return ""
    text = str(value or "")
    for token in text.replace("/", "-").split("-"):
        if len(token) == 4 and token.isdigit() and token.startswith(("19", "20")):
            return token
    return ""


def _claim_value(claims: dict[str, dict[str, Any]], field: str) -> Any:
    return (claims.get(field) or {}).get("value")


def _financial_year(claims: dict[str, dict[str, Any]]) -> str:
    value = _claim_value(claims, "latest_annual_accounts")
    return _period_year((value or {}).get("period") if isinstance(value, dict) else value)


def _posting_count(value: Any) -> int:
    if not isinstance(value, dict):
        return 0
    return sum(len(value.get(key) or []) for key in ("postings", "company_site_postings", "nav_ads", "ads") if isinstance(value.get(key), list))


def _starter_status(record: dict[str, Any] | None) -> str:
    status = str((record or {}).get("status") or "not_checked")
    return {
        "available": "available",
        "not_found": "not_available",
        "not_available": "not_available",
        "not_fetched": "not_available",
        "not_checked": "not_available",
        "blocked": "blocked",
        "blocked_robots": "blocked",
        "blocked_policy": "blocked",
        "not_applicable": "not_applicable",
        "ambiguous": "ambiguous",
        "failed": "failed",
        "source_error": "failed",
    }.get(status, "failed")


def _starter_view_contract(row: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Project a starter envelope into the viewer's existing claim/evidence model."""
    profile = row.get("profile") if isinstance(row.get("profile"), dict) else {}
    records = profile.get("evidence") if isinstance(profile.get("evidence"), dict) else {}
    claims: list[dict[str, Any]] = []
    evidence: list[dict[str, Any]] = []
    index = 0

    def add_claim(field: str, value: Any, record: dict[str, Any] | None, *, details: dict[str, Any] | None = None, span: Any = None, source_url: Any = None) -> None:
        nonlocal index
        source = record if isinstance(record, dict) else {}
        availability = _starter_status(source)
        if availability not in {"available", "ambiguous"}:
            value = None
        if availability == "available" and value in (None, ""):
            availability = "not_available"
        seed = json.dumps([row.get("organisation_number"), field, index, source.get("source_url"), value], ensure_ascii=False, sort_keys=True, default=str)
        evidence_id = "starter-" + hashlib.sha256(seed.encode()).hexdigest()[:16]
        evidence.append({
            "id": evidence_id,
            "source_url": source_url or source.get("source_url"),
            "source_class": source.get("source_class") or source.get("source_type"),
            "retrieved_at": source.get("retrieved_at"),
            "content_sha256": source.get("content_sha256"),
            "claim_span": span or source.get("claim_span"),
            "effective_at": source.get("effective_at"),
            "snapshot_path": source.get("snapshot_path") or source.get("archive_path"),
        })
        claim = {"field": field, "value": value, "availability": availability, "evidence_ids": [evidence_id] if availability in {"available", "ambiguous"} else []}
        if details:
            claim["value_details"] = details
        claims.append(claim)
        index += 1

    registry = records.get("registry") if isinstance(records.get("registry"), dict) else None
    if registry:
        add_claim("legal_identity", registry.get("value"), registry, span=registry.get("claim_span"))

    financials = records.get("financials") if isinstance(records.get("financials"), dict) else None
    financial_value = financials.get("value") if isinstance(financials, dict) else None
    financial_records = financial_value.get("records") if isinstance(financial_value, dict) else []
    if financial_records:
        ordered = [item for item in financial_records if isinstance(item, dict)]
        ordered.sort(key=lambda item: str(((item.get("period") or {}).get("tilDato") if isinstance(item.get("period"), dict) else item.get("period")) or ""), reverse=True)
        add_claim("latest_annual_accounts", ordered[0], financials)
        add_claim("accounts_history", ordered[1:], financials)
    elif financials:
        add_claim("latest_annual_accounts", financial_value, financials)

    roles = records.get("roles") if isinstance(records.get("roles"), dict) else None
    if roles:
        add_claim("leadership", roles.get("value"), roles)
    locations = records.get("locations") if isinstance(records.get("locations"), dict) else None
    if locations:
        add_claim("registered_workplaces", locations.get("value"), locations)

    website = records.get("website") if isinstance(records.get("website"), dict) else None
    website_value = website.get("value") if isinstance(website, dict) and isinstance(website.get("value"), dict) else {}
    if website:
        website_url = website_value.get("final_url") or website.get("source_url")
        add_claim("official_website", website_url, website, span=website.get("claim_span"), source_url=website.get("source_url") or website_url)
        links = website_value.get("social_links") or website_value.get("discovered_social_links") or []
        for link in links:
            if isinstance(link, dict) and link.get("url"):
                add_claim("social_profile", str(link["url"]), website, details={"platform": link.get("platform")}, span=link.get("claim_span"), source_url=website.get("source_url"))

    family_social = records.get("social_profile") if isinstance(records.get("social_profile"), dict) else None
    for link in ((family_social or {}).get("value") or {}).get("profiles") or []:
        if isinstance(link, dict) and link.get("url"):
            add_claim("social_profile", str(link["url"]), family_social, details={"platform": link.get("platform")}, source_url=family_social.get("source_url"))

    activity = records.get("public_activity") if isinstance(records.get("public_activity"), dict) else None
    family_news = records.get("dated_news") if isinstance(records.get("dated_news"), dict) else None
    news_source = family_news or activity
    news_items = ((news_source or {}).get("value") or {}).get("items") or []
    for item in news_items:
        if isinstance(item, dict) and item.get("title"):
            published = item.get("published_at") or item.get("date")
            add_claim("dated_news", f"{item['title']} ({published})" if published else str(item["title"]), news_source, details={"title": item.get("title"), "published_at": published, "url": item.get("url")}, span=item.get("claim_span") or item.get("title"), source_url=news_source.get("source_url"))

    hiring = records.get("hiring") if isinstance(records.get("hiring"), dict) else None
    family_hiring = records.get("hiring") if isinstance(records.get("hiring"), dict) else hiring
    hiring_value = (family_hiring or {}).get("value") if family_hiring else None
    if isinstance(hiring_value, dict):
        careers_url = hiring_value.get("careers_url") or hiring_value.get("careers_page_url")
        if careers_url:
            add_claim("hiring_signal", str(careers_url), family_hiring, details={"kind": "careers_page"}, source_url=family_hiring.get("source_url"))
        for posting in hiring_value.get("postings") or []:
            if isinstance(posting, dict) and posting.get("url"):
                add_claim("hiring_signal", str(posting["url"]), family_hiring, details={"kind": "posting", "title": posting.get("title")}, span=posting.get("claim_span") or posting.get("title"), source_url=family_hiring.get("source_url"))
    return claims, evidence


def _payload_iter(rows: Iterable[dict[str, Any]]) -> Iterable[dict[str, Any]]:
    for row in rows:
        profile = row.get("profile") or {}
        raw = profile.get("raw") or {}
        if isinstance(row.get("claims"), list):
            source_claims = row.get("claims") or []
            source_evidence = row.get("evidence") or []
        else:
            source_claims, source_evidence = _starter_view_contract(row)
        claims = {
            str(claim.get("field")): {
                "field": claim.get("field"),
                "availability": claim.get("availability", "not_checked"),
                "confidence": claim.get("confidence"),
                "value": _compact(claim.get("value")),
                "value_details": _compact(claim.get("value_details")) if claim.get("value_details") is not None else None,
                "evidence_ids": list(claim.get("evidence_ids") or []),
                "note": claim.get("note"),
                "stale_vs_registry": bool(claim.get("stale_vs_registry")),
            }
            for claim in source_claims
            if isinstance(claim, dict) and claim.get("field")
        }
        referenced = {ref for claim in claims.values() for ref in claim.get("evidence_ids") or []}
        evidence = []
        for item in source_evidence:
            if not isinstance(item, dict) or item.get("id") not in referenced:
                continue
            evidence.append({
                "id": item.get("id"),
                "source_url": item.get("source_url"),
                "source_class": item.get("source_class"),
                "retrieved_at": item.get("retrieved_at"),
                "content_sha256": item.get("content_sha256"),
                "claim_span": item.get("claim_span"),
                "effective_at": _compact(item.get("effective_at")),
            })
        brief = _claim_value(claims, "company_brief")
        evidence_urls = {item.get("id"): item.get("source_url") for item in source_evidence if isinstance(item, dict)}
        synthesis = row.get("synthesis") if isinstance(row.get("synthesis"), dict) else {}
        summary = [
            {"text": str(sentence.get("statement") or ""), "source_url": sentence.get("source_url")}
            for sentence in synthesis.get("sentences") or []
            if isinstance(sentence, dict) and sentence.get("statement")
        ]
        # S61: claims{} keeps one row per field; scored families repeat, so keep every item for the user.
        found_online: dict[str, list[dict[str, Any]]] = {}
        for item in source_claims:
            if not isinstance(item, dict) or item.get("availability") != "available":
                continue
            field = str(item.get("field") or "")
            if field not in FOUND_ONLINE_FIELDS or item.get("value") in (None, "", [], {}):
                continue
            details = item.get("value_details") if isinstance(item.get("value_details"), dict) else {}
            refs = [ref for ref in item.get("evidence_ids") or [] if evidence_urls.get(ref)]
            found_online.setdefault(field, []).append({
                "value": str(item.get("value")),
                "url": details.get("url") or (refs and evidence_urls.get(refs[0])) or None,
                "source_url": evidence_urls.get(refs[0]) if refs else None,
            })
        areas = brief.get("areas") if isinstance(brief, dict) else {}
        if not isinstance(areas, dict):
            areas = {}
        financials = _claim_value(claims, "latest_annual_accounts")
        hiring_value = _claim_value(claims, "hiring")
        activity_value = _claim_value(claims, "public_activity")
        yield {
            "organisation_number": row.get("organisation_number"),
            "name": profile.get("name") or raw.get("navn") or row.get("organisation_number"),
            "municipality": profile.get("municipality") or raw.get("forretningsadresse.kommune") or raw.get("postadresse.kommune") or "",
            "industry": profile.get("industry_label") or raw.get("naeringskode1.beskrivelse") or raw.get("naeringskode1_beskrivelse") or "",
            "legal_form": profile.get("legal_form") or raw.get("organisasjonsform.kode") or "",
            "employees": profile.get("employees") if profile.get("employees") is not None else raw.get("antallAnsatte"),
            "claims": claims,
            "evidence": evidence,
            "summary": summary,
            "found_online": found_online,
            "areas": _compact(areas),
            "unknown_areas": list(row.get("unknown_areas") or (brief.get("unknowns") if isinstance(brief, dict) else []) or [field for field, claim in claims.items() if claim.get("availability") not in {"available", "not_applicable"}]),
            "financial_year": _financial_year(claims),
            "financial_period": _compact((financials or {}).get("period")) if isinstance(financials, dict) else None,
            # Hybrid envelopes repeat hiring_signal/dated_news claims instead of one hiring/public_activity claim.
            "hiring_count": max(_posting_count(hiring_value), len(found_online.get("hiring_signal", []))),
            "news_count": max(len((activity_value or {}).get("items") or []) if isinstance(activity_value, dict) else 0, len(found_online.get("dated_news", []))),
        }


def _payload(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Materialized compatibility view for callers that need a list."""
    return list(_payload_iter(rows))


def _payload_json(rows: Iterable[dict[str, Any]]) -> str:
    """Serialize compact viewer rows incrementally rather than retaining a list."""
    # StringIO(initial) starts writing at position 0 and would overwrite "[".
    output = io.StringIO()
    output.write("[")
    first = True
    for item in _payload_iter(rows):
        if not first:
            output.write(",")
        output.write(json.dumps(item, ensure_ascii=False, separators=(",", ":"), sort_keys=True))
        first = False
    output.write("]")
    return output.getvalue()


def build_report(rows: Iterable[dict[str, Any]]) -> str:
    data = _payload_json(rows)
    data = data.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    css = r"""
:root { color-scheme: light; --ink:#17202a; --muted:#5f6b76; --line:#d9e0e7; --accent:#075985; --soft:#f4f7fa; --good:#166534; --warn:#92400e; }
* { box-sizing:border-box; }
body { margin:0; font:15px/1.45 system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif; color:var(--ink); background:#fff; }
header { padding:22px clamp(16px,4vw,52px); border-bottom:1px solid var(--line); background:linear-gradient(135deg,#f7fafc,#eef6fb); }
header h1 { max-width:900px; margin:0 0 5px; font-size:clamp(1.45rem,3vw,2.15rem); letter-spacing:-.02em; }
header p { margin:0; color:var(--muted); }
main { max-width:1500px; margin:0 auto; padding:18px clamp(12px,3vw,44px) 52px; }
.stats { display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:10px; margin-bottom:18px; }
.stat { border:1px solid var(--line); border-radius:9px; padding:11px 13px; background:var(--soft); }.stat strong { display:block; font-size:1.35rem; }.stat span { color:var(--muted); font-size:.84rem; }
.toolbar { display:grid; grid-template-columns:minmax(220px,2fr) repeat(4,minmax(120px,1fr)); gap:9px; align-items:end; margin-bottom:10px; }
.toolbar label { display:flex; flex-direction:column; gap:4px; color:var(--muted); font-size:.83rem; font-weight:650; }
input[type=search], select { min-height:40px; border:1px solid #aebac5; border-radius:7px; padding:8px 10px; background:#fff; color:var(--ink); font:inherit; }
button { min-height:38px; border:1px solid #7d8a96; border-radius:7px; padding:7px 11px; background:#fff; color:var(--ink); cursor:pointer; font:inherit; } button:hover,button:focus-visible { border-color:var(--accent); outline:3px solid #bae6fd; outline-offset:1px; }
.toolbar-actions { display:flex; gap:8px; flex-wrap:wrap; align-items:center; margin-bottom:16px; }.toolbar-actions .muted { margin-left:auto; }
.layout { display:grid; grid-template-columns:minmax(250px,340px) minmax(0,1fr); gap:18px; align-items:start; }.layout,.panel,.company-view { min-width:0; }.panel { border:1px solid var(--line); border-radius:10px; background:#fff; overflow:hidden; }.panel-title { padding:12px 14px; background:var(--soft); border-bottom:1px solid var(--line); font-weight:750; }
#company-list { max-height:calc(100vh - 250px); overflow:auto; }.company-row { display:block; width:100%; text-align:left; border:0; border-bottom:1px solid var(--line); border-radius:0; padding:12px 14px; }.company-row[aria-current=true] { background:#e0f2fe; border-left:4px solid var(--accent); padding-left:10px; }.company-name { font-weight:700; display:block; }.company-meta,.muted { color:var(--muted); font-size:.88rem; }.count { float:right; border-radius:999px; background:#dbeafe; color:#0c4a6e; padding:2px 8px; font-size:.78rem; }
.pager { display:flex; gap:8px; align-items:center; padding:10px 12px; border-top:1px solid var(--line); }.pager button { min-height:32px; }.pager span { flex:1; text-align:center; color:var(--muted); font-size:.84rem; }
.company-head { display:flex; gap:12px; align-items:flex-start; justify-content:space-between; flex-wrap:wrap; }.company-head h2 { margin:0 0 4px; font-size:1.4rem; }.company-head p { margin:0; color:var(--muted); }.summary-box,.found-box { margin:14px 0; padding:12px 14px; background:#f0f9ff; border:1px solid #bae6fd; border-radius:8px; }.summary-box h3,.found-box h3 { margin:0 0 8px; }.summary-box p { margin:6px 0; }.summary-box a,.found-box a { color:var(--accent); font-size:.85em; overflow-wrap:anywhere; }.found-box ul { margin:4px 0 10px; padding-left:20px; }.found-box li { margin:3px 0; overflow-wrap:anywhere; }.found-box h4 { margin:8px 0 2px; font-size:.95rem; }.unknown { margin:14px 0; padding:10px 12px; background:#fff7ed; border:1px solid #fed7aa; border-radius:7px; }.unknown strong { color:#9a3412; }
.areas { display:grid; grid-template-columns:repeat(auto-fit,minmax(260px,1fr)); gap:12px; margin-top:14px; }.area { border:1px solid var(--line); border-radius:8px; padding:12px; min-width:0; }.area h3 { margin:0 0 8px; font-size:1rem; }.state { display:inline-block; margin-left:6px; padding:1px 6px; border-radius:999px; font-size:.73rem; font-weight:700; background:#e5e7eb; color:#374151; }.state.available { background:#dcfce7; color:var(--good); }.state.ambiguous { background:#fef3c7; color:var(--warn); }.state.not_available,.state.not_checked { background:#f3f4f6; color:#4b5563; }
.area-part { padding:7px 0; border-top:1px solid #edf0f2; }.area-part:first-of-type { border-top:0; }.area-label { color:var(--muted); font-size:.78rem; font-weight:700; text-transform:uppercase; letter-spacing:.04em; }.fact-text { white-space:pre-wrap; overflow-wrap:anywhere; }.source-list { margin-top:7px; }.source-detail { border-top:1px dashed #dfe5ea; padding:6px 0; font-size:.82rem; }.source-detail summary { cursor:pointer; color:var(--accent); }.source-detail a { color:var(--accent); overflow-wrap:anywhere; }.hash,.span { display:block; margin-top:4px; overflow-wrap:anywhere; font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:.74rem; }.span { font-family:inherit; color:var(--muted); }
.compare-box,.ask-box,.claim-audit { margin-top:18px; padding:13px; background:var(--soft); border-radius:8px; }.compare-box h3,.ask-box h3,.claim-audit h3 { margin:0 0 8px; }.compare-table-wrap { overflow-x:auto; max-width:100%; min-width:0; }.compare-table { width:100%; min-width:620px; border-collapse:collapse; background:#fff; }.compare-table th,.compare-table td { border:1px solid var(--line); padding:8px; text-align:left; vertical-align:top; }.compare-table th { background:#f8fafc; }.compare-table th:first-child { width:180px; }.compare-table caption { text-align:left; padding-bottom:8px; font-weight:700; }.value-details { margin-top:6px; }.value-details summary { cursor:pointer; color:var(--accent); }.value-details pre { max-width:100%; max-height:260px; overflow:auto; white-space:pre-wrap; overflow-wrap:anywhere; margin:6px 0 0; padding:8px; background:#fff; border:1px solid var(--line); font:12px/1.4 ui-monospace,SFMono-Regular,Menlo,monospace; }.news-list { margin:8px 0 0; padding-left:20px; }.news-list li { margin:4px 0; }.news-list a { color:var(--accent); overflow-wrap:anywhere; }
.ask-row { display:flex; gap:8px; flex-wrap:wrap; }.ask-row input { flex:1 1 260px; min-height:38px; border:1px solid #aebac5; border-radius:7px; padding:8px 10px; font:inherit; }.answer { margin-top:10px; padding:9px 10px; background:#fff; border:1px solid var(--line); border-radius:7px; }.claim-row { display:grid; grid-template-columns:170px 100px 1fr; gap:8px; padding:8px 0; border-top:1px solid var(--line); align-items:start; }.claim-row:first-of-type { border-top:0; }.claim-field { font-weight:700; overflow-wrap:anywhere; }
@media (max-width:900px) { .toolbar { grid-template-columns:repeat(3,minmax(140px,1fr)); }.toolbar label:first-child { grid-column:1/-1; } }
@media (max-width:700px) { .layout { grid-template-columns:1fr; } #company-list { max-height:280px; }.stats { grid-template-columns:repeat(2,minmax(0,1fr)); }.claim-row { grid-template-columns:1fr; gap:2px; } }
@media (max-width:520px) { .toolbar { display:flex; flex-direction:column; align-items:stretch; }.toolbar label,.toolbar input,.toolbar select,.toolbar button { width:100%; }.toolbar-actions { align-items:stretch; }.toolbar-actions label,.toolbar-actions select,.toolbar-actions button { width:100%; }.toolbar-actions .muted { margin-left:0; } }
@media (max-width:375px) { main { padding-left:9px; padding-right:9px; }.toolbar-actions { align-items:stretch; }.toolbar-actions label,.toolbar-actions select,.toolbar-actions button { width:100%; } }
@media (max-width:360px) { body { font-size:14px; } main { padding:10px 8px 30px; } header { padding:14px 10px; }.toolbar { display:flex; flex-direction:column; align-items:stretch; }.toolbar label,.toolbar input,.toolbar select,.toolbar button { width:100%; }.toolbar-actions .muted { margin-left:0; }.stats { gap:6px; }.stat { padding:8px; }.areas { grid-template-columns:1fr; }.compare-table { min-width:560px; } }
"""
    js = r"""
const companies = JSON.parse(document.getElementById('report-data').textContent);
const AREA_DEFS = %s;
const PAGE_SIZE = 50;
const state = { selectedId: companies[0]?.organisation_number || null, compare: new Set(), page: 0 };
const list = document.getElementById('company-list');
const view = document.getElementById('company-view');
const search = document.getElementById('search');
const controls = Object.fromEntries(['industry','municipality','legal-form','website','news','hiring','financial-year','sort'].map(id => [id, document.getElementById(id)]));
const claimMap = company => company.claims || {};
const findCompany = id => companies.find(item => String(item.organisation_number) === String(id));
const claim = (company, field) => claimMap(company)[field] || { field, availability:'not_checked', evidence_ids:[] };
const available = (company, field) => claim(company, field).availability === 'available';
const readableDate = value => {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  return `${date.getUTCDate()} ${['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'][date.getUTCMonth()]} ${date.getUTCFullYear()}`;
};
const formatPeriodText = text => String(text || 'Not reported').replace(/\b\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z\b/g, value => readableDate(value));
const UNKNOWN_LABELS = {
  company_profiles:'Company profiles on other platforms',
  group_links:'Group links',
  hiring:'Hiring signal',
  legal_identity:'Registered identity',
  official_website:'Company website',
  public_activity:'Recent public activity',
  public_brand:'Brand description',
  registered_workplaces:'Registered workplaces',
  accounts_history:'Earlier financial filings',
  latest_annual_accounts:'Latest financials',
  leadership:'Leadership records',
  company_brief:'Company brief',
  stale_vs_registry:'Latest filing not verified against the registry',
};
const humanLabel = key => UNKNOWN_LABELS[key] || String(key || 'unknown').replaceAll('_',' ').replace(/(^|\s)\S/g, token => token.toUpperCase());
const unknownReason = (company, key) => {
  const status = claim(company, key).availability;
  if (key === 'stale_vs_registry' || status === 'ambiguous') return 'not verified';
  if (['failed','source_error','not_checked','not_fetched'].includes(status)) return 'not retrieved';
  if (status === 'not_applicable') return 'not applicable';
  if (['public_brand','group_links'].includes(key)) return 'not published';
  return 'not found';
};
const coverage = company => {
  const areas = AREA_DEFS.map(([key,label,fields]) => {
    const primary = fields[0] || key;
    const primaryClaim = claim(company, primary);
    const filled = ['available','not_applicable'].includes(primaryClaim.availability);
    return { key, label, primary, filled, reason: filled ? '' : unknownReason(company, primary) };
  });
  const unknown = new Map(areas.filter(area => !area.filled).map(area => [area.primary, { key:area.primary, label:humanLabel(area.primary), reason:area.reason, area:area.label }]));
  for (const key of company.unknown_areas || []) if (!unknown.has(key)) unknown.set(key, { key, label:humanLabel(key), reason:unknownReason(company, key) });
  return { areas, byKey:Object.fromEntries(areas.map(area => [area.key, area])), filled:areas.filter(area => area.filled).length, total:areas.length, unknown:[...unknown.values()] };
};
const valueText = value => {
  if (value == null || value === '') return 'Not reported';
  if (typeof value === 'string' || typeof value === 'number' || typeof value === 'boolean') return String(value);
  if (Array.isArray(value)) return value.map(valueText).join('; ') || 'No retained items';
  if (typeof value === 'object') return value.text || value.title || value.summary || value.name || value.period?.tilDato || `${Object.keys(value).length} retained field(s)`;
  return String(value);
};
const formatFinancialPeriod = value => {
  const period = value?.period || value?.reporting_period || value?.financial_period || value;
  const end = typeof period === 'object' ? (period.tilDato || period.til_dato || period.to || period.end || '') : String(period || '');
  const start = typeof period === 'object' ? (period.fraDato || period.fra_dato || period.from || period.start || '') : '';
  const parts = [];
  if (end) parts.push(`period end ${end}${start ? ` (from ${start})` : ''}`);
  else if (value?.year) parts.push(`financial year ${value.year}`);
  const currency = value?.currency || value?.valuta;
  const scope = value?.account_type || value?.regnskapstype || value?.scope;
  if (currency) parts.push(`currency ${currency}`);
  if (scope) parts.push(`scope ${scope}`);
  return parts.join(' · ') || 'Period not reported';
};
const objectSummary = (field, value) => {
  if (field === 'latest_annual_accounts' || value?.period || value?.reporting_period) return formatFinancialPeriod(value);
  if (field === 'hiring') {
    const postings = [...(value?.postings || []), ...(value?.company_site_postings || []), ...(value?.nav_ads || [])];
    return `${postings.length} verified hiring posting(s)${value?.careers_page_url ? ` · careers page ${value.careers_page_url}` : ''}`;
  }
  if (field === 'refresh_metadata') {
    const metrics = value?.run_metrics || {};
    return `Refresh ${value?.run_id || 'completed'} · ${metrics.requests ?? 0} request(s) · ${metrics.bytes ?? 0} bytes recorded`;
  }
  if (value?.items) return `${value.items.length} dated item(s) retained`;
  if (value?.records) return `${value.records.length} financial record(s) retained`;
  if (value?.areas) return `${Object.keys(value.areas).length} data area(s) retained`;
  return valueText(value);
};
const claimValueNode = claimValue => {
  const wrapper = make('div');
  const value = claimValue?.value;
  if (value && typeof value === 'object') {
    wrapper.append(make('div', objectSummary(claimValue.field, value), 'fact-text'));
    const details = document.createElement('details'); details.className = 'value-details'; details.append(make('summary', 'Show full retained details'));
    const pre = document.createElement('pre'); pre.textContent = JSON.stringify(value, null, 2); details.append(pre); wrapper.append(details);
  } else wrapper.append(make('div', valueText(value), 'fact-text'));
  return wrapper;
};
const factsFor = c => {
  const value = c?.value;
  if (!c) return [];
  if (c.field === 'public_activity') return value?.items || [];
  if (c.field === 'hiring' && value && typeof value === 'object') return [...(value.postings || []), ...(value.company_site_postings || []), ...(value.nav_ads || [])];
  if (c.field === 'company_brief' && value && typeof value === 'object' && value.parts) return value.parts;
  if (Array.isArray(value)) return value;
  return value && typeof value === 'object' ? [value] : (value == null ? [] : [value]);
};
const evidenceMap = company => Object.fromEntries((company.evidence || []).map(row => [row.id, row]));
function companyText(company) { return [company.name, company.organisation_number, company.municipality, company.industry, company.legal_form].join(' ').toLowerCase(); }
function options(id, values) { const select=controls[id]; [...new Set(values.filter(Boolean).map(String))].sort((a,b)=>a.localeCompare(b)).forEach(value=>{ const option=document.createElement('option'); option.value=value; option.textContent=value; select.append(option); }); }
options('industry', companies.map(c=>c.industry)); options('municipality', companies.map(c=>c.municipality)); options('legal-form', companies.map(c=>c.legal_form)); options('financial-year', companies.map(c=>c.financial_year));
document.getElementById('stat-companies').textContent=companies.length; document.getElementById('stat-websites').textContent=companies.filter(c=>available(c,'official_website')).length; document.getElementById('stat-news').textContent=companies.reduce((sum,c)=>sum+c.news_count,0); document.getElementById('stat-hiring').textContent=companies.reduce((sum,c)=>sum+c.hiring_count,0);
function filtered() {
  const query=search.value.toLowerCase().trim(); let rows=companies.filter(company => (!query || companyText(company).includes(query)) && (!controls.industry.value || company.industry===controls.industry.value) && (!controls.municipality.value || company.municipality===controls.municipality.value) && (!controls['legal-form'].value || company.legal_form===controls['legal-form'].value) && (!controls['financial-year'].value || company.financial_year===controls['financial-year'].value) && (controls.website.value==='any' || (controls.website.value==='yes')===available(company,'official_website')) && (controls.news.value==='any' || (controls.news.value==='yes')===(company.news_count>0)) && (controls.hiring.value==='any' || (controls.hiring.value==='yes')===(company.hiring_count>0)));
  rows.sort((a,b)=>controls.sort.value==='filled' ? coverage(b).filled-coverage(a).filled||String(a.name).localeCompare(String(b.name)) : controls.sort.value==='all' ? Number(coverage(b).filled===coverage(b).total)-Number(coverage(a).filled===coverage(a).total)||coverage(b).filled-coverage(a).filled||String(a.name).localeCompare(String(b.name)) : controls.sort.value==='news' ? b.news_count-a.news_count||String(a.name).localeCompare(String(b.name)) : String(a.name).localeCompare(String(b.name))||String(a.organisation_number).localeCompare(String(b.organisation_number))); return rows;
}
function make(tag, text, className) { const node=document.createElement(tag); if (text != null) node.textContent=text; if (className) node.className=className; return node; }
function renderList() {
  const rows=filtered(); const maxPage=Math.max(0,Math.ceil(rows.length/PAGE_SIZE)-1); state.page=Math.min(state.page,maxPage); const pageRows=rows.slice(state.page*PAGE_SIZE,(state.page+1)*PAGE_SIZE); list.replaceChildren();
  pageRows.forEach(company=>{ const button=make('button',null,'company-row'); button.type='button'; button.setAttribute('aria-current',String(String(company.organisation_number)===String(state.selectedId))); const stateCoverage=coverage(company); const count=make('span',`${stateCoverage.filled}/${stateCoverage.total}`,'count'); button.append(count,make('span',company.name,'company-name'),make('span',`${company.organisation_number} · ${company.municipality || 'Municipality unknown'}`,'company-meta')); button.addEventListener('click',()=>{state.selectedId=company.organisation_number; renderList(); renderCompany();}); list.append(button); });
  document.getElementById('result-count').textContent=`${rows.length} of ${companies.length} companies`; document.getElementById('page-label').textContent=rows.length ? `Page ${state.page+1} of ${maxPage+1}` : 'No matching companies'; document.getElementById('prev').disabled=state.page===0; document.getElementById('next').disabled=state.page>=maxPage;
}
function sourceDetails(company, ids, availability) {
  const map=evidenceMap(company); const wrap=make('div',null,'source-list'); const unique=[...new Set(ids || [])]; if (!unique.length) { wrap.append(make('div','No source row was retained for this claim.','muted')); return wrap; }
  unique.forEach(id=>{ const row=map[id] || {}; const detail=document.createElement('details'); detail.className='source-detail'; detail.append(make('summary',`Verify source · retrieved ${row.retrieved_at ? readableDate(row.retrieved_at) : 'unknown'}`)); if (row.source_url && /^https?:\/\//i.test(row.source_url)) { const link=make('a',row.source_url); link.href=row.source_url; link.target='_blank'; link.rel='noopener'; detail.append(link); } else detail.append(make('div','Source URL unavailable or unsafe.','muted')); detail.append(make('div',`Status: ${availability || 'not_checked'} · class: ${row.source_class || 'unknown'}`,'muted')); detail.append(make('div',`Hash: ${row.content_sha256 || 'not recorded'}`,'hash')); detail.append(make('div',`Verbatim span: ${row.claim_span || 'not recorded'}`,'span')); wrap.append(detail); }); return wrap;
}
function readableUnknownSentence(company, text) { return Object.entries(UNKNOWN_LABELS).reduce((result,[key,label])=>result.replaceAll(key,label), String(text || 'Not reported')); }
function areaNode(company, key, label, fallbackFields) {
  const area=company.areas?.[key] || {}; const node=make('section',null,'area'); const heading=make('h3',label); const sourceClaims=area.source_claim_ids || fallbackFields; const areaCoverage=coverage(company).byKey[key]; const first=claim(company,areaCoverage?.primary || sourceClaims[0]); const stateName=areaCoverage?.filled ? 'available' : (first.availability || 'not_checked'); heading.append(make('span',stateName,`state ${stateName}`)); node.append(heading);
  [['Period',formatPeriodText(area.period_sentence)],['What changed',area.changed_sentence],['Unknown',readableUnknownSentence(company,area.unknown_sentence)]].forEach(([labelText,text])=>{const part=make('div',null,'area-part'); part.append(make('div',labelText,'area-label'),make('div',text || 'Not reported','fact-text')); node.append(part);}); if (key === 'recent_activity') node.append(recentNewsList(company)); const ids=area.evidence_ids?.length ? area.evidence_ids : sourceClaims.flatMap(field=>claim(company,field).evidence_ids || []); node.append(sourceDetails(company,ids,stateName)); return node;
}
function unknownList(company) { const items=coverage(company).unknown; if(!items.length) return make('span','Nothing marked unknown.'); const listNode=document.createElement('ul'); listNode.className='unknown-list'; items.forEach(item=>{const line=document.createElement('li'); line.textContent=`${item.label} — ${item.reason}`; listNode.append(line);}); return listNode; }
function claimAudit(company) {
  const box=make('section',null,'claim-audit'); box.append(make('h3','Claim verification')); Object.values(company.claims || {}).forEach(c=>{ const row=make('div',null,'claim-row'); row.append(make('div',c.field,'claim-field'),make('div',c.availability || 'not_checked',`state ${c.availability || 'not_checked'}`)); const body=make('div',null); body.append(claimValueNode(c)); if(c.note) body.append(make('div',c.note,'muted')); body.append(sourceDetails(company,c.evidence_ids,c.availability)); row.append(body); box.append(row); }); return box;
}
function latestFinancial(company) { const value=claim(company,'latest_annual_accounts').value; return value && typeof value==='object' ? value : {}; }
function newsItems(company) { return factsFor(claim(company,'public_activity')).filter(item=>item && typeof item==='object').sort((a,b)=>String(b.published_at||b.date||'').localeCompare(String(a.published_at||a.date||''))); }
function latestNews(company) { const item=newsItems(company)[0]; return item ? `${item.title || 'Untitled item'} (${item.published_at || item.date || 'date unknown'})` : 'not reported'; }
function recentNewsList(company) { const items=newsItems(company); const list=make('div',null,'news-list'); if(!items.length){list.append(make('div','No dated news retained.','muted'));return list;} const addItem=item=>{const li=document.createElement('li'); const text=`${readableDate(item.published_at || item.date)} · ${item.title || 'Untitled item'}`; const url=item.article_url || item.url; if(url && /^https?:\/\//i.test(url)){const link=make('a',text);link.href=url;link.target='_blank';link.rel='noopener';li.append(link);}else li.textContent=text; list.append(li);}; items.slice(0,5).forEach(addItem); if(items.length>5){const details=document.createElement('details'); details.className='value-details'; details.append(make('summary',`${items.length-5} more`)); const more=document.createElement('ul'); more.className='news-list'; items.slice(5).forEach(item=>{const li=document.createElement('li');li.textContent=`${readableDate(item.published_at || item.date)} · ${item.title || 'Untitled item'}`;more.append(li);}); details.append(more); list.append(details);} return list; }
function compareValue(company, key) { const financial=latestFinancial(company); if(key==='revenue') return valueText(financial.revenue); if(key==='result') return valueText(financial.operating_result ?? financial.annual_result); if(key==='assets') return valueText(financial.assets); if(key==='employees') return valueText(company.employees); if(key==='period') return formatFinancialPeriod(financial.period ? financial : company.financial_period); if(key==='currency') return valueText(financial.currency || financial.valuta); if(key==='scope') return valueText(financial.account_type || financial.regnskapstype); if(key==='website') { const c=claim(company,'official_website'); return available(company,'official_website') ? valueText(c.value) : c.availability; } if(key==='hiring') return `${company.hiring_count} verified posting(s)`; if(key==='news') return latestNews(company); return 'not reported'; }
function renderCompare(target) {
  target.replaceChildren(); const selected=[...state.compare].map(findCompany).filter(Boolean).slice(0,3); if(!selected.length){target.append(make('div','Select up to three companies above to compare them side by side.','muted'));return;}
  const wrap=make('div',null,'compare-table-wrap'); const table=document.createElement('table'); table.className='compare-table'; table.append(make('caption','Side-by-side comparison table')); const thead=document.createElement('thead'); const head=document.createElement('tr'); head.append(make('th','Field')); selected.forEach(c=>head.append(make('th',c.name))); thead.append(head); table.append(thead); const body=document.createElement('tbody'); [['Revenue','revenue'],['Result','result'],['Assets','assets'],['Employees','employees'],['Period','period'],['Currency','currency'],['Scope','scope'],['Website','website'],['Hiring','hiring'],['Latest news','news']].forEach(([label,key])=>{const row=document.createElement('tr');row.append(make('th',label));selected.forEach(c=>row.append(make('td',compareValue(c,key))));body.append(row);}); table.append(body); wrap.append(table); target.append(wrap);
}
function askBox(company) { const box=make('section',null,'ask-box'); box.append(make('h3','Ask this company')); const row=make('div',null,'ask-row'); const input=document.createElement('input'); input.type='text'; input.placeholder='e.g. What is unknown?'; const button=make('button','Answer from retained evidence'); button.type='button'; const answer=make('div','Ask a question and the answer will cite the retained evidence.','answer'); button.addEventListener('click',()=>{const q=input.value.toLowerCase(); let text='The viewer only answers from published claims and shows unknowns when evidence is missing.'; if(/unknown|missing|not know/.test(q)) text=`Unknown areas: ${coverage(company).unknown.map(item=>`${item.label} — ${item.reason}`).join('; ') || 'none marked'}.`; else if(/hire|job|career/.test(q)) text=`Hiring evidence contains ${company.hiring_count} verified posting(s); a careers URL alone is not counted.`; else if(/news|activity|recent/.test(q)) text=`${company.news_count} dated public-activity item(s) are retained, each with a source row when available.`; else if(/where|municipality|location/.test(q)) text=`Registered municipality: ${company.municipality || 'not reported'}.`; answer.textContent=text;}); row.append(input,button); box.append(row,answer); return box; }
const FOUND_LABELS = {official_website:'Official website', social_profile:'Company social profiles', hiring_signal:'Hiring', dated_news:'Dated news', dated_activity:'Dated registry activity'};
function safeLink(url, text) { if (!url || !/^https?:\/\//i.test(url)) return null; const a=make('a',text); a.href=url; a.target='_blank'; a.rel='noopener'; return a; }
function summaryBox(company) {
  const box=make('section',null,'summary-box'); box.append(make('h3','Summary'));
  if (!(company.summary||[]).length) { box.append(make('p','No sourced summary was produced for this company.','muted')); return box; }
  company.summary.forEach(s=>{ const p=make('p',s.text+' '); const link=safeLink(s.source_url,'Source ↗'); if(link) p.append(link); box.append(p); }); return box;
}
function foundBox(company) {
  const box=make('section',null,'found-box'); box.append(make('h3','Found online'));
  const groups=Object.keys(FOUND_LABELS).filter(k=>(company.found_online||{})[k]?.length).map(k=>[k,company.found_online[k]]); if(!groups.length){ box.append(make('p','No website, social profile, hiring signal or dated item was verified.','muted')); return box; }
  groups.forEach(([field,items])=>{ box.append(make('h4',`${FOUND_LABELS[field]||field} (${items.length})`)); const ul=document.createElement('ul'); items.slice(0,15).forEach(item=>{ const li=document.createElement('li'); const target=item.url || (field==='official_website'||field==='social_profile' ? 'https://'+item.value.replace(/^https?:\/\//,'') : null); const link=safeLink(target,item.value); li.append(link||make('span',item.value)); if(item.source_url && item.source_url!==target){ li.append(' '); const src=safeLink(item.source_url,'source ↗'); if(src) li.append(src);} ul.append(li); }); box.append(ul); }); return box;
}
function renderCompany() {
  const company=findCompany(state.selectedId); if(!company){view.replaceChildren(make('div','No company selected.'));return;} view.replaceChildren(); const stateCoverage=coverage(company); const head=make('div',null,'company-head'); const title=make('div'); title.append(make('h2',company.name),make('p',`${company.organisation_number} · ${company.municipality || 'Municipality unknown'} · ${company.industry || 'Industry unknown'}`)); head.append(title,make('div',`${stateCoverage.filled} of ${stateCoverage.total} data areas filled`,'muted')); view.append(head);
  view.append(summaryBox(company), foundBox(company));
  const unknown=make('div',null,'unknown'); unknown.append(make('strong','What remains unknown: '),unknownList(company)); view.append(unknown);
  const areas=make('div',null,'areas'); AREA_DEFS.forEach(([key,label,fields])=>areas.append(areaNode(company,key,label,fields))); view.append(areas);
  const compare=make('section',null,'compare-box'); compare.append(make('h3','Compare this company')); const check=document.createElement('input'); check.type='checkbox'; check.checked=state.compare.has(company.organisation_number); const label=make('label',' Include in side-by-side comparison'); label.prepend(check); compare.append(label); const compareTable=make('div'); compare.append(compareTable); check.addEventListener('change',()=>{if(check.checked){if(state.compare.size>=3){check.checked=false;return;}state.compare.add(company.organisation_number);}else state.compare.delete(company.organisation_number);renderCompare(compareTable);}); view.append(compare); renderCompare(compareTable);
  view.append(askBox(company),claimAudit(company));
}
function resetFilters(){search.value='';Object.values(controls).forEach(control=>{if(control.id==='sort')control.value='name';else if(['website','news','hiring'].includes(control.id))control.value='any';else control.value='';});state.page=0;renderList();}
search.addEventListener('input',()=>{state.page=0;renderList();}); Object.values(controls).forEach(control=>control.addEventListener('change',()=>{state.page=0;renderList();})); document.getElementById('reset').addEventListener('click',resetFilters); document.getElementById('prev').addEventListener('click',()=>{state.page--;renderList();}); document.getElementById('next').addEventListener('click',()=>{state.page++;renderList();}); renderList(); renderCompany();
""" % json.dumps(list(AREA_DEFS), ensure_ascii=False)
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>SignalPost company viewer</title><style>{css}</style></head>
<body><header><h1>Know the company behind the registration.</h1><p>Find, compare and verify source-attributed company information. Every published claim keeps its source and retrieval time.</p></header>
<main><section class="stats" aria-label="Report statistics"><div class="stat"><strong id="stat-companies">0</strong><span>companies</span></div><div class="stat"><strong id="stat-websites">0</strong><span>verified websites</span></div><div class="stat"><strong id="stat-news">0</strong><span>dated news items</span></div><div class="stat"><strong id="stat-hiring">0</strong><span>hiring postings</span></div></section>
<div class="toolbar"><label>Find a company<input id="search" type="search" placeholder="Name, organisation number, municipality or industry" autocomplete="off"></label><label>Industry<select id="industry"><option value="">All industries</option></select></label><label>Municipality<select id="municipality"><option value="">All municipalities</option></select></label><label>Legal form<select id="legal-form"><option value="">All legal forms</option></select></label><label>Financial year<select id="financial-year"><option value="">Any year</option></select></label></div>
<div class="toolbar-actions"><label>Website <select id="website"><option value="any">Any</option><option value="yes">Available</option><option value="no">Unknown</option></select></label><label>News <select id="news"><option value="any">Any</option><option value="yes">Has dated news</option><option value="no">No dated news</option></select></label><label>Hiring <select id="hiring"><option value="any">Any</option><option value="yes">Has postings</option><option value="no">No postings</option></select></label><label>Sort <select id="sort"><option value="name">Name A-Z</option><option value="filled">Most data found</option><option value="all">All five areas</option><option value="news">Most dated news</option></select></label><button id="reset" type="button">Reset filters</button><span id="result-count" class="muted" aria-live="polite"></span></div>
<div class="layout"><section class="panel" aria-label="Company index"><div class="panel-title">Company index</div><div id="company-list"></div><div class="pager"><button id="prev" type="button">Previous</button><span id="page-label">Page 1</span><button id="next" type="button">Next</button></div></section><section class="panel" aria-live="polite"><div class="panel-title">Company view</div><div id="company-view" style="padding:14px"></div></section></div></main>
<script type="application/json" id="report-data">{data}</script><script>{js}</script></body></html>"""


def build_report_path(path: str | Path) -> str:
    """Build the viewer from JSONL without loading all rich envelopes."""
    def rows() -> Iterable[dict[str, Any]]:
        with Path(path).open(encoding="utf-8") as handle:
            for line in handle:
                if line.strip():
                    yield json.loads(line)

    return build_report(rows())


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--envelopes", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    rows = _rows(args.envelopes)
    report = build_report(rows)
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(report, encoding="utf-8")
    print(json.dumps({"output": str(output), "companies": len(rows), "bytes": len(report.encode("utf-8"))}, ensure_ascii=False))


if __name__ == "__main__":
    main()
