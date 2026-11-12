from __future__ import annotations

import re
import os
import time
from collections import Counter
from urllib.parse import urlparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from concurrent.futures import TimeoutError as FutureTimeout
from datetime import datetime, timezone
from typing import Any, Callable, Iterable

from ..cache.universe import CACHE_SCHEMA_VERSION
from ..core.identity import apply_g4_site_social_links, apply_website_identity_gate
from ..web.name_index import load_registry_name_index, registry_name_key_count
from ..registry.sampling import stratum
from ..web.candidates import (
    NAME_DOMAIN_LIMIT,
    name_candidate_refinements_enabled,
    name_domain_variant_is_partial,
    name_domain_variants,
    name_variant_slugs,
)
from ..web.first_party import assess_first_party_ownership, assess_g4_ownership, detect_related_only_site, final_website_publish_gate
from ..web.website import HostRequestPolicy, classify_company_site_fetch, fetch_website, normalize_homepage, registered_domain, resolve_host

FREE_EMAIL_DOMAINS = {"gmail.com", "outlook.com", "hotmail.com", "yahoo.com", "icloud.com", "proton.me", "online.no"}
HOST_EMAIL_DOMAINS = {"brreg.no", "nav.no", "altinn.no", "regnskap-norge.no"}
STRONG_CANDIDATE_SOURCES = frozenset({
    "registry_website",
    "registry_email_domain",
    "subunit_website_or_email_domain",
    "nav_employer_homepage",
    "nav_contact_email_domain",
})
HTTPS_PREFERENCE_ENV = "SIGNALPOST_HTTPS_PREFERENCE"


def https_preference_enabled(env: dict[str, str] | None = None) -> bool:
    """Prefer HTTPS for explicit HTTP candidates unless explicitly rolled back."""
    values = env if env is not None else os.environ
    return str(values.get(HTTPS_PREFERENCE_ENV, "1")).strip() != "0"


def _email_domain(value: Any) -> str:
    text = str(value or "").strip().casefold()
    return text.rsplit("@", 1)[-1] if "@" in text else ""


def candidate_domains(
    record: dict[str, Any],
    *,
    nav_index: dict[str, dict[str, Any]] | None = None,
    subunit_domains: dict[str, list[str]] | None = None,
    include_name_variants: bool = False,
    allowed_sources: Iterable[str] | None = None,
) -> list[dict[str, str]]:
    """Return registry/NAV/name candidates in strongest-first order."""
    # Candidate enumeration is also the natural batch setup point. Loading the
    # optional immutable index here lets callers that pre-resolve candidates do
    # so before their per-record deadline clock starts.
    load_registry_name_index()
    registry_name_key_count(record.get("name"))
    found: list[dict[str, str]] = []
    seen: set[str] = set()
    seed_candidates_added = 0
    deferred_seed_candidates: list[tuple[Any, dict[str, Any]]] = []
    allowed_source_set = {str(source) for source in allowed_sources} if allowed_sources is not None else None

    def add(value: Any, source: str, related_only: bool = False, metadata: dict[str, Any] | None = None) -> None:
        nonlocal seed_candidates_added
        if allowed_source_set is not None and source not in allowed_source_set:
            return
        if source == "candidate_seed_file" and seed_candidates_added >= SEED_CANDIDATE_LIMIT:
            return
        normalized = normalize_homepage(str(value or ""))
        if not normalized:
            return
        domain = registered_domain(normalized)
        if not domain:
            return
        if domain in seen:
            existing = next((item for item in found if item.get("domain") == domain), None)
            if existing and metadata and metadata.get("wikidata_social_links"):
                existing["wikidata_social_links"] = metadata["wikidata_social_links"]
                existing["wikidata_proof"] = metadata.get("wikidata_proof")
            if source == "candidate_seed_file":
                existing_seed = next(
                    (item for item in found if item.get("domain") == domain and item.get("source") == "candidate_seed_file"),
                    None,
                )
                if existing_seed:
                    merged = set(existing_seed.get("seed_sources") or [])
                    merged.update(metadata.get("seed_sources") or [])
                    existing_seed["seed_sources"] = sorted(merged)
                elif existing and (
                    str(existing.get("source") or "").startswith("name_derived")
                    or existing.get("source") == "name_variant"
                ):
                    # Keep the name-derived candidate in its original position
                    # and tier.  A seed nomination for the same domain is a
                    # separate deferred second look, not a promotion.
                    seed_candidate = {
                        "url": normalized,
                        "domain": domain,
                        "source": "candidate_seed_file",
                        "related_only": str(related_only).lower(),
                        "seed_sources": sorted(set(metadata.get("seed_sources") or [])),
                    }
                    found.append(seed_candidate)
                    seed_candidates_added += 1
            return
        seen.add(domain)
        candidate = {"url": normalized, "domain": domain, "source": source, "related_only": str(related_only).lower()}
        if metadata:
            for key in ("part_of_name", "wikidata_social_links", "wikidata_proof", "seed_sources"):
                if metadata.get(key):
                    candidate[key] = metadata[key]
        found.append(candidate)
        if source == "candidate_seed_file":
            seed_candidates_added += 1

    raw = record.get("raw") if isinstance(record.get("raw"), dict) else {}
    add(record.get("website") or raw.get("hjemmeside") or raw.get("Hjemmeside"), "registry_website")
    domain = _email_domain(record.get("email") or raw.get("epostadresse") or raw.get("Epostadresse"))
    if domain and domain not in FREE_EMAIL_DOMAINS and domain not in HOST_EMAIL_DOMAINS:
        add("https://" + domain, "registry_email_domain")
    for item in (subunit_domains or {}).get(str(record.get("organisation_number")), []):
        add(item, "subunit_website_or_email_domain")
    locations = (((record.get("evidence") or {}).get("locations") or {}).get("value") or {}).get("locations") or []
    for location in locations:
        if not isinstance(location, dict):
            continue
        add(location.get("website"), "subunit_website_or_email_domain")
        location_email = location.get("email") or location.get("epostadresse") or location.get("Epostadresse")
        location_domain = _email_domain(location_email)
        if location_domain and location_domain not in FREE_EMAIL_DOMAINS and location_domain not in HOST_EMAIL_DOMAINS:
            add("https://" + location_domain, "subunit_website_or_email_domain")
    nav = (nav_index or {}).get(str(record.get("organisation_number")), {})
    for homepage in nav.get("homepages") or []:
        add(homepage, "nav_employer_homepage")
    for email_domain in nav.get("contact_email_domains") or []:
        add("https://" + str(email_domain), "nav_contact_email_domain")
    for item in record.get("_external_website_candidates") or []:
        if isinstance(item, dict):
            if str(item.get("source") or "") == "candidate_seed_file":
                deferred_seed_candidates.append((
                    item.get("url"),
                    {
                        "seed_sources": item.get("seed_sources"),
                    },
                ))
                continue
            add(
                item.get("url"),
                str(item.get("source") or "external_candidate"),
                metadata={
                    "wikidata_social_links": item.get("wikidata_social_links"),
                    "wikidata_proof": item.get("wikidata_proof"),
                    "seed_sources": item.get("seed_sources"),
                },
            )
    name_refinements = name_candidate_refinements_enabled()
    name_candidates_added = 0
    for variant in name_domain_variants(record.get("name"), include_com=True):
        if name_refinements and name_candidates_added >= NAME_DOMAIN_LIMIT:
            break
        before = len(found)
        if variant.endswith(".com"):
            add("https://" + variant, "name_derived_distinctive_com", metadata={"part_of_name": name_domain_variant_is_partial(record.get("name"), variant)})
        else:
            add("https://" + variant + ".no", "name_derived_no", metadata={"part_of_name": name_domain_variant_is_partial(record.get("name"), variant)})
        if len(found) > before:
            name_candidates_added += 1
    if include_name_variants:
        added_variants = 0
        for variant in name_variant_slugs(record.get("name")):
            before = len(found)
            hostname = variant if variant.endswith(".com") else variant + ".no"
            add("https://" + hostname, "name_variant", metadata={"part_of_name": name_domain_variant_is_partial(record.get("name"), variant)})
            if len(found) > before:
                added_variants += 1
            if added_variants >= 2:
                break
    # S47 fill-only rule: seed nominations are appended after every non-seed
    # source, including name-derived candidates.  process_record() therefore
    # can stop before this block whenever any stronger source publishes.
    for value, metadata in deferred_seed_candidates:
        add(value, "candidate_seed_file", metadata=metadata)
    return found


