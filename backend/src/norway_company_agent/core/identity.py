from __future__ import annotations

import re
import os
import unicodedata
import urllib.parse
from typing import Any

from .orgnumber import digits_only, extract_org_numbers
from .text import fold_tokens


LEGAL_AND_GENERIC = {
    "as", "asa", "ans", "da", "enk", "iks", "sa", "sam", "sti", "stiftelsen",
    "nuf", "ab", "b", "v", "limited", "ltd", "inc", "plc", "the", "og", "and",
}

# Shared with name-derived domain generation.  The social rule adds a few
# words that are also common but are not removed from generated candidates.
NAME_DOMAIN_GENERIC = frozenset({
    "norge", "norsk", "gruppen", "group", "holding", "company", "bygg", "byggservice",
    "transport", "invest", "service", "consult", "regnskap", "eiendom",
})
SOCIAL_DOMAIN_GENERIC = NAME_DOMAIN_GENERIC | frozenset({"post", "info", "firma", "norway"})
SOCIAL_G4_SITE_ENV = "SIGNALPOST_SOCIAL_G4_SITE"
SOCIAL_LEGAL_NAME_REASONS = frozenset({
    "normalized legal-name sequence appears in the social handle",
    "single distinctive legal-name token appears in the social handle",
})
FB_PAGE_ID_REASON = "only facebook page id linked by the verified website"


def _admit_sole_facebook_page_id(assessments: list[dict[str, Any]]) -> None:
    """A verified site linking one numeric facebook page id, and no named page, links its own page."""
    facebook = [item for item in assessments if item.get("platform") == "facebook"]
    page_ids = {str(item.get("url") or "") for item in facebook if "/profile.php?id=" in str(item.get("url") or "")}
    if len(page_ids) != 1 or len(facebook) != sum(1 for item in facebook if str(item.get("url") or "") in page_ids):
        return
    for item in facebook:
        item.update(publishable=True, identity_score=0.95, reason=FB_PAGE_ID_REASON)


MAX_OTHER_ORG_NUMBERS = 3


def _tokens(value: Any) -> list[str]:
    return [token for token in fold_tokens(value) if token not in LEGAL_AND_GENERIC and len(token) > 1]


name_tokens = _tokens


def _structured_names(value: Any) -> list[str]:
    names: list[str] = []
    if isinstance(value, dict):
        for key, child in value.items():
            if key in {"name", "legalName", "alternateName"} and isinstance(child, str):
                names.append(child)
            else:
                names.extend(_structured_names(child))
    elif isinstance(value, list):
        for child in value:
            names.extend(_structured_names(child))
    return names


def _group_org_numbers(profile: dict[str, Any]) -> set[str]:
    """Return registry group numbers that are allowed as related evidence."""
    found: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key in ("organisasjonsnummer", "parentOrganisasjonsnummer"):
                number = digits_only(node.get(key))
                if number:
                    found.add(number)
            for child in node.values():
                walk(child)
        elif isinstance(node, list):
            for child in node:
                walk(child)

    walk(((profile.get("evidence") or {}).get("group") or {}).get("value"))
    found.discard(digits_only(profile.get("organisation_number")))
    return found


