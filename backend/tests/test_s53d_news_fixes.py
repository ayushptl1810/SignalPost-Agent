from __future__ import annotations

import hashlib
import html
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from norway_company_agent.external import third_party_news  # noqa: E402
from scripts.build.build_norwegian_news_places import collect_places, normalize_place  # noqa: E402


def _profile(
    name: str,
    *,
    organisation_number: str = "998000011",
    municipality: str = "Stavanger",
    employees: int | None = 1,
    nace: str = "46.900",
    include_employees: bool = True,
    legal_form: str = "AS",
) -> dict:
    raw = {
        "registreringsdatoEnhetsregisteret": "2020-01-01",
        "forretningsadresse.kommune": municipality,
        "forretningsadresse.poststed": municipality,
        "naeringskode1.kode": nace,
    }
    if include_employees:
        raw["antallAnsatte"] = employees
    return {
        "organisation_number": organisation_number,
        "name": name,
        "legal_form": legal_form,
        "municipality": municipality,
        "raw": raw,
        "evidence": {},
    }


HELGO_TITLE = "Stavanger-gutten Johannes Helgø (16) ble norgesmester i tennis"


def test_s53d_person_name_company_withholds_location_only_person_story() -> None:
    profile = _profile("JOHANNES HELGØ AS")

    assert third_party_news._feed_identity_allowed(
        profile,
        HELGO_TITLE,
        "",
        "Stavanger Aftenblad",
    ) is False


def test_s53d_person_name_company_still_accepts_rule_b() -> None:
    profile = _profile("JOHANNES HELGØ AS")

    assert third_party_news._feed_identity_allowed(
        profile,
        "Johannes Helgø AS kjøper eiendom",
        "",
        "Estate Nyheter",
    ) is True


def test_s53d_hardanger_skog_is_not_a_person_name_company() -> None:
    profile = _profile("HARDANGER SKOG AS", municipality="Ullensvang", nace="02.200")

    assert third_party_news._feed_identity_allowed(
        profile,
        "Hardanger Skog AS utvider driften",
        "",
        "Hardanger Folkeblad",
    ) is True


def test_s53d_person_name_guard_has_a_rollback_switch(monkeypatch) -> None:
    monkeypatch.setenv("SIGNALPOST_NEWS_PERSON_NAME_GUARD", "0")
    profile = _profile("JOHANNES HELGØ AS")

    assert third_party_news._feed_identity_allowed(
        profile,
        HELGO_TITLE,
        "",
        "Stavanger Aftenblad",
    ) is True
    assert third_party_news.news_person_name_guard_enabled({}) is True
    assert third_party_news.news_person_name_guard_enabled({"SIGNALPOST_NEWS_PERSON_NAME_GUARD": "0"}) is False


def test_s53d_bundled_ssb_given_name_list_is_substantial() -> None:
    assert "johannes" in third_party_news.NORWEGIAN_GIVEN_NAMES
    assert len(third_party_news.NORWEGIAN_GIVEN_NAMES) >= 1800


@pytest.mark.parametrize("nace", ["64.101", "64.209", "68.201"])
def test_s53d_holding_guard_treats_missing_employees_as_zero(nace: str) -> None:
    profile = _profile(
        "NORDIC CAPITAL AS",
        municipality="Stavanger",
        employees=None,
        nace=nace,
        include_employees=False,
    )

    assert third_party_news._feed_holding_or_dormant(profile) is True
    assert third_party_news._feed_identity_allowed(
        profile,
        "Nordic Capital investerer i Stavanger",
        "",
        "Stavanger Aftenblad",
    ) is False


def test_s53d_holding_guard_handles_explicit_none_employees() -> None:
    profile = _profile("NORDIC CAPITAL AS", employees=None, nace="64.101")

    assert third_party_news._feed_holding_or_dormant(profile) is True


