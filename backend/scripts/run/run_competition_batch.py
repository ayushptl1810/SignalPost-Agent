#!/usr/bin/env python3
from __future__ import annotations

import argparse
from copy import deepcopy
import hashlib
import json
import math
import os
import resource
import signal
import sys
import threading
import time
import urllib.parse
import urllib.request
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, ThreadPoolExecutor, as_completed, wait
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from norway_company_agent.registry.batch import apply_empty_available_guard, empty_available_guard_enabled, profile_complete_for_modules, profiles_from_bulk, profiles_from_live_registry, read_organisation_inputs, terminal_envelope, to_hybrid_envelope, to_starter_envelope, validate_envelopes  # noqa: E402
from norway_company_agent.core.evidence import evidence, utc_now  # noqa: E402
from norway_company_agent.core.operations import percentile  # noqa: E402
from norway_company_agent.core.refresh import diff_datasets  # noqa: E402
from norway_company_agent.core.http import fetch_json  # noqa: E402
from norway_company_agent.cache import CacheLookup, merge_cache_profile  # noqa: E402
from norway_company_agent.core.identity import apply_website_identity_gate  # noqa: E402
from norway_company_agent.discovery import discover_profile, enforce_domain_uniqueness  # noqa: E402
from norway_company_agent.discovery.engine import NAME_DERIVED_TIMEOUT, NAME_DERIVED_TOTAL, REGISTRY_TIER_TIMEOUT, REGISTRY_TIER_TOTAL, SEED_CANDIDATE_LIMIT, SEED_CANDIDATE_TIMEOUT, SEED_CANDIDATE_TOTAL, SEED_REEVALUATION_TIMEOUT, SEED_REEVALUATION_TOTAL, _failed_to_not_available_reason  # noqa: E402
from norway_company_agent.external.nav_jobs import FEED_SOURCE_URL, LIVE_DETAIL_TIMEOUT, MAX_LIVE_ADS_PER_COMPANY, NavFeedClient, collect as collect_nav_jobs, load_index  # noqa: E402
from norway_company_agent.discovery.external_candidates import CANDIDATE_SEED_ENV, DEFAULT_OVERTURE_SEED_PATH, OVERTURE_SEED_ENV, candidate_seed_file_enabled_by_env, fetch_fagfolkguiden_candidate, fetch_wikidata_candidates, load_candidate_seed_file, load_wikidata_cache, overture_seeds_enabled  # noqa: E402
from norway_company_agent.registry.official import BRREG_ENTITY, fetch_official_modules  # noqa: E402
from norway_company_agent.web.first_party import assess_first_party_ownership, final_website_publish_gate, shared_registry_phone_counts  # noqa: E402
from norway_company_agent.web.first_party import _name_postcode_domain_matches_legal_name, assess_g4_ownership  # noqa: E402
from norway_company_agent.web.candidates import FREEMAIL_DOMAINS  # noqa: E402
from norway_company_agent.site_facts import attach_site_facts, enrich_site_facts  # noqa: E402
from norway_company_agent.external.third_party_news import attach_third_party_news, collect_third_party_news, third_party_news_enabled  # noqa: E402
from norway_company_agent.search.providers import ProviderError, SerperSearchProvider  # noqa: E402
from norway_company_agent.search.optional import OptionalSearchPool  # noqa: E402
from norway_company_agent.web.discovery import choose_search_candidates  # noqa: E402
from norway_company_agent.web.website import CompanySiteEgressBreaker, HostRequestPolicy, NetworkPreflightError, fetch_website, network_failure_class, network_preflight, normalize_social_url, registered_domain, resolve_host  # noqa: E402
from scripts.demo.build_report import build_report_path  # noqa: E402

PHASE_NAMES = ("discovery", "activity", "hiring", "brief", "dns", "fetch", "parse")
DEFAULT_RUN_BUDGET_SECONDS = 1500.0
_SIGNAL_RECEIVED = False
TRANSIENT_RETRY_FAILURE_KINDS = frozenset({"timeout", "connect", "http_5xx", "nxdomain"})
TRANSIENT_RETRY_SOURCES = frozenset({
    "registry_website",
    "registry_email_domain",
    "candidate_seed_file",
    "wikidata_p856_cache",
})
TRANSIENT_RETRY_DELAY_SECONDS = 0.25
DNS_BURST_RETRY_SOURCES = frozenset({"registry_website", "registry_email_domain", "candidate_seed_file"})
SECOND_CHANCE_FAILURE_KINDS = TRANSIENT_RETRY_FAILURE_KINDS
SECOND_CHANCE_STRONG_SOURCES = TRANSIENT_RETRY_SOURCES
SECOND_CHANCE_RETRY_REASONS = ("registry_declared", "seed", "wikidata_cache")
SEED_RUN_COUNTER_KEYS = (
    "seeds_consulted",
    "seeds_skipped_other_source_won",
    "seeds_published",
    "seed_re_evaluations",
    "seed_re_evaluation_published",
    "seed_fetch_errors",
    "seed_fetch_timeouts",
)
OVERTURE_REPORT_ENV = "SIGNALPOST_OVERTURE_REPORT"


def _is_name_derived_source(source: Any) -> bool:
    return str(source or "").startswith("name_derived") or str(source or "") == "name_variant"


def _accepted_seed_source_counts(profiles: list[dict[str, Any]]) -> dict[str, int]:
    """Count seed tags that remain published after post-discovery uniqueness."""
    counts: Counter[str] = Counter()
    for profile in profiles:
        if ((profile.get("evidence") or {}).get("website") or {}).get("status") != "available":
            continue
        for candidate in (profile.get("discovery") or {}).get("candidates") or []:
            if not isinstance(candidate, dict) or candidate.get("source") != "candidate_seed_file" or candidate.get("state") != "available":
                continue
            tags = [str(tag) for tag in candidate.get("seed_sources") or [] if str(tag)] or ["unknown"]
            for tag in tags:
                counts[tag] += 1
    return dict(sorted(counts.items()))


def overture_seed_report_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Keep the Overture report-only projection enabled unless rolled back."""
    values = os.environ if env is None else env
    return str(values.get(OVERTURE_REPORT_ENV, "1")).strip() != "0"


def _overture_seed_report_counts(profiles: list[dict[str, Any]], *, enabled: bool | None = None) -> dict[str, int]:
    """Project Overture counters from merged seed result rows without changing discovery."""
    counts = {"seeds_consulted": 0, "seeds_published": 0, "verified": 0}
    if enabled is None:
        enabled = overture_seed_report_enabled()
    if not enabled:
        return counts
    for profile in profiles:
        for candidate in (profile.get("discovery") or {}).get("candidates") or []:
            if not isinstance(candidate, dict) or candidate.get("source") != "candidate_seed_file":
                continue
            tags = {str(tag) for tag in candidate.get("seed_sources") or [] if str(tag)}
            if not any(tag.startswith("overture_") for tag in tags):
                continue
            if candidate.get("block_reason") == "other_source_published":
                continue
            counts["seeds_consulted"] += 1
            if candidate.get("website_status") == "available":
                counts["verified"] += 1
            if candidate.get("state") == "available":
                counts["seeds_published"] += 1
    return counts


def _aggregate_third_party_news_report(
    metrics_by_org: Mapping[str, dict[str, Any]],
    *,
    enabled: bool | None = None,
) -> dict[str, Any]:
    """Aggregate deterministic per-company news metrics for the run report."""
    if enabled is None:
        enabled = third_party_news_enabled()
    report: dict[str, Any] = {
        "enabled": bool(enabled),
        "companies": 0,
        "items": 0,
        "requests": 0,
        "bytes": 0,
        "candidates": 0,
        "verified": 0,
        "published": 0,
        "source_yield": {},
        "rejection_reasons": {},
        "companies_skipped_or_incomplete": [],
        "companies_skipped_or_incomplete_count": 0,
        "circuit_breaker": {},
    }
    rejection_totals: Counter[str] = Counter()
    source_totals: dict[str, Counter[str]] = {}
    breaker_totals: dict[str, dict[str, Any]] = {}
    skipped_companies: list[dict[str, str]] = []
    for org, news_metrics in sorted(metrics_by_org.items(), key=lambda item: str(item[0])):
        published = int(news_metrics.get("published") or 0)
        report["companies"] += int(published > 0)
        for key in ("requests", "bytes", "candidates", "verified", "published"):
            report[key] += int(news_metrics.get(key) or 0)
        reasons = sorted({str(reason) for reason in news_metrics.get("skipped_reasons") or [] if str(reason)})
        if reasons:
            skipped_companies.append({"organisation_number": str(org), "reason": ";".join(reasons)})
        for reason, count in (news_metrics.get("rejection_reasons") or {}).items():
            rejection_totals[str(reason)] += int(count or 0)
        for source, counts in (news_metrics.get("source_yield") or {}).items():
            aggregate = source_totals.setdefault(str(source), Counter())
            for key in ("candidates", "verified", "published"):
                aggregate[key] += int((counts or {}).get(key) or 0)
        for source, state in (news_metrics.get("circuit_breaker") or {}).items():
            source_key = str(source)
            aggregate = breaker_totals.setdefault(
                source_key,
                {
                    "open": False,
                    "opened_at_company": None,
                    "errors_by_kind": Counter(),
                    "requests": 0,
                    "skipped_deadline": 0,
                    "skipped_circuit_open": 0,
                },
            )
            aggregate["open"] = bool(aggregate["open"] or state.get("open"))
            opened_at = state.get("circuit_opened_at_company") or state.get("opened_at_company")
            if opened_at and aggregate["opened_at_company"] is None:
                aggregate["opened_at_company"] = str(opened_at)
            deltas = (news_metrics.get("source_diagnostics") or {}).get(source_key)
            counts = deltas if isinstance(deltas, dict) else state
            aggregate["requests"] += int(counts.get("requests") or 0)
            aggregate["skipped_deadline"] += int(counts.get("skipped_deadline") or 0)
            aggregate["skipped_circuit_open"] += int(counts.get("skipped_circuit_open") or 0)
            for reason, count in (counts.get("errors_by_kind") or {}).items():
                aggregate["errors_by_kind"][str(reason)] += int(count or 0)
    skipped_companies.sort(key=lambda item: (item["organisation_number"], item["reason"]))
    report["companies_skipped_or_incomplete"] = skipped_companies
    report["companies_skipped_or_incomplete_count"] = len(skipped_companies)
    report["items"] = report["published"]
    report["source_yield"] = {source: dict(counts) for source, counts in sorted(source_totals.items())}
    report["rejection_reasons"] = dict(sorted(rejection_totals.items()))
    report["circuit_breaker"] = {
        source: {
            "open": bool(state["open"]),
            "opened_at_company": state["opened_at_company"],
            "errors_by_kind": dict(sorted(state["errors_by_kind"].items())),
            "requests": int(state["requests"]),
            "skipped_deadline": int(state["skipped_deadline"]),
            "skipped_circuit_open": int(state["skipped_circuit_open"]),
        }
        for source, state in sorted(breaker_totals.items())
    }
    return report


def _load_candidate_seed_sources(
    *,
    discovery_enabled: bool,
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, Any], dict[str, Any], str | None]:
    """Load Kilde and optional Overture nominations through the shared loader."""
    seed_path = os.environ.get(CANDIDATE_SEED_ENV, "").strip() or None
    if not discovery_enabled:
        seed_candidates, seed_stats = load_candidate_seed_file(None)
        seed_stats.update({"path": seed_path, "error": "discovery_off_or_website_module_disabled"})
        _disabled, overture_stats = load_candidate_seed_file("0")
        overture_stats.update({"path": str(DEFAULT_OVERTURE_SEED_PATH), "error": "discovery_off_or_website_module_disabled", "switch": OVERTURE_SEED_ENV})
        return seed_candidates, seed_stats, overture_stats, seed_path

    seed_candidates, seed_stats = load_candidate_seed_file()
    _disabled, overture_stats = load_candidate_seed_file("0")
    if candidate_seed_file_enabled_by_env() and overture_seeds_enabled():
        overture_candidates, overture_stats = load_candidate_seed_file(DEFAULT_OVERTURE_SEED_PATH)
        for org, candidates in overture_candidates.items():
            seed_candidates.setdefault(org, []).extend(candidates)
    else:
        overture_stats["error"] = "disabled"
    overture_stats["switch"] = OVERTURE_SEED_ENV
    return seed_candidates, seed_stats, overture_stats, seed_path


def resolve_run_budget(flag_value: float | None, env_value: str | None) -> tuple[float | None, str]:
    """Resolve the explicit flag, environment override, or safe default; zero or negative disables it."""
    if flag_value is not None:
        value, source = float(flag_value), "flag"
    elif env_value is not None and str(env_value).strip():
        value, source = float(env_value), "env"
    else:
        value, source = DEFAULT_RUN_BUDGET_SECONDS, "default"
    return (value if value > 0 else None), source


def resolve_transient_retry_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Keep the bounded second-pass retry on unless explicitly disabled."""
    values = os.environ if env is None else env
    return str(values.get("SIGNALPOST_RETRY_TRANSIENT", "1")).strip() != "0"


def resolve_discovery_priority_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Prioritize bounded discovery by registry-backed site likelihood by default."""
    values = os.environ if env is None else env
    return str(values.get("SIGNALPOST_DISCOVERY_PRIORITY", "1")).strip() != "0"


def _priority_number(value: Any, *, missing: float = -1.0) -> float:
    if value in (None, "") or isinstance(value, bool):
        return missing
    try:
        number = float(str(value).replace(" ", "").replace(",", "."))
    except (TypeError, ValueError):
        return missing
    return number if math.isfinite(number) else missing


def _profile_has_registry_site_signal(profile: dict[str, Any]) -> bool:
    website = profile.get("website")
    if isinstance(website, dict):
        website = website.get("final_url") or website.get("requested_url") or website.get("url")
    if str(website or "").strip().casefold() not in {"", "none", "null", "-"}:
        return True
    raw = profile.get("raw") if isinstance(profile.get("raw"), dict) else {}
    email = profile.get("email") or profile.get("epostadresse") or raw.get("epostadresse") or raw.get("Epostadresse") or raw.get("epost")
    email_text = str(email or "").strip().casefold().removeprefix("mailto:")
    if "@" not in email_text:
        return False
    domain = email_text.rsplit("@", 1)[-1].strip().rstrip(".")
    return bool(domain and domain not in FREEMAIL_DOMAINS)


def _profile_registered_employees(profile: dict[str, Any]) -> float:
    value = profile.get("employees")
    if value in (None, ""):
        raw = profile.get("raw") if isinstance(profile.get("raw"), dict) else {}
        value = raw.get("antallAnsatte") or raw.get("employees")
    return _priority_number(value)


def _record_period_end(record: dict[str, Any]) -> str:
    period = record.get("period")
    if isinstance(period, dict):
        return str(period.get("tilDato") or period.get("til_dato") or period.get("to") or period.get("fraDato") or "")
    return str(period or "")


def _profile_latest_revenue(profile: dict[str, Any]) -> float:
    records: list[dict[str, Any]] = []
    evidence = profile.get("evidence") if isinstance(profile.get("evidence"), dict) else {}
    for field in ("financials", "latest_annual_accounts", "accounts_history"):
        record = evidence.get(field)
        value = record.get("value") if isinstance(record, dict) else None
        if isinstance(value, dict) and isinstance(value.get("records"), list):
            records.extend(item for item in value["records"] if isinstance(item, dict))
        elif isinstance(value, dict) and "revenue" in value:
            records.append(value)
        elif isinstance(value, list):
            records.extend(item for item in value if isinstance(item, dict))
    for record in sorted(records, key=lambda item: (_record_period_end(item), str(item.get("record_id") or "")), reverse=True):
        revenue = _priority_number(record.get("revenue"), missing=-1.0)
        if revenue >= 0:
            return revenue
    raw = profile.get("raw") if isinstance(profile.get("raw"), dict) else {}
    for value in (profile.get("latest_revenue"), profile.get("revenue"), raw.get("latest_revenue"), raw.get("revenue"), raw.get("driftsinntekter")):
        revenue = _priority_number(value, missing=-1.0)
        if revenue >= 0:
            return revenue
    return -1.0


def _discovery_priority_entry(profile: dict[str, Any], input_index: int) -> dict[str, Any]:
    employees = _profile_registered_employees(profile)
    revenue = _profile_latest_revenue(profile)
    site_signal = _profile_has_registry_site_signal(profile)
    return {
        "registry_website_or_business_email": site_signal,
        "registered_employees": int(employees) if employees >= 0 and employees.is_integer() else employees if employees >= 0 else None,
        "latest_revenue": int(revenue) if revenue >= 0 and revenue.is_integer() else revenue if revenue >= 0 else None,
        "input_index": input_index,
        "priority_key": [int(site_signal), employees, revenue, -input_index],
    }


def prioritize_discovery_profiles(profiles: list[dict[str, Any]], *, input_order: list[str] | None = None, enabled: bool | None = None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Return a stable worker order while leaving the output/input order untouched."""
    use_priority = resolve_discovery_priority_enabled() if enabled is None else bool(enabled)
    order = [str(org) for org in (input_order or [profile.get("organisation_number") for profile in profiles])]
    index_by_org = {org: index for index, org in enumerate(order)}
    entries: dict[str, dict[str, Any]] = {}
    decorated: list[tuple[tuple[float, float, float, int], int, dict[str, Any]]] = []
    for position, profile in enumerate(profiles):
        org = str(profile.get("organisation_number") or "")
        input_index = index_by_org.get(org, len(order) + position)
        entry = _discovery_priority_entry(profile, input_index)
        entries[org] = entry
        sort_key = (-entry["priority_key"][0], -entry["priority_key"][1], -entry["priority_key"][2], input_index)
        decorated.append((sort_key, position, profile))
    ordered = [item[2] for item in (sorted(decorated, key=lambda item: item[0]) if use_priority else sorted(decorated, key=lambda item: item[1]))]
    return ordered, {
        "enabled": use_priority,
        "switch": "SIGNALPOST_DISCOVERY_PRIORITY",
        "policy": ["registry_website_or_business_email", "registered_employees_desc", "latest_revenue_desc", "input_order"],
        "order": [str(profile.get("organisation_number") or "") for profile in ordered],
        "keys": {org: entries[org] for org in sorted(entries)},
    }


def resolve_name_postcode_enabled(no_flag: bool, env: Mapping[str, str] | None = None) -> bool:
    """Enable the audited G4 rule unless the CLI or explicit zero env override disables it."""
    values = os.environ if env is None else env
    return not no_flag and str(values.get("SIGNALPOST_G4_NAME_POSTCODE", "1")).strip() != "0"


def resolve_search_fill_enabled(flag_value: bool | None, env: Mapping[str, str] | None = None) -> bool:
    """Enable candidate-only search by default, with an environment off switch."""
    values = os.environ if env is None else env
    if str(values.get("SIGNALPOST_SEARCH_FILL", "1")).strip() == "0":
        return False
    return True if flag_value is None else bool(flag_value)


def resolve_search_workers(value: int | None = None, env: Mapping[str, str] | None = None) -> int:
    """Resolve the bounded optional-search worker count without affecting keyless runs."""
    values = os.environ if env is None else env
    raw = value if value is not None else values.get("SIGNALPOST_SEARCH_WORKERS", "6")
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        return 6


def resolve_search_wall_cap(run_budget_seconds: float | None, env: Mapping[str, str] | None = None, *, configured: bool = True) -> float:
    """Bound search to a quarter of the run budget, never over 300 seconds."""
    if not configured:
        return 0.0
    values = os.environ if env is None else env
    budget = float(run_budget_seconds or DEFAULT_RUN_BUDGET_SECONDS)
    cap = min(max(0.0, 0.25 * budget), 300.0)
    raw = values.get("SIGNALPOST_SEARCH_WALL_SECONDS")
    if raw not in (None, ""):
        try:
            cap = min(cap, max(0.0, float(raw)))
        except (TypeError, ValueError):
            pass
    return cap


