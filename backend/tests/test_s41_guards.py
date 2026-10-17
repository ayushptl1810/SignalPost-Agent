from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.analysis.starter_fixture_check import check_fixture


def test_starter_fixture_check_allows_additive_paths_and_none() -> None:
    starter = [{"organisation_number": "1", "profile": {"value": {"name": "Example", "items": [{"x": "a"}]}}}]
    primary = deepcopy(starter)
    primary[0]["profile"]["value"]["items"][0]["x"] = None
    primary[0]["profile"]["extra"] = {"allowed": True}
    result = check_fixture(starter, primary, ["1"])
    assert result["passed"], result
    assert result["starter_paths_missing"] == 0


def test_starter_fixture_check_rejects_missing_path_and_type() -> None:
    starter = [{"organisation_number": "1", "profile": {"value": {"name": "Example", "count": 1}}}]
    primary = [{"organisation_number": "1", "profile": {"value": {"name": [], "extra": True}}}]
    result = check_fixture(starter, primary, ["1"])
    assert not result["passed"]
    assert any(item["path"] == "profile.value.count" for item in result["missing_paths"])
    assert any(item["path"] == "profile.value.name" for item in result["type_mismatches"])