def test_s53d_holding_guard_has_a_rollback_switch(monkeypatch) -> None:
    monkeypatch.setenv("SIGNALPOST_NEWS_HOLDING_GUARD", "0")
    profile = _profile(
        "NORDIC CAPITAL AS",
        municipality="Stavanger",
        employees=None,
        nace="64.101",
        include_employees=False,
    )

    assert third_party_news._feed_identity_allowed(
        profile,
        "Nordic Capital investerer i Stavanger",
        "",
        "Stavanger Aftenblad",
    ) is True
    assert third_party_news.news_holding_guard_enabled({}) is True
    assert third_party_news.news_holding_guard_enabled({"SIGNALPOST_NEWS_HOLDING_GUARD": "0"}) is False


def test_s53d_name_phrase_cannot_cross_title_separators() -> None:
    profile = _profile("ASKER MARINA AS", municipality="Asker", employees=8, nace="56.301")

    assert third_party_news._feed_identity_allowed(
        profile,
        "Leangbukta, Asker | Marina-sjefen: ny virksomhet åpner",
        "",
        "Estate Nyheter",
    ) is False


def test_s53d_intra_word_hyphen_does_not_break_menova_match() -> None:
    profile = _profile("MENOVA AS", municipality="Ringerike", employees=8, nace="88.991")

    assert third_party_news._feed_identity_allowed(
        profile,
        "Kommune vil kjøpe Menova-lokaler",
        "",
        "Ringerikes Blad",
    ) is True


def test_s53d_segment_gate_has_a_rollback_switch(monkeypatch) -> None:
    monkeypatch.setenv("SIGNALPOST_NEWS_SEGMENT_GATE", "0")
    monkeypatch.setenv("SIGNALPOST_NEWS_LOCATION_OUTSIDE_NAME", "0")
    monkeypatch.setenv("SIGNALPOST_NEWS_CAPITALISED_NEIGHBOUR", "0")
    profile = _profile("ASKER MARINA AS", municipality="Asker", employees=8, nace="56.301")

    assert third_party_news._feed_identity_allowed(
        profile,
        "Leangbukta, Asker | Marina-sjefen: ny virksomhet åpner",
        "",
        "Estate Nyheter",
    ) is True
    assert third_party_news.news_segment_gate_enabled({}) is True
    assert third_party_news.news_segment_gate_enabled({"SIGNALPOST_NEWS_SEGMENT_GATE": "0"}) is False


def test_s53d_location_inside_name_span_does_not_satisfy_rule_c() -> None:
    profile = _profile("ASKER MARINA AS", municipality="Asker", employees=8, nace="56.301")

    assert third_party_news._feed_identity_allowed(
        profile,
        "Skal utvikle og bygge Asker Marina",
        "",
        "Estate Nyheter",
    ) is False


def test_s53d_location_outside_name_span_satisfies_rule_c() -> None:
    profile = _profile("ASKER MARINA AS", municipality="Asker", employees=8, nace="56.301")

    assert third_party_news._feed_identity_allowed(
        profile,
        "Skal utvikle og bygge Asker Marina i Asker",
        "",
        "Budstikka",
    ) is True


def test_s53d_location_span_guard_has_a_rollback_switch(monkeypatch) -> None:
    monkeypatch.setenv("SIGNALPOST_NEWS_LOCATION_OUTSIDE_NAME", "0")
    profile = _profile("ASKER MARINA AS", municipality="Asker", employees=8, nace="56.301")

    assert third_party_news._feed_identity_allowed(
        profile,
        "Skal utvikle og bygge Asker Marina",
        "",
        "Estate Nyheter",
    ) is True
    assert third_party_news.news_location_outside_name_enabled({}) is True
    assert third_party_news.news_location_outside_name_enabled({"SIGNALPOST_NEWS_LOCATION_OUTSIDE_NAME": "0"}) is False


def _skyland_feed(title: str) -> bytes:
    return f"""<rss><channel><item>
      <title>{html.escape(title)}</title>
      <link>https://publisher.no/news/skyland</link>
      <description>Nyhet fra Skyland Trampolinepark</description>
      <source url="https://publisher.no/news">Publisher Norge</source>
      <pubDate>Fri, 06 Nov 2026 12:00:00 GMT</pubDate>
    </item></channel></rss>""".encode()


