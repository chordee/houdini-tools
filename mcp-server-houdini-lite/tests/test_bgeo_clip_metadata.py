"""read_bgeo_clip_metadata against a minimal hand-built BJSON stream.

Houdini stores detail attributes in the "globalattributes" section. The
fixtures only carry the two usdconfig* detail attributes, which the reader
consumes itself, so a detail attribute meant for topology / manifest needs a
synthetic file to show up at all.
"""

import pytest

from bgeo_reader import BJSON_MAGIC, ParseError, parse_inspect, read_bgeo_clip_metadata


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
    kind = "numeric" if strings is None else "string"
    return _arr(_arr(_s("type"), _s(kind), _s("name"), _s(name)), _arr(*data))


def _detail_stream(*attrs: bytes) -> bytes:
    return BJSON_MAGIC + b"b" + _arr(
        _s("attributes"), _arr(_s("globalattributes"), _arr(*attrs)),
    )


def test_custom_detail_attribute_is_collected_from_globalattributes():
    stream = _detail_stream(
        _attr("usdconfigpathprefix", 1, "string", ["/Geometry"]),
        _attr("usdconfigsampleframe", 1, "string", ["1001"]),
        _attr("shot_scale", 1, "fpreal32"),
    )

    meta = read_bgeo_clip_metadata(stream)

    assert meta["path_prefix"] == "/Geometry"
    assert meta["sample_frame"] == 1001
    assert [a[:3] for a in meta["detail_attribs"]] == [("shot_scale", 1, "fpreal32")]


@pytest.mark.parametrize(
    ("text", "frame"), [("1001", 1001), ("1001.0", 1001), (" 7", 7), ("5.5", None), ("abc", None)]
)
def test_sample_frame_is_the_whole_number_in_the_string(text, frame):
    meta = read_bgeo_clip_metadata(_detail_stream(_attr("usdconfigsampleframe", 1, "int32", [text])))

    assert meta["sample_frame_text"] == text
    assert meta["sample_frame"] == frame


def test_numeric_sample_frame_counts_as_absent():
    """Houdini ignores it unless it is a string, and then writes no samples."""
    meta = read_bgeo_clip_metadata(_detail_stream(_attr("usdconfigsampleframe", 1, "int32")))

    assert meta["sample_frame_text"] is None
    assert meta["sample_frame"] is None


@pytest.mark.parametrize("damaged", [
    _arr(_s("pointcount"), _s("bad")), _arr(_s("primitivecount"), _arr()), _arr(_s("vertexcount"), _s("")),
    _arr(_s("attributes"), _arr(_arr(), _arr())),
])
def test_damaged_header_values_are_parse_errors(damaged):
    """Any other exception ends a stitch that should only leave the file out."""
    stream = BJSON_MAGIC + b"b" + damaged

    with pytest.raises(ParseError):
        read_bgeo_clip_metadata(stream)
    assert not parse_inspect(stream)["complete"]


def test_header_cut_short_is_an_error():
    """Half a header names the wrong prims, which used to be stitched anyway."""
    stream = _detail_stream(_attr("usdconfigsampleframe", 1, "string", ["1001"]))

    with pytest.raises(ParseError):
        read_bgeo_clip_metadata(stream[:-4])