def resolve_registry_floor_enabled(no_flag: bool, env: Mapping[str, str] | None = None) -> bool:
    """Enable the registry-declared URL floor unless explicitly disabled."""
    values = os.environ if env is None else env
    return not no_flag and str(values.get("SIGNALPOST_G4_REGISTRY_FLOOR", "1")).strip() != "0"


def resolve_envelope_shape(flag_value: str | None, env: Mapping[str, str] | None = None) -> str:
    """Resolve the public envelope shape, defaulting to the hybrid contract."""
    values = os.environ if env is None else env
    shape = str(flag_value or values.get("SIGNALPOST_ENVELOPE_SHAPE", "hybrid")).strip().casefold()
    if shape not in {"starter", "full", "hybrid"}:
        raise ValueError("SIGNALPOST_ENVELOPE_SHAPE/--envelope-shape must be 'starter', 'full', or 'hybrid'")
    return shape


def resolve_primary_families_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Keep the additive family blocks on unless explicitly disabled."""
    values = os.environ if env is None else env
    return str(values.get("SIGNALPOST_PRIMARY_FAMILIES", "1")).strip() != "0"


def resolve_primary_quotes_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Keep primary evidence receipts on unless explicitly disabled."""
    values = os.environ if env is None else env
    return str(values.get("SIGNALPOST_PRIMARY_QUOTES", "1")).strip() != "0"


def resolve_name_variants_enabled(flag: bool, env: Mapping[str, str] | None = None) -> bool:
    """Keep the long-tail name spellings opt-in."""
    values = os.environ if env is None else env
    return bool(flag) or str(values.get("SIGNALPOST_G4_NAME_VARIANTS", "0")).strip() == "1"


def runtime_defaults() -> dict[str, int]:
    """Return process and network-worker defaults without coupling workers to CPUs."""
    cpu_count = max(1, os.cpu_count() or 1)
    return {
        "cpu_count": cpu_count,
        "workers": int(os.environ.get("SIGNALPOST_WORKERS") or 16),
        # Each discovery job holds its process for the whole company, network waits included,
        # so this pool bounds discovery concurrency and must not shrink with the CPU count.
        "discovery_processes": int(os.environ.get("SIGNALPOST_DISCOVERY_PROCESSES") or 8),
    }


def max_rss_mb() -> dict[str, float]:
    """Return peak resident memory for this process and its children."""
    self_rss = float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    children_rss = float(resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss)
    divisor = 1024 * 1024 if sys.platform == "darwin" else 1024
    self_mb = self_rss / divisor
    children_mb = children_rss / divisor
    return {
        "max_rss_mb": round(self_mb + children_mb, 3),
        "self_mb": round(self_mb, 3),
        "children_mb": round(children_mb, 3),
    }


def _add_phase_timings(target: dict, source: dict | None) -> None:
    timings = target.setdefault("phase_timings_ms", {phase: 0.0 for phase in PHASE_NAMES})
    for phase in PHASE_NAMES:
        timings[phase] = round(float(timings.get(phase) or 0.0) + float((source or {}).get(phase) or 0.0), 3)


def _run_second_chance_with_cap(
    orgs: list[str],
    retry: Callable[[str], tuple],
    *,
    cap_seconds: float,
    run_deadline: float | None,
    workers: int = 4,
    phase_deadline: float | None = None,
) -> tuple[list[tuple], dict[str, Any]]:
    """Run at most four retries at once without waiting past the phase wall cap."""
    started = time.monotonic()
    cap_deadline = phase_deadline if phase_deadline is not None else started + max(0.0, float(cap_seconds))
    next_index = 0
    active: dict[Any, str] = {}
    completed: list[tuple] = []
    cap_hit = False
    pool = ThreadPoolExecutor(max_workers=max(1, workers))

    def collect_done() -> None:
        for future in list(active):
            if not future.done():
                continue
            org = active.pop(future)
            try:
                completed.append(future.result())
            except Exception as exc:  # noqa: BLE001 - one retry must not erase completed recoveries
                completed.append((org, {"states": {}}, {"error": type(exc).__name__}))

    try:
        while True:
            while next_index < len(orgs) and len(active) < max(1, workers):
                now = time.monotonic()
                if now >= cap_deadline or (run_deadline is not None and now >= run_deadline):
                    cap_hit = now >= cap_deadline
                    break
                org = orgs[next_index]
                next_index += 1
                active[pool.submit(retry, org)] = org
            if not active:
                if next_index < len(orgs) and time.monotonic() >= cap_deadline:
                    cap_hit = True
                break
            remaining = cap_deadline - time.monotonic()
            if run_deadline is not None:
                remaining = min(remaining, run_deadline - time.monotonic())
            if remaining <= 0:
                cap_hit = cap_hit or time.monotonic() >= cap_deadline
                collect_done()
                break
            done, _pending = wait(list(active), timeout=remaining, return_when=FIRST_COMPLETED)
            if not done:
                cap_hit = cap_hit or time.monotonic() >= cap_deadline
                collect_done()
                break
            for future in done:
                org = active.pop(future)
                try:
                    completed.append(future.result())
                except Exception as exc:  # noqa: BLE001 - one retry must not erase completed recoveries
                    completed.append((org, {"states": {}}, {"error": type(exc).__name__}))
    finally:
        pool.shutdown(wait=not active and not cap_hit, cancel_futures=bool(active or cap_hit))
    return completed, {
        "attempted": next_index,
        "skipped": max(0, len(orgs) - next_index),
        "cap_hit": cap_hit,
        "elapsed_seconds": round(time.monotonic() - started, 3),
    }


def _failed_name_candidates(item: dict) -> list[dict]:
    """Retain the old diagnostic helper; name guesses are never retry-selected."""
    candidates: list[dict] = []
    for candidate in (item.get("discovery") or {}).get("candidates") or []:
        if not isinstance(candidate, dict) or candidate.get("state") not in {"failed", "not_available"}:
            continue
        if not _is_name_derived_source(candidate.get("source")):
            continue
        candidates.append(candidate)
    return candidates


def _transient_retry_failure_kind(candidate: dict) -> str | None:
    """Classify only the transient failures eligible for the second pass."""
    source = str(candidate.get("source") or "")
    try:
        requests = int(candidate.get("requests") or 0)
    except (TypeError, ValueError):
        requests = 0
    if source in DNS_BURST_RETRY_SOURCES and str(candidate.get("failure_kind") or "") == "resolution" and requests == 0 and candidate.get("fetch_attempted") is not True:
        return "nxdomain"
    if candidate.get("failure_class") == "permanent":
        return None
    try:
        status_code = int(candidate.get("status_code") or 0)
    except (TypeError, ValueError):
        status_code = 0
    if 500 <= status_code <= 599:
        return "http_5xx"
    kind = str(candidate.get("failure_kind") or "")
    return kind if kind in TRANSIENT_RETRY_FAILURE_KINDS else None


def _transient_retry_source_reason(candidate: dict) -> str | None:
    source = str(candidate.get("source") or "")
    if source in {"registry_website", "registry_email_domain"}:
        return "registry_declared"
    if source == "candidate_seed_file":
        return "seed"
    if source == "wikidata_p856_cache":
        return "wikidata_cache"
    return None


def _transient_retry_candidate(candidate: dict) -> bool:
    """Return true for one allowed, failed candidate and never for a name guess."""
    if not isinstance(candidate, dict) or candidate.get("state") not in {"failed", "not_available"}:
        return False
    if candidate.get("block_reason") or candidate.get("website_status") == "blocked":
        return False
    if _transient_retry_source_reason(candidate) is None:
        return False
    return _transient_retry_failure_kind(candidate) is not None


def _second_chance_retry_candidates(item: dict, refreshed_name_hosts: dict[str, dict] | None = None) -> list[dict]:
    """Return only registry, seed, or Wikidata-cache transient failures."""
    discovery = item.get("discovery") or {}
    eligible: list[tuple[int, dict]] = []
    for candidate in discovery.get("candidates") or []:
        if _transient_retry_candidate(candidate):
            reason = _transient_retry_source_reason(candidate)
            priority = SECOND_CHANCE_RETRY_REASONS.index(reason) if reason in SECOND_CHANCE_RETRY_REASONS else len(SECOND_CHANCE_RETRY_REASONS)
            eligible.append((priority, candidate))
    selected: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for _priority, candidate in sorted(eligible, key=lambda item: item[0]):
        host = _candidate_host(candidate)
        marker = (str(candidate.get("source") or ""), host or str(id(candidate)))
        if marker in seen:
            continue
        seen.add(marker)
        selected.append(candidate)
    return selected


def _second_chance_retry_orgs(state: dict[str, dict], refreshed_name_hosts: dict[str, dict[str, dict]] | None = None) -> list[str]:
    """Select each unpublished org at most once by allowed source class."""
    buckets = {reason: [] for reason in SECOND_CHANCE_RETRY_REASONS}
    for org, item in state.items():
        discovery = item.get("discovery") or {}
        website = (item.get("evidence") or {}).get("website") or {}
        if discovery.get("state") == "available" or website.get("status") == "available":
            continue
        candidates = _second_chance_retry_candidates(item, refreshed_name_hosts)
        if not candidates:
            continue
        reasons = {_transient_retry_source_reason(candidate) for candidate in candidates}
        for reason in SECOND_CHANCE_RETRY_REASONS:
            if reason in reasons:
                buckets[reason].append(org)
                break
    return [org for reason in SECOND_CHANCE_RETRY_REASONS for org in buckets[reason]]


def _second_chance_selection_reason_counts(
    state: dict[str, dict],
    retry_orgs: list[str],
    refreshed_name_hosts: dict[str, dict[str, dict]] | None = None,
) -> dict[str, int]:
    counts = {reason: 0 for reason in SECOND_CHANCE_RETRY_REASONS}
    for org in retry_orgs:
        candidates = _second_chance_retry_candidates(state[org], (refreshed_name_hosts or {}).get(org) or {})
        reasons = {_transient_retry_source_reason(candidate) for candidate in candidates}
        for reason in SECOND_CHANCE_RETRY_REASONS:
            if reason in reasons:
                counts[reason] += 1
    return counts


def _second_chance_unpublished_orgs(state: dict[str, dict]) -> list[str]:
    return [
        org for org, item in state.items()
        if (item.get("discovery") or {}).get("state") != "available"
        and ((item.get("evidence") or {}).get("website") or {}).get("status") != "available"
    ]


def _candidate_host(candidate: dict) -> str:
    return (urllib.parse.urlparse(str(candidate.get("requested_url") or candidate.get("url") or "")).hostname or "").casefold().rstrip(".")


def _reresolve_second_chance_name_hosts(
    state: dict[str, dict],
    retry_orgs: list[str],
    *,
    workers: int = 8,
    timeout: float = 1.0,
    deadline: float | None = None,
) -> dict[str, dict[str, dict]]:
    """Re-resolve selected name-derived hosts once before the low-concurrency retry."""
    hosts_by_org: dict[str, set[str]] = {}
    hosts: set[str] = set()
    for org in retry_orgs:
        selected = hosts_by_org.setdefault(org, set())
        for candidate in _failed_name_candidates(state[org]):
            host = _candidate_host(candidate)
            if host:
                selected.add(host)
                hosts.add(host)
    resolved_by_host: dict[str, dict] = {}
    pool = ThreadPoolExecutor(max_workers=max(1, workers))
    deadline_hit = False
    try:
        futures = {host: pool.submit(resolve_host, host, timeout=timeout) for host in sorted(hosts)}
        for host, future in futures.items():
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                deadline_hit = True
                break
            try:
                resolved_by_host[host] = future.result(timeout=remaining)
            except TimeoutError:
                deadline_hit = True
                break
            except OSError as exc:
                resolved_by_host[host] = {
                    "resolved": False,
                    "failure_kind": "resolution",
                    "failure_class": network_failure_class(exc) or "permanent",
                    "error": str(exc),
                }
    finally:
        pool.shutdown(wait=not deadline_hit, cancel_futures=deadline_hit)
    return {
        org: {host: resolved_by_host[host] for host in sorted(org_hosts) if host in resolved_by_host}
        for org, org_hosts in hosts_by_org.items()
    }


def _second_chance_resolution_overrides(item: dict, refreshed: dict[str, dict]) -> dict[str, dict]:
    """Force the retry to honor the bounded name-host refresh and its permanent skips."""
    overrides: dict[str, dict] = {}
    for candidate in _failed_name_candidates(item):
        host = _candidate_host(candidate)
        if not host:
            continue
        overrides[host] = refreshed.get(host) or {
            "resolved": False,
            "failure_kind": "resolution",
            "failure_class": "permanent",
        }
    return overrides


def _second_chance_failure_kind_counts(
    state: dict[str, dict],
    retry_orgs: list[str],
    refreshed_name_hosts: dict[str, dict[str, dict]] | None = None,
) -> dict[str, int]:
    counts = {kind: 0 for kind in sorted(TRANSIENT_RETRY_FAILURE_KINDS)}
    for org in retry_orgs:
        for candidate in _second_chance_retry_candidates(state[org], (refreshed_name_hosts or {}).get(org) or {}):
            kind = _transient_retry_failure_kind(candidate)
            if kind in counts:
                counts[kind] += 1
    return counts


def _discovery_published(discovery: dict, *, gate: str) -> bool:
    """Return true only when the retry produced publishable website evidence."""
    containers = [discovery.get("website") or {}]
    if gate == "g4":
        containers.append(discovery.get("website_g4") or {})
    return any((container.get("evidence") or {}).get("status") == "available" for container in containers)


def _name_postcode_audit_rows(discovery: dict) -> list[dict[str, Any]]:
    rows = []
    for candidate in discovery.get("candidates") or []:
        if not candidate.get("would_publish_name_postcode"):
            continue
        rows.append({
            "organisation_number": discovery.get("organisation_number"),
            "domain": candidate.get("domain"),
            "source": candidate.get("source"),
            "evidence_span": (candidate.get("g4") or {}).get("evidence_span", ""),
        })
    return rows


def _registry_floor_audit_rows(discovery: dict) -> list[dict[str, Any]]:
    rows = []
    for candidate in discovery.get("candidates") or []:
        if not candidate.get("would_publish_registry_floor"):
            continue
        floor = (candidate.get("g4") or {}).get("g4_signals", {}).get("registry_declared_floor", {})
        rows.append({
            "organisation_number": discovery.get("organisation_number"),
            "name": discovery.get("name"),
            "declared_url": floor.get("declared_url") or candidate.get("requested_url"),
            "final_url": candidate.get("final_url"),
            "rule_evidence": (candidate.get("g4") or {}).get("evidence_span", ""),
            "page_title": candidate.get("page_title"),
        })
    return rows


def _related_demoted_audit_rows(discovery: dict) -> list[dict[str, Any]]:
    """Record exact name-derived pages that the related-entity gate demoted."""
    rows: list[dict[str, Any]] = []
    target_org = "".join(char for char in str(discovery.get("organisation_number") or "") if char.isdigit())
    profile = {"name": discovery.get("name")}
    for candidate in discovery.get("candidates") or []:
        if not isinstance(candidate, dict) or candidate.get("source") != "name_derived_no":
            continue
        identity = candidate.get("identity") or {}
        first_party = candidate.get("first_party") or {}
        g4 = candidate.get("g4") or {}
        page_numbers = {
            "".join(char for char in str(value) if char.isdigit())
            for value in identity.get("page_organisation_numbers") or []
            if "".join(char for char in str(value) if char.isdigit())
        }
        identity_exact = str(identity.get("status") or "") == "exact"
        slug_profile = profile if profile.get("name") else {"name": " ".join(identity.get("legal_name_tokens") or [])}
        domain_match = _name_postcode_domain_matches_legal_name(slug_profile, str(candidate.get("domain") or ""))
        if not identity_exact or not domain_match or identity.get("contradicted") or (page_numbers - {target_org}):
            continue
        related = (
            first_party.get("status") == "related_entity"
            or g4.get("status") == "related_entity"
            or bool((g4.get("related_only") or {}).get("related_only"))
        )
        if not related:
            continue
        rows.append({
            "organisation_number": discovery.get("organisation_number"),
            "domain": candidate.get("domain"),
            "group_or_brand_tokens": list(identity.get("group_or_brand_tokens") or []),
            "evidence_span": g4.get("evidence_span") or "",
        })
    return rows


def _merge_discovery_metrics(target: dict[str, Any], discovery: dict[str, Any]) -> None:
    """Aggregate engine-level fetch/enrichment counters for the run report."""
    metrics = discovery.get("metrics") or {}
    for key in ("name_derived_homepage_only", "enrichment_attempted", "enrichment_failed", *SEED_RUN_COUNTER_KEYS):
        target[key] = int(target.get(key) or 0) + int(metrics.get(key) or 0)
    demotion_totals = target.setdefault("failed_to_not_available_by_reason", Counter())
    for reason, count in (metrics.get("failed_to_not_available_by_reason") or {}).items():
        demotion_totals[str(reason)] += int(count or 0)
    request_totals = target.setdefault("requests_by_source", Counter())
    candidate_totals = target.setdefault("candidate_counts_by_source", Counter())
    for source, value in (metrics.get("requests_by_source") or {}).items():
        request_totals[str(source)] += int(value or 0)
    for source, value in (metrics.get("candidate_counts_by_source") or {}).items():
        candidate_totals[str(source)] += int(value or 0)


def _read_search_fill_cache(path: Path) -> dict[str, dict]:
    if not path.exists():
        return {}
    rows: dict[str, dict] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if row.get("organisation_number"):
            rows[str(row["organisation_number"])] = row
    return rows