def _search_google_fixture(profile: dict, raw: bytes) -> tuple[list[dict], dict]:
    document = {
        "url": "https://news.google.com/rss/search?q=fixture",
        "raw": raw,
        "text": raw.decode(),
        "content_sha256": hashlib.sha256(raw).hexdigest(),
    }
    with patch.object(
        third_party_news,
        "_fetch_bytes",
        return_value=(document, {"requests": 1, "bytes": len(raw), "latencies_ms": [1]}),
    ):
        return third_party_news._search_google_feed_bytes(profile, timeout=1.0)


def test_s53d_name_only_title_is_withheld_after_source_suffix_strip() -> None:
    profile = _profile("SKYLAND TRAMPOLINEPARK AS", municipality="Oslo", employees=4, nace="93.299")

    items, report = _search_google_fixture(
        profile,
        _skyland_feed("Skyland Trampolinepark AS - Publisher Norge"),
    )

    assert items == []
    assert report["rejection_reasons"] == {"feed_title_name_only": 1}


def test_s53d_name_only_title_guard_has_a_rollback_switch(monkeypatch) -> None:
    monkeypatch.setenv("SIGNALPOST_NEWS_NAME_ONLY_TITLE", "0")
    profile = _profile("SKYLAND TRAMPOLINEPARK AS", municipality="Oslo", employees=4, nace="93.299")

    items, _report = _search_google_fixture(
        profile,
        _skyland_feed("Skyland Trampolinepark AS - Publisher Norge"),
    )

    assert len(items) == 1
    assert third_party_news.news_name_only_title_guard_enabled({}) is True
    assert third_party_news.news_name_only_title_guard_enabled({"SIGNALPOST_NEWS_NAME_ONLY_TITLE": "0"}) is False


def test_s53f_rule_b_requires_the_registry_legal_form() -> None:
    profile = _profile(
        "FOLGEFONN GJESTETUN DA",
        municipality="Ullensvang",
        employees=4,
        nace="55.101",
        legal_form="DA",
    )

    assert third_party_news._feed_identity_allowed(
        profile,
        "Folgefonn Gjestetun AS åpner for gjester",
        "",
        "Hardanger Folkeblad",
    ) is False
    assert third_party_news._feed_identity_allowed(
        profile,
        "Folgefonn Gjestetun DA åpner for gjester",
        "",
        "Hardanger Folkeblad",
    ) is True


def test_s53f_registry_legal_form_gate_has_a_rollback_switch(monkeypatch) -> None:
    monkeypatch.setenv("SIGNALPOST_NEWS_OWN_LEGAL_FORM", "0")
    profile = _profile(
        "FOLGEFONN GJESTETUN DA",
        municipality="Ullensvang",
        employees=4,
        nace="55.101",
        legal_form="DA",
    )

    assert third_party_news._feed_identity_allowed(
        profile,
        "Folgefonn Gjestetun AS åpner for gjester",
        "",
        "Hardanger Folkeblad",
    ) is True
    assert third_party_news.news_own_legal_form_enabled({}) is True
    assert third_party_news.news_own_legal_form_enabled({"SIGNALPOST_NEWS_OWN_LEGAL_FORM": "0"}) is False


def test_s53f_capitalised_token_before_name_is_withheld() -> None:
    profile = _profile("BYGGPARTNER AS", municipality="Bodø", employees=8)

    assert third_party_news._feed_identity_allowed(
        profile,
        "Nytt byggeselskap i Os: Min Byggpartner AS",
        "",
        "Avisa Nordland",
    ) is False


def test_s53f_initial_before_name_is_withheld() -> None:
    profile = _profile("OLSEN RØR AS", municipality="Asker", employees=8)

    assert third_party_news._feed_identity_allowed(
        profile,
        "T. Olsen Rør AS i Bardufoss",
        "",
        "Folkebladet",
    ) is False


