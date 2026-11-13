from __future__ import annotations

import csv
import gzip
import hashlib
import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from scripts.build.build_registry_name_index import build_index  # noqa: E402
from norway_company_agent.discovery import candidate_domains, process_record  # noqa: E402


ORG = "923609016"
DOMAIN = "uniquelegalname.no"


def _profile(*, org: str = ORG, name: str = "Unique Legal Name AS") -> dict:
    return {
        "organisation_number": org,
        "name": name,
        "website": "",
        "email": "",
        "phone": "",
        "raw": {},
        "evidence": {},
        "_external_website_candidates": [],
    }


def _page(*, final_url: str = f"https://{DOMAIN}/", title: str = "Unique Legal Name", text: str | None = None) -> dict:
    body = text or (
        "Unique Legal Name provides engineering and maintenance services for Norwegian customers. "
        "The company describes its own operations, people, services, and contact channels on this page."
    )
    return {
        "status": "available",
        "source_url": f"https://{DOMAIN}/",
        "retrieved_at": "2026-11-06T00:00:00Z",
        "content_sha256": "a" * 64,
        "value": {
            "requested_url": f"https://{DOMAIN}/",
            "final_url": final_url,
            "redirect_chain": [f"https://{DOMAIN}/", final_url],
            "title": title,
            "main_text_excerpt": body,
            "identity_text_excerpt": title,
            "pages": [],
            "status_code": 200,
        },
    }


def _run(
    profile: dict,
    page: dict,
    monkeypatch: pytest.MonkeyPatch,
    index: dict,
    *,
    write_index: bool = True,
    index_path: Path | None = None,
) -> dict:
    index_path = index_path or (ROOT / "tests" / ".s52-name-index-fixture.json.gz")
    if write_index:
        index_path.write_bytes(gzip.compress(json.dumps(index, sort_keys=True).encode(), mtime=0))
    monkeypatch.setenv("SIGNALPOST_REGISTRY_NAME_INDEX", str(index_path))
    # Individual tests may set the kill switch before calling this helper.
    if "SIGNALPOST_UNIQUE_NAME_PROOF" not in os.environ:
        monkeypatch.setenv("SIGNALPOST_UNIQUE_NAME_PROOF", "1")
    try:
        domains = {item["domain"]: {"resolved": True} for item in candidate_domains(profile)}

        def fetcher(url: str, **_kwargs: object):
            if url == f"https://{DOMAIN}/":
                return page, {"requests": 1, "bytes": 100, "status_code": 200}
            return {"status": "not_found", "source_url": url, "value": {}}, {"requests": 1, "bytes": 0, "status_code": 404}

        return process_record(profile, gate="g4", resolved_domains=domains, fetcher=fetcher, max_seconds=5.0)
    finally:
        index_path.unlink(missing_ok=True)


def _index(*, name_count: int = 1, owners: list[str] | None = None) -> dict:
    return {
        "schema": 1,
        "name_keys": {"legal name unique": name_count},
        "domains": {DOMAIN: owners or []},
    }


def test_build_index_streams_registry_inputs_and_excludes_webmail(tmp_path: Path) -> None:
    source = tmp_path / "enheter.csv.gz"
    fields = ["organisasjonsnummer", "navn", "organisasjonsform.kode", "hjemmeside", "epostadresse", "konkurs", "underAvvikling", "slettedato", "forretningsadresse.adresse", "forretningsadresse.postnummer", "overordnetEnhet"]
    with gzip.open(source, "wt", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, delimiter=";", lineterminator="\n")
        writer.writeheader()
        writer.writerow({"organisasjonsnummer": ORG, "navn": "LEGAL NAME UNIQUE AS", "organisasjonsform.kode": "AS", "hjemmeside": "https://uniquelegalname.no/", "epostadresse": "post@uniquelegalname.no", "konkurs": "false", "underAvvikling": "false", "slettedato": "", "forretningsadresse.adresse": "Main Street 1", "forretningsadresse.postnummer": "0123", "overordnetEnhet": ""})
        writer.writerow({"organisasjonsnummer": "923609024", "navn": "Inactive Name AS", "organisasjonsform.kode": "AS", "hjemmeside": "https://inactive.no/", "epostadresse": "x@gmail.com", "konkurs": "true", "underAvvikling": "false"})
        writer.writerow({"organisasjonsnummer": "923609025", "navn": "LEGAL NAME UNIQUE AS", "organisasjonsform.kode": "AS", "hjemmeside": "", "epostadresse": "", "konkurs": "false", "underAvvikling": "false", "slettedato": "2026-11-03", "forretningsadresse.adresse": "Main Street 1", "forretningsadresse.postnummer": "0123", "overordnetEnhet": ""})
    underunits = tmp_path / "underenheter.json.gz"
    with gzip.open(underunits, "wt", encoding="utf-8") as handle:
        json.dump([{"organisasjonsnummer": "999557244", "navn": "Legal Name Unique AS", "hjemmeside": "https://branch.uniquelegalname.no/", "epostadresse": "post@branch.uniquelegalname.no", "overordnetEnhet": ORG, "forretningsadresse.adresse": "Main Street 1", "forretningsadresse.postnummer": "0123"}], handle)
    output = tmp_path / "registry-name-index.json.gz"

    result = build_index(source, output, underunits_path=underunits)
    with gzip.open(output, "rt", encoding="utf-8") as handle:
        payload = json.load(handle)
    assert payload["name_keys"]["legal name unique"] == 2
    assert payload["domains"]["uniquelegalname.no"] == [ORG, "999557244"]
    assert "gmail.com" not in payload["domains"]
    assert result["organisation_count"] == 2
    assert result["input_sha256"] == hashlib.sha256(source.read_bytes()).hexdigest()
    assert result["underunits_sha256"] == hashlib.sha256(underunits.read_bytes()).hexdigest()
    with gzip.open(result["address_output"], "rt", encoding="utf-8") as handle:
        address_payload = json.load(handle)
    assert address_payload["name_key_addresses"]["legal name unique"] == [f"{ORG}\t0123\tMain Street 1"]


