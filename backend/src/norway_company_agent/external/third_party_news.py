"""Bounded, source-attributed third-party news qualification.

The two search connectors in this module are nominators only.  A publisher page
is fetched again through the existing public-URL and robots-safe opener before
an item can become a dated-news observation.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import hashlib
import html
import json
import os
import re
import time
import unicodedata
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Any, Callable

from bs4 import BeautifulSoup

from ..core.evidence import evidence, utc_now
from ..core.evidence_archive import quote_for
from ..core.orgnumber import extract_org_numbers
from ..site_facts import parse_activity_html, parse_datetime
from ..web import website as safe_web
from .external_footprint import policy_is_approved

GDELT_ENDPOINT = "https://api.gdeltproject.org/api/v2/doc/doc"
GOOGLE_NEWS_ENDPOINT = "https://news.google.com/rss/search"
BING_NEWS_ENDPOINT = "https://www.bing.com/news/search"
NEWS_FEED_BYTES_ENV = "SIGNALPOST_NEWS_FEED_BYTES"
NEWS_EXACT_GATE_ENV = "SIGNALPOST_NEWS_EXACT_GATE"
BING_NEWS_ENV = "SIGNALPOST_BING_NEWS"
GOOGLE_DIRECT_URL_ENV = "SIGNALPOST_GOOGLE_NEWS_DIRECT_URL"
NEWS_BREAKER_ENHANCEMENTS_ENV = "SIGNALPOST_NEWS_BREAKER_ENHANCEMENTS"
NEWS_ORGNR_QUERY_ENV = "SIGNALPOST_NEWS_ORGNR_QUERY"
_SEARCH_USER_AGENT = "SignalpostResearch/1.0 (bounded public-news qualification)"
_LEGAL = {
    "as", "asa", "sa", "ans", "da", "enk", "nuf", "ba", "brl", "sti", "sam", "ks", "iks",
    "is", "se", "ab", "oy", "ltd", "limited", "inc", "llc", "plc", "gmbh", "bv", "sarl", "srl",
}
_GENERIC = {
    "company", "companys", "group", "gruppen", "holding", "norge", "norsk", "norway",
    "service", "services", "bygg", "transport", "invest", "consult", "regnskap", "eiendom",
    "vvs", "entreprenor", "entreprenorer", "solutions", "solution", "system", "systems",
}
_COMMON_SURNAMES = {
    "hansen", "johansen", "olsen", "larsen", "andersen", "pedersen", "nilsen", "nielsen",
    "kristiansen", "jensen", "karlsen", "johnsen", "pettersen", "eriksen", "berg", "haugen",
    "johannessen", "sorensen", "sørensen", "lund", "holm", "dahl", "moen", "bakken",
}
_LIST_SEGMENTS = {"search", "sok", "tag", "tags", "category", "categories", "author", "page", "archive", "directory", "events", "event", "sport", "sports", "results", "list", "liste"}
_STATIC_SEGMENTS = {"about", "about-us", "contact", "kontakt", "careers", "career", "karriere", "jobs", "jobb", "om", "om-oss", "company", "company-profile"}
_PUBLISHER_HOSTS = {"news.google.com", "google.com", "gdeltproject.org", "api.gdeltproject.org"}


def _fold(value: Any) -> str:
    text = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode().casefold()
    return " ".join(re.findall(r"[a-z0-9]+", text))


def _name_core(profile: dict[str, Any]) -> tuple[str, list[str]]:
    tokens = _registered_name_tokens(profile)
    municipality = _fold(profile.get("municipality"))
    distinctive = [token for token in tokens if token not in _GENERIC and token != municipality]
    core = " ".join(distinctive)
    if len("".join(distinctive)) < 6 or not distinctive or (len(distinctive) == 1 and distinctive[0] in _COMMON_SURNAMES):
        return "", distinctive
    return core, distinctive


def _registered_name_tokens(profile: dict[str, Any]) -> list[str]:
    """Return the registered name with trailing legal-form tokens removed only."""
    tokens = _fold(profile.get("name")).split()
    legal_tokens = set(_LEGAL)
    legal_tokens.update(_fold(profile.get("legal_form")).split())
    while tokens and tokens[-1] in legal_tokens:
        tokens.pop()
    return tokens


def _registered_name_phrase(profile: dict[str, Any]) -> str:
    return " ".join(_registered_name_tokens(profile))


def _org(profile: dict[str, Any]) -> str:
    return "".join(char for char in str(profile.get("organisation_number") or "") if char.isdigit())


def _candidate_name_matches(profile: dict[str, Any], title: str, description: str = "") -> bool:
    core, tokens = _name_core(profile)
    if not core:
        return False
    candidate = _fold(f"{title} {description}")
    return core in candidate or all(token in candidate.split() for token in tokens)


def _candidate_matches(profile: dict[str, Any], title: str, description: str = "") -> bool:
    text = f"{title} {description}"
    return _candidate_name_matches(profile, title, description) or _org(profile) in extract_org_numbers(text)


def _query_terms(profile: dict[str, Any]) -> list[tuple[str, str]]:
    name_phrase = _registered_name_phrase(profile)
    org = _org(profile)
    terms: list[tuple[str, str]] = []
    if name_phrase:
        terms.append(("registered_name_core", f'"{name_phrase}"'))
    if org and news_orgnr_query_enabled():
        terms.append(("organisation_number", f'"{org}"'))
    return terms


def _published_at(value: Any) -> str | None:
    if not value:
        return None
    try:
        parsed = parsedate_to_datetime(str(value))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    except (TypeError, ValueError, OverflowError):
        return parse_datetime(value)


def _as_utc_datetime(value: Any) -> datetime | None:
    parsed = parse_datetime(value)
    if not parsed:
        return None
    try:
        iso_value = parsed[:-1] + "+00:00" if parsed.endswith(("Z", "z")) else parsed
        result = datetime.fromisoformat(iso_value)
    except (TypeError, ValueError, OverflowError):
        return None
    if result.tzinfo is None:
        result = result.replace(tzinfo=timezone.utc)
    return result.astimezone(timezone.utc)


def _feed_registration_date(profile: dict[str, Any]) -> str | None:
    """Return the Entity Register date, failing closed when it is absent."""
    raw = profile.get("raw") if isinstance(profile.get("raw"), dict) else {}
    values: list[Any] = [profile.get("registration_date"), profile.get("registered_at")]
    preferred = {
        "registreringsdatoenhetsregisteret",
        "registrationdate",
        "registrationdateenhetsregisteret",
    }
    for key, value in raw.items():
        normalized = _fold(key).replace(" ", "")
        if normalized in preferred:
            values.insert(0, value)
    for value in values:
        parsed = parse_datetime(value)
        if parsed:
            return parsed
    return None


def _feed_word_match(token: str, text: str) -> bool:
    normalized = _fold(text)
    return bool(re.search(rf"(?<![a-z0-9]){re.escape(_fold(token))}(?![a-z0-9])", normalized))


def _feed_distinctive_tokens(profile: dict[str, Any]) -> list[str]:
    tokens = _registered_name_tokens(profile)
    municipality = _fold(profile.get("municipality"))
    return [token for token in tokens if token not in _GENERIC and token != municipality]


def _feed_phrase_positions(tokens: list[str], phrase_tokens: list[str]) -> list[int]:
    if not phrase_tokens or len(tokens) < len(phrase_tokens):
        return []
    width = len(phrase_tokens)
    return [index for index in range(len(tokens) - width + 1) if tokens[index:index + width] == phrase_tokens]


def _feed_has_longer_entity_prefix(tokens: list[str], positions: list[int], phrase_tokens: list[str], legal_tokens: set[str]) -> bool:
    width = len(phrase_tokens)
    for index in positions:
        following = tokens[index + width:index + width + 5]
        if any(token in legal_tokens for token in following):
            return True
    return False


def _feed_holding_or_dormant(profile: dict[str, Any]) -> bool:
    name_tokens = set(_registered_name_tokens(profile))
    raw = profile.get("raw") if isinstance(profile.get("raw"), dict) else {}
    nace_values = [profile.get("industry_code"), raw.get("naeringskode1.kode"), raw.get("naeringskode2.kode")]
    nace_codes = {re.sub(r"\s+", "", str(value)).casefold() for value in nace_values if value}
    holding_like = "holding" in name_tokens or any(code.startswith(("64.2", "68.2")) for code in nace_codes)
    employees = profile.get("employees")
    if employees is None:
        employees = raw.get("antallAnsatte")
    no_employees = str(employees).strip() in {"0", "0.0"}
    dormant_code = any(code.startswith(("64.2", "68.2")) for code in nace_codes)
    return holding_like and (no_employees or dormant_code)


def _feed_location_match(term: Any, text: str) -> bool:
    folded_term = _fold(term)
    if not folded_term:
        return False
    folded_text = _fold(text)
    return bool(re.search(rf"(?<![a-z0-9]){re.escape(folded_term)}s?(?![a-z0-9])", folded_text))


def _feed_identity_allowed(profile: dict[str, Any], title: str, description: str, publisher: str = "") -> bool:
    if not news_exact_gate_enabled():
        return True
    text = f"{title} {description}"
    own_org = _org(profile)
    numbers = set(extract_org_numbers(text))
    if own_org and (numbers - {own_org}):
        return False
    if own_org and own_org in numbers:
        return True
    phrase_tokens = _registered_name_tokens(profile)
    if not phrase_tokens:
        return False
    text_tokens = _fold(text).split()
    positions = _feed_phrase_positions(text_tokens, phrase_tokens)
    if not positions:
        return False
    legal_terms = set(_fold(profile.get("legal_form")).split()) | _LEGAL
    if any(index + len(phrase_tokens) < len(text_tokens) and text_tokens[index + len(phrase_tokens)] in legal_terms for index in positions):
        return True
    if _feed_has_longer_entity_prefix(text_tokens, positions, phrase_tokens, legal_terms):
        return False
    distinctive = _feed_distinctive_tokens(profile)
    if not distinctive or (len(distinctive) == 1 and distinctive[0] in _COMMON_SURNAMES):
        return False
    if len("".join(distinctive)) < 6:
        return False
    municipality_values, _addresses = _identity_fields(profile)
    location_text = f"{title} {description} {publisher}"
    if not any(_feed_location_match(term, location_text) for term in municipality_values):
        return False
    return not _feed_holding_or_dormant(profile)


def _strip_feed_source_suffix(title: str, publisher: str) -> str:
    source = str(publisher or "").strip()
    if source and title.casefold().endswith((" - " + source).casefold()):
        return title[:-(len(source) + 3)].rstrip()
    return title


def google_news_direct_url_enabled(env: Any = None) -> bool:
    values = os.environ if env is None else env
    return str(values.get(GOOGLE_DIRECT_URL_ENV, "1")).strip() != "0"


def _google_description_publisher_url(description: str) -> str | None:
    if not google_news_direct_url_enabled():
        return None
    html_text = html.unescape(str(description or ""))
    soup = BeautifulSoup(html_text, "html.parser")
    candidates = [str(anchor.get("href") or "") for anchor in soup.find_all("a")]
    candidates.extend(re.findall(r"https?://[^\s\"'<>]+", html_text, flags=re.I))
    for candidate in candidates:
        parsed = urllib.parse.urlparse(candidate)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            continue
        try:
            if safe_web.registered_domain(candidate) in _PUBLISHER_HOSTS:
                continue
            safe_web.assert_public_url(candidate)
        except Exception:
            continue
        return candidate
    return None


def _feed_outlet_allowed(source_url: str) -> bool:
    parsed = urllib.parse.urlparse(source_url)
    host = (parsed.hostname or "").rstrip(".").casefold()
    return parsed.scheme in {"http", "https"} and bool(host) and host.endswith(".no")


def _feed_quote(exact: str, raw: bytes) -> dict[str, Any] | None:
    source = raw.decode("utf-8", errors="replace")
    for candidate in (exact, html.escape(exact, quote=False), html.escape(exact, quote=True)):
        quote = quote_for(candidate, source, text_view="raw")
        if quote:
            return quote
    return None


def _feed_published_at(value: Any) -> str | None:
    published = _published_at(value)
    if published and re.fullmatch(r"\d{4}-\d{2}-\d{2}", published):
        return published + "T00:00:00Z"
    return published


def _feed_date_allowed(profile: dict[str, Any], published_at: str | None) -> bool:
    published = _as_utc_datetime(published_at)
    registered = _as_utc_datetime(_feed_registration_date(profile))
    if published is None or registered is None:
        return False
    if published.date() <= registered.date():
        return False
    return published <= datetime.now(timezone.utc)


def _fetch_bytes(
    url: str,
    *,
    timeout: float,
    request_policy: Any = None,
    accept: str = "text/html,application/xhtml+xml,application/xml,text/xml,application/rss+xml,application/json",
    max_bytes: int = 1_000_000,
    expected_domain: str | None = None,
    honour_robots: bool = True,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Fetch one public document using the same SSRF, DNS, fetch and robots gates."""
    started = time.monotonic()
    metrics: dict[str, Any] = {"requests": 0, "bytes": 0, "latencies_ms": [], "url": url}
    try:
        safe_web.assert_public_url(url)
        host = request_policy.host_key(url) if request_policy else None
        robots_cached = bool(request_policy and host in getattr(request_policy, "_robots", {}))
        metrics["requests"] = 1 if not honour_robots or robots_cached else 2
        if honour_robots and not safe_web._robots_allowed(url, timeout, request_policy):
            metrics.update({"blocked": True, "error": "robots_blocked"})
            return None, metrics
        request = safe_web.urllib.request.Request(url, headers={"User-Agent": _SEARCH_USER_AGENT, "Accept": accept})
        with safe_web._open_response(request, timeout, request_policy) as response:
            raw = safe_web._read_response(response, max_bytes + 1, timeout)
            final_url = response.geturl()
            status = int(response.getcode() or 200)
            content_type = str(response.headers.get("content-type") or "")
            metrics["status_code"] = status
        elapsed = int((time.monotonic() - started) * 1000)
        metrics["latencies_ms"] = [elapsed]
        metrics["bytes"] = len(raw)
        safe_web.assert_public_url(final_url)
        final_domain = safe_web.registered_domain(final_url)
        if expected_domain and final_domain != expected_domain:
            metrics.update({"error": "publisher_redirected_to_different_domain", "final_url": final_url})
            return None, metrics
        if len(raw) > max_bytes:
            metrics["error"] = "oversized_document"
            return None, metrics
        text = raw.decode("utf-8", errors="replace")
        challenge = safe_web._bot_challenge_reason(text)
        if challenge:
            metrics.update({"blocked": True, "error": f"bot_challenge:{challenge}", "final_url": final_url})
            return None, metrics
        return {"url": final_url, "raw": raw, "text": text, "status": status, "content_type": content_type, "content_sha256": hashlib.sha256(raw).hexdigest()}, metrics
    except Exception as exc:  # noqa: BLE001 - a connector failure is an abstention
        metrics["latencies_ms"] = [int((time.monotonic() - started) * 1000)]
        if getattr(exc, "code", None) is not None:
            metrics["status_code"] = int(exc.code)
        metrics["error"] = f"{type(exc).__name__}: {str(exc)[:160]}"
        return None, metrics


