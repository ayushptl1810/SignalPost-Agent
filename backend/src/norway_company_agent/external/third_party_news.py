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
NEWS_FEED_BYTES_ENV = "SIGNALPOST_NEWS_FEED_BYTES"
_SEARCH_USER_AGENT = "SignalpostResearch/1.0 (bounded public-news qualification)"
_LEGAL = {"as", "asa", "sa", "ba", "da", "ans", "enk", "nuf", "sti", "iks"}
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
    tokens = [token for token in _fold(profile.get("name")).split() if token not in _LEGAL]
    municipality = _fold(profile.get("municipality"))
    distinctive = [token for token in tokens if token not in _GENERIC and token != municipality]
    core = " ".join(distinctive)
    if len("".join(distinctive)) < 6 or not distinctive or (len(distinctive) == 1 and distinctive[0] in _COMMON_SURNAMES):
        return "", distinctive
    return core, distinctive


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
    core, _tokens = _name_core(profile)
    org = _org(profile)
    terms: list[tuple[str, str]] = []
    if core:
        terms.append(("registered_name_core", f'"{core}"'))
    if org:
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
    tokens = [token for token in _fold(profile.get("name")).split() if token not in _LEGAL]
    municipality = _fold(profile.get("municipality"))
    return [token for token in tokens if token not in _GENERIC and token != municipality]


def _feed_identity_allowed(profile: dict[str, Any], title: str, description: str) -> bool:
    text = f"{title} {description}"
    own_org = _org(profile)
    numbers = set(extract_org_numbers(text))
    labelled_numbers = _labelled_org_numbers(text)
    if own_org and (labelled_numbers - {own_org}):
        return False
    distinctive = _feed_distinctive_tokens(profile)
    if not distinctive or (len(distinctive) == 1 and distinctive[0] in _COMMON_SURNAMES):
        return False
    if own_org and own_org in numbers:
        return True
    core = " ".join(distinctive)
    if len("".join(distinctive)) < 6 or not all(_feed_word_match(token, text) for token in distinctive):
        return False
    legal_terms = [token for token in _fold(profile.get("legal_form")).split() if token]
    name_legal_terms = [token for token in _fold(profile.get("name")).split() if token in _LEGAL]
    municipality_values, _addresses = _identity_fields(profile)
    identity_terms = [*legal_terms, *name_legal_terms, *municipality_values]
    return bool(core and any(_feed_word_match(term, text) for term in identity_terms if term))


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


