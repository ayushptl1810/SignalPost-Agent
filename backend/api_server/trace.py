"""Build a step-by-step replay of a stored run from its real evidence records.

Nothing here is invented: each step is one evidence record the agent actually
collected (with its source URL and retrieval time), plus a closing summary computed
from the stored claims. Steps retrieved before the run started came from a declared
cache and are labelled as such.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

_LABELS = {
    "official_registry_bulk": "Looked up the company in the Brønnøysund registry",
    "official_registry": "Read the registry record",
    "official_registry_live": "Re-checked the live registry entry",
    "official_rule_interpretation": "Checked whether the company must file accounts",
    "official_annual_accounts": "Fetched annual accounts",
    "official_group_structure": "Checked group structure",
    "official_subunits": "Listed registered workplaces",
    "official_roles": "Fetched roles (board, CEO, accountant)",
    "nav_public_feed_index": "Searched NAV job-ad index",
    "nav_feed": "Read a NAV job ad",
    "company_site": "Read a page on the company website",
    "company_owned": "Read a company-owned page",
    "registry_linked_company_website": "Visited the website listed in the registry",
    "third_party_news": "Matched a news item and verified the company",
    "wikidata": "Checked the cached Wikidata website list",
}
_MAX_STEPS = 40


def _parse(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _count(claims: list[dict[str, Any]], *fields: str) -> int:
    return sum(1 for c in claims if c.get("field") in fields and c.get("availability") == "available")


def _summary(envelope: dict[str, Any]) -> list[str]:
    claims = [c for c in envelope.get("claims", []) if isinstance(c, dict)]
    site = _count(claims, "official_website")
    social, news = _count(claims, "social_profile"), _count(claims, "dated_news")
    hiring, roles = _count(claims, "hiring_signal"), _count(claims, "role")
    years = {
        ((c.get("value_details") or {}).get("reporting_period") or {}).get("end")
        for c in claims
        if c.get("field") == "financial_figure" and c.get("availability") == "available"
    }
    return [
        "Official website: " + ("verified" if site else "none verified, so nothing published"),
        f"Social profiles verified: {social}",
        "Hiring signal: " + (f"{hiring} found" if hiring else "none found"),
        f"Dated news items verified: {news}",
        f"Financial years on record: {len(years - {None})}; roles on record: {roles}",
    ]


def build_trace(envelope: dict[str, Any]) -> list[dict[str, Any]]:
    run = envelope.get("run") if isinstance(envelope.get("run"), dict) else {}
    started = _parse(run.get("started_at") or envelope.get("started_at"))
    run_id = run.get("run_id") or envelope.get("run_id") or "unknown"
    steps: list[dict[str, Any]] = [{"kind": "start", "t": 0.0, "label": f"Run {run_id} started", "url": None, "cached": False}]
    seen: set[tuple[str, str]] = set()
    records = [e for e in envelope.get("evidence", []) if isinstance(e, dict)]
    for item in sorted(records, key=lambda e: str(e.get("retrieved_at") or "")):
        key = (str(item.get("source_class")), str(item.get("source_url")))
        if key in seen or item.get("source_class") == "runtime_metadata":
            continue
        seen.add(key)
        at = _parse(item.get("retrieved_at"))
        cached = bool(started and at and at < started)
        offset = 0.0 if not (started and at) or cached else max(0.0, (at - started).total_seconds())
        steps.append(
            {
                "kind": "source",
                "t": round(offset, 2),
                "label": _LABELS.get(str(item.get("source_class")), str(item.get("source_class") or "source").replace("_", " ").capitalize()),
                "url": item.get("source_url"),
                "cached": cached,
            }
        )
    steps = steps[: _MAX_STEPS - 6]
    for line in _summary(envelope):
        steps.append({"kind": "result", "t": steps[-1]["t"], "label": line, "url": None, "cached": False})
    operations = envelope.get("operations") if isinstance(envelope.get("operations"), dict) else {}
    kib = round((operations.get("bytes") or 0) / 1024)
    steps.append(
        {
            "kind": "done",
            "t": steps[-1]["t"],
            "label": f"{operations.get('requests', '?')} requests, {kib} KB, ${operations.get('third_party_cost_usd', 0)} third-party cost",
            "url": None,
            "cached": False,
        }
    )
    return steps