def _write_search_fill_cache(path: Path, rows: dict[str, dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text("".join(json.dumps(rows[key], ensure_ascii=False, separators=(",", ":")) + "\n" for key in sorted(rows)), encoding="utf-8")
    os.replace(temporary, path)


def _directory_search_result(url: str) -> bool:
    domain = registered_domain(url)
    return domain in {"proff.no", "1881.no", "gulesider.no", "purehelp.no", "brreg.no", "facebook.com", "linkedin.com"}


def run_search_fill(
    profile: dict,
    *,
    provider: SerperSearchProvider,
    cached_row: dict | None = None,
    search_cache_row: dict | None = None,
    timeout: float = 30.0,
    request_policy: HostRequestPolicy | None = None,
) -> tuple[dict | None, dict]:
    """Search one cache miss and route at most three results through G4."""
    name = str(profile.get("name") or "").strip()
    municipality = str(profile.get("municipality") or "").strip()
    query = f'"{name}" {municipality}'.strip()
    operation = {"requests": 0, "bytes": 0, "latencies_ms": [], "third_party_cost_usd": 0.0, "search_queries": 0, "query": query}
    if search_cache_row is not None:
        results = search_cache_row.get("results") or []
    else:
        try:
            results, provider_operation = provider.search(query, country="no", language="no", count=3, timeout=timeout)
            operation.update({"bytes": int(provider_operation.get("bytes") or 0), "latencies_ms": [int(provider_operation.get("latency_ms") or 0)], "search_queries": 1, "third_party_cost_usd": 0.001, "provider": "serper"})
        except ProviderError as exc:
            operation.update({"search_queries": 1, "third_party_cost_usd": 0.001, "provider": "serper", "error": type(exc).__name__})
            return None, operation
    operation["raw_results"] = results
    for result in results[:3]:
        url = str(result.get("url") or "")
        if not url or _directory_search_result(url):
            continue
        evidence, metrics = fetch_website(url, timeout=timeout, request_policy=request_policy, max_secondary_pages=2)
        operation["requests"] += int(metrics.get("requests") or 0)
        operation["bytes"] += int(metrics.get("bytes") or 0)
        operation["latencies_ms"].extend(metrics.get("latencies_ms") or [])
        gated = apply_website_identity_gate(profile, evidence)["website"]
        g4 = assess_g4_ownership(profile, gated, candidate_source="search_fill")
        if g4.get("publishable"):
            return {"evidence": gated, "identity_gate": gated.get("value", {}).get("identity_assessment"), "first_party_gate": g4}, operation
    return None, operation


_SEARCH_DIAGNOSTIC_VETO_KEYS = (
    "blocked_host",
    "directory_marker",
    "listing_path_marker",
    "third_party_marker",
    "contradicted",
    "group_related_only",
    "related_only",
    "parking_marker",
    "delegated_contact",
    "sports_name_only",
    "three_or_more_org_numbers",
    "branch_site",
    "housing_coop_marker",
    "managed_entity",
)


def _search_candidate_diagnostic(
    profile: dict,
    query: str,
    candidate: dict,
    *,
    fetch_status: str = "not_fetched",
    website: dict | None = None,
    g4: dict | None = None,
    published: bool = False,
    reason: str | None = None,
) -> dict[str, Any]:
    """Return replay/audit-safe search diagnostics without page secrets or keys."""
    website = website or {}
    g4 = g4 or {}
    value = website.get("value") or {}
    identity = value.get("identity_assessment") or {}
    base_signals = g4.get("signals") or {}
    g4_signals = g4.get("g4_signals") or {}
    vetoes = {
        key: bool(g4_signals.get(key) if key in g4_signals else base_signals.get(key))
        for key in _SEARCH_DIAGNOSTIC_VETO_KEYS
        if key in g4_signals or key in base_signals
    }
    reasons = [str(item) for item in (g4.get("reasons") or candidate.get("reasons") or []) if item]
    if reason:
        reasons.insert(0, reason)
    final_url = str(value.get("final_url") or website.get("source_url") or candidate.get("matched_url") or candidate.get("url") or "")
    domain = str(candidate.get("registered_domain") or registered_domain(final_url) or "")
    return {
        "organisation_number": str(profile.get("organisation_number") or ""),
        "query": query,
        "candidate_url": str(candidate.get("matched_url") or candidate.get("url") or final_url),
        "registered_domain": domain,
        "rank": candidate.get("rank"),
        "search_score": float(candidate.get("score") or 0.0),
        "fetch_status": fetch_status,
        "verified": fetch_status == "available",
        "identity_score": float(identity.get("score")) if identity.get("score") is not None else None,
        "g4_signals": {
            "name_tokens": g4_signals.get("legal_name_all_tokens"),
            "registered_postcode": g4_signals.get("registered_postcode"),
            "street_address": g4_signals.get("registered_street_and_postcode"),
            "org_number_evidence": bool(
                g4_signals.get("exact_org_number")
                or base_signals.get("legal_org_number_match")
                or base_signals.get("structured_organisation_number_match")
            ),
            "vetoes": vetoes,
        },
        "rule_applied": g4.get("rule"),
        "published": bool(published),
        "reason": reasons[0] if reasons else ("published" if published else "not assessed"),
        "reasons": reasons,
    }


def run_optional_search_for_profile(
    profile: dict,
    *,
    pool: OptionalSearchPool,
    timeout: float = 15.0,
    request_policy: HostRequestPolicy | None = None,
    deadline: float | None = None,
    search_cache_row: dict | None = None,
) -> tuple[dict | None, dict]:
    """Search only for a missing site and pass no more than three URLs through the gates."""
    name = str(profile.get("name") or "").strip()
    org = str(profile.get("organisation_number") or "").strip()
    municipality = str(profile.get("municipality") or "").strip()
    suffixes = {"AS", "ASA", "ANS", "DA", "ENK", "KS", "NUF", "SA"}
    name_without_suffix = " ".join(item for item in name.split() if item.upper() not in suffixes).strip()
    queries = [f'"{name}" {org}'.strip(), f'"{name_without_suffix}" {municipality}'.strip()]
    operation: dict[str, Any] = {
        "requests": 0,
        "search_queries": 0,
        "provider_attempts": 0,
        "candidates": 0,
        "verified": 0,
        "published": 0,
        "bytes": 0,
        "latencies_ms": [],
        "third_party_cost_usd": 0.0,
        "queries": [],
        "candidate_diagnostics": [],
        "cache_replays": 0,
    }
    crawled = 0
    cached_queries = {
        str(item.get("query")): item.get("results") or []
        for item in (search_cache_row or {}).get("queries") or []
        if isinstance(item, dict) and item.get("query")
    }
    published_result: dict | None = None
    for query_index, query in enumerate(queries):
        if not query or deadline is not None and time.monotonic() >= deadline:
            break
        if query in cached_queries:
            results = cached_queries[query]
            search_operation = {
                "search_queries": 0,
                "provider_attempts": 0,
                "bytes": 0,
                "latency_ms": 0,
                "cost_estimate_usd": 0.0,
                "provider": "cache",
                "cache_replay": True,
            }
            operation["cache_replays"] += 1
        else:
            remaining = None if deadline is None else max(0.1, deadline - time.monotonic())
            if remaining is not None and remaining <= 0:
                break
            results, search_operation = pool.search(query, timeout=min(timeout, remaining) if remaining is not None else timeout, count=3)
        if search_operation.get("error") and not search_operation.get("cache_replay"):
            # Keep provider/budget failures in the per-company report without
            # ever serialising adapter exceptions or credentials.  A later
            # query may still recover, so the terminal error is assigned only
            # after both nominations have been attempted below.
            operation.setdefault("provider_errors", []).append({
                "query": query,
                "error": str(search_operation.get("error")),
            })
        operation["requests"] += int(search_operation.get("provider_attempts") or 0)
        operation["search_queries"] += int(search_operation.get("search_queries") or 0)
        operation["provider_attempts"] += int(search_operation.get("provider_attempts") or 0)
        operation["bytes"] += int(search_operation.get("bytes") or 0)
        if search_operation.get("latency_ms"):
            operation["latencies_ms"].append(int(search_operation["latency_ms"]))
        operation["third_party_cost_usd"] += float(search_operation.get("cost_estimate_usd") or 0.0)
        safe_results = [
            {
                "url": str(item.get("url") or ""),
                "title": str(item.get("title") or ""),
                "snippet": str(item.get("snippet") or ""),
                "position": item.get("position") or item.get("rank"),
                "provider": str(item.get("provider") or search_operation.get("provider") or ""),
                "query": query,
            }
            for item in results
            if isinstance(item, dict) and item.get("url")
        ]
        operation["queries"].append({"query": query, "query_index": query_index, "provider": search_operation.get("provider"), "error": search_operation.get("error"), "cache_replay": bool(search_operation.get("cache_replay")), "results": safe_results})
        chosen = choose_search_candidates(profile, results, limit=max(0, 3 - crawled))
        accepted = chosen.get("selected") or []
        operation["candidates"] += len(accepted)
        selected_keys = {(str(item.get("matched_url") or item.get("url") or ""), str(item.get("registered_domain") or "")) for item in accepted}
        for candidate in chosen.get("candidates") or []:
            key = (str(candidate.get("matched_url") or candidate.get("url") or ""), str(candidate.get("registered_domain") or ""))
            if key not in selected_keys:
                operation["candidate_diagnostics"].append(
                    _search_candidate_diagnostic(profile, query, candidate, reason=(candidate.get("reasons") or ["not selected for crawl"])[0])
                )
        for candidate in accepted:
            if crawled >= 3:
                operation["candidate_diagnostics"].append(_search_candidate_diagnostic(profile, query, candidate, reason="candidate fetch cap reached"))
                break
            crawled += 1
            url = str(candidate.get("crawl_url") or candidate.get("matched_url") or candidate.get("url") or "")
            if not url:
                operation["candidate_diagnostics"].append(_search_candidate_diagnostic(profile, query, candidate, reason="candidate URL missing"))
                continue
            if deadline is not None and time.monotonic() >= deadline:
                operation["candidate_diagnostics"].append(_search_candidate_diagnostic(profile, query, candidate, reason="search wall cap exhausted"))
                break
            remaining = None if deadline is None else max(0.1, deadline - time.monotonic())
            fetch_timeout = min(timeout, remaining) if remaining is not None else timeout
            evidence_record, metrics = fetch_website(
                url,
                timeout=fetch_timeout,
                request_policy=request_policy,
                # Search candidates are nominations.  The live homepage is
                # sufficient for the identity gate and keeps each bounded
                # search fetch inside the phase wall cap; discovery owns the
                # richer same-domain crawl.
                max_secondary_pages=0,
                max_total_seconds=min(8.0, remaining) if remaining is not None else 8.0,
            )
            operation["requests"] += int(metrics.get("requests") or 0)
            operation["bytes"] += int(metrics.get("bytes") or 0)
            operation["latencies_ms"].extend(metrics.get("latencies_ms") or [])
            gated = apply_website_identity_gate(profile, evidence_record)["website"]
            if gated.get("status") == "available":
                operation["verified"] += 1
            g4 = assess_g4_ownership(profile, gated, candidate_source="search_fill")
            diagnostic = _search_candidate_diagnostic(profile, query, candidate, fetch_status=str(gated.get("status") or "unknown"), website=gated, g4=g4, published=bool(g4.get("publishable")))
            operation["candidate_diagnostics"].append(diagnostic)
            if g4.get("publishable"):
                operation["published"] += 1
                published_result = {"evidence": gated, "identity_gate": (gated.get("value") or {}).get("identity_assessment"), "first_party_gate": g4}
                for remaining_candidate in accepted[accepted.index(candidate) + 1 :]:
                    operation["candidate_diagnostics"].append(_search_candidate_diagnostic(profile, query, remaining_candidate, reason="search stopped after publication"))
                break
        if published_result is not None:
            break
        if operation["published"] or query_index == 1:
            break
    operation["cache_row"] = {"organisation_number": org, "queries": operation["queries"], "candidate_diagnostics": operation["candidate_diagnostics"]}
    if published_result is None and operation.get("provider_errors"):
        operation["error"] = str(operation["provider_errors"][-1]["error"])
    return published_result, operation


def run_optional_search_batch(
    profiles: list[dict],
    *,
    pool: OptionalSearchPool,
    workers: int = 6,
    timeout: float = 15.0,
    request_policy: HostRequestPolicy | None = None,
    deadline: float | None = None,
    search_cache_rows: Mapping[str, dict] | None = None,
) -> list[tuple[str, dict | None, dict]]:
    """Run independent search fills concurrently and return them in input order.

    Search workers never mutate the shared profiles.  The caller applies the
    returned website evidence in this stable order, so completion timing cannot
    alter the primary envelope or the diagnostics ordering.
    """
    if not profiles:
        return []
    worker_count = max(1, int(workers))
    # If less than two request windows remain, keep one worker.  A provider
    # adapter that does not honor the timeout must not multiply a nearly
    # exhausted wall cap with several in-flight calls; subsequent profiles
    # will observe the deadline and fail open without another provider call.
    if deadline is not None and max(0.0, deadline - time.monotonic()) < 0.5:
        worker_count = 1
    cache_rows = search_cache_rows or {}

    def work(profile: dict) -> tuple[str, dict | None, dict]:
        org = str(profile.get("organisation_number") or "")
        if deadline is not None and time.monotonic() >= deadline:
            return org, None, {
                "organisation_number": org,
                "error": "search_wall_cap_exhausted",
                "requests": 0,
                "search_queries": 0,
                "provider_attempts": 0,
                "candidates": 0,
                "verified": 0,
                "published": 0,
                "candidate_diagnostics": [],
            }
        try:
            result, operation = run_optional_search_for_profile(
                profile,
                pool=pool,
                timeout=timeout,
                request_policy=request_policy,
                deadline=deadline,
                search_cache_row=cache_rows.get(org),
            )
            operation.setdefault("organisation_number", org)
            return org, result, operation
        except Exception as exc:  # noqa: BLE001 - optional search must fail open
            return org, None, {
                "organisation_number": org,
                "error": type(exc).__name__,
                "requests": 0,
                "search_queries": 0,
                "provider_attempts": 0,
                "candidates": 0,
                "verified": 0,
                "published": 0,
                "candidate_diagnostics": [],
            }

    results: dict[int, tuple[str, dict | None, dict]] = {}
    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        futures = {executor.submit(work, profile): index for index, profile in enumerate(profiles)}
        for future in as_completed(futures):
            index = futures[future]
            try:
                results[index] = future.result()
            except Exception as exc:  # pragma: no cover - defensive future boundary
                org = str(profiles[index].get("organisation_number") or "")
                results[index] = (
                    org,
                    None,
                    {
                        "organisation_number": org,
                        "error": type(exc).__name__,
                        "requests": 0,
                        "search_queries": 0,
                        "provider_attempts": 0,
                        "candidates": 0,
                        "verified": 0,
                        "published": 0,
                        "candidate_diagnostics": [],
                    },
                )
    return [results[index] for index in range(len(profiles))]


def write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        for row in rows:
            _write_jsonl_row(handle, row)
    os.replace(temporary, path)


def _write_jsonl_row(handle: Any, row: dict[str, Any]) -> None:
    """Write one deterministic JSONL row without retaining a batch list."""
    # Escape U+2028/U+2029 as well as ordinary non-ASCII so a JSON string can
    # never be split by text tools treating line separators as JSONL boundaries.
    handle.write(json.dumps(row, ensure_ascii=True, separators=(",", ":")) + "\n")


def full_envelope_path(path: Path) -> Path:
    suffix = path.suffix or ".jsonl"
    return path.with_name(f"{path.stem}.full{suffix}")


def write_envelope_outputs(
    path: Path,
    envelopes: list[dict],
    shape: str,
    *,
    primary_families: bool | None = None,
    primary_quotes: bool | None = None,
) -> Path | None:
    """Write the selected public shape and, in starter mode, its rich sidecar."""
    if shape == "full":
        write_jsonl(path, envelopes)
        return None
    if shape == "hybrid":
        # Hybrid is deliberately a single additive primary file.  It carries
        # the rich checker blocks and the atomic contract, so emitting a
        # second sidecar would make it too easy to submit the wrong shape.
        write_jsonl(path, [to_hybrid_envelope(envelope) for envelope in envelopes])
        return None
    sidecar = full_envelope_path(path)
    write_jsonl(sidecar, envelopes)
    if primary_families is None:
        primary_families = resolve_primary_families_enabled()
    if primary_quotes is None:
        primary_quotes = resolve_primary_quotes_enabled()
    write_jsonl(
        path,
        [
            to_starter_envelope(
                envelope,
                primary_families=primary_families,
                primary_quotes=primary_quotes,
            )
            for envelope in envelopes
        ],
    )
    return sidecar


def _stream_validation_add(summary: dict[str, Any], envelope: dict[str, Any]) -> None:
    """Accumulate validator results while retaining only errors and counters."""
    single = validate_envelopes([envelope], 1)
    summary["count"] += 1
    if not (envelope.get("profile") or {}).get("input_error"):
        summary["organisation_numbers"].add(envelope.get("organisation_number"))
    summary["all_entity_states_terminal"] &= single["checks"]["all_entity_states_terminal"]
    summary["all_module_states_terminal"] &= single["checks"]["all_module_states_terminal"]
    summary["contract_blocks_valid"] &= single["checks"]["contract_blocks_valid"]
    summary["invalid_states"].extend(single.get("invalid_states") or [])
    summary["contract_errors"].extend(single.get("contract_errors") or [])


def _stream_validation_finish(summary: dict[str, Any], expected_count: int) -> dict[str, Any]:
    exact_count = summary["count"] == expected_count
    unique = len(summary["organisation_numbers"]) == summary["count"] - summary["input_errors"]
    checks = {
        "exact_expected_count": exact_count,
        "unique_organisation_numbers": unique,
        "all_entity_states_terminal": bool(summary["all_entity_states_terminal"]),
        "all_module_states_terminal": bool(summary["all_module_states_terminal"]),
        "zero_silent_drops": exact_count and unique,
        "contract_blocks_valid": bool(summary["contract_blocks_valid"]),
    }
    return {
        "passed": all(checks.values()),
        "checks": checks,
        "invalid_states": summary["invalid_states"],
        "contract_errors": summary["contract_errors"],
        "empty_available_guard_rows": int(summary["empty_available_guard_rows"]),
    }


def stream_output_snapshot(
    profiles_output: Path,
    output: Path,
    organisation_inputs: list[dict],
    state: Mapping[str, dict],
    profiles_by_org: Mapping[str, dict],
    requested_modules: list[str],
    *,
    shape: str,
    run_id: str,
    started_at: str,
    completed_at: str,
    changes_by_org: Mapping[str, list[dict]] | None = None,
    release_profiles: bool = False,
    empty_available_guard_counts: dict[str, int] | None = None,
) -> tuple[Path | None, dict[str, Any], int]:
    """Write profiles, envelopes, and the starter sidecar one row at a time.

    The old checkpoint path materialized three full lists at once.  This keeps
    only the current profile/envelope and compact validation errors in memory;
    callers may release each profile after the final write.
    """
    profiles_output.parent.mkdir(parents=True, exist_ok=True)
    output.parent.mkdir(parents=True, exist_ok=True)
    profile_temp = profiles_output.with_suffix(profiles_output.suffix + ".tmp")
    output_temp = output.with_suffix(output.suffix + ".tmp")
    sidecar = full_envelope_path(output) if shape == "starter" else None
    sidecar_temp = sidecar.with_suffix(sidecar.suffix + ".tmp") if sidecar else None
    primary_families = resolve_primary_families_enabled() if shape == "starter" else None
    primary_quotes = resolve_primary_quotes_enabled() if shape == "starter" else None
    summary: dict[str, Any] = {
        "count": 0,
        "input_errors": 0,
        "organisation_numbers": set(),
        "all_entity_states_terminal": True,
        "all_module_states_terminal": True,
        "contract_blocks_valid": True,
        "invalid_states": [],
        "contract_errors": [],
        "empty_available_guard_rows": 0,
    }
    try:
        with profile_temp.open("w", encoding="utf-8") as profile_handle, output_temp.open("w", encoding="utf-8") as output_handle:
            sidecar_handle = sidecar_temp.open("w", encoding="utf-8") if sidecar_temp else None
            try:
                for row in organisation_inputs:
                    if row.get("input_error"):
                        profile = _input_error_profile(row, requested_modules)
                        summary["input_errors"] += 1
                    else:
                        org = str(row["organisation_number"])
                        profile = state.get(org) or _run_incomplete_profile(profiles_by_org.get(org) or {"organisation_number": org}, requested_modules)
                    corrected = apply_empty_available_guard(profile)
                    summary["empty_available_guard_rows"] += corrected
                    if empty_available_guard_counts is not None:
                        empty_available_guard_counts["rows_rewritten"] = int(empty_available_guard_counts.get("rows_rewritten") or 0) + corrected
                    _write_jsonl_row(profile_handle, profile)
                    envelope_changes = (changes_by_org or {}).get(str(row.get("organisation_number") or ""), [])
                    envelope = terminal_envelope(
                        profile,
                        run_id=run_id,
                        modules=requested_modules,
                        started_at=started_at,
                        completed_at=completed_at,
                        changes=envelope_changes,
                    )
                    envelope["changes"] = envelope_changes
                    _stream_validation_add(summary, envelope)
                    if shape == "full":
                        published = envelope
                    elif shape == "hybrid":
                        published = to_hybrid_envelope(envelope)
                    else:
                        if sidecar_handle is None:
                            raise RuntimeError("starter sidecar handle was not opened")
                        _write_jsonl_row(sidecar_handle, envelope)
                        published = to_starter_envelope(envelope, primary_families=primary_families, primary_quotes=primary_quotes)
                    projected_corrected = apply_empty_available_guard(published)
                    summary["empty_available_guard_rows"] += projected_corrected
                    if empty_available_guard_counts is not None:
                        empty_available_guard_counts["rows_rewritten"] = int(empty_available_guard_counts.get("rows_rewritten") or 0) + projected_corrected
                    _write_jsonl_row(output_handle, published)
                    if release_profiles:
                        profile.clear()
                    envelope.clear()
            finally:
                if sidecar_handle is not None:
                    sidecar_handle.close()
        os.replace(profile_temp, profiles_output)
        os.replace(output_temp, output)
        if sidecar_temp is not None and sidecar is not None:
            os.replace(sidecar_temp, sidecar)
    except Exception:
        for temporary in (profile_temp, output_temp, sidecar_temp):
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        raise
    return sidecar, _stream_validation_finish(summary, len(organisation_inputs)), summary["count"]


def _fresh_nav_index(path: str | None) -> tuple[dict[str, dict], dict | None]:
    """Load a complete NAV snapshot and expose freshness at both thresholds."""
    if not path:
        return {}, None
    index_path = Path(path)
    meta_path = index_path.with_suffix(index_path.suffix + ".meta.json")
    if not index_path.exists() or not meta_path.exists():
        return {}, None
    try:
        metadata = json.loads(meta_path.read_text(encoding="utf-8"))
        built_at = datetime.fromisoformat(str(metadata.get("built_at", "")).replace("Z", "+00:00"))
        if built_at.tzinfo is None:
            built_at = built_at.replace(tzinfo=timezone.utc)
    except (OSError, ValueError, json.JSONDecodeError, TypeError):
        return {}, None
    age_seconds = (datetime.now(timezone.utc) - built_at).total_seconds()
    if not metadata.get("complete") or age_seconds < 0:
        return {}, metadata
    metadata = {
        **metadata,
        "age_days": round(max(0.0, age_seconds) / 86400, 3),
        "freshness_warning": age_seconds > 7 * 86400,
        "stale": age_seconds > 14 * 86400,
    }
    index = load_index(index_path)
    index["_meta"] = metadata
    return index, metadata


def _nav_slice(index: dict[str, dict], organisation_number: str) -> dict[str, dict]:
    row = index.get(str(organisation_number)) or {}
    metadata = index.get("_meta") or {}
    return {str(organisation_number): row, "_meta": metadata} if row or metadata else {}


def _attach_nav_evidence(profile: dict, nav_index: dict[str, dict], nav_metadata: dict | None, *, client: NavFeedClient | None = None) -> dict:
    """Attach NAV evidence only after each indexed ad is live-verified."""
    if not nav_metadata or not nav_index:
        return {}
    result = collect_nav_jobs(
        profile,
        now=datetime.now(timezone.utc),
        context={
            "index": nav_index,
            "index_meta": nav_metadata,
            "index_complete": True,
            "client": client,
            "max_ads": MAX_LIVE_ADS_PER_COMPANY,
        },
    )
    ads = result.get("ads") or []
    built_at = nav_metadata.get("built_at")
    live_hashes = sorted(str(ad.get("live_content_sha256")) for ad in ads if ad.get("live_content_sha256"))
    proof_ad = next((ad for ad in ads if ad.get("quote") and ad.get("archive_path") and ad.get("content_sha256")), None)
    content_hash = (
        str(proof_ad.get("content_sha256"))
        if proof_ad
        else live_hashes[0]
        if len(live_hashes) == 1
        else hashlib.sha256(json.dumps(live_hashes, separators=(",", ":")).encode()).hexdigest()
        if live_hashes
        else None
    )
    retrieved_at = max((str(ad.get("live_retrieved_at")) for ad in ads if ad.get("live_retrieved_at")), default=utc_now())
    value = {
        "ads": ads,
        "checked": result.get("status") in {"available", "not_available"},
        "index_built_at": built_at,
        "feed_source_url": FEED_SOURCE_URL,
        "live_verified": bool(ads) and all(ad.get("live_verified") for ad in ads),
        "live_retrieved_at": retrieved_at if ads else None,
        "stale": bool(nav_metadata.get("stale")),
        "live_verification_failures": int((result.get("operations") or {}).get("live_verification_failures") or 0),
        "live_rejection_reasons": dict((result.get("operations") or {}).get("live_rejection_reasons") or {}),
    }
    nav_record = evidence(
        "nav_jobs",
        result.get("status", "not_checked"),
        "nav_public_feed_index",
        str(proof_ad.get("link") or proof_ad.get("source_url") or FEED_SOURCE_URL) if proof_ad else FEED_SOURCE_URL,
        value=value,
        note=result.get("note"),
        retrieved_at=retrieved_at,
        content_sha256=content_hash,
    )
    if proof_ad:
        nav_record.update({"quote": proof_ad["quote"], "archive_path": proof_ad["archive_path"]})
    profile.setdefault("evidence", {})["nav_jobs"] = nav_record
    if result.get("status") == "available" and ads:
        profile.setdefault("claims", {})["nav_jobs"] = value
    return result.get("operations") or {}


def _terminal_website_evidence(profile: dict, *, status: str, note: str, source_url: str = "") -> dict:
    safe_status = status if status in {"not_found", "not_fetched", "failed", "blocked", "source_error"} else "failed"
    return evidence("website", safe_status, "company_site", source_url or str(profile.get("website") or ""), note=note)


def _discovery_evidence(profile: dict, discovery: dict, *, gate: str) -> tuple[dict, dict]:
    """Translate cache-shaped discovery output into the batch evidence contract."""
    states = discovery.get("states") or {}
    selected = None
    if gate == "g4" and states.get("official_website_g4") == "available":
        selected = ((discovery.get("website_g4") or {}).get("evidence") or {})
    if not selected and states.get("official_website") == "available":
        selected = ((discovery.get("website") or {}).get("evidence") or {})
    if selected:
        return selected, {"state": "available", "candidate_count": len(discovery.get("candidates") or [])}
    state = states.get("official_website_g4") if gate == "g4" else states.get("official_website")
    state = state or "not_available"
    candidates = discovery.get("candidates") or []
    demotion_reason = None
    if state == "failed" and not discovery.get("error") and not discovery.get("module_timeout") and not discovery.get("budget_exhausted"):
        demotion_reason = _failed_to_not_available_reason(candidates)
        if demotion_reason:
            state = "not_available"
    source_url = str(next((item.get("requested_url") for item in candidates if item.get("block_reason") and item.get("requested_url")), next((item.get("requested_url") for item in candidates if item.get("requested_url")), profile.get("website") or "")))
    status = {"not_available": "not_found", "not_checked": "not_fetched", "ambiguous": "not_found", "blocked": "blocked", "failed": "failed"}.get(state, "not_found")
    driver_note = next((str(item.get("block_reason")) for item in candidates if item.get("block_reason")), "")
    if state == "blocked" and driver_note:
        if "robot" in driver_note.casefold():
            parsed = urllib.parse.urlparse(source_url)
            policy_url = urllib.parse.urlunparse((parsed.scheme, parsed.netloc, "/robots.txt", "", "", "")) if parsed.netloc else source_url
            driver_note = f"{driver_note}; robots URL: {policy_url}"
        elif "policy" not in driver_note.casefold() or "url" not in driver_note.casefold():
            driver_note = f"{driver_note}; policy URL: https://builderr.ai/docs/signalpost-evaluation-harness.md"
    note = "run budget exhausted" if discovery.get("budget_exhausted") else driver_note if state == "blocked" and driver_note else f"live discovery state={state}; no publishable official website"
    if demotion_reason:
        note += f"; failed candidate demoted to not_available ({demotion_reason})"
    if state == "ambiguous":
        note += "; candidate carried entity evidence but did not pass the first-party gate"
    return _terminal_website_evidence(profile, status=status, note=note, source_url=source_url), {
        "state": state,
        "candidate_count": len(candidates),
        **({"failed_to_not_available_reason": demotion_reason} if demotion_reason else {}),
    }


def _run_discovery_bounded(
    profile: dict,
    *,
    gate: str,
    timeout: float,
    run_deadline: float | None,
    request_policy: HostRequestPolicy,
    nav_index: dict[str, dict],
    executor: ProcessPoolExecutor | None = None,
    resolution_overrides: dict[str, dict] | None = None,
    allow_name_postcode: bool = True,
    allow_registry_floor: bool = True,
    include_name_variants: bool = False,
    allowed_sources: frozenset[str] | None = None,
) -> tuple[dict, dict]:
    """Contain one company without making a slow host hold up the batch."""
    # The batch profile moves the registry row into evidence; discovery needs the registry
    # address, phone and e-mail (gates and the registry-e-mail candidate) on the record itself.
    if not profile.get("raw"):
        profile = {**profile, "raw": ((profile.get("evidence") or {}).get("registry") or {}).get("value") or {}}
    budget = timeout
    if run_deadline is not None:
        budget = min(budget, max(0.01, run_deadline - time.monotonic()))
    started = time.monotonic()
    local_executor = executor is None
    worker_pool = executor or ThreadPoolExecutor(max_workers=1)
    if executor is None:
        future = worker_pool.submit(
            discover_profile,
            profile,
            gate=gate,
            timeout=min(REGISTRY_TIER_TIMEOUT, budget),
            request_policy=request_policy,
            nav_index=nav_index,
            max_seconds=budget,
            resolution_overrides=resolution_overrides,
            allow_name_postcode=allow_name_postcode,
            allow_registry_floor=allow_registry_floor,
            include_name_variants=include_name_variants,
            allowed_sources=allowed_sources,
        )
    else:
        future = worker_pool.submit(_discover_process, profile, gate, min(REGISTRY_TIER_TIMEOUT, budget), nav_index, budget, resolution_overrides, allow_name_postcode, allow_registry_floor, include_name_variants, allowed_sources)
    try:
        # The worker enforces its own budget once it starts; the parent only guards against a hung
        # worker, with a grace period for queueing and process start-up.
        discovery = future.result(timeout=budget + (30.0 if executor is not None else 0.0))
        return discovery, {"timed_out": False, "elapsed_seconds": round(time.monotonic() - started, 3)}
    except TimeoutError:
        return {
            "states": {"official_website": "failed", "official_website_g4": "failed" if gate == "g4" else "not_checked"},
            "candidates": [],
            "module_timeout": True,
        }, {"timed_out": True, "state": "failed", "module_timeout": True, "elapsed_seconds": round(time.monotonic() - started, 3)}
    except Exception as exc:  # a website failure must not erase other modules
        if executor is not None:
            try:
                retry_budget = min(max(0.25, budget), 3.0)
                retry = discover_profile(profile, gate=gate, timeout=min(REGISTRY_TIER_TIMEOUT, retry_budget), request_policy=request_policy, nav_index=nav_index, max_seconds=retry_budget, resolution_overrides=resolution_overrides, allow_name_postcode=allow_name_postcode, allow_registry_floor=allow_registry_floor, include_name_variants=include_name_variants, allowed_sources=allowed_sources)
                return retry, {"timed_out": False, "retried_in_parent": True, "elapsed_seconds": round(time.monotonic() - started, 3)}
            except Exception as retry_exc:  # noqa: BLE001 - convert a dead worker to website failure
                exc = retry_exc
        return {
            "states": {"official_website": "failed", "official_website_g4": "failed" if gate == "g4" else "not_checked"},
            "candidates": [],
            "error": type(exc).__name__,
        }, {"timed_out": False, "state": "failed", "error": type(exc).__name__, "retried_in_parent": executor is not None, "elapsed_seconds": round(time.monotonic() - started, 3)}
    finally:
        if local_executor:
            worker_pool.shutdown(wait=False, cancel_futures=True)


def _discover_process(profile: dict, gate: str, timeout: float, nav_index: dict[str, dict], max_seconds: float | None = None, resolution_overrides: dict[str, dict] | None = None, allow_name_postcode: bool = True, allow_registry_floor: bool = True, include_name_variants: bool = False, allowed_sources: frozenset[str] | None = None) -> dict:
    """Process-pool entry point; each process gets its own bounded host policy."""
    policy = HostRequestPolicy(min_interval=1.0, max_inflight=2)
    return discover_profile(profile, gate=gate, timeout=timeout, request_policy=policy, nav_index=nav_index, max_seconds=max_seconds, resolution_overrides=resolution_overrides, allow_name_postcode=allow_name_postcode, allow_registry_floor=allow_registry_floor, include_name_variants=include_name_variants, allowed_sources=allowed_sources)


def _apply_discovery(profile: dict, discovery: dict, *, gate: str) -> dict:
    website, summary = _discovery_evidence(profile, discovery, gate=gate)
    if website.get("status") == "available":
        website_value = website.setdefault("value", {})
        existing_urls = {str(item.get("url") or "").casefold() for item in website_value.get("social_links") or [] if isinstance(item, dict)}
        for candidate in discovery.get("candidates") or []:
            if not isinstance(candidate, dict):
                continue
            proof = candidate.get("wikidata_proof") if isinstance(candidate.get("wikidata_proof"), dict) else {}
            if not candidate.get("wikidata_social_links") or proof.get("organisation_number") != str(profile.get("organisation_number") or ""):
                continue
            for raw_link in candidate.get("wikidata_social_links") or []:
                normalized = normalize_social_url(str((raw_link or {}).get("url") or "")) if isinstance(raw_link, dict) else None
                if not normalized or normalized["url"].casefold() in existing_urls:
                    continue
                website_value.setdefault("social_links", []).append({
                    "platform": normalized["platform"],
                    "url": normalized["url"],
                    "source": "wikidata",
                    "wikidata_proof": proof,
                })
                existing_urls.add(normalized["url"].casefold())
    profile.setdefault("evidence", {})["website"] = website
    profile_claims = profile.setdefault("claims", {})
    # The website value already lives under evidence.  Keeping the complete
    # page graph a second time in profile.claims made every terminal snapshot
    # retain a large duplicate.  Legacy/cache readers still work because the
    # contract falls back to the website evidence below.
    profile_claims.pop("official_website", None)
    profile_claims.pop("official_website_g4", None)
    profile_claims.update({
        key: value for key, value in (discovery.get("claims") or {}).items()
        if key in {"social_profiles", "contact", "nav_jobs"} and value
    })
    if (discovery.get("website_g4") or {}).get("evidence"):
        profile["evidence"]["website_g4"] = (discovery.get("website_g4") or {}).get("evidence")
    profile["discovery"] = {
        "gate": gate,
        "state": summary["state"],
        "candidate_count": summary["candidate_count"],
        "candidates": discovery.get("candidates") or [],
        "metrics": discovery.get("metrics") or {},
        "source_yield": discovery.get("source_yield") or {},
        "source_yield_detail": discovery.get("source_yield_detail") or {},
    }
    if discovery.get("error") or discovery.get("budget_exhausted"):
        profile.setdefault("errors", []).append({"module": "website", "kind": "budget_exhausted" if discovery.get("budget_exhausted") else discovery.get("error"), "detail": "run budget exhausted" if discovery.get("budget_exhausted") else "discovery worker failed"})
    return profile


def _enrich_and_attach_site_facts(
    profile: dict,
    *,
    request_policy: HostRequestPolicy | None,
    timeout: float,
    total_budget_seconds: float,
    deadline: float | None,
    requested_modules: set[str] | list[str],
) -> tuple[dict, dict, dict]:
    """Fetch and attach bounded site facts for an already-selected website."""
    fact_metrics: dict[str, Any] = {}
    try:
        facts, fact_metrics = enrich_site_facts(
            profile,
            request_policy=request_policy,
            timeout=timeout,
            max_extra_requests=8,
            total_budget_seconds=total_budget_seconds,
            deadline=deadline,
        )
        attach_site_facts(profile, facts)
        extra_errors = (fact_metrics or {}).get("extra_errors") or []
        if extra_errors:
            sources = ", ".join(
                f"{item.get('kind') or 'source'} {item.get('url') or 'unknown URL'}"
                for item in extra_errors
            )
            profile.setdefault("errors", []).append({
                "module": "site_facts",
                "kind": "source_error",
                "detail": f"{len(extra_errors)} bounded site-fact source(s) unavailable: {sources}",
            })
    except Exception as exc:  # noqa: BLE001 - fact extraction cannot erase registry/site output
        profile.setdefault("errors", []).append({"module": "site_facts", "kind": "source_error", "detail": f"{type(exc).__name__}: {exc}"})
        if "website" in requested_modules:
            for field in ("public_activity", "company_brief", "hiring"):
                profile.setdefault("evidence", {}).setdefault(
                    field,
                    evidence(field, "source_error", "company_site", str((profile.get("evidence", {}).get("website") or {}).get("source_url") or "https://builderr.ai/docs/signalpost-evaluation-harness.md"), note=f"site-facts extractor failed: {type(exc).__name__}"),
                )
    return profile, profile.get("run_metrics") or {}, fact_metrics


def _safe_official_modules(profile: dict, modules: set[str], *, include_updates: bool = False) -> tuple[dict[str, dict], list, list[dict]]:
    """Fetch each official module independently so one fault cannot erase a row."""
    records: dict[str, dict] = {}
    metrics: list = []
    errors: list[dict] = []
    for module in sorted(modules):
        try:
            module_records, module_metrics = fetch_official_modules(
                profile["organisation_number"],
                {module},
                include_updates=include_updates and module == "registry_live",
            )
            records.update(module_records)
            metrics.extend(module_metrics)
        except Exception as exc:  # noqa: BLE001 - a module failure is data, not a batch failure
            note = f"{type(exc).__name__}: {exc}"
            records[module] = evidence(module, "source_error", "official_registry", "https://data.brreg.no/enhetsregisteret/api", note=note)
            errors.append({"module": module, "kind": type(exc).__name__, "detail": str(exc)})
        if module not in records:
            note = "official module returned no record"
            records[module] = evidence(module, "source_error", "official_registry", "https://data.brreg.no/enhetsregisteret/api", note=note)
            errors.append({"module": module, "kind": "missing_module_result", "detail": note})
    return records, metrics, errors


def _input_error_profile(row: dict, requested_modules: list[str]) -> dict:
    error = row.get("input_error") or {"kind": "invalid_input"}
    org = str(row.get("organisation_number") or "")
    note = f"input row rejected: {error.get('kind', 'invalid_input')}"
    module_evidence = {
        module: evidence(module, "source_error", "signalpost_batch", "https://builderr.ai/docs/signalpost-evaluation-harness.md", note=note)
        for module in requested_modules
    }
    return {"organisation_number": org, "input_error": error, "evidence": module_evidence, "errors": [{"module": "input", **error}], "claims": {}, "requested_modules": requested_modules, "run_metrics": {}}


def _missing_registry_profile(profile: dict, requested_modules: list[str]) -> dict:
    unavailable_reason = str(profile.get("_registry_unavailable_reason") or "").strip()
    degraded = bool(unavailable_reason)
    note = unavailable_reason or "absent from registry snapshot"
    source = BRREG_ENTITY.format(org=str(profile.get("organisation_number") or "")) if degraded else "https://data.brreg.no/enhetsregisteret/api/enheter/lastned/csv"
    status = "source_error" if degraded else "not_found"
    source_type = "official_registry" if degraded else "official_registry_bulk"
    for module in requested_modules:
        if degraded or module not in profile.setdefault("evidence", {}):
            profile["evidence"][module] = evidence(module, status, source_type, source, note=note, source_row_key=str(profile.get("organisation_number") or ""))
    profile.setdefault("errors", []).append({"module": "registry", "kind": "registry_snapshot_unavailable" if degraded else "absent_from_registry_snapshot", "detail": note})
    return profile


def _contain_company_failure(profile: dict, requested_modules: list[str], exc: BaseException) -> dict:
    note = f"{type(exc).__name__}: {exc}"
    profile.setdefault("errors", []).append({"module": "company", "kind": type(exc).__name__, "detail": str(exc)})
    for module in requested_modules:
        if module not in profile.setdefault("evidence", {}):
            profile["evidence"][module] = evidence(module, "source_error", "signalpost_batch", "https://builderr.ai/docs/signalpost-evaluation-harness.md", note=note)
    profile["run_metrics"] = {"requests": 0, "bytes": 0, "latencies_ms": [], "failure_kind": type(exc).__name__}
    return profile


class RunInterrupted(Exception):
    """Internal control flow for a graceful SIGTERM/SIGINT stop."""


def _run_incomplete_profile(profile: dict, requested_modules: list[str]) -> dict:
    """Build the validator-clean fallback for work not reached by this run."""
    base = {
        "organisation_number": str(profile.get("organisation_number") or ""),
        "name": profile.get("name"),
        "evidence": dict(profile.get("evidence") or {}),
        "claims": {},
        "errors": list(profile.get("errors") or []),
        "requested_modules": list(requested_modules),
    }
    for key in ("raw", "_missing_registry", "evaluation_split", "sample_slice"):
        if key in profile:
            base[key] = profile[key]
    note = "run not finished"
    source_url = "https://builderr.ai/docs/signalpost-evaluation-harness.md"
    for module in requested_modules:
        if module in {"registry", "accounting_obligation"} and module in base["evidence"]:
            continue
        base["evidence"][module] = evidence(module, "not_fetched", "signalpost_batch", source_url, note=note)
    base["errors"].append({"module": "batch", "kind": "run_incomplete", "detail": note})
    base["run_metrics"] = {
        "requests": 0,
        "bytes": 0,
        "latencies_ms": [],
        "failure_kind": "run_incomplete",
    }
    return base


def build_output_snapshot(
    organisation_inputs: list[dict],
    state: dict[str, dict],
    profiles_by_org: dict[str, dict],
    requested_modules: list[str],
    *,
    run_id: str,
    started_at: str,
    completed_at: str,
    changes_by_org: dict[str, list[dict]] | None = None,
    include_envelopes: bool = True,
) -> tuple[list[dict], list[dict], dict]:
    """Build a complete, validator-checked snapshot without doing network work."""
    ordered_profiles: list[dict] = []
    for row in organisation_inputs:
        if row.get("input_error"):
            ordered_profiles.append(_input_error_profile(row, requested_modules))
        else:
            org = str(row["organisation_number"])
            ordered_profiles.append(
                state[org]
                if org in state
                else _run_incomplete_profile(profiles_by_org.get(org) or {"organisation_number": org}, requested_modules)
            )
    envelopes = []
    if include_envelopes:
        envelopes = [
            terminal_envelope(
                profile,
                run_id=run_id,
                modules=requested_modules,
                started_at=started_at,
                completed_at=completed_at,
                changes=(changes_by_org or {}).get(str(profile.get("organisation_number") or ""), []),
            )
            for profile in ordered_profiles
        ]
        for envelope in envelopes:
            envelope["changes"] = (changes_by_org or {}).get(envelope["organisation_number"], [])
    if not include_envelopes:
        return ordered_profiles, envelopes, {"passed": True, "checks": {}, "invalid_states": [], "contract_errors": []}
    return ordered_profiles, envelopes, validate_envelopes(envelopes, len(organisation_inputs))


def previous_profiles_for_batch(previous: list[dict], orgs: list[str]) -> tuple[list[dict], dict[str, int]]:
    """Keep refresh comparisons on the exact current/previous membership intersection."""
    current_orgs = {str(org) for org in orgs}
    previous_orgs = {str(row.get("organisation_number")) for row in previous if row.get("organisation_number")}
    selected = [row for row in previous if str(row.get("organisation_number") or "") in current_orgs]
    return selected, {
        "current": len(current_orgs),
        "previous": len(previous_orgs),
        "intersection": len(current_orgs & previous_orgs),
    }


def resumed_profile_state(prior: list[dict], orgs: list[str], requested_modules: list[str]) -> dict[str, dict]:
    """Resume only complete rows belonging to the current batch."""
    current_orgs = {str(org) for org in orgs}
    return {
        str(item["organisation_number"]): item
        for item in prior
        if str(item.get("organisation_number") or "") in current_orgs
        and profile_complete_for_modules(item, requested_modules)
        and not (
            "website" in requested_modules
            and (item.get("evidence", {}).get("website") or {}).get("status") == "available"
            and not {"company_brief", "public_activity", "hiring"}.issubset(item.get("evidence", {}))
        )
    }


BRREG_BULK_URL = "https://data.brreg.no/enhetsregisteret/api/enheter/lastned/csv"


def ensure_registry_snapshot(path: str) -> dict[str, Any]:
    """Download the public Brreg bulk file with retries and a resumable partial file."""
    target = Path(path)
    if target.exists() and target.stat().st_size > 0:
        return {"mode": "snapshot", "path": str(target), "resumed_bytes": 0, "attempts": 0}
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + ".part")
    read_timeout = max(1.0, float(os.environ.get("SIGNALPOST_REGISTRY_DOWNLOAD_READ_TIMEOUT", "60")))
    total_cap = max(read_timeout, float(os.environ.get("SIGNALPOST_REGISTRY_DOWNLOAD_CAP_SECONDS", "900")))
    started = time.monotonic()
    last_error = "download did not start"
    resumed_bytes = 0
    attempts = 0
    print(f"registry snapshot {target} not found; downloading {BRREG_BULK_URL}", file=sys.stderr)
    for attempt in range(3):
        if time.monotonic() - started >= total_cap:
            last_error = "download total cap exceeded"
            break
        attempts += 1
        offset = temporary.stat().st_size if temporary.exists() else 0
        headers = {"User-Agent": "signalpost-agent/1.0"}
        if offset:
            headers["Range"] = f"bytes={offset}-"
        request = urllib.request.Request(BRREG_BULK_URL, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=read_timeout) as response:  # noqa: S310 - fixed public https URL
                status = int(getattr(response, "status", 200) or 200)
                append = bool(offset and status == 206)
                if append:
                    resumed_bytes = max(resumed_bytes, offset)
                mode = "ab" if append else "wb"
                with temporary.open(mode) as handle:
                    while True:
                        if time.monotonic() - started >= total_cap:
                            raise TimeoutError("registry snapshot download total cap exceeded")
                        chunk = response.read(1 << 20)
                        if not chunk:
                            break
                        handle.write(chunk)
            if temporary.exists() and temporary.stat().st_size > 0:
                temporary.replace(target)
                return {
                    "mode": "snapshot",
                    "path": str(target),
                    "resumed_bytes": resumed_bytes,
                    "attempts": attempts,
                    "elapsed_seconds": round(time.monotonic() - started, 3),
                }
            last_error = "empty registry snapshot response"
        except Exception as exc:  # noqa: BLE001 - fallback is handled by the caller
            last_error = f"{type(exc).__name__}: {exc}"
            if time.monotonic() - started >= total_cap:
                break
            if attempt < 2:
                time.sleep(min(2.0 ** attempt, max(0.0, total_cap - (time.monotonic() - started))))
    return {
        "mode": "unavailable",
        "path": str(target),
        "resumed_bytes": resumed_bytes,
        "attempts": attempts,
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "error": last_error,
        "partial_path": str(temporary) if temporary.exists() else None,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluator-owned Signalpost batch contract")
    budget_default = os.environ.get("SIGNALPOST_RUN_BUDGET_SECONDS")
    defaults = runtime_defaults()
    parser.add_argument("--organisations", default=os.environ.get("SIGNALPOST_ORGANISATIONS"), help="JSON, JSONL, or text organisation-number list (or SIGNALPOST_ORGANISATIONS)")
    parser.add_argument("--bulk", default=os.environ.get("SIGNALPOST_REGISTRY_SNAPSHOT", "data/brreg-enheter.csv"), help="Frozen Brreg entity snapshot (or SIGNALPOST_REGISTRY_SNAPSHOT); downloaded from Brreg open data when the file is absent")
    parser.add_argument("--output", default=os.environ.get("SIGNALPOST_OUTPUT", "out/envelopes.jsonl"), help="Terminal envelope JSONL (or SIGNALPOST_OUTPUT)")
    parser.add_argument("--viewer-output", default=os.environ.get("SIGNALPOST_VIEWER_OUTPUT", "out/viewer.html"), help="Self-contained deterministic HTML viewer (or SIGNALPOST_VIEWER_OUTPUT)")
    parser.add_argument("--profiles-output", default="out/profiles.jsonl")
    parser.add_argument("--report", default="out/run-report.json")
    parser.add_argument("--run-id", default=None, help="Run identifier (default: run-<UTC timestamp>)")
    parser.add_argument("--expected-count", type=int, default=None, help="Optional check of the input line count; the default is whatever the batch file contains")
    parser.add_argument("--workers", type=int, default=defaults["workers"])
    parser.add_argument("--checkpoint-every", type=int, default=25)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--modules", default="registry,accounting_obligation,registry_live,financials,roles,group,locations,website")
    parser.add_argument("--previous-profiles", help="Previous profile JSONL used for material-change detection")
    parser.add_argument("--changes-output", help="JSONL material-change output")
    parser.add_argument("--cache", help="Declared universe cache directory or JSONL.gz")
    parser.add_argument("--cache-timeout", type=float, default=8.0, help="Per-company cache re-verification budget")
    parser.add_argument("--discovery", choices=("off", "g3", "g4"), default="g4", help="Live registry/NAV/name candidate discovery gate")
    parser.add_argument("--envelope-shape", choices=("starter", "full", "hybrid"), default=None, help="Primary envelope shape (default: hybrid; starter is the rollback; SIGNALPOST_ENVELOPE_SHAPE also supported)")
    parser.add_argument("--no-g4-name-postcode", action="store_true", help="Disable the audited name-derived .no plus postcode G4 rule")
    parser.add_argument("--no-g4-registry-floor", action="store_true", help="Disable the registry-declared website floor rule")
    parser.add_argument("--g4-name-variants", action="store_true", help="Opt in to bounded long-tail name-derived domain variants")
    parser.add_argument("--company-timeout", type=float, default=30.0, help="Maximum live discovery time per company")
    parser.add_argument("--second-chance-cap-seconds", type=float, default=90.0, help="Minimum wall cap for the whole second-chance phase; effective cap is max(this value, 10%% of first-phase wall time)")
    parser.add_argument("--run-budget-seconds", type=float, default=None, help="Wall-clock budget for live discovery; zero or negative disables the budget")
    parser.add_argument("--discovery-processes", type=int, default=defaults["discovery_processes"], help="CPU parsing process budget")
    parser.add_argument("--nav-index", help="Complete, fresh NAV employer index JSONL")
    parser.add_argument("--candidate-fagfolkguiden", action="store_true", help="Opt in to Fagfolkguiden JSON-LD sameAs website candidates")
    parser.add_argument("--shard-index", type=int, default=0)
    parser.add_argument("--shard-count", type=int, default=1)
    search_group = parser.add_mutually_exclusive_group()
    search_group.add_argument("--search-fill", dest="search_fill", action="store_true", help="Enable capped candidate-only search (the default)")
    search_group.add_argument("--no-search-fill", dest="search_fill", action="store_false", help="Disable optional candidate-only search")
    parser.set_defaults(search_fill=None)
    parser.add_argument("--search-budget", type=int, default=int(os.environ.get("SIGNALPOST_SEARCH_MAX_QUERIES", "1000")), help="Maximum optional search provider attempts (default: SIGNALPOST_SEARCH_MAX_QUERIES or 1000)")
    parser.add_argument("--search-cache", default="out/search-fill-cache.jsonl", help="Local replay cache for raw search results")
    args = parser.parse_args()
    args.allow_name_postcode = resolve_name_postcode_enabled(args.no_g4_name_postcode)
    args.search_fill = resolve_search_fill_enabled(args.search_fill)
    args.allow_registry_floor = resolve_registry_floor_enabled(args.no_g4_registry_floor)
    try:
        args.envelope_shape = resolve_envelope_shape(args.envelope_shape)
    except ValueError as exc:
        parser.error(str(exc))
    args.include_name_variants = resolve_name_variants_enabled(args.g4_name_variants)
    args.run_budget_seconds, args.run_budget_source = resolve_run_budget(args.run_budget_seconds, budget_default)
    if not args.organisations:
        raise SystemExit("--organisations (or SIGNALPOST_ORGANISATIONS) is required")
    if not args.run_id:
        args.run_id = "run-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    if args.workers < 1 or args.discovery_processes < 1 or args.second_chance_cap_seconds <= 0:
        raise SystemExit("--workers, --discovery-processes, and --second-chance-cap-seconds must be positive")
    if args.nav_index is None:
        shipped_nav = Path("data/nav-employer-index.jsonl")
        args.nav_index = str(shipped_nav) if shipped_nav.exists() else None

    started_at = utc_now()
    organisation_inputs = read_organisation_inputs(args.organisations, tolerant=True)
    if args.shard_count < 1 or args.shard_index < 0 or args.shard_index >= args.shard_count:
        raise SystemExit("--shard-index must be within --shard-count")
    if args.shard_count > 1:
        organisation_inputs = organisation_inputs[args.shard_index::args.shard_count]
    effective_expected_count = len(organisation_inputs) if args.shard_count > 1 or args.expected_count is None else args.expected_count
    orgs = [item["organisation_number"] for item in organisation_inputs if item.get("organisation_number") and not item.get("input_error")]
    if len(organisation_inputs) != effective_expected_count:
        # Never abort the batch over a count hint: every input still gets one envelope.
        print(f"warning: --expected-count {effective_expected_count} but the batch file has {len(organisation_inputs)} input lines; processing all of them", file=sys.stderr)
        effective_expected_count = len(organisation_inputs)
    requested_modules = [item.strip() for item in args.modules.split(",") if item.strip()]
    abort_state: dict[str, str | None] = {"signal": None, "at": None, "exception": None}
    stop_requested = False
    futures: dict[Any, str] = {}
    worker_pool: ThreadPoolExecutor | None = None
    discovery_executor: ProcessPoolExecutor | None = None
    previous_signal_handlers: dict[int, Any] = {}

    def request_abort(signum: int, _frame: Any) -> None:
        global _SIGNAL_RECEIVED
        nonlocal stop_requested
        _SIGNAL_RECEIVED = True
        if abort_state["signal"] is None:
            abort_state["signal"] = signal.Signals(signum).name
            abort_state["at"] = utc_now()
        stop_requested = True
        for future in futures:
            future.cancel()
        if discovery_executor is not None:
            discovery_executor.shutdown(wait=False, cancel_futures=True)
        raise RunInterrupted()

    if threading.current_thread() is threading.main_thread():
        for signum in (signal.SIGTERM, signal.SIGINT):
            previous_signal_handlers[signum] = signal.getsignal(signum)
            signal.signal(signum, request_abort)

    empty_available_guard_counts = {"rows_rewritten": 0}

    # Write a validator-clean provisional file before any snapshot/network work.  If the
    # snapshot URL is blocked or the process is interrupted while it is downloading, the
    # evaluator still has one terminal envelope per input to inspect.
    provisional_profiles = {
        str(row["organisation_number"]): {"organisation_number": str(row["organisation_number"])}
        for row in organisation_inputs
        if row.get("organisation_number") and not row.get("input_error")
    }
    provisional_profiles.update({"": _input_error_profile(row, requested_modules) for row in organisation_inputs if row.get("input_error")})
    provisional_profiles_by_org = {key: value for key, value in provisional_profiles.items() if key}
    provisional_profiles_by_org.update({"": value for value in provisional_profiles.values() if value.get("input_error")})
    _provisional_sidecar, provisional_validation, _provisional_count = stream_output_snapshot(
        Path(args.profiles_output),
        Path(args.output),
        organisation_inputs,
        {},
        provisional_profiles_by_org,
        requested_modules,
        shape=args.envelope_shape,
        run_id=args.run_id,
        started_at=started_at,
        completed_at=started_at,
        empty_available_guard_counts=empty_available_guard_counts,
    )
    if not provisional_validation["passed"]:
        print(f"warning: provisional checkpoint validation failed: {provisional_validation}", file=sys.stderr, flush=True)

    snapshot_result: dict[str, Any]
    try:
        snapshot_result = ensure_registry_snapshot(args.bulk)
        if snapshot_result.get("mode") == "snapshot":
            profiles, registry_metadata = profiles_from_bulk(args.bulk, orgs, allow_missing=True)
        elif not stop_requested and str(os.environ.get("SIGNALPOST_REGISTRY_LIVE_FALLBACK", "1")).strip() != "0":
            profiles, registry_metadata = profiles_from_live_registry(orgs)
            registry_metadata["snapshot_error"] = snapshot_result.get("error")
        else:
            profiles, registry_metadata = profiles_from_live_registry(orgs, total_timeout=0.1, workers=1, fetcher=lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("fallback disabled or interrupted")))
            registry_metadata["snapshot_error"] = snapshot_result.get("error")
            registry_metadata["fallback_disabled_or_interrupted"] = True
    except RunInterrupted:
        stop_requested = True
        snapshot_result = {"mode": "interrupted", "error": "run interrupted during registry snapshot preparation"}
        profiles, registry_metadata = profiles_from_live_registry(orgs, total_timeout=0.1, workers=1, fetcher=lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("run interrupted")))
    except Exception as exc:  # noqa: BLE001 - terminal fallback must survive snapshot failures
        snapshot_result = {"mode": "unavailable", "error": f"{type(exc).__name__}: {exc}"}
        if not stop_requested and str(os.environ.get("SIGNALPOST_REGISTRY_LIVE_FALLBACK", "1")).strip() != "0":
            profiles, registry_metadata = profiles_from_live_registry(orgs)
        else:
            profiles, registry_metadata = profiles_from_live_registry(orgs, total_timeout=0.1, workers=1, fetcher=lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("fallback disabled or interrupted")))
        registry_metadata["snapshot_error"] = snapshot_result.get("error")
    registry_metadata = {**registry_metadata, "snapshot_preparation": snapshot_result}
    if snapshot_result.get("mode") != "snapshot":
        snapshot_error = str(snapshot_result.get("error") or "registry snapshot could not be obtained")
        fallback_note = "live registry fallback disabled or interrupted" if registry_metadata.get("fallback_disabled_or_interrupted") else "live registry fallback did not return this company"
        degraded_reason = f"registry snapshot unavailable: {snapshot_error}; {fallback_note}"
        for profile in profiles:
            if profile.get("_missing_registry"):
                profile["_registry_unavailable_reason"] = degraded_reason

    try:
        preflight = {"passed": True, **network_preflight()}
    except NetworkPreflightError as exc:
        print(f"warning: {exc}", file=sys.stderr)
        preflight = {"passed": False, "error": str(exc)}
    if preflight.get("company_site_reachable") is False:
        print("warning: company-site reachability probe failed; continuing site-derived work and monitoring real fetches", file=sys.stderr)

    shared_phone_counts = shared_registry_phone_counts(profiles)
    for profile in profiles:
        raw_phone = profile.get("phone") or (profile.get("raw") or {}).get("telefon") or (profile.get("raw") or {}).get("Telefon")
        digits = "".join(char for char in str(raw_phone or "") if char.isdigit())
        if digits.startswith("47") and len(digits) == 10:
            digits = digits[2:]
        if digits:
            profile["shared_phone_count"] = int(shared_phone_counts.get(digits, 0))
    annotations = {item["organisation_number"]: item for item in organisation_inputs if item.get("organisation_number") and not item.get("input_error")}
    for profile in profiles:
        for key in ("evaluation_split", "sample_slice"):
            if key in annotations[profile["organisation_number"]]:
                profile[key] = annotations[profile["organisation_number"]][key]
    fetch_modules = set(requested_modules) - {"registry", "accounting_obligation", "website"}
    operations = {"requests": 0, "bytes": 0, "latencies_ms": [], "third_party_cost_usd": 0.0, "phase_timings_ms": {phase: 0.0 for phase in PHASE_NAMES}, "nav_live_rejection_reasons": {reason: 0 for reason in ("inactive", "expired", "organisation_mismatch", "payload_missing", "payload_mismatch")}, "run_budget_seconds": args.run_budget_seconds, "run_budget_source": args.run_budget_source}
    site_egress_breaker = CompanySiteEgressBreaker()
    failure_counts: Counter[str] = Counter()
    cache_lookup = CacheLookup(args.cache) if args.cache else None
    try:
        nav_index, nav_metadata = _fresh_nav_index(args.nav_index)
    except RunInterrupted:
        # SIGTERM can arrive while the shipped NAV JSONL is being parsed.  Keep
        # the batch on the terminalization path instead of letting the signal
        # escape before the remaining input rows receive envelopes.
        stop_requested = True
        nav_index, nav_metadata = {}, {"interrupted": True}
    nav_warning = None
    if nav_metadata and nav_metadata.get("freshness_warning"):
        nav_warning = (
            "NAV index is more than 7 days old "
            f"(built_at {nav_metadata.get('built_at')}; age {nav_metadata.get('age_days')} days); refresh recommended"
        )
        print(f"warning: {nav_warning}", flush=True)
    nav_live_client = NavFeedClient(token=os.environ.get("NAV_FEED_TOKEN") or None, timeout=LIVE_DETAIL_TIMEOUT)
    request_policy = HostRequestPolicy(min_interval=1.0, max_inflight=2)
    cache_stats: Counter[str] = Counter()
    material_cache_changes: list[dict] = []
    discovery_started = time.monotonic()
    discovery_deadline = discovery_started + args.run_budget_seconds if args.run_budget_seconds else None
    discovery_stats: Counter[str] = Counter()
    discovery_seconds = []
    name_postcode_audit_rows: list[dict[str, Any]] = []
    registry_floor_audit_rows: list[dict[str, Any]] = []
    related_demoted_audit_rows: list[dict[str, Any]] = []
    third_party_news_metrics_by_org: dict[str, dict[str, Any]] = {}
    third_party_news_metrics_lock = threading.Lock()
    third_party_news_circuit_state: dict[str, dict[str, Any]] = {}
    third_party_news_circuit_lock = threading.Lock()
    discovery_fetch_metrics: dict[str, Any] = {
        "name_derived_homepage_only": 0,
        "enrichment_attempted": 0,
        "enrichment_failed": 0,
        **{key: 0 for key in SEED_RUN_COUNTER_KEYS},
        "failed_to_not_available_by_reason": Counter(),
        "requests_by_source": Counter(),
        "candidate_counts_by_source": Counter(),
    }
    run_started_clock = time.monotonic()
    wikidata_candidates: dict[str, list[dict[str, str]]] = {}
    wikidata_cache_candidates: dict[str, list[dict[str, Any]]] = {}
    if args.discovery != "off" and "website" in requested_modules:
        wikidata_cache_candidates, wikidata_cache_stats = load_wikidata_cache()
    else:
        wikidata_cache_stats = {"enabled": False, "path": os.environ.get("SIGNALPOST_WIKIDATA_CACHE_PATH", "data/wikidata-no-websites.tsv"), "organisations": 0, "candidates": 0, "social_links": 0, "rejected": 0, "error": "discovery_off_or_website_module_disabled"}
    if args.discovery != "off" and "website" in requested_modules:
        wikidata_candidates, wikidata_stats = fetch_wikidata_candidates(organisation_inputs)
    else:
        wikidata_stats = {"enabled": False, "requested": len(organisation_inputs), "chunks": 0, "candidates": 0, "error": "discovery_off_or_website_module_disabled"}
    seed_candidates, seed_stats, overture_seed_stats, seed_path = _load_candidate_seed_sources(
        discovery_enabled=args.discovery != "off" and "website" in requested_modules,
    )
    operations["requests"] += int(wikidata_stats.get("chunks") or 0)
    for profile in profiles:
        org = str(profile.get("organisation_number"))
        external = [*wikidata_cache_candidates.get(org, []), *wikidata_candidates.get(org, []), *seed_candidates.get(org, [])]
        if external:
            profile["_external_website_candidates"] = external
    t7_source_stats: dict[str, dict[str, Any]] = {
        "wikidata_p856": {
            "requests": int(wikidata_stats.get("chunks") or 0),
            "candidates": int(wikidata_stats.get("candidates") or 0),
            "verified": 0,
            "published": 0,
            "fetch_errors": int(bool(wikidata_stats.get("error"))),
        },
        "wikidata_p856_cache": {
            "enabled": bool(wikidata_cache_stats.get("enabled")),
            "path": wikidata_cache_stats.get("path"),
            "organisations": int(wikidata_cache_stats.get("organisations") or 0),
            "requests": 0,
            "candidates": int(wikidata_cache_stats.get("candidates") or 0),
            "social_links": int(wikidata_cache_stats.get("social_links") or 0),
            "verified": 0,
            "published": 0,
            "fetch_errors": int(bool(wikidata_cache_stats.get("error") and wikidata_cache_stats.get("error") != "disabled")),
            "error": wikidata_cache_stats.get("error"),
            "content_sha256": wikidata_cache_stats.get("content_sha256"),
        },
        "fagfolkguiden_sameas": {"requests": 0, "candidates": 0, "verified": 0, "published": 0, "fetch_errors": 0},
        "candidate_seed_file": {
            "enabled": bool(seed_stats.get("enabled")),
            "default_enabled": bool(seed_stats.get("default_enabled")),
            "default_path": seed_stats.get("default_path"),
            "path": seed_stats.get("path"),
            "meta_path": seed_stats.get("meta_path"),
            "meta": seed_stats.get("meta"),
            "meta_error": seed_stats.get("meta_error"),
            "input_sha256": seed_stats.get("input_sha256"),
            "output_sha256": seed_stats.get("output_sha256"),
            "input_built_at": seed_stats.get("input_built_at"),
            "source_counts": dict(seed_stats.get("source_counts") or {}),
            "organisations": int(seed_stats.get("organisations") or 0),
            "rejected": int(seed_stats.get("rejected") or 0),
            "requests": 0,
            "candidates": int(seed_stats.get("candidates") or 0),
            "verified": 0,
            "published": 0,
            **{key: 0 for key in SEED_RUN_COUNTER_KEYS},
            "accepted_by_source": {},
            "fetch_errors": int(bool(seed_stats.get("error"))),
            "error": seed_stats.get("error"),
        },
        "overture_seed_file": {
            "enabled": bool(overture_seed_stats.get("enabled")),
            "report_enabled": overture_seed_report_enabled(),
            "default_enabled": bool(overture_seeds_enabled()),
            "default_path": str(DEFAULT_OVERTURE_SEED_PATH),
            "path": overture_seed_stats.get("path"),
            "meta_path": overture_seed_stats.get("meta_path"),
            "meta": overture_seed_stats.get("meta"),
            "meta_error": overture_seed_stats.get("meta_error"),
            "input_sha256": overture_seed_stats.get("input_sha256"),
            "output_sha256": overture_seed_stats.get("output_sha256"),
            "input_built_at": overture_seed_stats.get("input_built_at"),
            "source_counts": dict(overture_seed_stats.get("source_counts") or {}),
            "organisations": int(overture_seed_stats.get("organisations") or 0),
            "rejected": int(overture_seed_stats.get("rejected") or 0),
            "requests": 0,
            "candidates": int(overture_seed_stats.get("candidates") or 0),
            "verified": 0,
            "published": 0,
            **{key: 0 for key in SEED_RUN_COUNTER_KEYS},
            "accepted_by_source": {},
            "fetch_errors": int(bool(overture_seed_stats.get("error"))),
            "error": overture_seed_stats.get("error"),
            "switch": OVERTURE_SEED_ENV,
        },
    }
    discovery_executor = ProcessPoolExecutor(max_workers=max(1, args.discovery_processes)) if args.discovery != "off" and not stop_requested else None

    def budget_phase() -> str:
        if not args.run_budget_seconds:
            return "none"
        fraction = (time.monotonic() - run_started_clock) / args.run_budget_seconds
        return "hard" if fraction >= 0.95 else "soft" if fraction >= 0.80 else "open"

    def mark_site_egress_blocked(profile: dict) -> None:
        breaker_report = site_egress_breaker.report()
        note = (
            "egress_blocked: company-site fetch breaker tripped after "
            f"{breaker_report['attempts']} real fetch attempts"
        )
        for module in ("website", "public_activity", "hiring", "nav_jobs"):
            if module in requested_modules or module == "website":
                blocked = evidence(
                    module,
                    "not_available",
                    "signalpost_batch",
                    "https://builderr.ai/docs/signalpost-evaluation-harness.md",
                    note=note,
                )
                blocked["reason"] = "egress_blocked"
                blocked["detail_state"] = "egress_blocked"
                profile.setdefault("evidence", {})[module] = blocked
        profile.setdefault("errors", []).append({"module": "website", "kind": "egress_blocked", "detail": note})
        profile["_site_egress_blocked"] = True
        profile["run_metrics"] = {
            "requests": 0,
            "bytes": 0,
            "latencies_ms": [],
            "failure_kind": "egress_blocked",
            "site_egress_breaker": breaker_report,
        }

    def discovery_attempts(discovery: dict) -> list[dict[str, Any]]:
        metrics = discovery.get("metrics") or {}
        attempts = metrics.get("site_fetch_attempts")
        if isinstance(attempts, list):
            return [item for item in attempts if isinstance(item, dict)]
        # Keep patched/legacy discovery fixtures observable while the engine
        # migrates to the explicit per-fetch list.
        return [
            item
            for item in (discovery.get("candidates") or [])
            if isinstance(item, dict) and item.get("fetch_attempted")
        ]

    def apply_discovery_result(profile: dict, discovery: dict) -> bool:
        if site_egress_breaker.tripped:
            mark_site_egress_blocked(profile)
            return False
        _apply_discovery(profile, discovery, gate=args.discovery)
        return True

    def discover_or_budget(profile: dict) -> tuple[dict, dict]:
        if site_egress_breaker.tripped:
            return {"states": {"official_website": "not_checked", "official_website_g4": "not_checked" if args.discovery == "g4" else "not_checked"}, "candidates": [], "site_egress_blocked": True}, {"timed_out": False, "state": "not_checked", "site_egress_blocked": True, "elapsed_seconds": 0.0}
        phase = budget_phase()
        if phase in {"soft", "hard"}:
            return {"states": {"official_website": "not_checked", "official_website_g4": "not_checked" if args.discovery == "g4" else "not_checked"}, "candidates": [], "budget_exhausted": True}, {"timed_out": False, "state": "not_checked", "budget_exhausted": True, "elapsed_seconds": 0.0}
        discovery, metric = _run_discovery_bounded(profile, gate=args.discovery, timeout=args.company_timeout, run_deadline=discovery_deadline, request_policy=request_policy, nav_index=_nav_slice(nav_index, str(profile.get("organisation_number") or "")), executor=discovery_executor, allow_name_postcode=args.allow_name_postcode, allow_registry_floor=args.allow_registry_floor, include_name_variants=args.include_name_variants)
        site_egress_breaker.observe_many(discovery_attempts(discovery))
        if site_egress_breaker.tripped:
            return discovery, metric
        if args.candidate_fagfolkguiden and not _discovery_published(discovery, gate=args.discovery) and budget_phase() in {"open", "none"}:
            candidates, source_metric = fetch_fagfolkguiden_candidate(profile)
            t7_source_stats["fagfolkguiden_sameas"]["requests"] += int(bool(source_metric.get("requested")))
            t7_source_stats["fagfolkguiden_sameas"]["fetch_errors"] += int(bool(source_metric.get("error")))
            t7_source_stats["fagfolkguiden_sameas"]["candidates"] += len(candidates)
            if candidates:
                retry_profile = {**profile, "_external_website_candidates": [*(profile.get("_external_website_candidates") or []), *candidates]}
                second, second_metric = _run_discovery_bounded(retry_profile, gate=args.discovery, timeout=max(0.1, args.company_timeout - float(metric.get("elapsed_seconds") or 0.0)), run_deadline=discovery_deadline, request_policy=request_policy, nav_index=_nav_slice(nav_index, str(profile.get("organisation_number") or "")), executor=None, allow_name_postcode=args.allow_name_postcode, allow_registry_floor=args.allow_registry_floor, include_name_variants=args.include_name_variants)
                if _discovery_published(second, gate=args.discovery):
                    t7_source_stats["fagfolkguiden_sameas"]["published"] += 1
                site_egress_breaker.observe_many(discovery_attempts(second))
                metric = {**second_metric, "requests": int(second_metric.get("requests") or 0) + int(bool(source_metric.get("requested"))), "external_candidate_requests": int(bool(source_metric.get("requested")))}
                discovery = second
                if site_egress_breaker.tripped:
                    return discovery, metric
            else:
                metric["requests"] = int(metric.get("requests") or 0) + int(bool(source_metric.get("requested")))
        return discovery, metric

    def maybe_enrich_site_facts(profile: dict, metric: dict) -> tuple[dict, dict, dict]:
        if site_egress_breaker.tripped:
            mark_site_egress_blocked(profile)
            return profile, profile["run_metrics"], {}
        profile["run_metrics"] = metric
        remaining_company_budget = max(0.0, args.company_timeout - (float(metric.get("elapsed_ms") or 0.0) / 1000.0))
        if budget_phase() in {"open", "none"} and remaining_company_budget >= 0.40 * args.company_timeout:
            enriched, enriched_metric, fact_metrics = _enrich_and_attach_site_facts(
                profile,
                request_policy=request_policy,
                timeout=min(6.0, remaining_company_budget),
                total_budget_seconds=min(12.0, remaining_company_budget),
                deadline=discovery_deadline,
                requested_modules=requested_modules,
            )
            elapsed_after_site = float((enriched.get("run_metrics") or {}).get("elapsed_ms") or 0.0) / 1000.0
            remaining_after_site = max(0.0, args.company_timeout - elapsed_after_site)
            global_remaining = None if discovery_deadline is None else max(0.0, discovery_deadline - time.monotonic())
            # A tiny global budget is reserved for terminalization and output.
            # Third-party search is the first optional family to skip under
            # pressure; it must never turn a bounded run into a partial batch.
            if remaining_after_site >= 0.25 and (global_remaining is None or global_remaining >= 2.0):
                news_items, news_metrics = collect_third_party_news(
                    enriched,
                    request_policy=request_policy,
                    timeout=min(4.0, remaining_after_site),
                    total_budget_seconds=min(8.0, remaining_after_site),
                    deadline=discovery_deadline,
                    shared_circuit=third_party_news_circuit_state,
                    shared_circuit_lock=third_party_news_circuit_lock,
                )
                attach_third_party_news(enriched, news_items, news_metrics)
                fact_metrics["third_party_news"] = news_metrics
            else:
                reason = "company budget exhausted before third-party news" if remaining_after_site < 0.25 else "global budget reserved for terminalization"
                skip_reason = "company_budget_exhausted_before_news" if remaining_after_site < 0.25 else "global_budget_reserved_for_terminalization"
                news_metrics = {
                    "enabled": third_party_news_enabled(),
                    "requests": 0,
                    "bytes": 0,
                    "candidates": 0,
                    "verified": 0,
                    "published": 0,
                    "note": reason,
                    "skipped_reasons": [skip_reason],
                }
                attach_third_party_news(enriched, [], news_metrics)
                fact_metrics["third_party_news"] = news_metrics
            org = str(enriched.get("organisation_number") or "")
            with third_party_news_metrics_lock:
                third_party_news_metrics_by_org[org] = dict(news_metrics)
            operation_metric = dict(enriched.get("run_metrics") or enriched_metric or {})
            operation_metric["latencies_ms"] = list(operation_metric.get("latencies_ms") or []) + list(news_metrics.get("latencies_ms") or [])
            operation_metric["requests"] = int(operation_metric.get("requests") or 0) + int(news_metrics.get("requests") or 0)
            operation_metric["bytes"] = int(operation_metric.get("bytes") or 0) + int(news_metrics.get("bytes") or 0)
            phases = dict(operation_metric.get("phase_timings_ms") or {})
            phases["activity"] = round(float(phases.get("activity") or 0.0) + float((news_metrics.get("phase_timings_ms") or {}).get("activity") or 0.0), 3)
            operation_metric["phase_timings_ms"] = phases
            return enriched, operation_metric, fact_metrics
        if "website" in requested_modules:
            profile.setdefault("errors", []).append({"module": "site_facts", "kind": "budget_skipped", "detail": "less than 40% of the company budget remained or the global budget was soft"})
        return profile, profile.get("run_metrics") or metric, {}

    def enrich(profile: dict) -> tuple[dict, dict]:
        if profile.get("_missing_registry"):
            _missing_registry_profile(profile, requested_modules)
            _attach_nav_evidence(profile, nav_index, nav_metadata, client=nav_live_client)
            profile["run_metrics"] = {"requests": 0, "bytes": 0, "latencies_ms": [], "failure_kind": "registry_snapshot_unavailable" if profile.get("_registry_unavailable_reason") else "absent_from_registry_snapshot"}
            return profile, profile["run_metrics"]
        if budget_phase() == "hard":
            for module in fetch_modules:
                profile.setdefault("evidence", {})[module] = evidence(module, "not_fetched", "signalpost_batch", "https://builderr.ai/docs/signalpost-evaluation-harness.md", note="run budget exhausted")
            if "website" in requested_modules:
                profile.setdefault("evidence", {})["website"] = evidence("website", "not_fetched", "signalpost_batch", str(profile.get("website") or ""), note="run budget exhausted")
            _attach_nav_evidence(profile, nav_index, nav_metadata, client=nav_live_client)
            profile["errors"] = [{"module": "batch", "kind": "run_budget_exhausted", "detail": "hard stop at 95% of global run budget"}]
            profile["run_metrics"] = {"requests": 0, "bytes": 0, "latencies_ms": [], "failure_kind": "budget_exhausted"}
            return profile, profile["run_metrics"]
        include_brreg_updates = str(os.environ.get("SIGNALPOST_BRREG_UPDATES", "0")).strip() == "1" and budget_phase() == "open"
        records, metrics, module_errors = _safe_official_modules(profile, fetch_modules, include_updates=include_brreg_updates)
        profile["evidence"].update(records)
        profile.setdefault("errors", []).extend(module_errors)
        if site_egress_breaker.tripped:
            mark_site_egress_blocked(profile)
            return profile, profile["run_metrics"]
        website_metrics = {"requests": 0, "bytes": 0, "latencies_ms": []}
        discovery_elapsed_ms = 0.0
        cached = cache_lookup.get(profile["organisation_number"]) if cache_lookup else None
        if cached:
            cache_stats["hits"] += 1
            merge_cache_profile(profile, cached)
            cached_container = (cached.get("website_g4") or {}) if args.discovery == "g4" else (cached.get("website") or {})
            cached_evidence = (cached_container.get("evidence") or {})
            if not cached_evidence:
                cached_evidence = ((cached.get("website") or {}).get("evidence") or {})
            cached_value = cached_evidence.get("value") or {}
            cached_url = cached_value.get("final_url") or cached_evidence.get("source_url")
            if "website" in requested_modules and cached_url:
                reverified, website_metrics = fetch_website(cached_url, timeout=args.cache_timeout, request_policy=request_policy, max_secondary_pages=0)
                site_egress_breaker.observe(reverified, website_metrics)
                if site_egress_breaker.tripped:
                    mark_site_egress_blocked(profile)
                    return profile, profile["run_metrics"]
                gated = apply_website_identity_gate(profile, reverified)["website"]
                first_party = assess_first_party_ownership(profile, gated, istat_gate=True) if gated.get("status") == "available" else {"publishable": False}
                g4 = assess_g4_ownership(profile, gated, candidate_source="cache_reverification", g3_assessment=first_party, allow_name_postcode=args.allow_name_postcode, allow_registry_floor=args.allow_registry_floor) if args.discovery == "g4" else first_party
                accepted = g4 if args.discovery == "g4" else first_party
                final_publish_gate = final_website_publish_gate(
                    profile,
                    gated,
                    candidate_source="cache_reverification",
                    first_party=first_party,
                    g4=g4,
                )
                if accepted.get("publishable") and not final_publish_gate.get("publishable"):
                    accepted = {**accepted, "publishable": False, "final_publish_gate": final_publish_gate}
                if accepted.get("publishable"):
                    cache_stats["reverified"] += 1
                    old_hash = cached_value.get("content_sha256") or cached_evidence.get("content_sha256")
                    new_hash = (gated.get("value") or {}).get("content_sha256") or gated.get("content_sha256")
                    if old_hash and new_hash and old_hash != new_hash:
                        material = {"organisation_number": profile["organisation_number"], "field": "official_website", "previous_content_sha256": old_hash, "current_content_sha256": new_hash, "retrieved_at": gated.get("retrieved_at")}
                        material_cache_changes.append(material)
                        cache_stats["material_changes"] += 1
                    profile["evidence"]["website"] = gated
                    profile.setdefault("claims", {}).pop("official_website" if args.discovery != "g4" else "official_website_g4", None)
                    profile["discovery"] = {"gate": args.discovery, "state": "available", "candidate_count": 1, "source": "declared_cache"}
                else:
                    cache_stats["reverify_failed"] += 1
                    if args.discovery != "off":
                        discovery, discovery_metric = discover_or_budget(profile)
                        if not apply_discovery_result(profile, discovery):
                            return profile, profile["run_metrics"]
                        name_postcode_audit_rows.extend(_name_postcode_audit_rows(discovery))
                        registry_floor_audit_rows.extend(_registry_floor_audit_rows(discovery))
                        related_demoted_audit_rows.extend(_related_demoted_audit_rows(discovery))
                        _merge_discovery_metrics(discovery_fetch_metrics, discovery)
                        discovery_elapsed_ms = float(discovery_metric.get("elapsed_seconds") or 0.0) * 1000
                        discovery_stats["companies"] += 1
                        if discovery_metric.get("timed_out"):
                            discovery_stats["timeouts"] += 1
                        discovery_seconds.append(float(discovery_metric.get("elapsed_seconds") or 0.0))
            elif "website" in requested_modules:
                cache_stats["reverify_unavailable"] += 1
                if args.discovery != "off":
                    discovery, discovery_metric = discover_or_budget(profile)
                    if not apply_discovery_result(profile, discovery):
                        return profile, profile["run_metrics"]
                    name_postcode_audit_rows.extend(_name_postcode_audit_rows(discovery))
                    registry_floor_audit_rows.extend(_registry_floor_audit_rows(discovery))
                    related_demoted_audit_rows.extend(_related_demoted_audit_rows(discovery))
                    _merge_discovery_metrics(discovery_fetch_metrics, discovery)
                    discovery_elapsed_ms = float(discovery_metric.get("elapsed_seconds") or 0.0) * 1000
                    discovery_stats["companies"] += 1
                    if discovery_metric.get("timed_out"):
                        discovery_stats["timeouts"] += 1
                    discovery_seconds.append(float(discovery_metric.get("elapsed_seconds") or 0.0))
        elif "website" in requested_modules:
            cache_stats["misses"] += 1
            if args.discovery != "off":
                discovery, discovery_metric = discover_or_budget(profile)
                if not apply_discovery_result(profile, discovery):
                    return profile, profile["run_metrics"]
                name_postcode_audit_rows.extend(_name_postcode_audit_rows(discovery))
                registry_floor_audit_rows.extend(_registry_floor_audit_rows(discovery))
                related_demoted_audit_rows.extend(_related_demoted_audit_rows(discovery))
                _merge_discovery_metrics(discovery_fetch_metrics, discovery)
                discovery_elapsed_ms = float(discovery_metric.get("elapsed_seconds") or 0.0) * 1000
                discovery_stats["companies"] += 1
                if discovery_metric.get("timed_out"):
                    discovery_stats["timeouts"] += 1
                discovery_seconds.append(float(discovery_metric.get("elapsed_seconds") or 0.0))
                website_metrics = {
                    "requests": int((discovery.get("metrics") or {}).get("requests") or 0),
                    "bytes": int((discovery.get("metrics") or {}).get("bytes") or 0),
                    "latencies_ms": [],
                    "failure_kind": "timeout" if discovery_metric.get("timed_out") else None,
                }
            else:
                website_record, website_metrics = fetch_website(profile.get("website"), request_policy=request_policy)
                site_egress_breaker.observe(
                    website_record,
                    website_metrics,
                    attempted=bool(profile.get("website")),
                )
                if site_egress_breaker.tripped:
                    mark_site_egress_blocked(profile)
                    return profile, profile["run_metrics"]
                profile["evidence"]["website"] = apply_website_identity_gate(profile, website_record)["website"]
        metric = {
            "requests": len(metrics) + website_metrics["requests"],
            "bytes": sum(item.bytes_received for item in metrics) + website_metrics["bytes"],
            "latencies_ms": [item.elapsed_ms for item in metrics] + website_metrics["latencies_ms"],
            "failure_kind": website_metrics.get("failure_kind"),
            "phase_timings_ms": {phase: 0.0 for phase in PHASE_NAMES},
        }
        # Official response bodies have already been normalized into evidence
        # records.  Metrics need only scalars; release parsed/raw payloads
        # before website enrichment can run in the same worker.
        for result in metrics:
            result.body = None
            result.raw_body = None
        metric["phase_timings_ms"]["discovery"] = round(discovery_elapsed_ms, 3)
        metric["elapsed_ms"] = sum(metric["latencies_ms"])
        nav_operations = _attach_nav_evidence(profile, nav_index, nav_metadata, client=nav_live_client)
        metric["requests"] += int(nav_operations.get("requests") or 0)
        metric["nav_live_verified_ads"] = int(nav_operations.get("live_verified_ads") or 0)
        metric["nav_live_verification_failures"] = int(nav_operations.get("live_verification_failures") or 0)
        metric["nav_live_rejection_reasons"] = dict(nav_operations.get("live_rejection_reasons") or {})
        profile, metric, _fact_metrics = maybe_enrich_site_facts(profile, metric)
        metric = profile.get("run_metrics") or metric
        return profile, metric

    state: dict[str, dict] = {}
    resumed_profiles = 0
    profiles_output = Path(args.profiles_output)
    # The input list is already retained for worker submission.  A second
    # deep-copied profile index doubled every registry/site structure before
    # the output writer ran; keep only references until final release.
    profiles_by_org = {str(profile["organisation_number"]): profile for profile in profiles}
    if args.resume and profiles_output.exists():
        prior = [json.loads(line) for line in profiles_output.read_text(encoding="utf-8").splitlines() if line.strip()]
        state = resumed_profile_state(prior, orgs, requested_modules)
        resumed_profiles = len(state)
    pending_profiles = [profile for profile in profiles if profile["organisation_number"] not in state]
    pending_profiles, discovery_priority = prioritize_discovery_profiles(
        pending_profiles,
        input_order=[str(item["organisation_number"]) for item in organisation_inputs if item.get("organisation_number") and not item.get("input_error")],
    )
    operations["discovery_priority"] = discovery_priority
    _initial_sidecar, initial_validation, _initial_count = stream_output_snapshot(
        profiles_output,
        Path(args.output),
        organisation_inputs,
        state,
        profiles_by_org,
        requested_modules,
        shape=args.envelope_shape,
        run_id=args.run_id,
        started_at=started_at,
        completed_at=started_at,
        empty_available_guard_counts=empty_available_guard_counts,
    )
    if not initial_validation["passed"]:
        print(f"warning: initial checkpoint validation failed: {initial_validation}", file=sys.stderr, flush=True)

    try:
        worker_pool = ThreadPoolExecutor(max_workers=args.workers)
        futures = {worker_pool.submit(enrich, profile): profile["organisation_number"] for profile in pending_profiles}
        for index, future in enumerate(as_completed(futures), 1):
            if stop_requested:
                raise RunInterrupted()
            org = futures[future]
            try:
                profile, metric = future.result()
            except Exception as exc:  # noqa: BLE001 - preserve every input row
                original = next(item for item in profiles if item["organisation_number"] == org)
                profile = _contain_company_failure(original, requested_modules, exc)
                metric = profile["run_metrics"]
            state[profile["organisation_number"]] = profile
            operations["requests"] += metric["requests"]
            operations["bytes"] += metric["bytes"]
            operations["latencies_ms"].extend(metric["latencies_ms"])
            _add_phase_timings(operations, metric.get("phase_timings_ms"))
            for reason, count in (metric.get("nav_live_rejection_reasons") or {}).items():
                if reason in operations["nav_live_rejection_reasons"]:
                    operations["nav_live_rejection_reasons"][reason] += int(count or 0)
            if metric.get("failure_kind"):
                failure_counts[metric["failure_kind"]] += 1
            if index % args.checkpoint_every == 0 or index == len(pending_profiles):
                checkpoint_at = utc_now()
                _checkpoint_sidecar, checkpoint_validation, _checkpoint_count = stream_output_snapshot(
                    profiles_output,
                    Path(args.output),
                    organisation_inputs,
                    state,
                    profiles_by_org,
                    requested_modules,
                    shape=args.envelope_shape,
                    run_id=args.run_id,
                    started_at=started_at,
                    completed_at=checkpoint_at,
                    empty_available_guard_counts=empty_available_guard_counts,
                )
                if not checkpoint_validation["passed"]:
                    print(f"warning: checkpoint validation failed: {checkpoint_validation}", file=sys.stderr, flush=True)
                print(f"progress {index}/{len(pending_profiles)} profiles", flush=True)
    except RunInterrupted:
        pass
    except Exception as exc:  # noqa: BLE001 - finalization below preserves the batch contract
        abort_state["exception"] = type(exc).__name__
        abort_state["at"] = abort_state["at"] or utc_now()
    finally:
        if worker_pool is not None:
            worker_pool.shutdown(wait=not stop_requested, cancel_futures=stop_requested)
        if discovery_executor is not None:
            # A timed-out or dead worker must not hold the parent past its global deadline.
            discovery_executor.shutdown(wait=False, cancel_futures=True)
        for signum, previous_handler in previous_signal_handlers.items():
            signal.signal(signum, previous_handler)
    first_phase_wall_seconds = max(0.0, time.monotonic() - run_started_clock)

    # Second chance: one bounded retry for allowed transient candidates after the
    # main pass. Name-derived guesses are deliberately excluded.
    transient_retry_enabled = resolve_transient_retry_enabled()
    second_chance = {
        "enabled": transient_retry_enabled,
        "delay_seconds": TRANSIENT_RETRY_DELAY_SECONDS,
        "attempted": 0,
        "transient_retries": 0,
        "dns_retries": 0,
        "recovered": 0,
        "recovered_published": 0,
        "failure_kind_counts": {kind: 0 for kind in sorted(TRANSIENT_RETRY_FAILURE_KINDS)},
        "selected_by_reason": {reason: 0 for reason in SECOND_CHANCE_RETRY_REASONS},
        "cap_hit": False,
        "skipped": 0,
        "elapsed_seconds": 0.0,
    }
    second_chance_started = time.monotonic()
    second_chance_cap_seconds = max(float(args.second_chance_cap_seconds), 0.10 * first_phase_wall_seconds)
    second_chance_phase_deadline = second_chance_started + second_chance_cap_seconds
    if transient_retry_enabled and not stop_requested and abort_state["exception"] is None and args.discovery != "off" and not site_egress_breaker.tripped and not (discovery_deadline is not None and time.monotonic() >= discovery_deadline):
        unpublished_orgs = _second_chance_unpublished_orgs(state)
        # The previous implementation re-resolved name-derived hosts here. That
        # spent time and retried guesses; only the main-pass failure record now
        # selects registry, seed, and Wikidata-cache candidates.
        refreshed_name_hosts: dict[str, dict[str, dict]] = {}
        if time.monotonic() >= second_chance_phase_deadline:
            second_chance["cap_hit"] = True
        if stop_requested or abort_state["exception"]:
            retry_orgs = []
        else:
            try:
                retry_orgs = _second_chance_retry_orgs(state, refreshed_name_hosts)
            except Exception as exc:  # noqa: BLE001 - preserve final envelopes
                abort_state["exception"] = abort_state["exception"] or type(exc).__name__
                abort_state["at"] = abort_state["at"] or utc_now()
                retry_orgs = []
        if retry_orgs:
            second_chance["selected_by_reason"] = _second_chance_selection_reason_counts(state, retry_orgs, refreshed_name_hosts)
            second_chance["failure_kind_counts"] = _second_chance_failure_kind_counts(state, retry_orgs, refreshed_name_hosts)
            second_chance["dns_retries"] = sum(
                1
                for org in retry_orgs
                if any(_transient_retry_failure_kind(candidate) == "nxdomain" for candidate in _second_chance_retry_candidates(state[org], refreshed_name_hosts.get(org) or {}))
            )
            retry_policy = HostRequestPolicy(min_interval=1.0, max_inflight=2)

            def _retry(org: str) -> tuple[str, dict, dict]:
                item = state[org]
                remaining = second_chance_phase_deadline - time.monotonic()
                if discovery_deadline is not None:
                    remaining = min(remaining, discovery_deadline - time.monotonic())
                if remaining <= TRANSIENT_RETRY_DELAY_SECONDS:
                    return org, {}, {"transient_retry_skipped": "deadline", "elapsed_seconds": 0.0}
                time.sleep(TRANSIENT_RETRY_DELAY_SECONDS)
                if time.monotonic() >= second_chance_phase_deadline or (discovery_deadline is not None and time.monotonic() >= discovery_deadline):
                    return org, {}, {"transient_retry_skipped": "deadline", "elapsed_seconds": 0.0}
                overrides: dict[str, dict] = {}
                discovery, metric = _run_discovery_bounded(item, gate=args.discovery, timeout=25.0, run_deadline=discovery_deadline, request_policy=retry_policy, nav_index=nav_index, executor=None, resolution_overrides=overrides, allow_name_postcode=args.allow_name_postcode, allow_registry_floor=args.allow_registry_floor, include_name_variants=args.include_name_variants, allowed_sources=TRANSIENT_RETRY_SOURCES)
                metric["transient_retry"] = 1
                return org, discovery, metric

            try:
                results, retry_report = _run_second_chance_with_cap(
                    retry_orgs,
                    _retry,
                    cap_seconds=second_chance_cap_seconds,
                    run_deadline=discovery_deadline,
                    workers=4,
                    phase_deadline=second_chance_phase_deadline,
                )
            except RunInterrupted:
                stop_requested = True
                results, retry_report = [], {"attempted": 0, "skipped": len(retry_orgs), "cap_hit": False}
            except Exception as exc:  # noqa: BLE001 - retain any earlier recoveries
                abort_state["exception"] = abort_state["exception"] or type(exc).__name__
                abort_state["at"] = abort_state["at"] or utc_now()
                results, retry_report = [], {"attempted": 0, "skipped": len(retry_orgs), "cap_hit": False}
            second_chance["attempted"] = retry_report["attempted"]
            second_chance["skipped"] = retry_report["skipped"]
            second_chance["cap_hit"] = retry_report["cap_hit"]
            for org, discovery, metric in results:
                if metric.get("transient_retry_skipped") or metric.get("error"):
                    continue
                second_chance["transient_retries"] += int(metric.get("transient_retry") or 0)
                discovery_seconds.append(float(metric.get("elapsed_seconds") or 0.0))
                site_egress_breaker.observe_many(discovery_attempts(discovery))
                if not apply_discovery_result(state[org], discovery):
                    continue
                name_postcode_audit_rows.extend(_name_postcode_audit_rows(discovery))
                registry_floor_audit_rows.extend(_registry_floor_audit_rows(discovery))
                related_demoted_audit_rows.extend(_related_demoted_audit_rows(discovery))
                _merge_discovery_metrics(discovery_fetch_metrics, discovery)
                if _discovery_published(discovery, gate=args.discovery):
                    recovered_profile, _recovery_metric, fact_metrics = maybe_enrich_site_facts(state[org], state[org].get("run_metrics") or {})
                    state[org] = recovered_profile
                    if fact_metrics:
                        operations["requests"] += int(fact_metrics.get("requests") or 0)
                        operations["bytes"] += int(fact_metrics.get("bytes") or 0)
                        operations["latencies_ms"].extend(fact_metrics.get("latencies_ms") or [])
                        _add_phase_timings(operations, fact_metrics.get("phase_timings_ms"))
                    second_chance["recovered"] += 1
                    second_chance["recovered_published"] += 1
    second_chance["elapsed_seconds"] = round(time.monotonic() - second_chance_started, 3)

    search_stats: Counter[str] = Counter()
    search_pool = OptionalSearchPool.from_environment(max_queries=max(0, args.search_budget)) if args.search_budget > 0 else OptionalSearchPool([], max_queries=0)
    legacy_serper_configured = any(member.provider == "serper" for member in search_pool.members)
    search_workers = resolve_search_workers()
    search_wall_cap = resolve_search_wall_cap(args.run_budget_seconds, configured=bool(search_pool.members))
    search_deadline = None
    if search_wall_cap > 0:
        search_deadline = min(time.monotonic() + search_wall_cap, discovery_deadline) if discovery_deadline is not None else time.monotonic() + search_wall_cap
    # A cache is deliberately read and written only when a provider is configured.
    # This keeps keyless runs byte-for-byte and side-effect free with respect to
    # optional search, while making a keyed run replayable without paid queries.
    search_cache_path = Path(args.search_cache)
    search_replay_enabled = str(os.environ.get("SIGNALPOST_SEARCH_REPLAY", "0")).strip() == "1"
    search_cache_rows = _read_search_fill_cache(search_cache_path) if search_pool.members and args.search_fill and search_replay_enabled else {}
    search_cache_persisted = False

    def _search_size_key(profile: dict[str, Any]) -> tuple[float, float, int, str]:
        employees = profile.get("employees")
        try:
            employee_score = float(employees) if employees not in (None, "") else -1.0
        except (TypeError, ValueError):
            employee_score = -1.0
        records = (((profile.get("evidence") or {}).get("financials") or {}).get("value") or {}).get("records") or []
        revenue_values = []
        for record in records:
            if isinstance(record, dict):
                try:
                    revenue_values.append(float(record.get("revenue")))
                except (TypeError, ValueError):
                    pass
        legal_form = str(profile.get("legal_form") or "").upper()
        return employee_score, max(revenue_values, default=-1.0), int(legal_form in {"AS", "ASA"}), str(profile.get("organisation_number") or "")

    def _search_needs_fill(profile: dict[str, Any]) -> bool:
        claims = profile.get("claims") or {}
        evidence_state = profile.get("evidence") or {}
        return not (
            claims.get("official_website")
            or claims.get("official_website_g4")
            or (evidence_state.get("website") or {}).get("status") == "available"
        )

    # Candidate-only search is bounded and parallel.  Workers never mutate the
    # shared profiles; results are applied below in the stable sorted order.
    if args.search_fill and args.search_budget > 0:
        if not search_pool.members:
            search_stats["skipped_no_key"] = sum(1 for profile in state.values() if _search_needs_fill(profile))
        elif not stop_requested and abort_state["exception"] is None and not site_egress_breaker.tripped:
            search_profiles = sorted(state.values(), key=_search_size_key, reverse=True)
            eligible_profiles = [profile for profile in search_profiles if _search_needs_fill(profile)]
            search_stats["skipped_published"] = len(search_profiles) - len(eligible_profiles)
            if budget_phase() in {"soft", "hard"} or (discovery_deadline is not None and time.monotonic() >= discovery_deadline):
                # Search is the first optional phase to yield when the global
                # budget is under pressure.  Preserve the legacy counter name
                # as well as the explicit reason for the report.
                search_stats["skipped_budget_pressure"] = len(eligible_profiles)
                search_stats["budget_exhausted"] = len(eligible_profiles)
                eligible_profiles = []
            elif search_deadline is None or time.monotonic() >= search_deadline or search_pool.queries >= search_pool.max_queries:
                search_stats["search_wall_cap_exhausted"] = len(eligible_profiles)
                search_stats["budget_exhausted"] = len(eligible_profiles)
                eligible_profiles = []
            eligible_by_org = {str(profile.get("organisation_number") or ""): profile for profile in eligible_profiles}
            batch_results = run_optional_search_batch(
                eligible_profiles,
                pool=search_pool,
                workers=search_workers,
                timeout=min(args.cache_timeout, 15.0),
                request_policy=request_policy,
                deadline=search_deadline,
                search_cache_rows=search_cache_rows,
            )
            search_stats["companies"] = len(batch_results)
            diagnostics: list[dict[str, Any]] = []
            for org, result, search_operation in batch_results:
                search_stats["queries"] += int(search_operation.get("search_queries") or 0)
                search_stats["provider_attempts"] += int(search_operation.get("provider_attempts") or 0)
                search_stats["candidates"] += int(search_operation.get("candidates") or 0)
                search_stats["verified"] += int(search_operation.get("verified") or 0)
                search_stats["published"] += int(search_operation.get("published") or 0)
                search_stats["cache_replays"] += int(search_operation.get("cache_replays") or 0)
                operations["requests"] += int(search_operation.get("requests") or 0)
                operations["bytes"] += int(search_operation.get("bytes") or 0)
                operations["latencies_ms"].extend(search_operation.get("latencies_ms") or [])
                operations["third_party_cost_usd"] += float(search_operation.get("third_party_cost_usd") or 0.0)
                diagnostics.extend(search_operation.get("candidate_diagnostics") or [])
                cache_row = search_operation.get("cache_row")
                if isinstance(cache_row, dict) and org:
                    search_cache_rows[org] = cache_row
                if result:
                    # Search is an additive G4 route.  Publish through the same website
                    # contract as the existing G4 discovery path; failures above never
                    # touched the terminal website evidence.
                    profile = eligible_by_org.get(org)
                    if profile is not None:
                        profile.setdefault("evidence", {})["website"] = result["evidence"]
                        profile.setdefault("claims", {}).pop("official_website", None)
                elif search_operation.get("error"):
                    search_stats["errors"] += 1
                    if search_operation.get("error") in {"search_wall_cap_exhausted", "query_budget_exhausted"}:
                        search_stats["budget_exhausted"] += 1
            search_stats["candidate_diagnostics"] = diagnostics
            if search_cache_rows:
                _write_search_fill_cache(search_cache_path, search_cache_rows)
                search_cache_persisted = True
    search_stats["configured_members"] = len(search_pool.members)
    search_stats["legacy_serper_key_configured"] = int(legacy_serper_configured)
    search_stats["workers"] = search_workers
    search_stats["pool"] = search_pool.report()

    # All network phases are complete.  Do not carry homepage copies into the
    # in-memory terminal snapshot and final JSONL serialization.
    request_policy.clear_homepage_cache()
    completed_at = utc_now()
    ordered_profiles, _preview_envelopes, _preview_validation = build_output_snapshot(
        organisation_inputs,
        state,
        profiles_by_org,
        requested_modules,
        run_id=args.run_id,
        started_at=started_at,
        completed_at=completed_at,
        include_envelopes=False,
    )
    domain_uniqueness_report: dict[str, Any] = {}
    try:
        domain_conflicts = enforce_domain_uniqueness(
            ordered_profiles,
            cache_records=(cache_lookup.records.values() if cache_lookup else ()),
            report=domain_uniqueness_report,
        ) if args.discovery != "off" else []
    except Exception as exc:  # noqa: BLE001 - preserve final envelopes after a post-discovery crash
        abort_state["exception"] = abort_state["exception"] or type(exc).__name__
        abort_state["at"] = abort_state["at"] or utc_now()
        domain_conflicts = []
    for profile in ordered_profiles:
        if profile.get("_site_egress_blocked"):
            # Domain uniqueness is an existing post-discovery normalizer.  Its
            # related-only rewrite must not erase the breaker terminal state.
            mark_site_egress_blocked(profile)
    for profile in ordered_profiles:
        discovery = profile.get("discovery") or {}
        metric = profile.get("run_metrics") or {}
        if discovery.get("metrics"):
            metric["discovery_requests"] = int((discovery.get("metrics") or {}).get("requests") or 0)
            metric["discovery_bytes"] = int((discovery.get("metrics") or {}).get("bytes") or 0)
            profile["run_metrics"] = metric
    previous_profiles: list[dict] = []
    previous_profiles_overlap = {"current": len(set(orgs)), "previous": 0, "intersection": 0}
    first_run = not args.previous_profiles or not Path(args.previous_profiles).exists()
    if not first_run:
        previous_rows = [json.loads(line) for line in Path(args.previous_profiles).read_text(encoding="utf-8").splitlines() if line.strip()]
        previous_profiles, previous_profiles_overlap = previous_profiles_for_batch(previous_rows, orgs)
    current_profile_orgs = {str(item.get("organisation_number") or "") for item in previous_profiles}
    current_profiles_for_diff = [row for row in ordered_profiles if str(row.get("organisation_number") or "") in current_profile_orgs]
    try:
        changes = [] if first_run else diff_datasets(previous_profiles, current_profiles_for_diff)
    except Exception as exc:  # noqa: BLE001 - final envelopes must survive a diff failure
        abort_state["exception"] = abort_state["exception"] or type(exc).__name__
        abort_state["at"] = abort_state["at"] or utc_now()
        changes = []
    changes.extend(material_cache_changes)
    changes_by_org: dict[str, list[dict]] = {org: [] for org in orgs}
    for change in changes:
        changes_by_org.setdefault(change["organisation_number"], []).append(change)
    source_yield_detail: dict[str, Counter[str]] = {}
    for profile in ordered_profiles:
        for source, counts in ((profile.get("discovery") or {}).get("source_yield_detail") or {}).items():
            if not isinstance(counts, dict):
                continue
            aggregate = source_yield_detail.setdefault(str(source), Counter())
            for field in ("candidates", "verified", "published"):
                aggregate[field] += int(counts.get(field) or 0)
    for source, stats in t7_source_stats.items():
        measured = source_yield_detail.get(source)
        if measured:
            stats["candidates"] = measured["candidates"]
            stats["verified"] = measured["verified"]
            stats["published"] = measured["published"]
    for key in SEED_RUN_COUNTER_KEYS:
        t7_source_stats["candidate_seed_file"][key] = int(discovery_fetch_metrics.get(key) or 0)
    t7_source_stats["candidate_seed_file"]["accepted_by_source"] = _accepted_seed_source_counts(ordered_profiles)
    accepted_seed_sources = _accepted_seed_source_counts(ordered_profiles)
    t7_source_stats["overture_seed_file"]["accepted_by_source"] = {
        source: count for source, count in accepted_seed_sources.items() if source.startswith("overture_")
    }
    t7_source_stats["overture_seed_file"].update(_overture_seed_report_counts(ordered_profiles))
    registry_live_failures = [
        {"organisation_number": profile.get("organisation_number"), "status": (profile.get("evidence", {}).get("registry_live") or {}).get("status"), "note": (profile.get("evidence", {}).get("registry_live") or {}).get("note")}
        for profile in ordered_profiles
        if (profile.get("evidence", {}).get("registry_live") or {}).get("status") != "available"
        or str(((profile.get("evidence", {}).get("registry_live") or {}).get("value") or {}).get("organisation_number") or "") != str(profile.get("organisation_number"))
    ]
    fallback_profiles = sum(
        1
        for row in organisation_inputs
        if not row.get("input_error") and str(row.get("organisation_number") or "") not in state
    )
    finished_profiles_count = len(state)
    full_output_path, validation, emitted_count = stream_output_snapshot(
        profiles_output,
        Path(args.output),
        organisation_inputs,
        state,
        profiles_by_org,
        requested_modules,
        shape=args.envelope_shape,
        run_id=args.run_id,
        started_at=started_at,
        completed_at=completed_at,
        changes_by_org=changes_by_org,
        release_profiles=True,
        empty_available_guard_counts=empty_available_guard_counts,
    )
    validation["empty_available_guard_rows"] = int(empty_available_guard_counts.get("rows_rewritten") or 0)
    viewer_path = Path(args.viewer_output)
    viewer_error = None
    try:
        viewer_path.parent.mkdir(parents=True, exist_ok=True)
        viewer_source = full_output_path or Path(args.output)
        viewer_path.write_text(build_report_path(viewer_source), encoding="utf-8")
    except Exception as exc:  # noqa: BLE001 - viewer failure must not erase terminal envelopes
        viewer_error = f"{type(exc).__name__}: {exc}"
        print(f"warning: viewer generation failed: {viewer_error}", file=sys.stderr, flush=True)
    if args.changes_output:
        write_jsonl(Path(args.changes_output), changes)
    name_postcode_audit_path = Path(args.report).parent / "g4-name-postcode-audit.jsonl"
    write_jsonl(name_postcode_audit_path, name_postcode_audit_rows)
    registry_floor_audit_path = Path(args.report).parent / "g4-registry-floor-audit.jsonl"
    write_jsonl(registry_floor_audit_path, registry_floor_audit_rows)
    related_demoted_audit_path = Path(args.report).parent / "g4-related-demoted-audit.jsonl"
    write_jsonl(related_demoted_audit_path, related_demoted_audit_rows)
    latencies = sorted(operations.pop("latencies_ms"))
    operations["p50_ms"] = latencies[len(latencies) // 2] if latencies else None
    operations["p95_ms"] = latencies[min(len(latencies) - 1, int(len(latencies) * 0.95))] if latencies else None
    operations["website_failure_counts"] = dict(failure_counts)
    operations["transient_retries"] = int(second_chance.get("transient_retries") or 0)
    operations["dns_retries"] = int(second_chance.get("dns_retries") or 0)
    operations["failed_to_not_available_by_reason"] = dict(discovery_fetch_metrics["failed_to_not_available_by_reason"])
    operations["website_failure_rate"] = round(sum(failure_counts.values()) / effective_expected_count, 4) if effective_expected_count else 0.0
    operations["cpu_count"] = max(1, os.cpu_count() or 1)
    operations["processes"] = args.discovery_processes
    operations["discovery_processes"] = args.discovery_processes
    operations["workers"] = args.workers
    operations["wall_time_seconds"] = round(time.monotonic() - run_started_clock, 3)
    operations["phase_timings_ms"]["discovery"] = round(sum(discovery_seconds) * 1000, 3)
    operations["phase_timings_ms_average_per_company"] = {
        phase: round(float(operations["phase_timings_ms"].get(phase) or 0.0) / effective_expected_count, 3)
        for phase in PHASE_NAMES
    } if effective_expected_count else {phase: 0.0 for phase in PHASE_NAMES}
    operations["budget_phase_end"] = budget_phase()
    operations["budget_thresholds"] = {"soft_fraction": 0.80, "hard_fraction": 0.95}
    operations["third_party_cost_usd"] = round(float(operations.get("third_party_cost_usd") or 0.0), 6)
    # The final rows and viewer are now on disk.  Drop all rich per-company
    # structures before calculating the report and peak-RSS fields.
    for profile in profiles:
        profile.clear()
    profiles.clear()
    profiles_by_org.clear()
    for profile in state.values():
        if isinstance(profile, dict):
            profile.clear()
    state.clear()
    ordered_profiles.clear()
    rss = max_rss_mb()
    operations["max_rss_mb"] = rss["max_rss_mb"]
    operations["max_rss_self_mb"] = rss["self_mb"]
    operations["max_rss_children_mb"] = rss["children_mb"]
    operations["max_rss"] = {"self_mb": rss["self_mb"], "children_mb": rss["children_mb"]}
    operations["website_candidate_sources"] = t7_source_stats
    operations["discovery_priority"] = discovery_priority
    mean_requests_by_source = {
        source: round(float(total) / max(1, discovery_fetch_metrics["candidate_counts_by_source"][source]), 3)
        for source, total in sorted(discovery_fetch_metrics["requests_by_source"].items())
    }
    operations["discovery"] = {
        "mode": args.discovery,
        "second_chance": second_chance, "processes": args.discovery_processes,
        "workers": args.workers, "discovery_processes": args.discovery_processes,
        "companies": discovery_stats["companies"],
        "timeouts": discovery_stats["timeouts"],
        "total_runtime_seconds": round(time.monotonic() - discovery_started, 3),
        "seconds_per_company": round((sum(discovery_seconds) / len(discovery_seconds)), 3) if discovery_seconds else None,
        "per_company_seconds": {
            "count": len(discovery_seconds),
            "p50": round(percentile(discovery_seconds, 0.50), 3) if discovery_seconds else None,
            "p90": round(percentile(discovery_seconds, 0.90), 3) if discovery_seconds else None,
        },
        "seconds_per_company_p50": round(percentile(discovery_seconds, 0.50), 3) if discovery_seconds else None,
        "seconds_per_company_p90": round(percentile(discovery_seconds, 0.90), 3) if discovery_seconds else None,
        "limits": {
            "name_derived_timeout_seconds": NAME_DERIVED_TIMEOUT,
            "name_derived_total_seconds": NAME_DERIVED_TOTAL,
            "registry_tier_timeout_seconds": REGISTRY_TIER_TIMEOUT,
            "registry_tier_total_seconds": REGISTRY_TIER_TOTAL,
            "seed_candidate_limit": SEED_CANDIDATE_LIMIT,
            "seed_candidate_timeout_seconds": SEED_CANDIDATE_TIMEOUT,
            "seed_candidate_total_seconds": SEED_CANDIDATE_TOTAL,
            "seed_reevaluation_timeout_seconds": SEED_REEVALUATION_TIMEOUT,
            "seed_reevaluation_total_seconds": SEED_REEVALUATION_TOTAL,
            "strong_seed_secondary_pages": 3,
            "weak_seed_secondary_pages": 0,
            "transient_retry_delay_seconds": TRANSIENT_RETRY_DELAY_SECONDS,
        },
        "transient_retry": {
            "enabled": bool(second_chance.get("enabled")),
            "attempted": int(second_chance.get("attempted") or 0),
            "retries": int(second_chance.get("transient_retries") or 0),
            "dns_retries": int(second_chance.get("dns_retries") or 0),
            "failure_kind_counts": dict(second_chance.get("failure_kind_counts") or {}),
        },
        "g4_name_postcode": {
            "enabled": bool(args.allow_name_postcode),
            "would_publish": len(name_postcode_audit_rows),
            "audit_path": str(name_postcode_audit_path),
        },
        "g4_registry_floor": {
            "enabled": bool(args.allow_registry_floor),
            "would_publish": len(registry_floor_audit_rows),
            "audit_path": str(registry_floor_audit_path),
        },
        "g4_related_demoted_audit": {
            "rows": len(related_demoted_audit_rows),
            "audit_path": str(related_demoted_audit_path),
        },
        "g4_name_variants": {"enabled": bool(args.include_name_variants)},
        "name_derived_homepage_only": discovery_fetch_metrics["name_derived_homepage_only"],
        "enrichment_attempted": discovery_fetch_metrics["enrichment_attempted"],
        "enrichment_failed": discovery_fetch_metrics["enrichment_failed"],
        **{key: int(discovery_fetch_metrics.get(key) or 0) for key in SEED_RUN_COUNTER_KEYS},
        "failed_to_not_available_by_reason": dict(discovery_fetch_metrics["failed_to_not_available_by_reason"]),
        "mean_requests_per_candidate_by_source": mean_requests_by_source,
        "requests_by_source": dict(discovery_fetch_metrics["requests_by_source"]),
        "candidate_counts_by_source": dict(discovery_fetch_metrics["candidate_counts_by_source"]),
        "run_budget_seconds": args.run_budget_seconds,
        "run_budget_source": args.run_budget_source,
        "domain_conflicts": len(domain_conflicts),
        "shared_registry_declared_domains": int(domain_uniqueness_report.get("shared_registry_declared_domains") or 0),
        "source_yield": {source: dict(counts) for source, counts in sorted(source_yield_detail.items())},
        "nav": {
            "path": args.nav_index,
            "complete": bool(nav_metadata and nav_metadata.get("complete") and nav_index),
            "built_at": nav_metadata.get("built_at") if nav_metadata else None,
            "age_days": nav_metadata.get("age_days") if nav_metadata else None,
            "freshness_warning": nav_warning,
            "stale": bool(nav_metadata.get("stale")) if nav_metadata else False,
        },
    }
    third_party_news_report = _aggregate_third_party_news_report(
        third_party_news_metrics_by_org,
        enabled=third_party_news_enabled(),
    )
    operations["third_party_news"] = third_party_news_report
    operations["company_site_egress_breaker"] = site_egress_breaker.report()
    empty_available_guard_report = {
        "enabled": empty_available_guard_enabled(),
        "rows_rewritten": int(empty_available_guard_counts.get("rows_rewritten") or 0),
    }
    operations["empty_available_guard"] = empty_available_guard_report
    operations["empty_available_guard_rows"] = empty_available_guard_report["rows_rewritten"]
    report = {
        "run_id": args.run_id,
        "started_at": started_at,
        "completed_at": completed_at,
        "envelope_shape": args.envelope_shape,
        "full_envelope_path": str(full_output_path) if full_output_path else None,
        "output_path": str(Path(args.output).resolve()),
        "profiles_output_path": str(Path(args.profiles_output).resolve()),
        "viewer_path": str(viewer_path.resolve()),
        "viewer_error": viewer_error,
        "expected_count": effective_expected_count,
        "emitted_envelopes": emitted_count,
        "resumed_profiles": resumed_profiles,
        "profiles_fetched_this_run": len(pending_profiles),
        "modules": requested_modules,
        "registry": registry_metadata,
        "network_preflight": preflight,
        "company_site_egress_breaker": site_egress_breaker.report(),
        "warnings": [nav_warning] if nav_warning else [],
        "empty_available_guard": empty_available_guard_report,
        "operations": operations,
        "failed_to_not_available_by_reason": dict(discovery_fetch_metrics["failed_to_not_available_by_reason"]),
        "validation": validation,
        "first_run": first_run,
        "changes": len(changes),
        "previous_profiles": args.previous_profiles,
        "previous_profiles_overlap": previous_profiles_overlap,
        "aborted": {
            "signal": abort_state["signal"],
            "at": abort_state["at"],
            "exception": abort_state["exception"],
            "finished_profiles": finished_profiles_count,
            "fallback_profiles": fallback_profiles,
        },
        "cache": {"path": args.cache, "build": cache_lookup.manifest if cache_lookup else None, "stats": dict(cache_stats), "material_changes": len(material_cache_changes), "source_retrieval_times": sorted({key for item in (cache_lookup.records.values() if cache_lookup else []) for key in (item.get("source_retrieval_times") or {})})},
        "search": {"enabled": bool(args.search_fill), "max_queries": max(0, args.search_budget), "wall_cap_seconds": round(search_wall_cap, 3), "configured_members": len(search_pool.members), "skipped_no_key": int(search_stats.get("skipped_no_key") or 0), "stats": dict(search_stats), "results_persisted": search_cache_persisted, "cache_path": str(search_cache_path) if search_cache_persisted else None, "replay_enabled": search_replay_enabled, "default_off": not args.search_fill},
        "search_fill": {"enabled": bool(args.search_fill), "budget": max(0, args.search_budget), "configured_members": len(search_pool.members), "skipped_no_key": int(search_stats.get("skipped_no_key") or 0), "stats": dict(search_stats), "cache_path": str(search_cache_path) if search_cache_persisted else None, "replay_enabled": search_replay_enabled, "default_off": not args.search_fill},
        "discovery": operations["discovery"],
        "registry_live_failures": registry_live_failures,
        "discovery_priority": discovery_priority,
    }
    Path(args.report).parent.mkdir(parents=True, exist_ok=True)
    Path(args.report).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    print(f"output_path={Path(args.output).resolve()}")
    print(f"viewer_path={viewer_path.resolve()}")
    raise SystemExit(0 if validation["passed"] else 1)


if __name__ == "__main__":
    try:
        main()
    except SystemExit as exc:
        # After a signal the outputs are written; do not wait for in-flight network threads.
        if not _SIGNAL_RECEIVED:
            raise
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(exc.code if isinstance(exc.code, int) else 1)
