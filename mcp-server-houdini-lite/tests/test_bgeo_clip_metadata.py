"""read_bgeo_clip_metadata against a minimal hand-built BJSON stream.

Houdini stores detail attributes in the "globalattributes" section. The
fixtures only carry the two usdconfig* detail attributes, which the reader
consumes itself, so a detail attribute meant for topology / manifest needs a
synthetic file to show up at all.
"""

from bgeo_reader import read_bgeo_clip_metadata


def _s(text: str) -> bytes:
    data = text.encode("ascii")
    return b"\x27" + bytes([len(data)]) + data


def _arr(*items: bytes) -> bytes:
    return b"[" + b"".join(items) + b"]"


def _int(value: int) -> bytes:
    return b"\x11" + bytes([value])


def _attr(name: str, size: int, storage: str, strings: list[str] | None = None) -> bytes:
    data = [_s("size"), _int(size), _s("storage"), _s(storage)]
    if strings is not None:
        data += [_s("strings"), _arr(*(_s(x) for x in strings))]
    return _arr(_arr(_s("name"), _s(name)), _arr(*data))


def test_custom_detail_attribute_is_collected_from_globalattributes():
    stream = _arr(
        _s("attributes"),
        _arr(
            _s("globalattributes"),
            _arr(
                _attr("usdconfigpathprefix", 1, "string", ["/Geometry"]),
                _attr("usdconfigsampleframe", 1, "string", ["1001"]),
                _attr("shot_scale", 1, "fpreal32"),
            ),
        ),
    )

    meta = read_bgeo_clip_metadata(stream)

    assert meta["primpath"] == "/Geometry"
    assert meta["sample_frame"] == 1001
    assert meta["detail_attribs"] == [("shot_scale", 1, "fpreal32")]
