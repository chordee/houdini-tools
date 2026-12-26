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
import struct
from pathlib import Path

import pytest

from bgeo_reader import parse_inspect, read_bgeo_clip_metadata
from blosc_io import BgeoStream, BloscDecompressError

ORACLE = Path(__file__).parent / "fixtures" / "bjson_oracle"
CASES = ["many_attribs", "long_paths", "all_classes", "large"]


def _kind(storage):
    if storage is None:
        return None
    if storage == "string":
        return "string"
    return "float" if storage.startswith("fpreal") else "int"


def _load(case):
    expected = json.loads((ORACLE / f"{case}.expected.json").read_text(encoding="utf-8"))
    with BgeoStream(ORACLE / f"{case}.bgeo.sc") as data:
        return expected, parse_inspect(data)


def _clip_metadata(case):
    with BgeoStream(ORACLE / f"{case}.bgeo.sc") as data:
        return read_bgeo_clip_metadata(data)


def _attribs(result, scope):
    return sorted(
        ({"name": a["name"], "size": a["size"], "kind": _kind(a["storage"])}
         for a in result["attributes"][scope]),
        key=lambda a: a["name"],
    )


@pytest.mark.parametrize("case", CASES)
def test_inspect_matches_houdini(case):
    expected, got = _load(case)

    assert got["complete"] is True
    assert got["incomplete_reason"] is None
    for key in ("npoints", "nprims", "nvertices", "prim_paths"):
        assert got[key] == expected[key], key
    for scope in ("point", "prim", "vertex", "detail"):
        assert _attribs(got, scope) == expected["attributes"][scope], scope


def test_header_spanning_chunks_costs_only_the_chunks_it_touches(monkeypatch):
    """The numeric arrays between attribute definitions are skipped, not
    decompressed, or reading a multi-GB cache would mean decompressing it."""
    loaded = []
    load = BgeoStream._load
    monkeypatch.setattr(BgeoStream, "_load", lambda self, i: (loaded.append(i), load(self, i)))

    _, got = _load("large")

    assert got["complete"] is True
    assert len(loaded) < 7, "every chunk of the file was decompressed"


@pytest.mark.parametrize("keep", [0.3, 0.9, 0.999])
def test_truncated_file_is_an_error(tmp_path, keep):
    """A cache still being written, or cut short by a full disk."""
    whole = (ORACLE / "large.bgeo.sc").read_bytes()
    path = tmp_path / "cut.bgeo.sc"
    path.write_bytes(whole[: int(len(whole) * keep)])

    with pytest.raises(BloscDecompressError, match="truncated"):
        BgeoStream(path)


@pytest.mark.parametrize("end", [-5, 3, 10**12])
def test_damaged_chunk_index_is_an_error(tmp_path, end):
    """The offsets become read sizes, and -1 or a huge one reads everything."""
    data = bytearray((ORACLE / "large.bgeo.sc").read_bytes())
    index_size = struct.unpack(">q", data[-12:-4])[0]
    second = len(data) - 12 - index_size + 8
    data[second: second + 8] = struct.pack(">q", end)
    path = tmp_path / "damaged.bgeo.sc"
    path.write_bytes(data)

    with pytest.raises(BloscDecompressError, match="chunk index is damaged"):
        BgeoStream(path)


def test_uncompressed_bgeo_reads_like_the_compressed_one(tmp_path):
    with BgeoStream(ORACLE / "all_classes.bgeo.sc") as data:
        plain = tmp_path / "plain.bgeo"
        plain.write_bytes(data[:])

    with BgeoStream(plain) as data:
        assert parse_inspect(data) == _load("all_classes")[1]


def test_clip_metadata_reads_long_prim_paths():
    """read_bgeo_clip_metadata drives the stitcher's topology and manifest."""
    expected, _ = _load("long_paths")

    meta = _clip_metadata("long_paths")

    assert sorted(meta["parts"]) == sorted((path, "Polygon") for path in expected["prim_paths"])


def test_clip_metadata_types_string_attributes_as_strings():
    """A string attribute's file storage is its int32 index table; reporting
    that made the stitcher declare string primvars as int."""
    meta = _clip_metadata("all_classes")

    assert ("note", 1, "string") in [a[:3] for a in meta["detail_attribs"]]
    assert ("shop_materialpath", 1, "string") in [a[:3] for a in meta["prim_attribs"]]


def _stream(body: bytes) -> bytes:
    """A BJSON stream with Houdini's magic."""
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
