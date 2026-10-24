from __future__ import annotations

import csv
import gzip
import hashlib
import io
import shutil
import sys
import tracemalloc
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from norway_company_agent.registry.batch import profiles_from_bulk  # noqa: E402


FIELDNAMES = [
    "organisasjonsnummer",
    "navn",
    "organisasjonsform.kode",
    "description",
]
ROW_COUNT = 300_000
REQUESTED_COUNT = 200


def _csv_row_bytes(values: dict[str, str]) -> bytes:
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=FIELDNAMES, delimiter=";", lineterminator="\r\n")
    writer.writerow(values)
    return output.getvalue().encode("utf-8")


def _write_large_snapshot(path: Path) -> dict[str, bytes]:
    requested = {100_000_000 + index * 1_500 for index in range(REQUESTED_COUNT)}
    expected: dict[str, bytes] = {}
    with path.open("wb") as handle:
        handle.write((";".join(FIELDNAMES) + "\r\n").encode("utf-8"))
        for index in range(ROW_COUNT):
            organisation_number = str(100_000_000 + index)
            description = "x" * 180
            if int(organisation_number) in requested:
                description = "første linje\nandre; linje"
            row = _csv_row_bytes({
                "organisasjonsnummer": organisation_number,
                "navn": f"Synthetic {index} AS",
                "organisasjonsform.kode": "AS",
                "description": description,
            })
            handle.write(row)
            if int(organisation_number) in requested:
                expected[organisation_number] = row
    return expected


def _assert_requested_rows_are_exact(snapshot: Path, expected: dict[str, bytes], monkeypatch) -> float:
    monkeypatch.setenv("SIGNALPOST_EVIDENCE_DIR", str(snapshot.parent / "evidence"))
    tracemalloc.start()
    try:
        profiles, metadata = profiles_from_bulk(snapshot, sorted(expected), allow_missing=False)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert metadata["requested"] == REQUESTED_COUNT
    assert metadata["selected"] == REQUESTED_COUNT
    assert len(profiles) == REQUESTED_COUNT
    for profile in profiles:
        organisation_number = profile["organisation_number"]
        row_bytes = expected[organisation_number]
        receipt = profile["evidence"]["registry"]
        archive_path = Path(receipt["archive_path"])
        assert archive_path.read_bytes() == row_bytes
        assert receipt["content_sha256"] == hashlib.sha256(row_bytes).hexdigest()
    return peak / (1024 * 1024)


def test_large_plain_and_gzip_bulk_receipts_stream_requested_rows_only(tmp_path, monkeypatch) -> None:
    plain = tmp_path / "large.csv"
    expected = _write_large_snapshot(plain)
    assert plain.stat().st_size >= 60 * 1024 * 1024
    compressed = tmp_path / "large.csv.gz"
    with gzip.open(compressed, "wb") as handle:
        with plain.open("rb") as source:
            shutil.copyfileobj(source, handle, length=1 << 20)

    plain_peak = _assert_requested_rows_are_exact(plain, expected, monkeypatch)
    gzip_peak = _assert_requested_rows_are_exact(compressed, expected, monkeypatch)

    assert plain_peak < 25.0
    assert gzip_peak < 25.0