def assess_website_identity(profile: dict[str, Any]) -> dict[str, Any]:
    website = profile.get("evidence", {}).get("website", {})
    value = website.get("value") or {}
    core = _tokens(profile.get("name"))
    hostname = urllib.parse.urlparse(value.get("final_url") or website.get("source_url") or "").hostname or ""
    structured_names = _structured_names(value.get("structured_organisations") or [])
    structured_identity_text = __import__("json").dumps(
        [*(value.get("structured_organisations") or []), *(value.get("structured_identifiers") or [])],
        ensure_ascii=False,
    )
    rendered = value.get("js_fallback") or {}
    homepage_identity_parts = [
        value.get("title"), value.get("description"), value.get("identity_text_excerpt"), hostname, *structured_names, structured_identity_text,
        rendered.get("title"),
    ]
    candidate_parts = [
        *homepage_identity_parts, value.get("main_text_excerpt"),
        *[page.get("title") for page in value.get("pages", [])],
        *[page.get("main_text_excerpt") for page in value.get("pages", [])],
        *[page.get("identity_text_excerpt") for page in value.get("pages", [])],
    ]
    candidate_parts.append(rendered.get("main_text_excerpt"))
    candidate_text = " ".join(str(part or "") for part in candidate_parts)
    homepage_candidate_text = " ".join(str(part or "") for part in [*homepage_identity_parts, value.get("main_text_excerpt"), rendered.get("main_text_excerpt")])
    normalized_candidate_text = " ".join(_tokens(candidate_text))
    candidate_tokens = set(_tokens(candidate_text))
    org_digits = digits_only(profile.get("organisation_number"))
    homepage_org_numbers = extract_org_numbers(homepage_candidate_text)
    other_org_numbers = homepage_org_numbers - {org_digits}
    overlap = sorted(set(core) & candidate_tokens)
    ratio = len(overlap) / len(set(core)) if core else 0.0
    reasons = []
    parked_markers = (
        "domain is for sale", "domain for sale", "hugedomains", "parked at", "miss hosting",
        "her flytter snart en ny gjest", "has been informing visitors",
        "find the best information and most relevant links on all topics related to",
    )
    normalized_raw = unicodedata.normalize("NFKD", candidate_text).encode("ascii", "ignore").decode().casefold()
    homepage_token_sets = [set(_tokens(part)) for part in homepage_identity_parts if part]
    exact_homepage_name = bool(core and any(set(core).issubset(tokens) for tokens in homepage_token_sets))
    substantive_homepage = len(str(value.get("main_text_excerpt") or "").strip()) >= 100
    registry_listed_website = bool(profile.get("website") or (profile.get("raw") or {}).get("hjemmeside") or (profile.get("raw") or {}).get("Hjemmeside"))
    title_tokens = set(_tokens(value.get("title") or rendered.get("title") or ""))
    title_brand_tokens = sorted(token for token in title_tokens if token not in set(core) and len(token) > 3)
    group_markers = (
        "gruppen", "gruppe", "group", "konsern", "konsernet", "våre skoler", "our schools",
        "our companies", "subsidiaries", "brands", "brand", "international schools",
    )
    # The company's own name is never a foreign brand: "rsvgruppen" in the title of RSV GRUPPEN AS,
    # and "gruppen" from the legal name is not a group marker.
    core_compact = "".join(core)
    title_has_compact_name = bool(core_compact and any(core_compact in token for token in title_tokens))
    foreign_group_markers = [marker for marker in group_markers if marker not in set(core)]
    group_or_brand = bool(
        title_brand_tokens
        and core
        and not (set(core) & title_tokens)
        and not title_has_compact_name
        and any(marker in normalized_raw for marker in foreign_group_markers)
    )
    is_business_sports_club = bool(re.search(r"(?:^|\s)B\.?\s*I\.?\s*L\.?(?:\s|$)", str(profile.get("name") or ""), re.I))
    allowed_group_numbers = _group_org_numbers(profile)
    page_org_numbers = extract_org_numbers(candidate_text)
    contradicting_org_numbers = sorted(page_org_numbers - {org_digits} - allowed_group_numbers)
    related_org_numbers = sorted(page_org_numbers & allowed_group_numbers)
    if group_or_brand:
        score = 0.3
        reasons.append(f"site title is dominated by a brand/group name outside the legal name: {', '.join(title_brand_tokens[:4])}")
    elif any(marker in normalized_raw for marker in parked_markers):
        score = 0.1
        reasons.append("captured page is a parked, for-sale, or generic hosting placeholder")
    elif is_business_sports_club and "bedriftsidrett" not in normalized_candidate_text and "b i l" not in normalized_candidate_text:
        score = 0.3
        reasons.append("business sports-club entity points to the operating company's site without club evidence")
    elif org_digits and org_digits in homepage_org_numbers and len(other_org_numbers) >= MAX_OTHER_ORG_NUMBERS:
        score = 0.85
        reasons.append("organisation number appears on a page that lists many other organisations (directory-like)")
    elif contradicting_org_numbers:
        score = 0.0
        reasons.append(f"page contains a contradicting organisation number: {', '.join(contradicting_org_numbers)}")
    elif org_digits and org_digits in homepage_org_numbers:
        score = 1.0
        reasons.append("exact organisation number appears in homepage identity evidence")
    elif len(core) >= 2 and exact_homepage_name:
        score = 0.95
        reasons.append("all normalized legal-name tokens appear together in homepage identity evidence")
    elif len(core) == 1 and exact_homepage_name and substantive_homepage:
        score = 0.95
        reasons.append("single distinctive legal-name token appears in homepage identity evidence with substantive content")
    elif len(core) == 1 and exact_homepage_name and registry_listed_website and not other_org_numbers:
        score = 0.95
        reasons.append("registry-listed homepage names the legal entity; sparse content is accepted without a contradicting organisation number")
    elif ratio >= 0.75 and len(overlap) >= 2:
        score = 0.85
        reasons.append("most legal-name tokens appear, but exact identity is incomplete")
    elif ratio >= 0.5 and len(overlap) >= 2:
        score = 0.65
        reasons.append("partial legal-name overlap only")
    else:
        score = 0.3
        reasons.append("registry-linked URL lacks strong exact-entity identity evidence")
    status = "exact" if score >= 0.9 else "review" if score >= 0.8 else "related_or_uncertain"
    return {
        "status": status,
        "score": score,
        "publishable": status == "exact" and not group_or_brand,
        "legal_name_tokens": core,
        "matched_tokens": overlap,
        "page_organisation_numbers": sorted(page_org_numbers),
        "allowed_group_organisation_numbers": related_org_numbers,
        "contradicting_organisation_numbers": contradicting_org_numbers,
        "contradicted": bool(contradicting_org_numbers),
        "group_or_brand": group_or_brand,
        "group_or_brand_tokens": title_brand_tokens,
        "reasons": reasons,
        "method": "deterministic_name_org_evidence_v2",
    }


