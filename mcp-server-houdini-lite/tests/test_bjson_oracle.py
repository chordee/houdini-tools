"""bgeo_reader against what Houdini itself reports for the same files.

The fixtures in fixtures/bjson_oracle/ and their .expected.json were written
by fixtures/make_bjson_fixtures.py under hython, reading each file back with
hou. Regenerate them there; these tests only need the committed files.

Each case targets a part of the binary JSON format a hand-written reader is
likely to get wrong: encoded lengths and token ids past one byte, uniform
string arrays, every attribute class and storage kind, and a cache whose first
Blosc chunk ends before its header does.
"""

import json
from pathlib import Path

import pytest

from bgeo_reader import parse_inspect, read_bgeo_clip_metadata
from blosc_io import read_first_chunk

ORACLE = Path(__file__).parent / "fixtures" / "bjson_oracle"
COMPLETE_CASES = ["many_attribs", "long_paths", "all_classes"]


def _kind(storage):
    if storage is None:
        return None
    if storage == "string":
        return "string"
    return "float" if storage.startswith("fpreal") else "int"


def _load(case):
    expected = json.loads((ORACLE / f"{case}.expected.json").read_text(encoding="utf-8"))
    return expected, parse_inspect(read_first_chunk(ORACLE / f"{case}.bgeo.sc"))


def _attribs(result, scope):
    return sorted(
        ({"name": a["name"], "size": a["size"], "kind": _kind(a["storage"])}
         for a in result["attributes"][scope]),
        key=lambda a: a["name"],
    )


@pytest.mark.parametrize("case", COMPLETE_CASES)
def test_inspect_matches_houdini(case):
    expected, got = _load(case)

    assert got["complete"] is True
    assert got["incomplete_reason"] is None
    for key in ("npoints", "nprims", "nvertices", "prim_paths"):
        assert got[key] == expected[key], key
    for scope in ("point", "prim", "vertex", "detail"):
        assert _attribs(got, scope) == expected["attributes"][scope], scope


def test_truncated_header_is_reported_not_hidden():
    """The first chunk of 'large' ends inside the attribute section. Counts
    come earlier and stay exact; the attribute names survive through the
    summary, but their size and storage are unknown, and the result says so."""
    expected, got = _load("large")

    assert got["complete"] is False
    assert "first Blosc chunk" in got["incomplete_reason"]
    for key in ("npoints", "nprims", "nvertices"):
        assert got[key] == expected[key], key
    assert {a["name"] for a in got["attributes"]["point"]} == {
        a["name"] for a in expected["attributes"]["point"]
    }


def test_clip_metadata_reads_long_prim_paths():
    """read_bgeo_clip_metadata drives the stitcher's topology and manifest."""
    expected, _ = _load("long_paths")
    raw = read_first_chunk(ORACLE / "long_paths.bgeo.sc")

    meta = read_bgeo_clip_metadata(raw[4:])

    assert meta["prim_paths"] == expected["prim_paths"]


def test_clip_metadata_types_string_attributes_as_strings():
    """A string attribute's file storage is its int32 index table; reporting
    that made the stitcher declare string primvars as int."""
    raw = read_first_chunk(ORACLE / "all_classes.bgeo.sc")

    meta = read_bgeo_clip_metadata(raw[4:])

    assert ("name", 1, "string") in meta["point_attribs"]
    assert ("shop_materialpath", 1, "string") in meta["prim_attribs"]


def _stream(body: bytes) -> bytes:
    """A BJSON stream with Houdini's magic, as read_first_chunk returns it."""
    return b"\x7fNSJb" + body


def _s(text: str) -> bytes:
    data = text.encode("ascii")
    return b"\x27" + bytes([len(data)]) + data


def test_header_without_its_closing_token_is_incomplete():
    """A chunk can end right after a whole key/value pair; running out of
    data there is still running out of data."""
    got = parse_inspect(_stream(b"[" + _s("fileversion") + _s("22.0.429")))

    assert got["fileversion"] == "22.0.429"
    assert got["complete"] is False


def test_non_string_map_key_is_a_parse_error_not_a_crash():
    got = parse_inspect(_stream(b"[" + _s("info") + b"{[]\x00}" + b"]"))

    assert got["complete"] is False
    assert "map key" in got["incomplete_reason"]
