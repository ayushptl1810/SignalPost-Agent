from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from norway_company_agent.core.identity import apply_g4_site_social_links, apply_website_identity_gate  # noqa: E402
from norway_company_agent.web.website import normalize_social_url  # noqa: E402

PAGE = "https://facebook.com/profile.php?id=61550686697634"


def test_s64_page_id_url_keeps_numeric_id_only() -> None:
    assert normalize_social_url("https://www.facebook.com/profile.php?id=61550686697634&ref=x") == {"platform": "facebook", "url": PAGE}
    assert normalize_social_url("https://www.facebook.com/profile.php?id=union.vvs") is None
    assert normalize_social_url("https://www.facebook.com/profile.php") is None
    # Posts are not profiles, so they must not count as a second facebook link (Berg & Wigum).
    assert normalize_social_url("https://www.facebook.com/permalink.php?story_fbid=1&id=100063574990562") is None


def _gate(links: list[dict[str, str]]) -> dict:
    profile = {"organisation_number": "930755869", "name": "UNION VVS AS", "raw": {}, "evidence": {}}
    website = {
        "status": "available",
        "value": {"final_url": "https://www.union-vvs.no/", "title": "Union VVS AS", "main_text_excerpt": "Union VVS AS org.nr 930 755 869", "discovered_social_links": links},
    }
    return apply_website_identity_gate(profile, website)["website"]["value"]


def test_s64_sole_page_id_on_verified_site_is_published() -> None:
    value = _gate([{"platform": "facebook", "url": PAGE}])
    assert {"platform": "facebook", "url": PAGE} in value["social_links"]
    assert apply_g4_site_social_links({"value": value})["value"]["social_links"] == [{"platform": "facebook", "url": PAGE}]


@pytest.mark.parametrize(
    "extra",
    [
        {"platform": "facebook", "url": "https://facebook.com/profile.php?id=100063466390070"},  # two ids: whose is whose?
        {"platform": "facebook", "url": "https://facebook.com/unionvvs"},  # a named page wins
    ],
)
def test_s64_page_id_withheld_when_not_the_only_facebook_link(extra: dict[str, str]) -> None:
    value = _gate([{"platform": "facebook", "url": PAGE}, extra])
    assert all(link["url"] != PAGE for link in value["social_links"])


def test_s64_page_id_has_rollback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIGNALPOST_FB_PROFILE_ID", "0")
    assert normalize_social_url("https://www.facebook.com/profile.php?id=61550686697634") is None