def _social_handle_compact(link: dict[str, str]) -> str:
    parsed = urllib.parse.urlparse(link.get("url") or "")
    segment = next((part for part in reversed(parsed.path.split("/")) if part), "")
    folded = unicodedata.normalize("NFKD", urllib.parse.unquote(segment)).encode("ascii", "ignore").decode().casefold()
    tokens = re.findall(r"[a-z0-9]+", folded)
    suffixes = {"as", "asa", "ans", "da", "norge", "norway", "no", "group"}
    while tokens and tokens[-1] in suffixes:
        tokens.pop()
    return "".join(tokens)


def assess_social_identity(profile: dict[str, Any], link: dict[str, str], *, domain_label: str | None = None) -> dict[str, Any]:
    core = _tokens(profile.get("name"))
    parsed = urllib.parse.urlparse(link.get("url") or "")
    handle_text = urllib.parse.unquote(parsed.path)
    handle_compact = "".join(_tokens(handle_text))
    matched = [token for token in core if token in handle_compact]
    core_compact = "".join(core)
    ratio = len(set(matched)) / len(set(core)) if core else 0.0
    if core_compact and core_compact in handle_compact:
        score = 0.98
        reason = "normalized legal-name sequence appears in the social handle"
    elif len(core) == 1 and matched:
        score = 0.95
        reason = "single distinctive legal-name token appears in the social handle"
    elif ratio >= 0.75 and len(set(matched)) >= 2:
        score = 0.9
        reason = "most legal-name tokens appear in the social handle"
    elif domain_label:
        raw_label = str(domain_label).casefold().split(".", 1)[0]
        label = re.sub(r"[^a-z0-9]", "", unicodedata.normalize("NFKD", raw_label).encode("ascii", "ignore").decode().casefold())
        handle_compact = _social_handle_compact(link)
        if len(label) >= 5 and label not in SOCIAL_DOMAIN_GENERIC and handle_compact == label:
            score = 0.92
            reason = "handle matches verified domain label"
        else:
            score = 0.3
            reason = "social handle lacks strong exact-entity name evidence"
    else:
        score = 0.3
        reason = "social handle lacks strong exact-entity name evidence"
    return {
        **link,
        "identity_score": score,
        "publishable": score >= 0.9,
        "matched_tokens": matched,
        "reason": reason,
        "method": "deterministic_social_handle_identity_v1",
    }


def social_g4_site_enabled(env: Any = None) -> bool:
    """Allow high-confidence name-handle links on a website published by G4."""
    values = os.environ if env is None else env
    return str(values.get(SOCIAL_G4_SITE_ENV, "1")).strip() != "0"


