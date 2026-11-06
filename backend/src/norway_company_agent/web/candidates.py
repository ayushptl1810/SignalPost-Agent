from __future__ import annotations

import os
import re
import unicodedata
from typing import Any, Callable

from ..core.identity import LEGAL_AND_GENERIC, NAME_DOMAIN_GENERIC as CORE_NAME_DOMAIN_GENERIC
from ..core.text import ascii_fold, fold_tokens
from ..core.orgnumber import digits_only
from .first_party import _domain_from_email, _host_is_blocked, _registry_email, _registry_raw
from .website import network_failure_class, normalize_homepage, registered_domain, resolve_host, site_root

# Consumer and ISP mailbox domains say nothing about a company's own website.
FREEMAIL_DOMAINS = {
    "gmail.com", "googlemail.com", "hotmail.com", "hotmail.no", "outlook.com", "outlook.no", "live.com", "live.no",
    "msn.com", "yahoo.com", "yahoo.no", "icloud.com", "me.com", "mac.com", "aol.com", "proton.me", "protonmail.com",
    "online.no", "getmail.no", "broadpark.no", "c2i.net", "start.no", "altibox.no", "lyse.net", "tele2.no",
    "telenor.net", "frisurf.no", "powertech.no", "bbnett.no", "chello.no", "combell.no", "sensewave.com", "gmx.com",
    "yandex.com", "mail.com",
}
# ponytail: sequential DNS check per generated name; thread pool if the universe run needs it.
NAME_DOMAIN_LIMIT = 6
NAME_DOMAIN_LOOKUP_LIMIT = 6
NAME_DOMAIN_STOPWORDS = set(LEGAL_AND_GENERIC) - {"og", "and"}
NAME_DOMAIN_GENERIC = set(CORE_NAME_DOMAIN_GENERIC)
NAME_CANDIDATE_REFINEMENTS_ENV = "SIGNALPOST_NAME_CANDIDATES"
EXTRA_NAME_SLUGS_ENV = "SIGNALPOST_EXTRA_SLUGS"
# A single generic word is not a useful company-domain discriminator.  Keep this
# list intentionally conservative: a distinctive one-word legal name still gets
# its bounded DNS-first attempt, while obvious category words do not.
COMMON_ONE_WORD_NAME_TOKENS = frozenset({
    "agency", "bygg", "byggservice", "company", "consult", "consulting", "design",
    "drift", "eiendom", "firma", "group", "gruppen", "handel", "holding", "hotel",
    "industri", "invest", "it", "klinikk", "media", "norge", "norsk", "office",
    "partner", "partners", "property", "regnskap", "restaurant", "service", "solutions",
    "senter", "studio", "transport", "utleie", "web", "verksted", "vvs",
})


def name_candidate_refinements_enabled() -> bool:
    """Return whether the S43 name-guess precision refinements are enabled."""
    return str(os.environ.get(NAME_CANDIDATE_REFINEMENTS_ENV, "1")).strip() != "0"


def extra_name_slugs_enabled(env: dict[str, str] | None = None) -> bool:
    """Return whether the bounded S52 fallback slugs are enabled."""
    values = env if env is not None else os.environ
    return str(values.get(EXTRA_NAME_SLUGS_ENV, "1")).strip() != "0"


def _resolves(host: str) -> dict[str, Any]:
    return resolve_host(host)


