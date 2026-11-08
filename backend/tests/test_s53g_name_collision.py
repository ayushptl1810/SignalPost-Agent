from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from norway_company_agent.external import third_party_news  # noqa: E402
from scripts.analysis.report_news_name_collisions import build_report  # noqa: E402
from scripts.build.build_norwegian_news_name_collisions import build  # noqa: E402


def _profile(
    name: str,
    *,
    organisation_number: str = "998000011",
    municipality: str = "Asker",
    poststed: str | None = None,
) -> dict:
    poststed = poststed or municipality
    return {
        "organisation_number": organisation_number,
        "name": name,
        "legal_form": "AS",
        "municipality": municipality,
        "raw": {
            "registreringsdatoEnhetsregisteret": "2020-01-01",
            "forretningsadresse.kommune": municipality,
            "forretningsadresse.poststed": poststed,
            "naeringskode1.kode": "46.900",
        },
        "evidence": {},
    }


def _write_registry(path: Path) -> None:
    rows = [
        {
            "organisasjonsnummer": "929265211",
            "navn": "OLSEN RØR AS",
            "organisasjonsform.kode": "AS",
            "forretningsadresse.kommune": "Asker",
            "forretningsadresse.poststed": "Vettre",
        },
        {
            "organisasjonsnummer": "931527150",
            "navn": "T. OLSEN RØR AS",
            "organisasjonsform.kode": "AS",
            "forretningsadresse.kommune": "Målselv",
            "forretningsadresse.poststed": "Bardufoss",
        },
        {
            "organisasjonsnummer": "998000011",
            "navn": "HANSEN MEKANISKE AS",
            "organisasjonsform.kode": "AS",
            "forretningsadresse.kommune": "Stavanger",
            "forretningsadresse.poststed": "Stavanger",
        },
    ]
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=sorted(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


@pytest.fixture
def collision_artifact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    registry = tmp_path / "brreg.csv"
    artifact = tmp_path / "news-name-collisions.json.gz"
    _write_registry(registry)
    build(registry, artifact)
    monkeypatch.setattr(third_party_news, "NORWEGIAN_NAME_COLLISION_PATH", artifact)
    monkeypatch.setattr(third_party_news, "_NEWS_NAME_COLLISION_CACHE", {})
    return artifact


def test_s53g_collision_artifact_is_deterministic_and_token_bounded(tmp_path: Path) -> None:
    registry = tmp_path / "brreg.csv"
    first = tmp_path / "first.json.gz"
    second = tmp_path / "second.json.gz"
    _write_registry(registry)

    first_result = build(registry, first)
    second_result = build(registry, second)

    assert first.read_bytes() == second.read_bytes()
    assert first_result["active_name_count"] == 3
    assert first_result["collision_name_count"] == 1
    assert first_result["collisions"] == {"olsen ror": ["929265211", "931527150"]}
    assert second_result["output_sha256"] == first_result["output_sha256"]


def test_s53g_collision_requires_org_or_registry_place(collision_artifact: Path) -> None:
    profile = _profile("OLSEN RØR AS", organisation_number="929265211", poststed="Vettre")

    assert third_party_news._feed_identity_allowed(
        profile,
        "Olsen Rør AS får ny eier",
        "",
        "VVSForum",
    ) is False
    assert third_party_news._feed_identity_allowed(
        profile,
        "Olsen Rør AS får ny eier i Vettre",
        "",
        "VVSForum",
    ) is True
    assert third_party_news._feed_identity_allowed(
        profile,
        "Olsen Rør AS får ny eier",
        "Selskapet holder til i Asker.",
        "VVSForum",
    ) is True
    assert third_party_news._feed_identity_allowed(
        profile,
        "Olsen Rør AS får ny eier (929265211)",
        "",
        "VVSForum",
    ) is True


def test_s53g_collision_guard_rolls_back_and_noncollision_follows_rule_b(
    collision_artifact: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    olsen = _profile("OLSEN RØR AS", organisation_number="929265211")
    hansen = _profile("HANSEN MEKANISKE AS", organisation_number="998000011", municipality="Stavanger")

    assert third_party_news._feed_identity_allowed(olsen, "Olsen Rør AS får ny eier", "", "VVSForum") is False
    assert third_party_news._feed_identity_allowed(
        hansen,
        "Hansen Mekaniske AS åpner nytt verksted",
        "",
        "Stavanger Aftenblad",
    ) is True

    monkeypatch.setenv("SIGNALPOST_NEWS_NAME_COLLISION", "0")
    assert third_party_news._feed_identity_allowed(olsen, "Olsen Rør AS får ny eier", "", "VVSForum") is True
    assert third_party_news.news_name_collision_enabled({}) is True
    assert third_party_news.news_name_collision_enabled({"SIGNALPOST_NEWS_NAME_COLLISION": "0"}) is False


def test_s53g_offline_collision_report_counts_published_drops(
    collision_artifact: Path,
    tmp_path: Path,
) -> None:
    row = {
        "organisation_number": "929265211",
        "profile": _profile("OLSEN RØR AS", organisation_number="929265211"),
        "claims": [{
            "field": "dated_news",
            "availability": "available",
            "value_details": {
                "title": "Olsen Rør AS får ny eier",
                "url": "https://vvsforum.no/olsen-ror",
            },
        }],
    }
    envelopes = tmp_path / "envelopes.jsonl"
    envelopes.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")

    report = build_report(envelopes, collision_artifact)

    assert report["company_count"] == 1
    assert report["collision_company_count"] == 1
    assert report["published_item_count"] == 1
    assert report["would_drop_item_count"] == 1
