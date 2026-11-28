"""read_vdb_inspect against headers built byte-for-byte to the OpenVDB layout.

OpenVDB's Metadata::write emits a uint32 size before every value, numeric
types included (MetaMap::writeMeta -> Metadata::write -> writeSize +
writeValue). A reader that skips that prefix for numbers reads the size as
the value and desynchronizes everything after it.
"""

import struct

from vdb_tools import read_vdb_inspect


def _string(s: str) -> bytes:
    data = s.encode("utf-8")
    return struct.pack("<I", len(data)) + data


def _meta(key: str, type_name: str, value: bytes) -> bytes:
    return _string(key) + _string(type_name) + struct.pack("<I", len(value)) + value


def _vdb(metadata: list[bytes], grid_names: list[str]) -> bytes:
    out = struct.pack("<q", 0x56444220)
    out += struct.pack("<I", 224)
    out += struct.pack("<II", 11, 0)
    out += struct.pack("<?", True)
    out += b"0" * 36
    out += struct.pack("<I", len(metadata)) + b"".join(metadata)
    out += struct.pack("<I", len(grid_names))
    for name in grid_names:
        desc = _string(name) + _string("Tree_float_5_4_3") + _string("")
        end = len(out) + len(desc) + 24
        out += desc + struct.pack("<qqq", end, end, end)
    return out


def test_numeric_file_metadata_is_read_past_its_size_prefix(tmp_path):
    path = tmp_path / "numeric.vdb"
    path.write_bytes(_vdb(
        [
            _meta("frame", "int32", struct.pack("<i", 1001)),
            _meta("scale", "float", struct.pack("<f", 0.5)),
            _meta("dense", "bool", b"\x01"),
            _meta("origin", "vec3d", struct.pack("<ddd", 1.0, 2.0, 3.0)),
            _meta("creator", "string", b"houdini"),
        ],
        ["density", "temperature"],
    ))

    result = read_vdb_inspect(str(path))

    assert {m["key"]: m["value"] for m in result["metadata"]} == {
        "frame": 1001,
        "scale": 0.5,
        "dense": True,
        "origin": [1.0, 2.0, 3.0],
        "creator": "houdini",
    }
    assert [g["name"] for g in result["grids"]] == ["density", "temperature"]


def test_unknown_metadata_type_is_skipped_by_its_size(tmp_path):
    path = tmp_path / "unknown.vdb"
    path.write_bytes(_vdb(
        [
            _meta("blob", "vec2s", struct.pack("<ff", 1.0, 2.0)),
            _meta("after", "int32", struct.pack("<i", 7)),
        ],
        ["density"],
    ))

    result = read_vdb_inspect(str(path))

    assert [(m["key"], m["value"]) for m in result["metadata"]] == [("blob", None), ("after", 7)]
    assert [g["name"] for g in result["grids"]] == ["density"]