def test_s53f_capitalised_description_neighbours_are_withheld() -> None:
    profile = _profile("GLASS & RAMME AS", municipality="Ålesund", employees=8)
    person_profile = _profile("AKSETØY AS", municipality="Trondheim", employees=8)

    assert third_party_news._feed_identity_allowed(
        profile,
        "Flyr høyt med Avinor-avtale",
        "Bodø Glass & Ramme AS inngår avtale",
        "Sunnmørsposten",
    ) is False
    assert third_party_news._feed_identity_allowed(
        person_profile,
        "Her har det ikke vært boliger i Trondheim",
        "arkitekt André Aksetøy og Aksetøy Arkitektur",
        "Adresseavisen",
    ) is False


def test_s53f_segment_first_name_has_no_left_neighbour() -> None:
    profile = _profile("HARDANGER SKOG AS", municipality="Ullensvang", employees=8, nace="02.200")
    frid_profile = _profile("FRID COSMETICS AS", municipality="Oslo", employees=8)

    assert third_party_news._feed_identity_allowed(
        profile,
        "Hardanger Skog AS: Regnskapet viser vekst",
        "",
        "Hardanger Folkeblad",
    ) is True
    assert third_party_news._feed_identity_allowed(
        frid_profile,
        "Kraftig inntektshopp for Frid Cosmetics AS",
        "",
        "E24",
    ) is True


def test_s53f_capitalised_right_neighbour_is_withheld_for_rule_c() -> None:
    profile = _profile("AKSETØY AS", municipality="Trondheim", employees=8)

    assert third_party_news._feed_identity_allowed(
        profile,
        "Aksetøy Arkitektur i Trondheim",
        "",
        "Adresseavisen",
    ) is False


def test_s53f_capitalised_neighbour_guard_has_a_rollback_switch(monkeypatch) -> None:
    monkeypatch.setenv("SIGNALPOST_NEWS_CAPITALISED_NEIGHBOUR", "0")
    monkeypatch.setenv("SIGNALPOST_NEWS_CONTRADICTING_PLACE", "0")
    profile = _profile("BYGGPARTNER AS", municipality="Bodø", employees=8)

    assert third_party_news._feed_identity_allowed(
        profile,
        "Nytt byggeselskap i Os: Min Byggpartner AS",
        "",
        "Avisa Nordland",
    ) is True
    assert third_party_news.news_capitalised_neighbour_enabled({}) is True
    assert third_party_news.news_capitalised_neighbour_enabled(
        {"SIGNALPOST_NEWS_CAPITALISED_NEIGHBOUR": "0"}
    ) is False


@pytest.mark.parametrize(
    "title",
    [
        "Olsen Rør AS i Bardufoss",
        "Olsen Rør AS fra Bardufoss",
        "Bardufoss-bedriften Olsen Rør AS",
        "Bardufoss-selskapet Olsen Rør AS",
    ],
)
def test_s53f_contradicting_registered_place_is_withheld(title: str, monkeypatch) -> None:
    monkeypatch.setenv("SIGNALPOST_NEWS_CAPITALISED_NEIGHBOUR", "0")
    profile = _profile("OLSEN RØR AS", municipality="Asker", employees=8)

    assert third_party_news._feed_identity_allowed(
        profile,
        title,
        "",
        "Folkebladet",
    ) is False


def test_s53f_place_gate_allows_a_registered_place() -> None:
    profile = _profile("RINGSTAD AUTOMASJON AS", municipality="Levanger", employees=8)

    assert third_party_news._feed_identity_allowed(
        profile,
        "Ringstad Automasjon AS – nytt selskap i Levanger kommune",
        "",
        "Innherred",
    ) is True


def test_s53f_place_gate_has_a_rollback_switch(monkeypatch) -> None:
    monkeypatch.setenv("SIGNALPOST_NEWS_CAPITALISED_NEIGHBOUR", "0")
    monkeypatch.setenv("SIGNALPOST_NEWS_CONTRADICTING_PLACE", "0")
    profile = _profile("OLSEN RØR AS", municipality="Asker", employees=8)

    assert third_party_news._feed_identity_allowed(
        profile,
        "Olsen Rør AS i Bardufoss",
        "",
        "Folkebladet",
    ) is True
    assert third_party_news.news_contradicting_place_enabled({}) is True
    assert third_party_news.news_contradicting_place_enabled(
        {"SIGNALPOST_NEWS_CONTRADICTING_PLACE": "0"}
    ) is False