def test_unique_name_domain_proof_publishes_without_postcode(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _run(_profile(), _page(), monkeypatch, _index())

    assert result["states"]["official_website_g4"] == "available"
    candidate = next(item for item in result["candidates"] if item["source"] == "name_derived_no" and item["domain"] == DOMAIN)
    assert candidate["g4"]["rule"] == "unique_legal_name_domain"
    assert "unique_legal_name_domain" in candidate["identity"].get("proofs", [])


def test_unique_name_proof_is_disabled_by_its_kill_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIGNALPOST_UNIQUE_NAME_PROOF", "0")
    result = _run(_profile(), _page(), monkeypatch, _index())

    assert result["states"]["official_website_g4"] != "available"


def test_shared_name_is_withheld(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _run(_profile(), _page(), monkeypatch, _index(name_count=2))

    assert result["states"]["official_website_g4"] != "available"


def test_reverse_owner_guard_withholds_domain_declared_by_other_org(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _run(_profile(), _page(), monkeypatch, _index(owners=["999557244"]))

    assert result["states"]["official_website_g4"] != "available"
    candidate = next(item for item in result["candidates"] if item["domain"] == DOMAIN)
    assert candidate["g4"]["g4_signals"]["registry_domain_owner_guard"]["blocked"] is True


@pytest.mark.parametrize(
    ("page", "index"),
    [
        (_page(title="Domain is for sale", text="This domain is for sale."), _index()),
        (_page(final_url="https://other.no/", title="Unique Legal Name", text="Unique Legal Name operates a company."), _index()),
    ],
)
def test_unique_proof_keeps_parked_and_cross_domain_redirects_withheld(
    page: dict, index: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _run(_profile(), page, monkeypatch, index)

    assert result["states"]["official_website_g4"] != "available"


def test_missing_index_fails_open_without_enabling_unique_proof(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    result = _run(_profile(), _page(), monkeypatch, _index(), write_index=False, index_path=tmp_path / "missing.json.gz")

    assert result["states"]["official_website_g4"] != "available"


def test_s61_own_same_name_branch_is_not_a_namesake_but_foreign_branch_is(tmp_path: Path) -> None:
    source = tmp_path / "enheter.csv.gz"
    fields = ["organisasjonsnummer", "navn", "organisasjonsform.kode", "hjemmeside", "epostadresse", "konkurs", "underAvvikling", "slettedato", "forretningsadresse.adresse", "forretningsadresse.postnummer", "overordnetEnhet"]
    with gzip.open(source, "wt", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, delimiter=";", lineterminator="\n")
        writer.writeheader()
        writer.writerow({"organisasjonsnummer": ORG, "navn": "LEGAL NAME UNIQUE AS", "organisasjonsform.kode": "AS", "konkurs": "false", "underAvvikling": "false", "forretningsadresse.adresse": "Main Street 1", "forretningsadresse.postnummer": "0123"})
        writer.writerow({"organisasjonsnummer": "923609033", "navn": "OTHER PARENT AS", "organisasjonsform.kode": "AS", "konkurs": "false", "underAvvikling": "false", "forretningsadresse.adresse": "Side Street 2", "forretningsadresse.postnummer": "5000"})
    underunits = tmp_path / "underenheter.json.gz"
    with gzip.open(underunits, "wt", encoding="utf-8") as handle:
        json.dump([
            {"organisasjonsnummer": "999557244", "navn": "Legal Name Unique AS", "overordnetEnhet": ORG},
            {"organisasjonsnummer": "999557252", "navn": "Other Parent AS", "overordnetEnhet": "923609033"},
            {"organisasjonsnummer": "999557260", "navn": "Other Parent AS", "overordnetEnhet": ORG},
        ], handle)

    def counts(ignore: bool) -> dict:
        output = tmp_path / f"index-{ignore}.json.gz"
        build_index(source, output, underunits_path=underunits, address_output_path=tmp_path / f"addr-{ignore}.json.gz", ignore_own_branches=ignore)
        with gzip.open(output, "rt", encoding="utf-8") as handle:
            return json.load(handle)["name_keys"]

    legacy, own = counts(False), counts(True)
    assert legacy["legal name unique"] == 2 and own["legal name unique"] == 1
    # A same-name sub-unit under a different parent is still a namesake.
    assert legacy["other parent"] == 3 and own["other parent"] == 2
    assert (tmp_path / "addr-False.json.gz").read_bytes() == (tmp_path / "addr-True.json.gz").read_bytes()


def test_s63_branch_domain_is_owned_by_parent_in_v2(tmp_path: Path) -> None:
    source = tmp_path / "enheter.csv.gz"
    fields = ["organisasjonsnummer", "navn", "organisasjonsform.kode", "hjemmeside", "konkurs", "underAvvikling", "slettedato"]
    with gzip.open(source, "wt", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, delimiter=";", lineterminator="\n")
        writer.writeheader()
        writer.writerow({"organisasjonsnummer": ORG, "navn": "KJELDE AS", "organisasjonsform.kode": "AS", "hjemmeside": "www.kjelde.no", "konkurs": "false", "underAvvikling": "false"})
        writer.writerow({"organisasjonsnummer": "923609033", "navn": "OTHER PARENT AS", "organisasjonsform.kode": "AS", "konkurs": "false", "underAvvikling": "false"})
    underunits = tmp_path / "underenheter.json.gz"
    with gzip.open(underunits, "wt", encoding="utf-8") as handle:
        json.dump([
            {"organisasjonsnummer": "999557244", "navn": "KJELDE AS AVD BERGEN", "overordnetEnhet": ORG, "hjemmeside": "kjelde.no"},
            {"organisasjonsnummer": "999557252", "navn": "OTHER PARENT AS", "overordnetEnhet": "923609033", "hjemmeside": "shared.no"},
        ], handle)

    def domains(ignore: bool) -> dict:
        output = tmp_path / f"index-{ignore}.json.gz"
        build_index(source, output, underunits_path=underunits, address_output_path=tmp_path / f"addr-{ignore}.json.gz", ignore_own_branches=ignore)
        with gzip.open(output, "rt", encoding="utf-8") as handle:
            return json.load(handle)["domains"]

    legacy, own = domains(False), domains(True)
    assert legacy["kjelde.no"] == sorted([ORG, "999557244"]) and own["kjelde.no"] == [ORG]
    # Another company's branch still counts as that other company.
    assert own["shared.no"] == ["923609033"]


def test_s61_v2_name_index_is_default_and_switch_restores_v1(monkeypatch: pytest.MonkeyPatch) -> None:
    from norway_company_agent.web import name_index

    monkeypatch.delenv("SIGNALPOST_REGISTRY_NAME_INDEX", raising=False)
    monkeypatch.delenv("SIGNALPOST_NAME_INDEX_OWN_BRANCHES", raising=False)
    assert name_index.registry_name_index_path().name == "registry-name-index-v2.json.gz"
    monkeypatch.setenv("SIGNALPOST_NAME_INDEX_OWN_BRANCHES", "0")
    assert name_index.registry_name_index_path().name == "registry-name-index.json.gz"


def _hakadal_profile() -> dict:
    profile = _profile()
    profile["raw"] = {"forretningsadresse.postnummer": "1488", "forretningsadresse.kommunenummer": "3232"}
    return profile


def _page_with(text: str) -> dict:
    return _page(text="Unique Legal Name provides engineering and maintenance services for Norwegian customers. " + text)


def test_s61_unique_name_withheld_when_page_address_is_in_another_municipality(monkeypatch: pytest.MonkeyPatch) -> None:
    # Ditt Interiør: a same-name shop in Fagernes/Beitostølen, registered company in Hakadal.
    result = _run(_hakadal_profile(), _page_with("Besøk oss: Bygdinvegen 110, 2900 Fagernes og Bygdinvegen 3734, 2953 Beitostølen."), monkeypatch, _index())
    assert result["states"]["official_website_g4"] != "available"


def test_s61_unique_name_publishes_with_same_municipality_or_year_like_number(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1480 SLATTUM is in the same municipality (3232) as registered 1488 HAKADAL.
    assert _run(_hakadal_profile(), _page_with("Kontor: Slattumveien 1, 1480 Slattum."), monkeypatch, _index())["states"]["official_website_g4"] == "available"
    # "2026 Kirkenes" is a copyright year, not a real postcode/town pair (2026 is SKJETTEN).
    assert _run(_hakadal_profile(), _page_with("© 2026 Kirkenes og omegn."), monkeypatch, _index())["states"]["official_website_g4"] == "available"


def test_s61_address_guard_kill_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIGNALPOST_UNIQUE_NAME_ADDRESS_GUARD", "0")
    result = _run(_hakadal_profile(), _page_with("Bygdinvegen 110, 2900 Fagernes."), monkeypatch, _index())
    assert result["states"]["official_website_g4"] == "available"