def _search_google_feed_bytes(
    profile: dict[str, Any],
    *,
    timeout: float,
    request_policy: Any = None,
    query_text: str | None = None,
    query_kind: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Qualify bounded Google RSS items directly from the fetched feed bytes."""
    query = query_text or f'"{profile.get("name", "")}"'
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
        report["error"] = metrics.get("error")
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
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        description = (item.findtext("description") or "").strip()
        pub_date_text = (item.findtext("pubDate") or "").strip()
        source_node = item.find("source")
        publisher_name = (source_node.text or "").strip() if source_node is not None else ""
        publisher_url = str(source_node.get("url") or "").strip() if source_node is not None else ""
        published_at = _feed_published_at(pub_date_text)
        parsed_link = urllib.parse.urlparse(link)
        reason: str | None = None
        if not title or not link or parsed_link.scheme not in {"http", "https"} or not parsed_link.hostname:
            reason = "feed_item_url_or_title_invalid"
        elif not _feed_identity_allowed(profile, title, description):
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
                "candidate_url": link,
                "url": link,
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


def _search_google(profile: dict[str, Any], *, timeout: float, request_policy: Any = None, query_text: str | None = None, query_kind: str | None = None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    if news_feed_bytes_enabled():
        return _search_google_feed_bytes(profile, timeout=timeout, request_policy=request_policy, query_text=query_text, query_kind=query_kind)
    query = query_text or f'"{profile.get("name", "")}"'
    url = GOOGLE_NEWS_ENDPOINT + "?" + urllib.parse.urlencode({"q": query, "hl": "no", "gl": "NO", "ceid": "NO:no"})
    document, metrics = _fetch_bytes(url, timeout=timeout, request_policy=request_policy, accept="application/rss+xml, application/xml, text/xml", max_bytes=500_000, honour_robots=False)
    if not document:
        return [], {"source": "google_news_rss", "candidates": 0, "error": metrics.get("error"), "metrics": metrics}
    try:
        root = ET.fromstring(document["raw"])
    except ET.ParseError:
        return [], {"source": "google_news_rss", "candidates": 0, "error": "invalid_rss", "metrics": metrics}
    candidates: list[dict[str, Any]] = []
    for item in root.findall(".//item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        publisher = (item.findtext("source") or "").strip()
        description = (item.findtext("description") or "").strip()
        if link and title and _candidate_matches(profile, title, description):
            candidates.append({"connector": "google_news_rss", "query_kind": query_kind, "search_url": url, "candidate_url": link, "title": title, "description": description, "publisher": publisher, "candidate_date": _published_at(item.findtext("pubDate"))})
    return candidates[:8], {"source": "google_news_rss", "candidates": len(candidates[:8]), "metrics": metrics}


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
        if link and title and _candidate_matches(profile, title, description):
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


def _circuit_failure(report: dict[str, Any]) -> bool:
    metrics = report.get("metrics") if isinstance(report, dict) else {}
    if not isinstance(metrics, dict):
        metrics = {}
    status = int(metrics.get("status_code") or 0)
    error = str(report.get("error") or metrics.get("error") or "").casefold() if isinstance(report, dict) else str(metrics.get("error") or "").casefold()
    return status in {403, 429} or any(token in error for token in ("timeout", "timed_out", "timed out", "operation exceeded", "urlopen error", "too many requests", "http 403", "http 429"))


def _record_circuit_failure(state: dict[str, Any], report: dict[str, Any]) -> None:
    if _circuit_failure(report):
        state["consecutive_failures"] = int(state.get("consecutive_failures") or 0) + 1
    else:
        state["consecutive_failures"] = 0
    if state["consecutive_failures"] >= 2:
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
        "source_yield": {"gdelt_news": {"candidates": 0, "verified": 0, "published": 0}, "google_news_rss": {"candidates": 0, "verified": 0, "published": 0}},
        "phase_timings_ms": {"activity": 0.0},
        "queries": {"gdelt_news": 0, "google_news_rss": 0},
        "circuit_breaker": {},
    }
    if not metrics["enabled"]:
        metrics["note"] = "SIGNALPOST_THIRD_PARTY_NEWS=0" + (" (default off)" if configured is None else "")
        return [], metrics
    if not _org(profile) or not _name_core(profile)[0]:
        metrics["note"] = "registered name core or organisation number unavailable"
        return [], metrics
    policy_item = {"platform": "news", "acquisition_mode": "permitted_public_page", "rights_status": "approved"}
    approved = {connector: policy_is_approved({**policy_item, "connector_id": connector}, path=policy_path) for connector in ("gdelt_news", "google_news_rss")}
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
    candidates_by_source: dict[str, list[dict[str, Any]]] = {"gdelt_news": [], "google_news_rss": []}
    seen_nominations: dict[str, set[tuple[str, str]]] = {"gdelt_news": set(), "google_news_rss": set()}
    circuits: dict[str, dict[str, Any]] = {
        "gdelt_news": {"open": False, "consecutive_failures": 0},
        "google_news_rss": {"open": False, "consecutive_failures": 0},
    }

    def shared_open(source: str) -> bool:
        if shared_circuit is None:
            return False
        if shared_circuit_lock is None:
            return bool((shared_circuit.get(source) or {}).get("open"))
        with shared_circuit_lock:
            return bool((shared_circuit.get(source) or {}).get("open"))

    def publish_shared_state(source: str) -> None:
        if shared_circuit is None or not circuits.get(source, {}).get("open"):
            return
        state = dict(circuits[source])
        state["shared"] = True
        if shared_circuit_lock is None:
            shared_circuit[source] = state
        else:
            with shared_circuit_lock:
                shared_circuit[source] = state

    searchers: tuple[tuple[str, Callable[..., tuple[list[dict[str, Any]], dict[str, Any]]]], ...] = (
        ("google_news_rss", search_fetcher or _search_google),
        ("gdelt_news", _search_gdelt),
    )
    for source, search in searchers:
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
            _record_circuit_failure(circuits.setdefault(source, {"open": False, "consecutive_failures": 0}), report)
            publish_shared_state(source)
            source_bucket = candidates_by_source.setdefault(source, [])
            seen = seen_nominations.setdefault(source, set())
            source_cap = 3 if source == "google_news_rss" and news_feed_bytes_enabled() else 10
            for row in rows:
                if not isinstance(row, dict):
                    continue
                target = str(row.get("candidate_url") or "")
                nomination_key = (target, _fold(row.get("title")))
                if not target or nomination_key in seen or len(source_bucket) >= source_cap:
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
    feed_published = 0
    for candidate in sorted(candidates, key=lambda item: (str(item.get("candidate_date") or ""), str(item.get("candidate_url") or ""), str(item.get("connector") or "")), reverse=True):
        target = str(candidate.get("candidate_url") or "")
        source = str(candidate.get("connector") or "")
        if target in seen_urls or time.monotonic() >= local_deadline or len(qualified) >= 10 or circuits.get(source, {}).get("open"):
            continue
        if candidate.get("feed_bytes") and feed_published >= 3:
            continue
        seen_urls.add(target)
        if candidate.get("feed_bytes"):
            # The RSS response itself is the verified source for this opt-in
            # path. Do not resolve the Google wrapper or fetch a publisher
            # page, while retaining the existing identity/date/outlet gates.
            article, report = dict(candidate), {"reason": "verified"}
        else:
            article, report = _qualify_candidate(profile, candidate, timeout=min(timeout, max(0.1, local_deadline - time.monotonic())), request_policy=request_policy, fetcher=publisher_fetcher)
        _record_circuit_failure(circuits.setdefault(source, {"open": False, "consecutive_failures": 0}), report)
        publish_shared_state(source)
        if article:
            qualified.append(article)
            if candidate.get("feed_bytes"):
                feed_published += 1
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
    seen_article_titles: set[str] = set()
    for article in sorted(qualified, key=lambda item: (str(item.get("published_at") or item.get("date") or ""), str(item.get("url") or ""), _fold(item.get("title"))), reverse=True):
        article_url = str(article.get("url") or "")
        article_title = _fold(article.get("title"))
        if article_url in seen_article_urls or article_title in seen_article_titles:
            continue
        seen_article_urls.add(article_url)
        seen_article_titles.add(article_title)
        published.append(article)
        source = str(article.get("connector") or "")
        metrics["source_yield"].setdefault(source, {"candidates": 0, "verified": 0, "published": 0})["published"] += 1
        if len(published) >= 10:
            break
    metrics["published"] = len(published)
    metrics["circuit_breaker"] = {source: dict(state) for source, state in sorted(circuits.items())}
    metrics["rejection_reasons"] = dict(metrics["rejection_reasons"])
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
    seen = {(str(item.get("date") or ""), str(item.get("url") or ""), str(item.get("title") or "")) for item in existing_items if isinstance(item, dict)}
    merged = [*existing_items]
    for item in items:
        key = (str(item.get("date") or ""), str(item.get("url") or ""), str(item.get("title") or ""))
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


__all__ = ["GDELT_ENDPOINT", "GOOGLE_NEWS_ENDPOINT", "attach_third_party_news", "collect_third_party_news", "third_party_news_enabled"]