def news_feed_bytes_enabled(env: Any = None) -> bool:
    values = os.environ if env is None else env
    return str(values.get(NEWS_FEED_BYTES_ENV, "0")).strip() == "1"


def news_exact_gate_enabled(env: Any = None) -> bool:
    values = os.environ if env is None else env
    return str(values.get(NEWS_EXACT_GATE_ENV, "1")).strip() != "0"


def bing_news_enabled(env: Any = None) -> bool:
    values = os.environ if env is None else env
    return str(values.get(BING_NEWS_ENV, "0")).strip() == "1"


def news_breaker_enhancements_enabled(env: Any = None) -> bool:
    """Enable the S53b RSS failure classifications unless explicitly rolled back."""
    values = os.environ if env is None else env
    return str(values.get(NEWS_BREAKER_ENHANCEMENTS_ENV, "1")).strip() != "0"


def news_orgnr_query_enabled(env: Any = None) -> bool:
    """Keep the legacy organisation-number nomination query opt-in."""
    values = os.environ if env is None else env
    return str(values.get(NEWS_ORGNR_QUERY_ENV, "0")).strip() == "1"


def _rss_response_error_kind(document: dict[str, Any] | None, metrics: dict[str, Any]) -> str | None:
    """Classify RSS endpoint failures before XML parsing can hide an HTML block page."""
    if not news_breaker_enhancements_enabled():
        return None
    try:
        status = int(metrics.get("status_code") or (document or {}).get("status") or 0)
    except (TypeError, ValueError):
        status = 0
    if status == 503:
        return "http_503"
    if not document:
        return None
    text = str(document.get("text") or "")
    content_type = str(document.get("content_type") or "").casefold()
    looks_like_rss = bool(re.search(r"<\s*(?:rss|feed)(?:\s|>)", text, flags=re.I))
    looks_like_html = bool(re.search(r"<!doctype\s+html|<\s*(?:html|head|body)\b", text, flags=re.I))
    sorry_page = bool(re.search(r"\bsorry\b", text, flags=re.I))
    if not looks_like_rss and ("text/html" in content_type or "application/xhtml" in content_type or looks_like_html or sorry_page):
        return "html_instead_of_rss"
    return None