def _contact_fields(profile: dict[str, Any], website: dict[str, Any]) -> dict[str, Any]:
    value = website.get("value") or {}
    text = " ".join(str(value.get(key) or "") for key in ("title", "description", "main_text_excerpt", "identity_text_excerpt"))
    raw = profile.get("raw") or {}
    registry_email = str(profile.get("email") or raw.get("epostadresse") or raw.get("Epostadresse") or "").casefold()
    emails = sorted(set(re.findall(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", text, flags=re.I)))
    phones = re.findall(r"(?<!\d)(?:\+47[ .]?)?\d{2}(?:[ .]?\d{2}){3}(?!\d)", text)
    registry_digits = re.sub(r"\D", "", str(profile.get("phone") or raw.get("telefon") or raw.get("Telefon") or ""))
    email_match = registry_email and any(item.casefold() == registry_email for item in emails)
    phone_match = registry_digits and any(re.sub(r"\D", "", item).endswith(registry_digits[-8:]) for item in phones)
    return {"email": registry_email if email_match else None, "phone": next((item for item in phones if phone_match), None), "address": None, "matched_registry": bool(email_match or phone_match)}


def _resolve_domain(domain: str) -> dict[str, Any]:
    return resolve_host(domain)


def _candidate_resolution_info(candidate: dict[str, Any], resolved: dict[str, Any] | None) -> dict[str, Any] | None:
    if resolved is None:
        return None
    domain = str(candidate.get("domain") or "")
    host = (urlparse(str(candidate.get("url") or "")).hostname or "").casefold()
    for key in (host, domain, f"www.{domain}" if domain else ""):
        if not key or key not in resolved:
            continue
        value = resolved[key]
        if isinstance(value, dict):
            return {"resolved": bool(value.get("resolved")), "failure_class": value.get("failure_class"), "failure_kind": value.get("failure_kind")}
        return {"resolved": bool(value), "failure_class": None if value else "permanent", "failure_kind": None if value else "resolution"}
    return None


def usable_candidate_url(candidate: dict[str, Any], resolved: dict[str, Any] | None) -> str | None:
    """Pick the host form that actually resolves (as listed, apex, then www); None if none does."""
    url = str(candidate.get("url") or "")
    if resolved is None:
        return url
    domain = str(candidate.get("domain") or "")
    host = (urlparse(url).hostname or "").casefold()
    for key, candidate_url in ((host, url), (domain, "https://" + domain + "/"), ("www." + domain, "https://www." + domain + "/")):
        if not key or key not in resolved:
            continue
        info = _candidate_resolution_info({**candidate, "url": "https://" + key + "/", "domain": domain}, {key: resolved[key]}) or {}
        if info.get("resolved") or info.get("failure_class") == "transient":
            return candidate_url
    return None


def pre_resolve_domains(
    records: Iterable[dict[str, Any]],
    *,
    nav_index: dict[str, dict[str, Any]] | None = None,
    subunit_domains: dict[str, list[str]] | None = None,
    workers: int = 256,
    include_name_variants: bool = False,
    allowed_sources: Iterable[str] | None = None,
) -> dict[str, dict[str, Any]]:
    domains: set[str] = set()
    for record in records:
        for candidate in candidate_domains(record, nav_index=nav_index, subunit_domains=subunit_domains, include_name_variants=include_name_variants, allowed_sources=allowed_sources):
            domain = candidate.get("domain")
            if not domain:
                continue
            domains.add(domain)
            domains.add("www." + domain)
            host = (urlparse(candidate.get("url") or "").hostname or "").casefold()
            if host:
                domains.add(host)
    result: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = {pool.submit(_resolve_domain, domain): domain for domain in sorted(domains)}
        for future in as_completed(futures):
            domain = futures[future]
            try:
                result[domain] = future.result()
            except OSError:
                result[domain] = {"resolved": False, "failure_kind": "resolution", "failure_class": "permanent"}
    return result


def _is_name_derived_source(source: Any) -> bool:
    return str(source or "").startswith("name_derived") or str(source or "") == "name_variant"


def _part_name_proof(identity: dict[str, Any], first_party: dict[str, Any], g4: dict[str, Any]) -> bool:
    """Require full-name or registry-contact proof for a partial name guess."""
    identity_assessment = (identity.get("value") or {}).get("identity_assessment") or {}
    g4_signals = g4.get("g4_signals") or {}
    signals = first_party.get("signals") or {}
    full_name = bool(
        g4_signals.get("legal_name_all_tokens")
        or (g4_signals.get("registry_declared") or {}).get("full_name_phrase")
        or (identity_assessment.get("status") == "exact" and float(identity_assessment.get("score") or 0.0) >= 0.95)
    )
    registry_contact = bool(signals.get("phone_match") or signals.get("registry_email_domain_match"))
    return full_name or registry_contact


def _candidate_failure_reason(candidate: dict[str, Any]) -> str | None:
    """Classify a name-derived candidate failure for honest run metrics."""
    first_party = candidate.get("first_party") or {}
    g4 = candidate.get("g4") or {}
    if str(candidate.get("website_status") or "") == "blocked":
        return None
    if first_party.get("status") == "insufficient_evidence" or g4.get("status") == "insufficient_evidence":
        return "insufficient_evidence"
    website_status = str(candidate.get("website_status") or "")
    try:
        status_code = int(candidate.get("status_code") or 0)
    except (TypeError, ValueError):
        status_code = 0
    if candidate.get("failure_kind") == "resolution" and candidate.get("failure_class") != "transient":
        return "nxdomain"
    if website_status == "not_found" or status_code in {404, 410}:
        return "http_404_410"
    if candidate.get("failure_kind") == "connect":
        return "connect"
    if candidate.get("failure_kind") == "timeout" or candidate.get("homepage_timed_out"):
        return "timeout"
    if candidate.get("state") == "not_available":
        return "not_available"
    return None


def _failed_to_not_available_reason(candidate_results: list[dict[str, Any]]) -> str | None:
    """Return a demotion reason when no strong source failed the entrant."""
    if not candidate_results:
        return "no_candidates"
    if any(
        str(item.get("source") or "") in STRONG_CANDIDATE_SOURCES and str(item.get("state") or "") == "failed"
        for item in candidate_results
    ):
        return None
    name_candidates = [item for item in candidate_results if _is_name_derived_source(item.get("source"))]
    if not name_candidates:
        return None
    reasons = [_candidate_failure_reason(item) for item in name_candidates]
    if not all(reason for reason in reasons):
        return None
    # Keep one deterministic counter per company.  The priority makes mixed
    # NXDOMAIN/timeout guesses easy to read without inflating row counts.
    for reason in ("http_404_410", "nxdomain", "connect", "timeout", "insufficient_evidence", "not_available"):
        if reason in reasons:
            return reason
    return None


def _final_state(candidate_results: list[dict[str, Any]], *, published: bool) -> str:
    if published:
        return "available"
    states = [str(item.get("state") or "") for item in candidate_results]
    if not states or all(state == "not_available" for state in states):
        return "not_available"
    # A failed registry/NAV-linked source remains a real source failure even if
    # a guessed candidate was merely ambiguous.  Name-derived failures alone
    # do not establish an entrant error.
    if any(
        str(item.get("source") or "") in STRONG_CANDIDATE_SOURCES and str(item.get("state") or "") == "failed"
        for item in candidate_results
    ):
        return "failed"
    if _failed_to_not_available_reason(candidate_results):
        return "not_available"
    if any(state == "ambiguous" for state in states):
        return "ambiguous"
    if any(state == "blocked" for state in states) and all(state in {"blocked", "not_available"} for state in states):
        return "blocked"
    if any(state == "failed" for state in states):
        return "not_available"
    return "ambiguous"


NAME_DERIVED_TIMEOUT = 10.0
NAME_DERIVED_TOTAL = 9.0
REGISTRY_TIER_TIMEOUT = 15.0
REGISTRY_TIER_TOTAL = 25.0
SEED_CANDIDATE_TIMEOUT = 10.0
SEED_CANDIDATE_TOTAL = 9.0
SEED_CANDIDATE_LIMIT = 2
STRONG_SEED_SOURCE_TAGS = frozenset({"crawl_orgnr", "commoncrawl"})
# A same-domain seed re-evaluation is a second look at a domain that already
# paid for the name-derived homepage attempt. It gets the name tier's complete
# per-candidate clock and is not charged against the ordinary deferred-seed
# sub-budget.
SEED_REEVALUATION_TIMEOUT = NAME_DERIVED_TIMEOUT
SEED_REEVALUATION_TOTAL = NAME_DERIVED_TOTAL


def _is_seed_candidate(candidate: dict[str, Any]) -> bool:
    return str(candidate.get("source") or "") == "candidate_seed_file"


def _candidate_fetch_key(candidate: dict[str, Any]) -> tuple[str, str]:
    """Keep a deferred seed look distinct from the main same-domain attempt."""
    return str(candidate.get("source") or ""), str(candidate.get("domain") or "")


def _is_seed_reevaluation(candidate: dict[str, Any], seed_reevaluation_domains: set[str]) -> bool:
    return _is_seed_candidate(candidate) and str(candidate.get("domain") or "") in seed_reevaluation_domains


def _seed_secondary_page_limit(candidate: dict[str, Any]) -> int:
    """Give only org-number-backed seeds the deeper identity crawl."""
    tags = {str(tag) for tag in candidate.get("seed_sources") or []}
    return 3 if tags & STRONG_SEED_SOURCE_TAGS else 0


def _compact_candidate_diagnostic(value: Any, *, key: str | None = None) -> Any:
    """Keep audit diagnostics bounded after the gate has consumed page evidence."""
    if isinstance(value, dict):
        return {str(child_key): _compact_candidate_diagnostic(child_value, key=str(child_key)) for child_key, child_value in value.items()}
    if isinstance(value, list):
        return [_compact_candidate_diagnostic(item) for item in value[:64]]
    if isinstance(value, str) and key == "evidence_span":
        return value[:1200]
    return value


def _call_fetcher(
    fetcher: Callable[..., tuple[dict[str, Any], dict[str, Any]]],
    url: str,
    *,
    timeout: float,
    request_policy: HostRequestPolicy | None,
    max_secondary_pages: int = 1,
    max_total_seconds: float | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    kwargs: dict[str, Any] = {
        "timeout": timeout,
        "request_policy": request_policy,
        "max_secondary_pages": max_secondary_pages,
    }
    if max_total_seconds is not None:
        kwargs["max_total_seconds"] = max_total_seconds
    try:
        return fetcher(url, **kwargs)
    except TypeError:
        kwargs.pop("max_total_seconds", None)
        try:
            return fetcher(url, **kwargs)
        except TypeError:
            kwargs.pop("max_secondary_pages", None)
            return fetcher(url, **kwargs)


def fetch_with_http_fallback(
    fetcher: Callable[..., tuple[dict[str, Any], dict[str, Any]]],
    url: str,
    *,
    timeout: float,
    request_policy: HostRequestPolicy | None,
    max_secondary_pages: int = 1,
    max_total_seconds: float | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Prefer https deterministically and retry plain http once when needed.

    Many small Norwegian company sites still answer only on http (the starter pipeline
    normalised registry-listed sites that way); without this fallback they were lost.
    """
    supplied_url = str(url or "")
    upgraded_from_http = supplied_url.casefold().startswith("http://")
    if upgraded_from_http and https_preference_enabled():
        primary_url = "https://" + supplied_url[len("http://"):]
        fallback_url = supplied_url
    elif upgraded_from_http:
        primary_url = supplied_url
        fallback_url = ""
    else:
        primary_url = supplied_url
        fallback_url = "http://" + supplied_url[len("https://"):] if supplied_url.casefold().startswith("https://") else ""
    evidence, metrics = _call_fetcher(
        fetcher,
        primary_url,
        timeout=timeout,
        request_policy=request_policy,
        max_secondary_pages=max_secondary_pages,
        max_total_seconds=max_total_seconds,
    )
    if fallback_url and evidence.get("status") in {"failed", "source_error"} and (metrics.get("failure_kind") != "resolution" or upgraded_from_http):
        fallback_evidence, fallback_metrics = _call_fetcher(
            fetcher,
            fallback_url,
            timeout=timeout,
            request_policy=request_policy,
            max_secondary_pages=max_secondary_pages,
            max_total_seconds=max_total_seconds,
        )
        merged = {key: (int(metrics.get(key) or 0) + int(fallback_metrics.get(key) or 0)) if key in {"requests", "bytes"} else fallback_metrics.get(key, metrics.get(key)) for key in set(metrics) | set(fallback_metrics)}
        if fallback_evidence.get("status") not in {"failed", "source_error"}:
            return fallback_evidence, merged
        return evidence, merged
    return evidence, metrics


def process_record(
    record: dict[str, Any],
    *,
    nav_index: dict[str, dict[str, Any]] | None = None,
    subunit_domains: dict[str, list[str]] | None = None,
    request_policy: HostRequestPolicy | None = None,
    timeout: float = 12.0,
    fetcher: Callable[..., tuple[dict[str, Any], dict[str, Any]]] = fetch_website,
    gate: str = "g3",
    resolved_domains: dict[str, Any] | None = None,
    max_seconds: float | None = None,
    allow_name_postcode: bool = True,
    allow_registry_floor: bool = True,
    include_name_variants: bool = False,
    allowed_sources: Iterable[str] | None = None,
) -> dict[str, Any]:
    if gate not in {"g3", "g4"}:
        raise ValueError("gate must be g3 or g4")
    # The optional local registry index is immutable support data. Prepare it
    # before the per-company discovery clock starts so a JSON decompression or
    # first-use parse cannot consume the existing fetch/deadline budget.
    load_registry_name_index()
    started = time.monotonic()
    candidates = candidate_domains(
        record,
        nav_index=nav_index,
        subunit_domains=subunit_domains,
        include_name_variants=include_name_variants,
        allowed_sources=allowed_sources,
    )
    for item in candidates:
        resolution = _candidate_resolution_info(item, resolved_domains)
        if resolution and resolution.get("failure_class"):
            item["failure_class"] = resolution["failure_class"]
        usable = usable_candidate_url(item, resolved_domains)
        if usable:
            item["url"] = usable
    candidate_results: list[dict[str, Any]] = []
    evidence: dict[str, Any] = {}
    metrics: dict[str, Any] = {}
    future: Any = None
    website_record = None
    gate_record = None
    first_party = None
    website_g4_record = None
    g4_gate_record = None
    requests = bytes_received = 0
    source_times: dict[str, str] = {}
    source_yield: Counter[str] = Counter()
    source_yield_detail: dict[str, Counter[str]] = {}
    source_request_totals: Counter[str] = Counter()
    source_candidate_counts: Counter[str] = Counter()
    source_generated_counts: Counter[str] = Counter()
    site_fetch_attempts: list[dict[str, Any]] = []
    name_derived_homepage_only = 0
    enrichment_attempted = 0
    enrichment_failed = 0
    seed_phase_started: float | None = None
    seed_budget_exhausted = False
    seed_candidates_skipped = 0
    seeds_consulted = 0
    seeds_skipped_other_source_won = 0
    seeds_published = 0
    seed_fetch_errors = 0
    seed_fetch_timeouts = 0
    seed_re_evaluations = 0
    seed_re_evaluation_published = 0
    for candidate in candidates:
        source_yield_detail.setdefault(candidate["source"], Counter())["candidates"] += 1
        source_generated_counts[candidate["source"]] += 1
    deadline_hit = False
    prefetched: dict[tuple[str, str], tuple[dict[str, Any], dict[str, Any]]] = {}
    futures: dict[tuple[str, str], Any] = {}
    future_deadlines: dict[tuple[str, str], float | None] = {}
    seed_reevaluation_domains = {
        str(candidate.get("domain") or "")
        for candidate in candidates
        if _is_name_derived_source(candidate.get("source"))
    }
    fetch_candidates = [
        candidate
        for candidate in candidates
        if candidate.get("related_only") != "true" and usable_candidate_url(candidate, resolved_domains) is not None
    ]
    main_fetch_candidates = [candidate for candidate in fetch_candidates if not _is_seed_candidate(candidate)]
    # Non-seed candidates retain the existing eager prefetch behavior. Seeds are
    # deliberately excluded from this pool and are submitted only after the
    # complete non-seed list has failed to publish a website. This keeps seed
    # work from occupying a slot ahead of a registry/Wikidata/name candidate.
    try:
        max_inflight_candidates = max(1, int(os.environ.get("SIGNALPOST_CANDIDATE_INFLIGHT", "3")))
    except ValueError:
        max_inflight_candidates = 3
    pool_candidates = main_fetch_candidates or fetch_candidates
    fetch_pool = ThreadPoolExecutor(max_workers=max(1, min(len(pool_candidates), max_inflight_candidates))) if pool_candidates else None
    if fetch_pool:
        for candidate in fetch_candidates:
            url = candidate["url"]
            fetch_key = _candidate_fetch_key(candidate)
            if fetch_key in futures:
                continue
            if candidate.get("source") == "name_variant" or _is_seed_candidate(candidate):
                # Variants are submitted only after the primary name slug has
                # been observed not to load a live page. Seeds wait until every
                # non-seed candidate has had its chance, so they cannot occupy
                # the in-flight pool ahead of the main discovery phase.
                continue
            tier_name_derived = str(candidate["source"]).startswith("name_derived") or candidate.get("source") == "name_variant"
            tier_timeout = min(timeout, NAME_DERIVED_TIMEOUT) if tier_name_derived else min(timeout, REGISTRY_TIER_TIMEOUT)
            tier_total = NAME_DERIVED_TOTAL if tier_name_derived else REGISTRY_TIER_TOTAL
            max_secondary_pages = 0 if tier_name_derived else 1
            max_total_seconds = tier_total if tier_name_derived else 8.0
            futures[fetch_key] = fetch_pool.submit(
                fetch_with_http_fallback,
                fetcher,
                url,
                timeout=tier_timeout,
                request_policy=request_policy,
                max_secondary_pages=max_secondary_pages,
                max_total_seconds=max_total_seconds,
            )
            # Name-derived total time starts when its worker starts the fetch;
            # fetch_website enforces that clock internally. Registry candidates
            # retain their existing submit-time outer cap.
            future_deadlines[fetch_key] = None if tier_name_derived else time.monotonic() + tier_total

    seed_skip_recorded = False

    def record_seeds_skipped_for_winner() -> None:
        """Record the fill-only short-circuit without fetching any seed URL."""
        nonlocal seed_skip_recorded, seeds_skipped_other_source_won
        if seed_skip_recorded:
            return
        seed_skip_recorded = True
        for seed in (candidate for candidate in candidates if _is_seed_candidate(candidate)):
            seeds_skipped_other_source_won += 1
            candidate_results.append({
                "source": seed["source"],
                "domain": seed["domain"],
                "requested_url": seed["url"],
                "website_status": "not_available",
                "state": "not_available",
                "block_reason": "other_source_published",
                "fetch_attempted": False,
                "seed_sources": seed.get("seed_sources") or [],
            })

    try:
        for candidate in candidates:
            if candidate.get("related_only") == "true":
                continue
            if candidate.get("source") == "name_variant":
                primary_live = any(
                    str(item.get("source") or "") in {"name_derived_no", "name_derived_distinctive_com"}
                    and item.get("website_status") == "available"
                    for item in candidate_results
                )
                if primary_live:
                    candidate_results.append({
                        "source": candidate["source"],
                        "domain": candidate["domain"],
                        "requested_url": candidate["url"],
                        "website_status": "not_available",
                        "state": "not_available",
                        "block_reason": "primary_name_domain_live",
                        "identity": None,
                        "first_party": {"publishable": False, "status": "not_checked"},
                    })
                    continue
            is_seed = _is_seed_candidate(candidate)
            seed_reevaluation = _is_seed_reevaluation(candidate, seed_reevaluation_domains)
            if is_seed:
                seeds_consulted += 1
                if seed_reevaluation:
                    seed_re_evaluations += 1
            if is_seed and not seed_reevaluation:
                if seed_phase_started is None:
                    seed_phase_started = time.monotonic()
                if time.monotonic() - seed_phase_started >= SEED_CANDIDATE_TOTAL:
                    seed_budget_exhausted = True
                    seed_candidates_skipped += 1
                    candidate_results.append({
                        "source": candidate["source"],
                        "domain": candidate["domain"],
                        "requested_url": candidate["url"],
                        "website_status": "not_available",
                        "state": "not_available",
                        "block_reason": "seed_sub_budget_exhausted",
                        "fetch_attempted": False,
                        "seed_sources": candidate.get("seed_sources") or [],
                    })
                    continue
            chosen_url = usable_candidate_url(candidate, resolved_domains)
            if chosen_url is None:
                resolution = _candidate_resolution_info(candidate, resolved_domains) or {}
                candidate_results.append({"source": candidate["source"], "domain": candidate["domain"], "requested_url": candidate["url"], "website_status": "failed", "state": "not_available", "failure_kind": resolution.get("failure_kind") or "resolution", "failure_class": resolution.get("failure_class") or "permanent", "fetch_attempted": False, "requests": 0, "identity": None, "first_party": {"publishable": False, "status": "not_checked"}, "seed_sources": candidate.get("seed_sources") or []})
                continue
            source_candidate_counts[candidate["source"]] += 1
            url = candidate["url"]
            fetch_key = _candidate_fetch_key(candidate)
            if fetch_key not in futures and fetch_pool is not None:
                tier_name_derived = str(candidate["source"]).startswith("name_derived") or candidate.get("source") == "name_variant"
                tier_timeout = (
                    min(timeout, SEED_REEVALUATION_TIMEOUT)
                    if seed_reevaluation
                    else min(timeout, SEED_CANDIDATE_TIMEOUT)
                    if is_seed
                    else min(timeout, NAME_DERIVED_TIMEOUT)
                    if tier_name_derived
                    else min(timeout, REGISTRY_TIER_TIMEOUT)
                )
                seed_remaining = SEED_CANDIDATE_TOTAL - (time.monotonic() - (seed_phase_started or time.monotonic())) if is_seed and not seed_reevaluation else None
                if is_seed and not seed_reevaluation and (seed_remaining is None or seed_remaining <= 0):
                    seed_budget_exhausted = True
                    seed_candidates_skipped += 1
                    candidate_results.append({
                        "source": candidate["source"],
                        "domain": candidate["domain"],
                        "requested_url": candidate["url"],
                        "website_status": "not_available",
                        "state": "not_available",
                        "block_reason": "seed_sub_budget_exhausted",
                        "fetch_attempted": False,
                        "seed_sources": candidate.get("seed_sources") or [],
                    })
                    continue
                futures[fetch_key] = fetch_pool.submit(
                    fetch_with_http_fallback,
                    fetcher,
                    url,
                    timeout=tier_timeout,
                    request_policy=request_policy,
                    max_secondary_pages=_seed_secondary_page_limit(candidate) if is_seed else 0 if tier_name_derived else 1,
                    max_total_seconds=(
                        SEED_REEVALUATION_TOTAL
                        if seed_reevaluation
                        else max(0.1, min(seed_remaining, 8.0))
                        if is_seed and seed_remaining is not None
                        else NAME_DERIVED_TOTAL
                        if tier_name_derived
                        else 8.0
                    ),
                )
                future_deadlines[fetch_key] = (
                    time.monotonic() + SEED_REEVALUATION_TOTAL
                    if seed_reevaluation
                    else (seed_phase_started or time.monotonic()) + SEED_CANDIDATE_TOTAL
                    if is_seed
                    else None
                    if tier_name_derived
                    else time.monotonic() + REGISTRY_TIER_TOTAL
                )
            if fetch_key not in prefetched:
                future = futures.get(fetch_key)
                wait_until = future_deadlines.get(fetch_key)
                if wait_until is None:
                    wait_until = time.monotonic() + NAME_DERIVED_TOTAL
                if max_seconds is not None:
                    wait_until = min(wait_until, started + max_seconds)
                try:
                    prefetched[fetch_key] = future.result(timeout=max(0.0, wait_until - time.monotonic())) if future is not None else ({"status": "failed", "note": "candidate was not submitted"}, {"requests": 0, "bytes": 0, "failure_kind": "timeout"})
                except FutureTimeout:
                    if is_seed and not seed_reevaluation:
                        seed_budget_exhausted = True
                        if max_seconds is not None and time.monotonic() >= started + max_seconds:
                            deadline_hit = True
                    elif not is_seed and not (str(candidate.get("source") or "").startswith("name_derived") or candidate.get("source") == "name_variant"):
                        deadline_hit = True
                    if future is not None:
                        future.cancel()
                    prefetched[fetch_key] = ({"status": "failed", "note": "candidate exceeded its total fetch budget"}, {"requests": 0, "bytes": 0, "failure_kind": "timeout", "homepage_timed_out": True})
                except Exception as exc:  # noqa: BLE001 - one candidate must not abort the company
                    failure_kind = "timeout" if isinstance(exc, TimeoutError) else "connect"
                    prefetched[fetch_key] = ({"status": "failed", "note": f"candidate fetch failed: {type(exc).__name__}"}, {"requests": 0, "bytes": 0, "failure_kind": failure_kind, "homepage_timed_out": bool(isinstance(exc, TimeoutError) and (str(candidate.get("source") or "").startswith("name_derived") or candidate.get("source") == "name_variant"))})
            evidence, metrics = prefetched.pop(fetch_key)
            futures.pop(fetch_key, None)
            future_deadlines.pop(fetch_key, None)
            future = None
            if is_seed:
                failure_kind = str(metrics.get("failure_kind") or "")
                if failure_kind == "timeout" or metrics.get("homepage_timed_out"):
                    seed_fetch_timeouts += 1
                elif evidence.get("status") in {"failed", "source_error"}:
                    seed_fetch_errors += 1
            site_fetch_attempts.append({
                "url": url,
                "outcome": classify_company_site_fetch(evidence, metrics),
                "error": str(metrics.get("error") or evidence.get("note") or "") or None,
            })
            requests += int(metrics.get("requests") or 0)
            bytes_received += int(metrics.get("bytes") or 0)
            source_times[candidate["source"]] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            detail = source_yield_detail.setdefault(candidate["source"], Counter())
            profile = {"organisation_number": record.get("organisation_number"), "name": record.get("name"), "website": record.get("website"), "raw": record.get("raw") or {}, "evidence": {}}
            identity = apply_website_identity_gate(profile, evidence)["website"]
            assessment = assess_first_party_ownership({**profile, "evidence": {"website": identity}}, identity, istat_gate=True)
            related = detect_related_only_site({**profile, "evidence": {"website": identity}}, identity)
            if related.get("related_only"):
                assessment = {
                    **assessment,
                    "publishable": False,
                    "status": "related_entity",
                    "related_only": related,
                    "reasons": [str(related.get("reason"))],
                }
            g4_assessment = assess_g4_ownership({**profile, "evidence": {"website": identity}}, identity, candidate_source=candidate["source"], g3_assessment=assessment, allow_name_postcode=allow_name_postcode, allow_registry_floor=allow_registry_floor) if gate == "g4" else {"publishable": False, "rule": None}
            name_derived = str(candidate["source"]).startswith("name_derived") or str(candidate["source"]) == "name_variant"
            enrichment_requests = 0
            if name_derived:
                name_derived_homepage_only += 1
            if name_derived and identity.get("status") == "available" and (assessment.get("publishable") or g4_assessment.get("publishable")):
                enrichment_attempted += 1
                try:
                    enriched, enrichment_metrics = _call_fetcher(
                        fetcher,
                        url,
                        timeout=min(6.0, max(0.1, float(timeout))),
                        request_policy=request_policy,
                        max_secondary_pages=4,
                        max_total_seconds=12.0,
                    )
                except Exception as exc:  # noqa: BLE001 - retain the lean publication
                    enriched, enrichment_metrics = {"status": "failed", "source_url": url, "value": {}}, {"requests": 0, "failure_kind": "connect", "error": type(exc).__name__}
                site_fetch_attempts.append({
                    "url": url,
                    "outcome": classify_company_site_fetch(enriched, enrichment_metrics),
                    "error": str(enrichment_metrics.get("error") or enriched.get("note") or "") or None,
                })
                enrichment_requests = int(enrichment_metrics.get("requests") or 0)
                requests += enrichment_requests
                bytes_received += int(enrichment_metrics.get("bytes") or 0)
                if enriched.get("status") == "available":
                    identity = apply_website_identity_gate(profile, enriched)["website"]
                    if enrichment_metrics.get("enrichment_failed"):
                        enrichment_failed += 1
                        value = identity.setdefault("value", {})
                        value.setdefault("crawl_errors", []).append({"error": "enrichment_failed"})
                else:
                    enrichment_failed += 1
                    value = identity.setdefault("value", {})
                    value.setdefault("crawl_errors", []).append({"error": "enrichment_failed", "detail": str(enrichment_metrics.get("error") or enrichment_metrics.get("failure_kind") or "unavailable")})
            source_request_totals[candidate["source"]] += int(metrics.get("requests") or 0) + enrichment_requests
            failure_class = metrics.get("failure_class") or metrics.get("retry_failure_class") or candidate.get("failure_class")
            part_name_proof = not candidate.get("part_of_name") or _part_name_proof(identity, assessment, g4_assessment)
            if candidate.get("part_of_name") and not part_name_proof:
                assessment = {
                    **assessment,
                    "publishable": False,
                    "status": "insufficient_evidence",
                    "reasons": [*(assessment.get("reasons") or []), "part-of-name domain lacks full legal-name or registry phone/email proof"],
                }
                g4_assessment = {
                    **g4_assessment,
                    "publishable": False,
                    "rule": None,
                    "reasons": [*(g4_assessment.get("reasons") or []), "part-of-name domain lacks full legal-name or registry phone/email proof"],
                }
            if (g4_assessment.get("g4_signals") or {}).get("unique_legal_name_domain"):
                identity_assessment = (identity.get("value") or {}).get("identity_assessment") or {}
                proofs = list(identity_assessment.get("proofs") or [])
                if "unique_legal_name_domain" not in proofs:
                    proofs.append("unique_legal_name_domain")
                identity_assessment["proofs"] = proofs
                identity_assessment["proof"] = "unique_legal_name_domain"
            final_publish_gate = final_website_publish_gate(
                profile,
                identity,
                candidate_source=candidate["source"],
                first_party=assessment,
                g4=g4_assessment,
            )
            candidate_results.append({"source": candidate["source"], "domain": candidate["domain"], "requested_url": candidate["url"], "final_url": (identity.get("value") or {}).get("final_url") or identity.get("source_url"), "page_title": (identity.get("value") or {}).get("title"), "website_status": identity.get("status"), "status_code": metrics.get("status_code"), "block_reason": identity.get("note") if identity.get("status") == "blocked" else None, "failure_kind": metrics.get("failure_kind"), "failure_class": failure_class, "homepage_timed_out": bool(metrics.get("homepage_timed_out")), "fetch_attempted": True, "requests": int(metrics.get("requests") or 0), "fetch_outcome": classify_company_site_fetch(evidence, metrics), "fetch_mode": "seed" if is_seed else "homepage_only" if name_derived else "full", "identity": _compact_candidate_diagnostic((identity.get("value") or {}).get("identity_assessment")), "first_party": _compact_candidate_diagnostic(assessment), "g4": _compact_candidate_diagnostic(g4_assessment), "final_publish_gate": _compact_candidate_diagnostic(final_publish_gate), "would_publish_name_postcode": bool(g4_assessment.get("would_publish_name_postcode")), "would_publish_registry_floor": bool(g4_assessment.get("would_publish_registry_floor")), "related_only": related, "part_of_name": bool(candidate.get("part_of_name")), "part_name_proof": part_name_proof, "wikidata_social_links": candidate.get("wikidata_social_links") or [], "wikidata_proof": candidate.get("wikidata_proof"), "seed_sources": candidate.get("seed_sources") or []})
            if identity.get("status") == "blocked":
                state = "blocked"
            elif identity.get("status") in {"failed", "source_error"}:
                state = "not_available" if failure_class == "permanent" else "failed"
            elif identity.get("status") in {"not_found", "not_available"}:
                state = "not_available"
            elif assessment.get("publishable") and final_publish_gate.get("publishable"):
                state = "available"
                detail["verified"] += 1
                detail["published"] += 1
                source_yield[candidate["source"]] += 1
                if is_seed:
                    seeds_published += 1
                    if seed_reevaluation:
                        seed_re_evaluation_published += 1
                else:
                    record_seeds_skipped_for_winner()
                website_record, gate_record, first_party = identity, identity.get("value", {}).get("identity_assessment"), assessment
                website_g4_record, g4_gate_record = identity, g4_assessment
                candidate_results[-1]["state"] = state
                break
            elif g4_assessment.get("publishable") and final_publish_gate.get("publishable"):
                state = "available"
                detail["verified"] += 1
                detail["published"] += 1
                if is_seed:
                    seeds_published += 1
                    if seed_reevaluation:
                        seed_re_evaluation_published += 1
                else:
                    record_seeds_skipped_for_winner()
                website_g4_record = identity
                published_url = g4_assessment.get("published_url")
                if published_url:
                    website_g4_record = {**identity, "source_url": published_url, "value": {**(identity.get("value") or {}), "final_url": published_url}}
                g4_gate_record = g4_assessment
                source_yield[f"{candidate['source']}:g4"] += 1
                candidate_results[-1]["gate"] = "g4"
                candidate_results[-1]["state"] = state
                break
            else:
                identity_assessment = (identity.get("value") or {}).get("identity_assessment") or {}
                entity_evidence = bool(
                    float(identity_assessment.get("score") or 0.0) >= 0.65
                    or (assessment.get("signals") or {}).get("address_match")
                    or (assessment.get("signals") or {}).get("phone_match")
                    or (assessment.get("signals") or {}).get("registry_email_domain_match")
                    or (assessment.get("signals") or {}).get("registry_website_match")
                )
                state = "ambiguous" if entity_evidence else "not_available"
                if identity.get("status") == "available":
                    detail["verified"] += 1
            candidate_results[-1]["state"] = state
    finally:
        if fetch_pool:
            for future in futures.values():
                future.cancel()
            fetch_pool.shutdown(wait=False, cancel_futures=True)
        prefetched.clear()
        futures.clear()
        future_deadlines.clear()
        evidence = {}
        metrics = {}
        future = None
        if request_policy:
            request_policy.clear_homepage_cache()
    if website_g4_record and not website_record:
        apply_g4_site_social_links(website_g4_record)
    org = str(record.get("organisation_number"))
    website_state = _final_state(candidate_results, published=bool(website_record))
    website_g4_state = "not_checked" if gate != "g4" else _final_state(candidate_results, published=bool(website_g4_record))
    if deadline_hit:
        if not website_record:
            website_state = "failed"
        if gate == "g4" and not website_g4_record:
            website_g4_state = "failed"
    website_value = (website_record or {}).get("value") or {}
    website_g4_value = (website_g4_record or {}).get("value") or {}
    social_value = website_value if website_record else website_g4_value
    social_links = social_value.get("social_links") or []
    social_state = "available" if social_links else ("blocked" if website_record else "not_checked")
    contact = _contact_fields(record, website_record or {}) if website_record else {}
    contact_state = "available" if contact.get("matched_registry") else ("not_available" if website_record else "not_checked")
    nav = (nav_index or {}).get(org)
    nav_complete = bool((nav_index or {}).get("_meta", {}).get("complete"))
    nav_state = "available" if nav and nav.get("ads") else "not_available" if nav_complete else "not_checked"
    failed_to_not_available_by_reason: Counter[str] = Counter()
    demotion_reason = _failed_to_not_available_reason(candidate_results)
    if demotion_reason and not website_record and website_state == "not_available":
        failed_to_not_available_by_reason[demotion_reason] += 1
    claims = {"official_website": website_value if website_state == "available" else {}, "official_website_g4": website_g4_value if website_g4_state == "available" else {}, "social_profiles": social_links if social_state == "available" else [], "contact": contact if contact_state == "available" else {}, "nav_jobs": (nav or {}).get("ads", []) if nav_state == "available" else []}
    try:
        record_stratum = stratum(record)
    except (KeyError, TypeError):
        record_stratum = "unknown"
    mean_requests = {
        source: round(float(total) / max(1, source_candidate_counts[source]), 3)
        for source, total in sorted(source_request_totals.items())
    }
    return {"cache_schema": CACHE_SCHEMA_VERSION, "organisation_number": org, "name": record.get("name"), "municipality": record.get("municipality"), "employees": record.get("employees"), "stratum": record_stratum, "built_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"), "candidate_domains": candidates, "candidates": candidate_results, "website": {"evidence": website_record, "identity_gate": gate_record, "first_party_gate": first_party} if website_record else {}, "website_g4": {"evidence": website_g4_record, "identity_gate": (website_g4_record or {}).get("value", {}).get("identity_assessment"), "first_party_gate": g4_gate_record} if website_g4_record else {}, "claims": claims, "states": {"official_website": website_state, "official_website_g4": website_g4_state, "social_profiles": social_state, "contact": contact_state, "nav_jobs": nav_state}, "nav_jobs": nav or {}, "source_retrieval_times": source_times, "metrics": {"requests": requests, "bytes": bytes_received, "elapsed_ms": int((time.monotonic() - started) * 1000), "name_derived_homepage_only": name_derived_homepage_only, "enrichment_attempted": enrichment_attempted, "enrichment_failed": enrichment_failed, "failed_to_not_available_by_reason": dict(failed_to_not_available_by_reason), "requests_by_source": dict(source_request_totals), "candidate_counts_by_source": dict(source_candidate_counts), "generated_candidate_counts_by_source": dict(source_generated_counts), "mean_requests_per_candidate_by_source": mean_requests, "site_fetch_attempts": site_fetch_attempts, "seed_sub_budget_seconds": SEED_CANDIDATE_TOTAL, "seed_candidates_skipped": seed_candidates_skipped, "seed_budget_exhausted": seed_budget_exhausted, "seeds_consulted": seeds_consulted, "seeds_skipped_other_source_won": seeds_skipped_other_source_won, "seeds_published": seeds_published, "seed_re_evaluations": seed_re_evaluations, "seed_re_evaluation_published": seed_re_evaluation_published, "seed_fetch_errors": seed_fetch_errors, "seed_fetch_timeouts": seed_fetch_timeouts}, "source_yield": dict(source_yield), "source_yield_detail": {source: dict(counts) for source, counts in source_yield_detail.items()}}


def discover_profile(profile: dict[str, Any], *, gate: str = "g4", timeout: float = 12.0, request_policy: HostRequestPolicy | None = None, nav_index: dict[str, dict[str, Any]] | None = None, resolved_domains: dict[str, Any] | None = None, max_seconds: float | None = None, resolution_overrides: dict[str, Any] | None = None, allow_name_postcode: bool = True, allow_registry_floor: bool = True, include_name_variants: bool = False, allowed_sources: Iterable[str] | None = None) -> dict[str, Any]:
    """Discover a profile using the same engine as the cache builder."""
    if resolved_domains is None:
        # Keep DNS resolution ahead of HTTP in the official path too.  The
        # cache builder supplies a whole-batch map; a live batch worker resolves
        # its own bounded candidate set in the process that owns the fetch.
        resolved_domains = pre_resolve_domains([profile], nav_index=nav_index, workers=16, include_name_variants=include_name_variants, allowed_sources=allowed_sources)
    if resolution_overrides:
        resolved_domains = {**resolved_domains, **resolution_overrides}
    return process_record(profile, nav_index=nav_index, request_policy=request_policy, timeout=timeout, gate=gate, resolved_domains=resolved_domains, max_seconds=max_seconds, allow_name_postcode=allow_name_postcode, allow_registry_floor=allow_registry_floor, include_name_variants=include_name_variants, allowed_sources=allowed_sources)