def apply_g4_site_social_links(website: dict[str, Any]) -> dict[str, Any]:
    """Select conservative social links after a G4-only website publication."""
    value = website.setdefault("value", {})
    if not social_g4_site_enabled():
        value["social_links"] = []
        return website

    accepted: list[dict[str, str]] = []
    accepted_by_platform: dict[str, int] = {}
    for item in value.get("social_link_assessments") or []:
        if not isinstance(item, dict) or item.get("publishable") is not True:
            continue
        if str(item.get("reason") or "") not in SOCIAL_LEGAL_NAME_REASONS | {FB_PAGE_ID_REASON}:
            continue
        try:
            identity_score = float(item.get("identity_score") or 0.0)
        except (TypeError, ValueError):
            identity_score = 0.0
        if identity_score < 0.95:
            continue
        platform = str(item.get("platform") or "unknown")
        url = str(item.get("url") or "")
        if not url or accepted_by_platform.get(platform, 0) >= 2:
            continue
        accepted.append({"platform": platform, "url": url})
        accepted_by_platform[platform] = accepted_by_platform.get(platform, 0) + 1
    value["social_links"] = accepted
    return website


def apply_website_identity_gate(profile: dict[str, Any], website: dict[str, Any]) -> dict[str, Any]:
    if website.get("status") != "available":
        return {"website": website, "assessment": None, "quarantined_social_links": 0}
    temporary_profile = {**profile, "evidence": {**profile.get("evidence", {}), "website": website}}
    value = website.get("value") or {}
    assessment = assess_website_identity(temporary_profile)
    value["identity_assessment"] = assessment
    original = list(value.get("discovered_social_links") or value.get("social_links") or [])
    value["discovered_social_links"] = original
    registered = str(value.get("registered_domain") or "")
    if not registered:
        host = urllib.parse.urlparse(str(value.get("final_url") or website.get("source_url") or "")).hostname or ""
        registered = host.removeprefix("www.")
    domain_label = registered.rsplit(".", 2)[0] if registered.count(".") >= 2 else registered.split(".", 1)[0]
    social_assessments = [assess_social_identity(profile, link, domain_label=domain_label) for link in original]
    _admit_sole_facebook_page_id(social_assessments)
    social_v2 = str(os.environ.get("SIGNALPOST_SOCIAL_V2", "1")).strip() != "0"
    homepage_context = {
        str(item.get("url") or "").casefold()
        for item in value.get("social_link_context") or []
        if isinstance(item, dict)
        and str(item.get("location") or "").casefold() in {"header", "footer"}
    }
    passing_by_platform: dict[str, set[str]] = {}
    for item in social_assessments:
        if item.get("publishable"):
            passing_by_platform.setdefault(str(item.get("platform") or "unknown"), set()).add(str(item.get("url") or ""))
    if social_v2:
        for item in social_assessments:
            if not item.get("publishable"):
                if str(item.get("url") or "").casefold() in homepage_context:
                    item["publishable"] = True
                    item["reason"] = "link appears in verified homepage header or footer"
                else:
                    item["reason"] = item.get("reason") or "social link lacks verified identity or homepage chrome provenance"
        accepted_by_platform: dict[str, int] = {}
        for item in social_assessments:
            if not item.get("publishable"):
                continue
            platform = str(item.get("platform") or "unknown")
            accepted_by_platform[platform] = accepted_by_platform.get(platform, 0) + 1
            if accepted_by_platform[platform] > 2:
                item["publishable"] = False
                item["reason"] = "platform_cap_exceeded"
    else:
        capped_platforms = {platform for platform, urls in passing_by_platform.items() if len(urls) > 2}
        for item in social_assessments:
            if item.get("publishable") and str(item.get("platform") or "unknown") in capped_platforms:
                item["publishable"] = False
                item["reason"] = "platform_cap_exceeded"
    value["social_link_assessments"] = social_assessments
    value["social_links"] = [
        {"platform": item["platform"], "url": item["url"]}
        for item in social_assessments
        if assessment["publishable"] and item["publishable"]
    ]
    website["value"] = value
    return {
        "website": website,
        "assessment": assessment,
        "quarantined_social_links": len(original) - len(value["social_links"]),
    }