def _set_feed_error(report: dict[str, Any], error_kind: str | None) -> None:
    if not error_kind:
        return
    report["error"] = error_kind
    report["error_kind"] = error_kind
    metrics = report.get("metrics")
    if isinstance(metrics, dict):
        metrics["error_kind"] = error_kind


def _search_google_feed_bytes(
    profile: dict[str, Any],
    *,
    timeout: float,
    request_policy: Any = None,
    query_text: str | None = None,
    query_kind: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Qualify bounded Google RSS items directly from the fetched feed bytes."""
    query = query_text or f'"{_registered_name_phrase(profile)}"'
    url = GOOGLE_NEWS_ENDPOINT + "?" + urllib.parse.urlencode({"q": query, "hl": "no", "gl": "NO", "ceid": "NO:no"})
    document, metrics = _fetch_bytes(
        url,
        timeout=timeout,
        request_policy=request_policy,
        accept="application/rss+xml, application/xml, text/xml",
        max_bytes=500_000,
        honour_robots=False,
    )
    report: dict[str, Any] = {"source": "google_news_rss", "candidates": 0, "metrics": metrics}
    if not document:
        error_kind = _rss_response_error_kind(document, metrics)
        _set_feed_error(report, error_kind)
        report.setdefault("error", metrics.get("error"))
        return [], report
    error_kind = _rss_response_error_kind(document, metrics)
    if error_kind:
        _set_feed_error(report, error_kind)
        return [], report
    raw = document.get("raw") or b""
    content_hash = str(document.get("content_sha256") or "")
    if not re.fullmatch(r"[0-9a-f]{64}", content_hash):
        report["error"] = "missing_feed_content_hash"
        return [], report
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        report["error"] = "invalid_rss"
        return [], report
    retrieved_at = str(document.get("retrieved_at") or utc_now())
    candidates: list[dict[str, Any]] = []
    rejection_reasons: Counter[str] = Counter()
    for item in root.findall(".//item"):
        raw_title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        description = (item.findtext("description") or "").strip()
        pub_date_text = (item.findtext("pubDate") or "").strip()
        source_node = item.find("source")
        publisher_name = (source_node.text or "").strip() if source_node is not None else ""
        publisher_url = str(source_node.get("url") or "").strip() if source_node is not None else ""
        title = _strip_feed_source_suffix(raw_title, publisher_name)
        direct_url = _google_description_publisher_url(description)
        published_url = direct_url or link
        published_at = _feed_published_at(pub_date_text)
        parsed_link = urllib.parse.urlparse(link)
        reason: str | None = None
        if not title or not link or parsed_link.scheme not in {"http", "https"} or not parsed_link.hostname:
            reason = "feed_item_url_or_title_invalid"
        elif not _feed_identity_allowed(profile, title, description, publisher_name):
            reason = "feed_identity_gate"
        elif not _feed_outlet_allowed(publisher_url):
            reason = "feed_outlet_not_no"
        elif not _feed_date_allowed(profile, published_at):
            reason = "feed_date_gate"
        title_quote = _feed_quote(title, raw)
        date_quote = _feed_quote(pub_date_text, raw)
        if reason is None and (not title_quote or not date_quote):
            reason = "feed_quote_missing"
        if reason:
            rejection_reasons[reason] += 1
            continue
        item_value = f"{title} ({published_at})"
        candidates.append(
            {
                "connector": "google_news_rss",
                "query_kind": query_kind,
                "feed_bytes": True,
                "search_url": url,
                "source_url": url,
                "candidate_url": published_url,
                "url": published_url,
                **({"feed_link": link} if direct_url else {}),
                "title": title,
                "description": description,
                "value": item_value,
                "publisher": publisher_name or publisher_url,
                "publisher_url": publisher_url,
                "candidate_date": published_at,
                "published_at": published_at,
                "date": published_at,
                "effective_at": published_at,
                "content_sha256": content_hash,
                "article_content_sha256": content_hash,
                "claim_span": title,
                "quote": title_quote,
                "quote_pub_date": date_quote,
                "feed_quotes": {"title": title_quote, "pubDate": date_quote},
                "source_class": "third_party_news",
                "extraction_method": "google_news_rss_feed_bytes",
                "retrieved_at": retrieved_at,
                "discovered_via": url,
            }
        )
        if len(candidates) >= 3:
            break
    report["candidates"] = len(candidates)
    if rejection_reasons:
        report["rejection_reasons"] = dict(rejection_reasons)
    return candidates, report


def _bing_publisher_url(link: str) -> str | None:
    parsed = urllib.parse.urlparse(str(link or ""))
    host = (parsed.hostname or "").casefold()
    if parsed.scheme not in {"http", "https"} or not host.endswith("bing.com") or not parsed.path.casefold().endswith("apiclick.aspx"):
        return None
    values = urllib.parse.parse_qs(parsed.query).get("url") or []
    if not values:
        return None
    publisher_url = values[0]
    for _ in range(2):
        decoded = urllib.parse.unquote(publisher_url)
        if decoded == publisher_url:
            break
        publisher_url = decoded
    target = urllib.parse.urlparse(publisher_url)
    if target.scheme not in {"http", "https"} or not target.hostname:
        return None
    try:
        if safe_web.registered_domain(publisher_url) in _PUBLISHER_HOSTS:
            return None
    except (TypeError, ValueError):
        return None
    return publisher_url


def _search_bing_feed_bytes(
    profile: dict[str, Any],
    *,
    timeout: float,
    request_policy: Any = None,
    query_text: str | None = None,
    query_kind: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Qualify Bing RSS items from feed bytes without fetching publisher pages."""
    query = query_text or f'"{_registered_name_phrase(profile)}"'
    url = BING_NEWS_ENDPOINT + "?" + urllib.parse.urlencode({"q": query, "format": "rss"})
    document, metrics = _fetch_bytes(
        url,
        timeout=timeout,
        request_policy=request_policy,
        accept="application/rss+xml, application/xml, text/xml",
        max_bytes=500_000,
        honour_robots=False,
    )
    report: dict[str, Any] = {"source": "bing_news_rss", "candidates": 0, "metrics": metrics}
    if not document:
        error_kind = _rss_response_error_kind(document, metrics)
        _set_feed_error(report, error_kind)
        report.setdefault("error", metrics.get("error"))
        return [], report
    error_kind = _rss_response_error_kind(document, metrics)
    if error_kind:
        _set_feed_error(report, error_kind)
        return [], report
    raw = document.get("raw") or b""
    content_hash = str(document.get("content_sha256") or "")
    if not re.fullmatch(r"[0-9a-f]{64}", content_hash):
        report["error"] = "missing_feed_content_hash"
        return [], report
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        report["error"] = "invalid_rss"
        return [], report
    retrieved_at = str(document.get("retrieved_at") or utc_now())
    candidates: list[dict[str, Any]] = []
    rejection_reasons: Counter[str] = Counter()
    for item in root.findall(".//item"):
        raw_title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        description = (item.findtext("description") or "").strip()
        pub_date_text = (item.findtext("pubDate") or "").strip()
        source_node = item.find("source")
        publisher_name = (source_node.text or "").strip() if source_node is not None else ""
        publisher_url = str(source_node.get("url") or "").strip() if source_node is not None else ""
        title = _strip_feed_source_suffix(raw_title, publisher_name)
        published_at = _feed_published_at(pub_date_text)
        publisher_article_url = _bing_publisher_url(link)
        reason: str | None = None
        if not title or not publisher_article_url:
            reason = "bing_redirect_url_invalid"
        elif not _feed_identity_allowed(profile, title, description, publisher_name):
            reason = "feed_identity_gate"
        elif not _feed_outlet_allowed(publisher_url):
            reason = "feed_outlet_not_no"
        elif not _feed_date_allowed(profile, published_at):
            reason = "feed_date_gate"
        elif not _feed_quote(title, raw) or not _feed_quote(pub_date_text, raw):
            reason = "feed_quote_missing"
        try:
            if reason is None:
                safe_web.assert_public_url(publisher_article_url)
        except Exception:
            reason = "bing_publisher_url_not_public"
        title_quote = _feed_quote(title, raw)
        date_quote = _feed_quote(pub_date_text, raw)
        if reason:
            rejection_reasons[reason] += 1
            continue
        candidates.append(
            {
                "connector": "bing_news_rss",
                "query_kind": query_kind,
                "feed_bytes": True,
                "search_url": url,
                "source_url": url,
                "feed_link": link,
                "candidate_url": publisher_article_url,
                "url": publisher_article_url,
                "title": title,
                "description": description,
                "publisher": publisher_name or publisher_url,
                "publisher_url": publisher_url,
                "candidate_date": published_at,
                "published_at": published_at,
                "date": published_at,
                "effective_at": published_at,
                "content_sha256": content_hash,
                "article_content_sha256": content_hash,
                "claim_span": title,
                "quote": title_quote,
                "quote_pub_date": date_quote,
                "feed_quotes": {"title": title_quote, "pubDate": date_quote},
                "source_class": "third_party_news",
                "extraction_method": "bing_news_rss_feed_bytes",
                "retrieved_at": retrieved_at,
                "discovered_via": url,
            }
        )
        if len(candidates) >= 3:
            break
    report["candidates"] = len(candidates)
    if rejection_reasons:
        report["rejection_reasons"] = dict(rejection_reasons)
    return candidates, report


def _search_google(profile: dict[str, Any], *, timeout: float, request_policy: Any = None, query_text: str | None = None, query_kind: str | None = None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    if news_feed_bytes_enabled():
        return _search_google_feed_bytes(profile, timeout=timeout, request_policy=request_policy, query_text=query_text, query_kind=query_kind)
    query = query_text or f'"{profile.get("name", "")}"'
    url = GOOGLE_NEWS_ENDPOINT + "?" + urllib.parse.urlencode({"q": query, "hl": "no", "gl": "NO", "ceid": "NO:no"})
    document, metrics = _fetch_bytes(url, timeout=timeout, request_policy=request_policy, accept="application/rss+xml, application/xml, text/xml", max_bytes=500_000, honour_robots=False)
    if not document:
        report = {"source": "google_news_rss", "candidates": 0, "metrics": metrics}
        _set_feed_error(report, _rss_response_error_kind(document, metrics))
        report.setdefault("error", metrics.get("error"))
        return [], report
    report = {"source": "google_news_rss", "candidates": 0, "metrics": metrics}
    _set_feed_error(report, _rss_response_error_kind(document, metrics))
    if report.get("error_kind"):
        return [], report
    try:
        root = ET.fromstring(document["raw"])
    except ET.ParseError:
        report["error"] = "invalid_rss"
        return [], report
    candidates: list[dict[str, Any]] = []
    for item in root.findall(".//item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        publisher = (item.findtext("source") or "").strip()
        description = (item.findtext("description") or "").strip()
        if link and title and _feed_identity_allowed(profile, title, description, publisher):
            candidates.append({"connector": "google_news_rss", "query_kind": query_kind, "search_url": url, "candidate_url": link, "title": title, "description": description, "publisher": publisher, "candidate_date": _published_at(item.findtext("pubDate"))})
    report["candidates"] = len(candidates[:8])
    return candidates[:8], report


def _search_bing(profile: dict[str, Any], *, timeout: float, request_policy: Any = None, query_text: str | None = None, query_kind: str | None = None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    if not bing_news_enabled():
        return [], {"source": "bing_news_rss", "candidates": 0, "metrics": {}}
    return _search_bing_feed_bytes(profile, timeout=timeout, request_policy=request_policy, query_text=query_text, query_kind=query_kind)


def _search_gdelt(profile: dict[str, Any], *, timeout: float, request_policy: Any = None, query_text: str | None = None, query_kind: str | None = None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    query = query_text or f'"{profile.get("name", "")}"'
    url = GDELT_ENDPOINT + "?" + urllib.parse.urlencode({"query": query, "mode": "artlist", "maxrecords": 10, "format": "json", "sort": "datedesc"})
    document, metrics = _fetch_bytes(url, timeout=timeout, request_policy=request_policy, accept="application/json", max_bytes=500_000, honour_robots=False)
    if not document:
        return [], {"source": "gdelt_news", "candidates": 0, "error": metrics.get("error"), "metrics": metrics}
    try:
        body = json.loads(document["text"])
    except json.JSONDecodeError:
        return [], {"source": "gdelt_news", "candidates": 0, "error": "invalid_json", "metrics": metrics}
    candidates: list[dict[str, Any]] = []
    for item in body.get("articles") or [] if isinstance(body, dict) else []:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        link = str(item.get("url") or "").strip()
        description = str(item.get("snippet") or "")
        if link and title and _feed_identity_allowed(profile, title, description, str(item.get("domain") or "")):
            candidates.append({"connector": "gdelt_news", "query_kind": query_kind, "search_url": url, "candidate_url": link, "title": title, "description": description, "publisher": str(item.get("domain") or ""), "candidate_date": _published_at(item.get("seendate"))})
    return candidates[:8], {"source": "gdelt_news", "candidates": len(candidates[:8]), "metrics": metrics}


def _identity_fields(profile: dict[str, Any]) -> tuple[list[str], list[str]]:
    raw = profile.get("raw") or {}
    municipality = [profile.get("municipality"), raw.get("forretningsadresse.kommune"), raw.get("postadresse.kommune"), raw.get("forretningsadresse.poststed"), raw.get("postadresse.poststed")]
    addresses: list[str] = []
    for key, value in raw.items():
        if any(token in str(key).casefold() for token in ("adresse", "address", "poststed", "kommune")):
            addresses.append(str(value))
    return [item for item in municipality if item], [*addresses, str(raw.get("forretningsadresse.postnummer") or ""), str(raw.get("postadresse.postnummer") or "")]


def _labelled_org_numbers(page_text: str) -> set[str]:
    found: set[str] = set()
    for match in re.finditer(r"(?:org(?:anisasjons|anisation)?(?:nummer|nr)?|organisation\s+number)[^\d]{0,32}(\d{3}[ .\u00a0]?\d{3}[ .\u00a0]?\d{3})", page_text, re.I):
        found.update(extract_org_numbers(match.group(1)))
    return found


def _identity_proof(profile: dict[str, Any], page_text: str, candidate: dict[str, Any]) -> dict[str, Any] | None:
    org = _org(profile)
    core, tokens = _name_core(profile)
    normalized = _fold(page_text)
    numbers = set(extract_org_numbers(page_text))
    labelled_numbers = _labelled_org_numbers(page_text)
    if org and (numbers - {org} or labelled_numbers - {org}):
        return None
    name_hit = bool(core and (core in normalized or all(token in normalized.split() for token in tokens)))
    org_hit = bool(org and org in numbers)
    municipalities, addresses = _identity_fields(profile)
    location_hit = any(_fold(item) and _fold(item) in normalized for item in [*municipalities, *addresses])
    if not name_hit or not (org_hit or location_hit):
        return None
    return {
        "kind": "org_number_and_registered_name" if org_hit else "registered_name_and_address_or_municipality",
        "organisation_number": org,
        "registered_name_core": core,
        "publisher_name_match": name_hit,
        "publisher_org_number_match": org_hit,
        "publisher_location_match": location_hit,
    }


def _is_google_news_redirect(candidate: dict[str, Any]) -> bool:
    parsed = urllib.parse.urlparse(str(candidate.get("candidate_url") or ""))
    return bool(
        parsed.hostname
        and parsed.hostname.casefold() == "news.google.com"
        and str(candidate.get("connector") or "") == "google_news_rss"
        and parsed.path.startswith("/rss/articles/")
    )


def _publisher_candidate_allowed(candidate: dict[str, Any]) -> bool:
    parsed = urllib.parse.urlparse(str(candidate.get("candidate_url") or ""))
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return False
    try:
        domain = safe_web.registered_domain(str(candidate.get("candidate_url") or ""))
    except (TypeError, ValueError):
        return False
    google_redirect = _is_google_news_redirect(candidate)
    if domain in _PUBLISHER_HOSTS and not google_redirect:
        return False
    segments = {segment.casefold() for segment in parsed.path.split("/") if segment}
    if segments.intersection(_LIST_SEGMENTS):
        return False
    if len(segments) == 1 and next(iter(segments)) in _STATIC_SEGMENTS:
        return False
    query = urllib.parse.parse_qs(parsed.query)
    return not any(key.casefold() in {"q", "query", "search", "sok"} for key in query)


def _qualify_candidate(
    profile: dict[str, Any],
    candidate: dict[str, Any],
    *,
    timeout: float,
    request_policy: Any = None,
    fetcher: Callable[..., tuple[dict[str, Any] | None, dict[str, Any]]] = _fetch_bytes,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    if not _publisher_candidate_allowed(candidate):
        return None, {"reason": "candidate_is_not_an_article_url"}
    google_redirect = _is_google_news_redirect(candidate)
    document, metrics = fetcher(
        str(candidate["candidate_url"]),
        timeout=timeout,
        request_policy=request_policy,
        **({"honour_robots": False} if google_redirect else {}),
    )
    if not document:
        return None, {"reason": metrics.get("error") or "publisher_fetch_failed", "metrics": metrics}
    final_url = str(document.get("url") or candidate["candidate_url"])
    if google_redirect:
        try:
            final_domain = safe_web.registered_domain(final_url)
        except (TypeError, ValueError):
            final_domain = ""
        final_host = (urllib.parse.urlparse(final_url).hostname or "").casefold()
        if final_host == "news.google.com" or final_domain in _PUBLISHER_HOSTS:
            return None, {"reason": "publisher_redirected_to_search_host", "metrics": metrics}
        # The first fetch only resolves the Google wrapper.  Fetching the
        # publisher URL separately re-applies the normal robots rule.
        publisher_document, publisher_metrics = fetcher(final_url, timeout=timeout, request_policy=request_policy)
        metrics = {
            **metrics,
            "requests": int(metrics.get("requests") or 0) + int(publisher_metrics.get("requests") or 0),
            "bytes": int(metrics.get("bytes") or 0) + int(publisher_metrics.get("bytes") or 0),
            "latencies_ms": [*(metrics.get("latencies_ms") or []), *(publisher_metrics.get("latencies_ms") or [])],
        }
        if not publisher_document:
            return None, {"reason": publisher_metrics.get("error") or "publisher_fetch_failed", "metrics": metrics}
        document = publisher_document
        final_url = str(document.get("url") or final_url)
    try:
        if safe_web.registered_domain(final_url) in _PUBLISHER_HOSTS:
            return None, {"reason": "publisher_redirected_to_search_host", "metrics": metrics}
    except (TypeError, ValueError):
        return None, {"reason": "publisher_url_invalid", "metrics": metrics}
    page_text = BeautifulSoup(document.get("text") or "", "lxml").get_text(" ", strip=True)
    proof = _identity_proof(profile, page_text, candidate)
    if not proof:
        return None, {"reason": "publisher_identity_gate"}
    article_items = parse_activity_html(document.get("raw") or document.get("text") or "", final_url, source_class="third_party_news", allow_root_article=True)
    if len(article_items) != 1:
        return None, {"reason": "publisher_not_one_dated_article"}
    article = article_items[0]
    if not _candidate_matches(profile, str(article.get("title") or ""), page_text):
        return None, {"reason": "article_title_identity_gate"}
    content_hash = str(document.get("content_sha256") or "")
    if not re.fullmatch(r"[0-9a-f]{64}", content_hash):
        return None, {"reason": "publisher_missing_content_hash", "metrics": metrics}
    claim_span = str(article.get("claim_span") or article.get("title") or "").strip()
    if not claim_span:
        return None, {"reason": "publisher_missing_claim_span", "metrics": metrics}
    article["url"] = final_url
    article["source_url"] = final_url
    article["source_class"] = "third_party_news"
    article["extraction_method"] = "publisher_article_html"
    article["article_verified"] = True
    article["article_url"] = final_url
    article["article_content_sha256"] = content_hash
    article["article_claim_span"] = claim_span
    article["discovered_via"] = candidate.get("search_url")
    article["publisher"] = candidate.get("publisher") or urllib.parse.urlparse(final_url).hostname
    article["connector"] = candidate.get("connector")
    article["identity_proof"] = proof
    article["candidate_date"] = candidate.get("candidate_date")
    article["retrieved_at"] = utc_now()
    return article, {"reason": "verified", "metrics": metrics}


def _circuit_failure_kind(report: dict[str, Any]) -> str | None:
    metrics = report.get("metrics") if isinstance(report, dict) else {}
    if not isinstance(metrics, dict):
        metrics = {}
    explicit_kind = str(report.get("error_kind") or metrics.get("error_kind") or "").casefold() if isinstance(report, dict) else str(metrics.get("error_kind") or "").casefold()
    if explicit_kind in {"http_503", "html_instead_of_rss"}:
        return explicit_kind if news_breaker_enhancements_enabled() else None
    try:
        status = int(metrics.get("status_code") or 0)
    except (TypeError, ValueError):
        status = 0
    if status in {403, 429}:
        return f"http_{status}"
    if status == 503 and news_breaker_enhancements_enabled():
        return "http_503"
    error = str(report.get("error") or metrics.get("error") or "").casefold() if isinstance(report, dict) else str(metrics.get("error") or "").casefold()
    if any(token in error for token in ("timeout", "timed_out", "timed out", "operation exceeded")):
        return "timeout"
    if "urlopen error" in error:
        return "urlopen_error"
    if "too many requests" in error or "http 429" in error:
        return "http_429"
    if "http 403" in error:
        return "http_403"
    return None


def _circuit_failure(report: dict[str, Any]) -> bool:
    return _circuit_failure_kind(report) is not None


def _news_dedup_key(item: dict[str, Any]) -> tuple[str, str]:
    title = _fold(item.get("title"))
    raw_date = item.get("published_at") or item.get("date") or item.get("candidate_date") or ""
    parsed = _as_utc_datetime(raw_date)
    date = parsed.date().isoformat() if parsed else str(raw_date)[:10]
    return title, date


def _record_circuit_failure(state: dict[str, Any], report: dict[str, Any], *, company: str | None = None) -> None:
    failure_kind = _circuit_failure_kind(report)
    if failure_kind:
        state["consecutive_failures"] = int(state.get("consecutive_failures") or 0) + 1
        errors_by_kind = state.setdefault("errors_by_kind", {})
        errors_by_kind[failure_kind] = int(errors_by_kind.get(failure_kind) or 0) + 1
    else:
        state["consecutive_failures"] = 0
    if state["consecutive_failures"] >= 2:
        if not state.get("open") and company:
            state["circuit_opened_at_company"] = company
        state["open"] = True


def third_party_news_enabled(env: Any = None) -> bool:
    values = os.environ if env is None else env
    return str(values.get("SIGNALPOST_THIRD_PARTY_NEWS", "0")).strip() == "1"


def collect_third_party_news(
    profile: dict[str, Any],
    *,
    request_policy: Any = None,
    timeout: float = 3.0,
    total_budget_seconds: float = 6.0,
    deadline: float | None = None,
    policy_path: str = "config/connector-policy.json",
    search_fetcher: Callable[..., tuple[list[dict[str, Any]], dict[str, Any]]] | None = None,
    publisher_fetcher: Callable[..., tuple[dict[str, Any] | None, dict[str, Any]]] = _fetch_bytes,
    shared_circuit: dict[str, dict[str, Any]] | None = None,
    shared_circuit_lock: Any = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    configured = os.environ.get("SIGNALPOST_THIRD_PARTY_NEWS")
    metrics: dict[str, Any] = {
        "enabled": third_party_news_enabled(),
        "requests": 0,
        "bytes": 0,
        "latencies_ms": [],
        "candidates": 0,
        "verified": 0,
        "published": 0,
        "rejection_reasons": Counter(),
        "source_yield": {source: {"candidates": 0, "verified": 0, "published": 0} for source in ("gdelt_news", "google_news_rss", "bing_news_rss")},
        "phase_timings_ms": {"activity": 0.0},
        "queries": {"gdelt_news": 0, "google_news_rss": 0, "bing_news_rss": 0},
        "circuit_breaker": {},
    }
    if not metrics["enabled"]:
        metrics["note"] = "SIGNALPOST_THIRD_PARTY_NEWS=0" + (" (default off)" if configured is None else "")
        return [], metrics
    if not _org(profile) or not _name_core(profile)[0]:
        metrics["note"] = "registered name core or organisation number unavailable"
        return [], metrics
    policy_item = {"platform": "news", "acquisition_mode": "permitted_public_page", "rights_status": "approved"}
    policy_connectors = ["gdelt_news", "google_news_rss"]
    if bing_news_enabled():
        policy_connectors.append("bing_news_rss")
    approved = {connector: policy_is_approved({**policy_item, "connector_id": connector}, path=policy_path) for connector in policy_connectors}
    if not all(approved.values()):
        metrics["enabled"] = False
        metrics["note"] = "connector policy is not approved"
        metrics["policy_approved"] = approved
        return [], metrics
    metrics["policy_approved"] = approved
    started = time.monotonic()
    local_deadline = started + max(0.1, float(total_budget_seconds))
    if deadline is not None:
        local_deadline = min(local_deadline, deadline)
    candidates: list[dict[str, Any]] = []
    candidates_by_source: dict[str, list[dict[str, Any]]] = {source: [] for source in ("gdelt_news", "google_news_rss", "bing_news_rss")}
    seen_nominations: dict[str, set[tuple[str, str]]] = {source: set() for source in ("gdelt_news", "google_news_rss", "bing_news_rss")}
    circuits: dict[str, dict[str, Any]] = {
        "gdelt_news": {"open": False, "consecutive_failures": 0, "errors_by_kind": {}, "circuit_opened_at_company": None},
        "google_news_rss": {"open": False, "consecutive_failures": 0, "errors_by_kind": {}, "circuit_opened_at_company": None},
        "bing_news_rss": {"open": False, "consecutive_failures": 0, "errors_by_kind": {}, "circuit_opened_at_company": None},
    }

    def hydrate_shared_state(source: str) -> None:
        if shared_circuit is None:
            return
        if shared_circuit_lock is None:
            shared = shared_circuit.get(source)
        else:
            with shared_circuit_lock:
                shared = shared_circuit.get(source)
        if not isinstance(shared, dict):
            return
        local = circuits.setdefault(source, {"open": False, "consecutive_failures": 0, "errors_by_kind": {}, "circuit_opened_at_company": None})
        local.update({key: value for key, value in shared.items() if key != "shared"})
        local["errors_by_kind"] = dict(shared.get("errors_by_kind") or {})

    def shared_open(source: str) -> bool:
        if shared_circuit is None:
            return False
        if shared_circuit_lock is None:
            return bool((shared_circuit.get(source) or {}).get("open"))
        with shared_circuit_lock:
            return bool((shared_circuit.get(source) or {}).get("open"))

    def publish_shared_state(source: str) -> None:
        if shared_circuit is None:
            return
        state = dict(circuits[source])
        state["errors_by_kind"] = dict(state.get("errors_by_kind") or {})
        state["shared"] = True
        if shared_circuit_lock is None:
            shared_circuit[source] = state
        else:
            with shared_circuit_lock:
                shared_circuit[source] = state

    searcher_list: list[tuple[str, Callable[..., Any]]] = [
        ("google_news_rss", search_fetcher or _search_google),
    ]
    if bing_news_enabled():
        searcher_list.append(("bing_news_rss", _search_bing))
    searcher_list.append(("gdelt_news", _search_gdelt))
    searchers = tuple(searcher_list)
    for source, search in searchers:
        hydrate_shared_state(source)
        if shared_open(source):
            circuits[source]["open"] = True
            circuits[source]["shared"] = True
            continue
        for query_kind, query_text in _query_terms(profile):
            if time.monotonic() >= local_deadline or circuits[source]["open"] or shared_open(source):
                if shared_open(source):
                    circuits[source]["open"] = True
                    circuits[source]["shared"] = True
                break
            remaining = max(0.1, local_deadline - time.monotonic())
            try:
                rows, report = search(
                    profile,
                    timeout=min(timeout, remaining),
                    request_policy=request_policy,
                    query_text=query_text,
                    query_kind=query_kind,
                )
            except Exception as exc:  # noqa: BLE001 - search is nomination-only
                rows, report = [], {"source": source, "error": type(exc).__name__}
            source = str(report.get("source") or source)
            metrics["queries"][source] = int(metrics["queries"].get(source) or 0) + 1
            search_metrics = report.get("metrics") or {}
            metrics["requests"] += int(search_metrics.get("requests") or 0)
            metrics["bytes"] += int(search_metrics.get("bytes") or 0)
            metrics["latencies_ms"].extend(search_metrics.get("latencies_ms") or [])
            for reason, count in (report.get("rejection_reasons") or {}).items():
                metrics["rejection_reasons"][str(reason)] += int(count or 0)
            _record_circuit_failure(circuits.setdefault(source, {"open": False, "consecutive_failures": 0, "errors_by_kind": {}, "circuit_opened_at_company": None}), report, company=_org(profile))
            publish_shared_state(source)
            source_bucket = candidates_by_source.setdefault(source, [])
            seen = seen_nominations.setdefault(source, set())
            source_cap = 3 if (source == "google_news_rss" and news_feed_bytes_enabled()) or source == "bing_news_rss" else 10
            for row in rows:
                if not isinstance(row, dict):
                    continue
                target = str(row.get("candidate_url") or "")
                nomination_key = (target, _fold(row.get("title")))
                if not target or nomination_key in seen or len(source_bucket) >= source_cap:
                    continue
                if not _feed_identity_allowed(
                    profile,
                    str(row.get("title") or ""),
                    str(row.get("description") or ""),
                    str(row.get("publisher") or ""),
                ):
                    metrics["rejection_reasons"]["feed_identity_gate"] += 1
                    continue
                seen.add(nomination_key)
                row = {**row, "connector": source, "query_kind": row.get("query_kind") or query_kind}
                source_bucket.append(row)
        candidates.extend(candidates_by_source.get(source, []))
    for source, rows in candidates_by_source.items():
        metrics["source_yield"].setdefault(source, {"candidates": 0, "verified": 0, "published": 0})["candidates"] = len(rows)
    metrics["candidates"] = sum(len(rows) for rows in candidates_by_source.values())
    seen_urls: set[str] = set()
    qualified: list[dict[str, Any]] = []
    existing_activity = (profile.get("evidence") or {}).get("public_activity") if isinstance(profile.get("evidence"), dict) else None
    existing_items = ((existing_activity or {}).get("value") or {}).get("items") if isinstance(existing_activity, dict) else []
    seen_article_keys = {_news_dedup_key(item) for item in existing_items if isinstance(item, dict)}
    feed_published: dict[str, int] = {"google_news_rss": 0, "bing_news_rss": 0}
    for candidate in sorted(candidates, key=lambda item: (str(item.get("candidate_date") or ""), str(item.get("candidate_url") or ""), str(item.get("connector") or "")), reverse=True):
        target = str(candidate.get("candidate_url") or "")
        source = str(candidate.get("connector") or "")
        if target in seen_urls or time.monotonic() >= local_deadline or len(qualified) >= 10 or circuits.get(source, {}).get("open"):
            continue
        if candidate.get("feed_bytes") and feed_published.get(source, 0) >= 3:
            continue
        seen_urls.add(target)
        if candidate.get("feed_bytes"):
            # The RSS response itself is the verified source for this opt-in
            # path. Do not resolve the Google wrapper or fetch a publisher
            # page, while retaining the existing identity/date/outlet gates.
            article, report = dict(candidate), {"reason": "verified"}
        else:
            article, report = _qualify_candidate(profile, candidate, timeout=min(timeout, max(0.1, local_deadline - time.monotonic())), request_policy=request_policy, fetcher=publisher_fetcher)
        _record_circuit_failure(circuits.setdefault(source, {"open": False, "consecutive_failures": 0, "errors_by_kind": {}, "circuit_opened_at_company": None}), report, company=_org(profile))
        publish_shared_state(source)
        if article:
            article_key = _news_dedup_key(article)
            if article_key in seen_article_keys:
                metrics["rejection_reasons"]["duplicate_title_date"] += 1
                continue
            seen_article_keys.add(article_key)
            qualified.append(article)
            if candidate.get("feed_bytes"):
                feed_published[source] = feed_published.get(source, 0) + 1
            metrics["verified"] += 1
            metrics["source_yield"].setdefault(source, {"candidates": 0, "verified": 0, "published": 0})["verified"] += 1
        else:
            metrics["rejection_reasons"][str(report.get("reason") or "publisher_rejected")] += 1
        publisher_metrics = (report.get("metrics") or {}) if isinstance(report, dict) else {}
        metrics["requests"] += int(publisher_metrics.get("requests") or 0)
        metrics["bytes"] += int(publisher_metrics.get("bytes") or 0)
        metrics["latencies_ms"].extend(publisher_metrics.get("latencies_ms") or [])
    published: list[dict[str, Any]] = []
    seen_article_urls: set[str] = set()
    seen_article_keys: set[tuple[str, str]] = set()
    for article in sorted(qualified, key=lambda item: (str(item.get("published_at") or item.get("date") or ""), str(item.get("url") or ""), _fold(item.get("title"))), reverse=True):
        article_url = str(article.get("url") or "")
        article_key = _news_dedup_key(article)
        if article_url in seen_article_urls or article_key in seen_article_keys:
            continue
        seen_article_urls.add(article_url)
        seen_article_keys.add(article_key)
        published.append(article)
        source = str(article.get("connector") or "")
        metrics["source_yield"].setdefault(source, {"candidates": 0, "verified": 0, "published": 0})["published"] += 1
        if len(published) >= 10:
            break
    metrics["published"] = len(published)
    metrics["circuit_breaker"] = {
        source: {**dict(state), "errors_by_kind": dict(sorted((state.get("errors_by_kind") or {}).items()))}
        for source, state in sorted(circuits.items())
    }
    metrics["rejection_reasons"] = dict(sorted(metrics["rejection_reasons"].items()))
    metrics["elapsed_seconds"] = round(time.monotonic() - started, 3)
    return published, metrics


def attach_third_party_news(profile: dict[str, Any], items: list[dict[str, Any]], metrics: dict[str, Any]) -> dict[str, Any]:
    """Merge only qualified dated items into the existing public-activity record."""
    # Connector timings belong in the batch report, not the published profile.
    # Keeping live latency in run_metrics made two otherwise identical keyless
    # envelopes differ solely because the public search endpoints responded at
    # different speeds.  The profile contract contains the evidence, while the
    # runner retains the full metrics for operations accounting.
    if not items:
        return profile
    records = profile.setdefault("evidence", {})
    existing = records.get("public_activity") if isinstance(records.get("public_activity"), dict) else None
    existing_value = (existing or {}).get("value") if isinstance(existing, dict) else {}
    existing_items = list(existing_value.get("items") or []) if isinstance(existing_value, dict) else []
    seen = {_news_dedup_key(item) for item in existing_items if isinstance(item, dict)}
    merged = [*existing_items]
    for item in items:
        key = _news_dedup_key(item)
        if key not in seen:
            merged.append(item)
            seen.add(key)
    merged.sort(key=lambda item: (str(item.get("date") or ""), str(item.get("url") or "")), reverse=True)
    if existing is None:
        first = items[0]
        feed_item = bool(first.get("feed_bytes"))
        records["public_activity"] = evidence(
            "public_activity", "available", "third_party_news", str(first.get("source_url") or first.get("url") or ""),
            value={"items": merged[:20], "checked": True, "max_items": 20},
            note=("Approved Google News RSS item; the RSS response bytes were identity-checked." if feed_item else "Approved third-party dated news; every item was live-fetched and identity-checked."),
            retrieved_at=first.get("retrieved_at") or utc_now(), content_sha256=first.get("article_content_sha256") or first.get("content_sha256"),
            effective_at=first.get("published_at") or first.get("date"), extraction_method=str(first.get("extraction_method") or "publisher_article_html"),
        )
        records["public_activity"]["claim_span"] = str(first.get("article_claim_span") or first.get("claim_span") or first.get("title") or "")[:1000]
        if isinstance(first.get("quote"), dict):
            records["public_activity"]["quote"] = first["quote"]
        if isinstance(first.get("feed_quotes"), dict):
            records["public_activity"]["quote_fields"] = first["feed_quotes"]
    else:
        existing.setdefault("value", {})["items"] = merged[:20]
        existing["value"]["checked"] = True
    return profile


__all__ = [
    "GDELT_ENDPOINT",
    "GOOGLE_NEWS_ENDPOINT",
    "BING_NEWS_ENDPOINT",
    "BING_NEWS_ENV",
    "GOOGLE_DIRECT_URL_ENV",
    "NEWS_BREAKER_ENHANCEMENTS_ENV",
    "NEWS_ORGNR_QUERY_ENV",
    "NEWS_EXACT_GATE_ENV",
    "attach_third_party_news",
    "bing_news_enabled",
    "collect_third_party_news",
    "google_news_direct_url_enabled",
    "news_breaker_enhancements_enabled",
    "news_exact_gate_enabled",
    "news_orgnr_query_enabled",
    "third_party_news_enabled",
]