def _poisoned_anter_feed() -> bytes:
    rows = [
        (
            "Anter kjøper opp Olsen Rør AS i Bardufoss",
            "https://vvsforum.no/anter-olsen-bardufoss",
            "VVSForum",
        ),
        (
            "Anter kjøper opp Olsen Rør i Bardufoss",
            "https://bygg.no/anter-olsen-bardufoss",
            "Bygg.no",
        ),
        (
            "Anter kjøper Olsen Rør AS og etablerer seg i Nord-Norge",
            "https://vvsaktuelt.no/anter-olsen-nord-norge",
            "VVS Aktuelt",
        ),
    ]
    items = "".join(
        f"""<item>
          <title>{html.escape(title)}</title>
          <link>{link}</link>
          <description>Anter kjøper Olsen Rør</description>
          <source url="https://{publisher.casefold().replace(' ', '')}.no/news">{html.escape(publisher)}</source>
          <pubDate>Fri, 06 Nov 2026 12:00:00 GMT</pubDate>
        </item>"""
        for title, link, publisher in rows
    )
    return f"<rss><channel>{items}</channel></rss>".encode()


def test_s53g_poisoned_feed_withholds_all_anter_siblings(monkeypatch) -> None:
    monkeypatch.setenv("SIGNALPOST_NEWS_NAME_COLLISION", "0")
    monkeypatch.setenv("SIGNALPOST_NEWS_REGION_GUARD", "0")
    profile = _profile("OLSEN RØR AS", organisation_number="929265211", municipality="Asker", employees=8)

    items, report = _search_google_fixture(profile, _poisoned_anter_feed())

    assert items == []
    assert report["rejection_reasons"]["feed_identity_gate"] == 2
    assert report["rejection_reasons"]["sibling_contradicted"] == 1


def test_s53g_poisoned_feed_has_a_rollback_switch(monkeypatch) -> None:
    monkeypatch.setenv("SIGNALPOST_NEWS_POISONED_FEED", "0")
    monkeypatch.setenv("SIGNALPOST_NEWS_NAME_COLLISION", "0")
    monkeypatch.setenv("SIGNALPOST_NEWS_REGION_GUARD", "0")
    profile = _profile("OLSEN RØR AS", organisation_number="929265211", municipality="Asker", employees=8)

    items, report = _search_google_fixture(profile, _poisoned_anter_feed())

    assert len(items) == 1
    assert items[0]["title"].startswith("Anter kjøper Olsen Rør AS")
    assert "sibling_contradicted" not in report.get("rejection_reasons", {})
    assert third_party_news.news_poisoned_feed_enabled({}) is True
    assert third_party_news.news_poisoned_feed_enabled({"SIGNALPOST_NEWS_POISONED_FEED": "0"}) is False


def test_s53g_runas_markiser_items_are_not_poisoned() -> None:
    profile = _profile("RUNAS MARKISER AS", municipality="Oslo", employees=8)
    candidates = [
        {"title": f"Runas Markiser AS sak {index}", "publisher": "Runas Nytt"}
        for index in range(5)
    ]

    assert all(
        third_party_news._feed_identity_allowed(profile, candidate["title"], "", candidate["publisher"])
        for candidate in candidates
    )
    filtered, dropped = third_party_news._filter_poisoned_feed_siblings(profile, candidates, [])

    assert filtered == candidates
    assert dropped == 0


def test_s53g_poison_reasons_cover_orgnr_and_longer_entity() -> None:
    profile = _profile("OLSEN RØR AS", organisation_number="929265211", municipality="Asker", employees=8)
    longer_profile = _profile("GLASS & RAMME AS", municipality="Ålesund", employees=8)

    assert third_party_news._feed_poison_rejection_reason(
        profile,
        "Olsen Rør AS får ny eier",
        "Organisasjonsnummer 931527150",
        "VVSForum",
    ) == "other_orgnr"
    assert third_party_news._feed_poison_rejection_reason(
        longer_profile,
        "Glass & Ramme Holding AS vokser",
        "",
        "Sunnmørsposten",
    ) == "longer_entity"