def _resolution_outcome(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return {
            "resolved": bool(value.get("resolved")),
            "failure_class": value.get("failure_class"),
            "failure_kind": value.get("failure_kind"),
        }
    if value:
        return {"resolved": True, "failure_class": None, "failure_kind": None}
    return {"resolved": False, "failure_class": "permanent", "failure_kind": "resolution"}


def _candidate(url: str, provider: str, score: float, reason: str, *, failure_class: str | None = None) -> dict[str, Any] | None:
    matched_url = normalize_homepage(url)
    normalized = site_root(matched_url)
    domain = registered_domain(normalized) if normalized else ""
    if not normalized or not domain or domain in FREEMAIL_DOMAINS or _host_is_blocked(domain):
        return None
    return {
        "url": normalized,
        "crawl_url": normalized,
        "matched_url": matched_url,
        "host": domain,
        "registered_domain": domain,
        "rank": 0,
        "score": score,
        "status": "accepted_for_crawl",
        "publishable_candidate": True,
        "provider": provider,
        "query": None,
        "reasons": [reason],
        "method": "registry_derived_candidate_v1",
        "failure_class": failure_class,
    }


def registry_email_candidate(profile: dict[str, Any]) -> dict[str, Any] | None:
    domain = _domain_from_email(_registry_email(profile, _registry_raw(profile)))
    return _candidate(f"https://{domain}/", "registry_email_domain", 0.95, "registry email domain is not a mailbox provider") if domain else None


def nav_employer_candidates(profile: dict[str, Any], nav_index: dict[str, dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Homepage the employer registered with NAV for this exact organisation number."""
    entry = (nav_index or {}).get(digits_only(profile.get("organisation_number")))
    homepages = (entry or {}).get("homepages") or []
    found = (_candidate(homepage, "nav_employer_homepage", 0.95, "NAV job feed lists this homepage for the exact organisation number") for homepage in homepages)
    return [candidate for candidate in found if candidate]


def subunit_website_candidates(profile: dict[str, Any]) -> list[dict[str, Any]]:
    locations = (((profile.get("evidence") or {}).get("locations") or {}).get("value") or {}).get("locations") or []
    found = (_candidate(str(item.get("website") or ""), "registry_subunit_website", 0.9, "registered establishment lists this website") for item in locations if item.get("website"))
    return [candidate for candidate in found if candidate]


def name_domain_candidates(
    profile: dict[str, Any],
    *,
    resolves: Callable[[str], Any] = _resolves,
    limit: int = NAME_DOMAIN_LIMIT,
    lookup_limit: int = NAME_DOMAIN_LOOKUP_LIMIT,
    include_com: bool = False,
) -> list[dict[str, Any]]:
    """Guess bounded DNS-first name variants; every hit still passes all gates."""
    slugs = name_domain_variants(profile.get("name"), include_com=include_com)
    candidates = []
    lookups = 0
    for slug in slugs:
        if lookups >= lookup_limit:
            break
        host = slug if slug.endswith(".com") else f"{slug}.no"
        lookups += 1
        try:
            resolution = _resolution_outcome(resolves(host))
        except OSError as exc:
            resolution = {"resolved": False, "failure_class": network_failure_class(exc) or "permanent", "failure_kind": "resolution"}
        if not resolution["resolved"] and resolution.get("failure_class") != "transient":
            continue
        provider = "name_derived_distinctive_com" if host.endswith(".com") else "name_derived_domain"
        reason = "domain guessed from the legal name resolves in DNS" if resolution["resolved"] else "domain guessed from the legal name had a transient DNS failure"
        candidate = _candidate(f"https://{host}/", provider, 0.5, reason, failure_class=resolution.get("failure_class"))
        if candidate:
            candidates.append(candidate)
        if len(candidates) >= limit:
            break
    return candidates


def _raw_name_tokens(value: Any) -> list[str]:
    return [token for token in re.findall(r"[^\W_]+", str(value or "").casefold(), flags=re.UNICODE) if token]


def _token_forms(token: str) -> list[str]:
    """Return the common Norwegian spelling forms used in domain names."""
    direct = token.translate(str.maketrans({"æ": "ae", "ø": "o", "å": "a"}))
    aa_or_a = token.replace("å", "aa").replace("Å", "Aa").translate(str.maketrans({"æ": "ae", "ø": "o"}))
    ae_or_a = token.replace("æ", "a").replace("Æ", "A").translate(str.maketrans({"ø": "o", "å": "a"}))
    oe = token.translate(str.maketrans({"æ": "ae", "ø": "oe", "å": "a"}))
    values = [direct, aa_or_a, ae_or_a, oe]
    return list(dict.fromkeys(re.sub(r"[^a-z0-9]", "", ascii_fold(item)) for item in values if item))


def name_domain_variants(name: Any, *, include_com: bool = False) -> list[str]:
    """Generate deterministic joined, hyphenated and Norwegian name variants.

    The returned values are hostnames and are deliberately small.  Callers must
    resolve them before fetching; spelling variants are candidates, not proof.
    """
    raw_tokens = _raw_name_tokens(name)
    if not raw_tokens:
        return []
    token_forms = [_token_forms(token) for token in raw_tokens]
    canonical = [forms[0] for forms in token_forms]
    legal = [token for token in canonical if token not in NAME_DOMAIN_STOPWORDS and len(token) > 1]
    if not legal:
        return []
    distinctive = [token for token in legal if token not in {"og", "and"}]
    trimmed = list(distinctive)
    while len(trimmed) > 1 and trimmed[-1] in NAME_DOMAIN_GENERIC:
        trimmed.pop()
    refinements_enabled = name_candidate_refinements_enabled()
    if refinements_enabled and len(distinctive) == 1 and distinctive[0] in COMMON_ONE_WORD_NAME_TOKENS:
        return []
    slugs: list[str] = []

    def add_forms(tokens: list[str]) -> None:
        if not tokens:
            return
        joined = "".join(tokens)
        hyphenated = "-".join(tokens)
        for base in (joined, hyphenated):
            if 4 <= len(base) <= 40:
                slugs.extend((base, f"{base}-as"))

    if refinements_enabled:
        # A short all-caps legal token is often the whole public brand.  Put it
        # before the longer permutations so the six-domain cap does not hide it.
        short_acronyms = [
            ascii_fold(token)
            for token in re.findall(r"(?<![^\W\d_])([A-Z]{2,4})(?![^\W\d_])", str(name or ""))
            if ascii_fold(token) not in NAME_DOMAIN_STOPWORDS
        ]
        for acronym in dict.fromkeys(short_acronyms):
            slugs.extend((acronym, f"{acronym}-as"))

    # Keeping the connector first preserves the high-value "...og..." form.
    add_forms(legal)
    add_forms(distinctive)
    add_forms(trimmed)
    if len(distinctive) >= 2:
        add_forms(distinctive[:2])
    if distinctive and len(distinctive[0]) >= 4:
        slugs.extend((distinctive[0], f"{distinctive[0]}-as"))

    # Add non-canonical Norwegian spellings without multiplying every compound.
    legal_positions = [index for index, token in enumerate(canonical) if token in legal]
    distinctive_positions = [index for index in legal_positions if canonical[index] not in {"og", "and"}]
    for index, forms in enumerate(token_forms):
        if index not in legal_positions:
            continue
        for alternative in forms[1:]:
            altered = [canonical[position] for position in legal_positions]
            altered[legal_positions.index(index)] = alternative
            add_forms(altered)
            if index in distinctive_positions:
                altered_distinctive = [canonical[position] for position in distinctive_positions]
                altered_distinctive[distinctive_positions.index(index)] = alternative
                add_forms(altered_distinctive)
    if extra_name_slugs_enabled() and len(distinctive) >= 2:
        joined_distinctive = "".join(distinctive)
        joined_as = joined_distinctive + "as"
        if 4 <= len(joined_as) <= 40:
            slugs.append(joined_as)
        if len(distinctive) >= 3:
            first_last = distinctive[0] + distinctive[-1]
            if 4 <= len(first_last) <= 40:
                slugs.append(first_last)
    unique = list(dict.fromkeys(slugs))
    if include_com:
        distinctive_enough = bool(distinctive and (len(distinctive) == 1 or len("".join(distinctive)) >= 9))
        if distinctive_enough:
            unique.extend(f"{slug}.com" for slug in unique if not slug.endswith(".com"))
    return list(dict.fromkeys(unique))


def name_domain_variant_is_partial(name: Any, variant: Any) -> bool:
    """Return whether a generated hostname omits part of the legal name.

    This is a nomination-time marker only.  The discovery engine applies the
    publication guard after the page identity and registry contact signals have
    been evaluated.
    """
    legal = [token for token in _raw_name_tokens(name) if token not in NAME_DOMAIN_STOPWORDS and len(token) > 1]
    if len(legal) <= 1:
        return False
    canonical = [_token_forms(token)[0] for token in legal]
    base = str(variant or "").casefold().split(".", 1)[0].removesuffix("-as")
    compact = re.sub(r"[^a-z0-9]", "", base)
    full = "".join(canonical)
    return compact != full and compact in full


def name_variant_slugs(name: Any) -> list[str]:
    """Return the small opt-in set of deliberately unusual name-domain forms."""
    raw = str(name or "")
    raw_tokens = _raw_name_tokens(raw)
    if not raw_tokens:
        return []
    canonical = [_token_forms(token)[0] for token in raw_tokens]
    legal = [token for token in canonical if token not in NAME_DOMAIN_STOPWORDS and len(token) > 1]
    if not legal:
        return []
    variants: list[str] = []

    def add(tokens: list[str], suffix: str = "") -> None:
        if not tokens:
            return
        base = "-".join(tokens) + suffix
        if 4 <= len(base) <= 40:
            variants.append(base)

    # Dotted initials are the most specific long-tail form, so keep them ahead
    # of the generic .com spelling when the company-level cap is applied.
    dotted_initials = re.search(r"\b((?:[A-Za-z]\.){2,})\s+(.+)$", raw)
    if dotted_initials:
        initials = "".join(char.casefold() for char in dotted_initials.group(1) if char.isalpha())
        tail = [_token_forms(token)[0] for token in _raw_name_tokens(dotted_initials.group(2)) if token not in NAME_DOMAIN_STOPWORDS]
        add([initials, *tail])

    # The ordinary generator already covers the compact .no spelling.  These
    # opt-in forms cover the observed long-tail spelling used by small sites.
    add(legal, ".com")
    if raw_tokens and raw_tokens[0] == "the":
        with_the = ["the", *[token for token in legal if token != "the"]]
        add(with_the)
        add(with_the, ".com")

    if raw_tokens[0] in {"sameiet", "stiftelsen"}:
        dropped = [token for token in canonical[1:] if token not in NAME_DOMAIN_STOPWORDS and len(token) > 1]
        add(dropped)
        add(dropped, ".com")
    return list(dict.fromkeys(variants))


def registry_candidates(
    profile: dict[str, Any],
    *,
    name_domains: bool = True,
    resolves: Callable[[str], bool] = _resolves,
    nav_index: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Deterministic candidates that need no search call, strongest first, deduplicated by registered domain."""
    ordered = [*nav_employer_candidates(profile, nav_index), registry_email_candidate(profile), *subunit_website_candidates(profile)]
    if name_domains:
        ordered.extend(name_domain_candidates(profile, resolves=resolves, include_com=True))
    seen: set[str] = set()
    result = []
    for candidate in ordered:
        if candidate and candidate["registered_domain"] not in seen:
            seen.add(candidate["registered_domain"])
            result.append(candidate)
    return result


def should_skip_search_triage(profile: dict[str, Any], nav_index: dict[str, dict[str, Any]] | None) -> bool:
    """Gate only the paid search fallback for low-yield S2/S3 profiles."""
    raw = _registry_raw(profile)
    legal_form = str(profile.get("legal_form") or raw.get("organisasjonsform.kode") or "").casefold()
    employees = profile.get("employees")
    if employees not in (None, ""):
        return False
    activity = str(profile.get("industry_code") or raw.get("naeringskode1.kode") or "").split(".", 1)[0]
    explicit_stratum = str(profile.get("stratum") or "")
    low_value = explicit_stratum in {"S2", "S3"} or (legal_form in {"as", "asa"} and activity in {"68", "64", "00"})
    if not low_value:
        return False
    registry_website = profile.get("website") or raw.get("hjemmeside") or raw.get("Hjemmeside")
    if str(registry_website or "").strip() or registry_email_candidate(profile):
        return False
    org = digits_only(profile.get("organisation_number"))
    return not bool(((nav_index or {}).get(org) or {}).get("homepages"))