def test_s53f_place_artifact_is_normalised_and_deterministic() -> None:
    records = [
        {
            "raw": {
                "forretningsadresse.kommune": "Ålesund",
                "forretningsadresse.poststed": "Ålesund",
                "postadresse.kommune": "Oslo",
                "postadresse.poststed": "Oslo",
            }
        },
        {
            "raw": {
                "forretningsadresse.kommune": "Os",
                "forretningsadresse.poststed": "Bergen",
                "postadresse.kommune": "",
                "postadresse.poststed": "",
            }
        },
    ]

    places, counts = collect_places(records)

    assert places == sorted({"alesund", "oslo", "os", "bergen"})
    assert counts["rows"] == 2
    assert counts["place_count"] == 4
    assert normalize_place("Ålesund") == "alesund"
    assert "os" in third_party_news.NORWEGIAN_PLACE_SET
    assert "bardufoss" in third_party_news.NORWEGIAN_PLACE_SET


def test_s53f_single_common_word_lowercase_is_withheld() -> None:
    relevant = _profile("RELEVANT AS", municipality="Stavanger", employees=8)
    arbeidslaget = _profile("ARBEIDSLAGET AS", municipality="Oslo", employees=8)

    assert third_party_news._feed_identity_allowed(
        relevant,
        "Opportunisten som forble relevant",
        "",
        "Stavanger Aftenblad",
    ) is False
    assert third_party_news._feed_identity_allowed(
        relevant,
        "– Samfunnssikkerhet – relevant kunnskap fra Norge",
        "",
        "Stavanger Aftenblad",
    ) is False
    assert third_party_news._feed_identity_allowed(
        arbeidslaget,
        "Arbeidslaget var sekunder unna å bli påkjørt av t-banen",
        "arbeidslaget var sekunder unna å bli påkjørt av t-banen",
        "Oslo Nyheter",
    ) is False


def test_s53f_single_token_at_segment_start_is_not_enough() -> None:
    profile = _profile("RELEVANT AS", municipality="Stavanger", employees=8)

    assert third_party_news._feed_identity_allowed(
        profile,
        "Relevant. Relevant i Stavanger",
        "",
        "Stavanger Aftenblad",
    ) is False


def test_s53f_single_token_mid_sentence_locative_is_withheld() -> None:
    profile = _profile("CEMENTEN AS", municipality="Stavanger", employees=8)

    assert third_party_news._feed_identity_allowed(
        profile,
        "Sneik seg inn på Cementen",
        "",
        "Stavanger Aftenblad",
    ) is False


def test_s53f_single_token_in_description_publishes() -> None:
    profile = _profile("EURODENT AS", municipality="Oslo", employees=8)

    assert third_party_news._feed_identity_allowed(
        profile,
        "Velkommen til klinikken",
        "Velkommen til Eurodent i Oslo",
        "Aftenposten",
    ) is True
    assert third_party_news._feed_identity_allowed(
        profile,
        "Velkommen til Eurodent!",
        "Eurodent AS åpner dørene",
        "Aftenposten",
    ) is True


def test_s53f_single_token_capitalisation_guard_has_a_rollback_switch(monkeypatch) -> None:
    monkeypatch.setenv("SIGNALPOST_NEWS_SINGLE_TOKEN_CAPITALISED", "0")
    profile = _profile("RELEVANT AS", municipality="Stavanger", employees=8)

    assert third_party_news._feed_identity_allowed(
        profile,
        "Opportunisten som forble relevant",
        "",
        "Stavanger Aftenblad",
    ) is True
    assert third_party_news.news_single_token_capitalised_enabled({}) is True
    assert third_party_news.news_single_token_capitalised_enabled(
        {"SIGNALPOST_NEWS_SINGLE_TOKEN_CAPITALISED": "0"}
    ) is False
