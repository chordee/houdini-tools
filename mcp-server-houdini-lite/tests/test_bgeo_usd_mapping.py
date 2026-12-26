"""The generated manifest and topology against Houdini's own bgeo USD plugin.

USD reads from a clip only what the manifest declares, by exact name, so a name
or type that differs from the plugin's loses that attribute without an error.
The .usd.json files were written by verify_houdini_clips.py under hython.
"""

import json
from pathlib import Path

import pytest
from conftest import BGEO_SEQ_DIR
from pxr import Usd, UsdGeom

import bgeo_clips
from bgeo_clips import BgeoClipsError, stitch_bgeo_clips

ORACLE = Path(__file__).parent / "fixtures" / "bjson_oracle"
CASES = [
    "usd_mesh", "usd_unnamed", "usd_points", "usd_named", "usd_split", "usd_anchor", "usd_clashes", "usd_particles",
]


def _stitch(case, tmp_path):
    result = stitch_bgeo_clips(str(ORACLE / f"{case}.bgeo.sc"), str(tmp_path / "out.usda"))
    expected = json.loads((ORACLE / f"{case}.usd.json").read_text(encoding="utf-8"))["prims"]
    return result, expected


def _declared(stage):
    return {str(p.GetPath()): p for p in stage.Traverse() if p.IsA(UsdGeom.PointBased)}


def _interpolation(name, value):
    if name.startswith("primvars:"):
        return value or "constant"
    return value or "vertex"


@pytest.mark.parametrize("case", CASES)
def test_manifest_declares_exactly_what_the_plugin_samples(case, tmp_path):
    result, expected = _stitch(case, tmp_path)
    expected = {p: e for p, e in expected.items() if e["type"] != "BasisCurves"}
    stage = Usd.Stage.Open(result["manifest_path"])
    declared = _declared(stage)

    assert {p: str(prim.GetTypeName()) for p, prim in declared.items()} == {
        p: e["type"] for p, e in expected.items()
    }
    for path, prim in declared.items():
        got = {a.GetName(): a for a in prim.GetAuthoredAttributes()}
        want = expected[path]["attributes"]
        assert set(got) == set(want), path
        for name, (type_name, interpolation, element_size) in want.items():
            assert str(got[name].GetTypeName()) == type_name, name
            assert (got[name].GetMetadata("elementSize") or 1) == (element_size or 1), name
            if not name.endswith(":indices") and name not in ("extent", "faceVertexCounts", "faceVertexIndices"):
                assert _interpolation(name, got[name].GetMetadata("interpolation")) == _interpolation(
                    name, interpolation
                ), name


# Measured in Houdini 22.0.508 and 21.0.729, for a cache whose two polygons have
# these 'path' values.
@pytest.mark.parametrize(("prefix", "values", "prims"), [
    (None, [], ["/Geometry/mesh_0"]),
    ("/", [], ["/mesh_0"]),
    ("", [], ["/mesh_0"]),
    ("//", [], ["/mesh_0"]),
    ("/Geometry/", [], ["/mesh_0"]),
    ("Geo/sub", [], ["/Geo/sub/mesh_0"]),
    ("/", ["a", "b/c"], ["/a", "/b/c"]),
    ("/G/", ["a", "/abs/c"], ["/a", "/abs/c"]),
    ("/Geo-1", ["a", "/abs/c"], ["/a", "/abs/c"]),
    ("/Geo", ["/", "/Geo/x"], ["/Geo/x"]),
    ("/Geo", ["//", "/Geo/x"], ["/Geo/x"]),
    ("/Geo", ["../q", "/Geo/./x"], ["/q", "/Geo/x"]),
    ("/Geo", ["./a/../b", "/Geo/x"], ["/Geo/b", "/Geo/x"]),
    ("/Geo", ["g/a/", "//x//y"], ["/Geo/g/a", "/x/y"]),
])
def test_odd_prefixes_and_paths_name_the_prims_houdini_makes(prefix, values, prims):
    meta = {"path_prefix": prefix, "parts": [(v, "Polygon") for v in values or [""]]}

    assert list(bgeo_clips._geometry_paths(meta)) == prims


P, C = "Polygon", "PolygonCurve"


# Measured in Houdini 22.0.508. The order is that of the parts within a file,
# with polygons first among those that share a name.
@pytest.mark.parametrize(("parts", "prims"), [
    ([("", P), ("/Geo/mesh_0", P)], ["mesh_0_0", "mesh_0_1"]),
    ([("mesh_0", P), ("mesh_1", P), ("", P)], ["mesh_0_0", "mesh_1", "mesh_0_1"]),
    ([("a-b", P), ("a_b", P), ("a b", P)], ["a_b_0", "a_b_1", "a_b_2"]),
    ([("x", P), ("/Geo/x", P)], ["x_0", "x_1"]),
    ([("x/", P), ("x", P), ("//Geo//x", P)], ["x_0", "x_1", "x_2"]),
    ([("a-b/x", P), ("a_b/x", P), ("a_b/y", P)], ["a_b/x_0", "a_b/x_1", "a_b/y"]),
    ([("a", C), ("a", P)], ["a_0", "a_1"]),
    ([("a", C), ("a", "BezierCurve"), ("a", P)], ["a_0", "a_1", "a_2"]),
    ([("", "PolySoup"), ("", C), ("", P)], ["mesh_0", "mesh_1", "curve_0"]),
    ([("z", P), ("a-b", C), ("a_b", P), ("a-b", P)], ["z", "a_b_0", "a_b_1", "a_b_2"]),
    # The numbers may be taken already.
    ([("a", P), ("a", C), ("a_1", P)], ["a_0", "a_1_0", "a_1_1"]),
    ([("a_1", P), ("a", P), ("a", C)], ["a_1_0", "a_0", "a_1_1"]),
    ([("a_b_0", P), ("a-b", P), ("a_b", P)], ["a_b_0", "a_b_1", "a_b_2"]),
    # Houdini writes the first and the last of these to one prim too.
    ([("a-b", P), ("a_b", P), ("a_b_0", P)], ["a_b_0", "a_b_1"]),
    # A field only takes part when its name is absolute.
    ([("piece", P), ("piece", "VDB")], ["piece"]),
    ([("/Geo/a", "Volume"), ("/Geo/a", P)], ["a_0", "a_1"]),
    ([("\u77f3\u982d", P), ("\u00f1-1", P), ("\U0001f600", P)], ["\u77f3\u982d", "\u00f1_1", "_"]),
    ([("0a", P), ("1", P), ("_1", P), ("0", P)], ["_a", "__0", "_1", "__1"]),
])
def test_prims_that_would_share_a_path_are_numbered_like_houdini(parts, prims):
    meta = {"path_prefix": "/Geo", "parts": parts}

    assert list(bgeo_clips._geometry_paths(meta)) == [f"/Geo/{p}" for p in prims]


def test_mesh_at_the_clip_anchor_stays_a_mesh(tmp_path):
    result, _ = _stitch("usd_anchor", tmp_path)

    stage = Usd.Stage.Open(result["output_path"])

    assert result["primpath"] == "/Geo"
    assert stage.GetPrimAtPath("/Geo").GetTypeName() == "Mesh"


def test_unsupported_primitives_do_not_get_in_the_way_of_the_meshes(tmp_path):
    """usd_split has a curve outside primpath and one that shares a mesh's path."""
    result, expected = _stitch("usd_split", tmp_path)

    topology = Usd.Stage.Open(result["topology_path"])

    assert expected["/Outside/curve"]["type"] == expected["/Geo/both_1"]["type"] == "BasisCurves"
    assert not topology.GetPrimAtPath("/Outside")
    assert not topology.GetPrimAtPath("/Geo/both_1")
    assert result["unsupported_geometry"] == ["PolygonCurve"]


@pytest.mark.parametrize("primpath", ["/", "Geo", "/Geo/", "/Geo.points"])
def test_primpath_that_cannot_hold_clips_is_refused(tmp_path, primpath):
    with pytest.raises(BgeoClipsError, match="absolute USD prim path"):
        stitch_bgeo_clips(str(ORACLE / "usd_mesh.bgeo.sc"), str(tmp_path / "out.usda"), primpath=primpath)

    assert list(tmp_path.iterdir()) == []


def _with_meta(monkeypatch, **changes):
    read = bgeo_clips._read_meta
    monkeypatch.setattr(bgeo_clips, "_read_meta", lambda *args, **kwargs: read(*args, **kwargs) | changes)


def test_cache_at_the_root_says_what_is_wrong_with_its_prefix(tmp_path, monkeypatch):
    _with_meta(monkeypatch, path_prefix="/Geo/")

    with pytest.raises(BgeoClipsError, match="usdconfigpathprefix '/Geo/'.*at the root"):
        stitch_bgeo_clips(str(ORACLE / "usd_unnamed.bgeo.sc"), str(tmp_path / "out.usda"))


@pytest.mark.parametrize("text", ["", "abc", "5.5"])
def test_explicit_range_accepts_any_sample_frame_text(tmp_path, monkeypatch, text):
    """Houdini gives such a cache one time sample, which its clip holds: the
    stitched stage reads the right values, checked in 22.0.508."""
    _with_meta(monkeypatch, sample_frame_text=text, sample_frame=None)

    result = stitch_bgeo_clips(
        str(BGEO_SEQ_DIR / "configured.$F.bgeo.sc"), str(tmp_path / "out.usda"), frame_range=(2, 4),
    )

    assert result["frame_count"] == 3


@pytest.mark.parametrize("texts, rewrite, explicit_range, unreadable", [
    ([None, None], True, False, False),
    (["5.5", "abc"], False, True, False),
    ([None, "5.5"], True, True, False),
    ([None, "unreadable"], True, False, True),
    (["unreadable", "5.5"], False, True, True),
])
def test_scan_that_places_no_file_gives_the_fix_for_each_cause(
    tmp_path, monkeypatch, texts, rewrite, explicit_range, unreadable,
):
    for frame, text in enumerate(texts, 1):
        (tmp_path / f"a.{frame}.bgeo.sc").write_text(str(text))

    def read_meta(path, with_parts=True):
        text = Path(path).read_text()
        if text == "unreadable":
            raise BgeoClipsError(f"could not read {path}")
        return {"sample_frame": None, "sample_frame_text": None if text == "None" else text}

    monkeypatch.setattr(bgeo_clips, "_read_meta", read_meta)

    with pytest.raises(BgeoClipsError) as error:
        stitch_bgeo_clips(str(tmp_path / "a.$F.bgeo.sc"), str(tmp_path / "out.usda"))

    message = str(error.value)
    assert ("write the caches again" in message) == rewrite
    assert ("Pass a frame_range" in message) == explicit_range
    assert ("could not be read" in message) == unreadable


def test_topology_carries_the_mesh_defaults_clips_cannot(tmp_path):
    """Without them the stage falls back to a right-handed subdivision surface."""
    result, _ = _stitch("usd_mesh", tmp_path)

    stage = Usd.Stage.Open(result["topology_path"])
    mesh = UsdGeom.Mesh(stage.GetPrimAtPath("/Geo/a"))

    assert mesh.GetSubdivisionSchemeAttr().Get() == "none"
    assert mesh.GetOrientationAttr().Get() == "leftHanded"


def test_cache_without_polygons_or_points_is_refused(tmp_path):
    with pytest.raises(BgeoClipsError, match="PolygonCurve"):
        _stitch("usd_curves", tmp_path)

    assert list(tmp_path.iterdir()) == []


def test_what_the_generated_layers_leave_out_is_reported(tmp_path):
    result, expected = _stitch("usd_mixed", tmp_path)

    assert set(expected) == {"/Geo/mesh_0", "/Geo/curve_0", "/Geo/points_0"}
    assert result["unsupported_geometry"] == ["PolygonCurve", "loose points"]
    assert result["unsupported_options"] == ["usdconfigpolygonsassubd"]


def test_explicit_range_over_a_cache_without_sample_frames_is_refused(tmp_path):
    """The plugin writes no time samples for such a cache, so the stage used to
    come out "ok" with every attribute reading None."""
    with pytest.raises(BgeoClipsError, match="usdconfigsampleframe"):
        stitch_bgeo_clips(
            str(BGEO_SEQ_DIR / "plain.$F.bgeo.sc"), str(tmp_path / "out.usda"),
            frame_range=(1, 3), primpath="/grid",
        )

    assert list(tmp_path.iterdir()) == []


def _sequence_with_a_frame_without_samples(tmp_path):
    for frame in range(2, 5):
        source = "plain.2" if frame == 3 else f"configured.{frame}"
        (tmp_path / f"c.{frame}.bgeo.sc").write_bytes((BGEO_SEQ_DIR / f"{source}.bgeo.sc").read_bytes())
    return str(tmp_path / "c.$F.bgeo.sc")


def test_explicit_range_reports_later_frames_without_samples(tmp_path):
    """Only the probe used to be checked, and frame 3 read None unannounced."""
    template = _sequence_with_a_frame_without_samples(tmp_path)

    result = stitch_bgeo_clips(template, str(tmp_path / "out.usda"), frame_range=(2, 4))

    (unusable,) = result["unusable_files"]
    assert unusable["path"].endswith("c.3.bgeo.sc")
    assert "usdconfigsampleframe" in unusable["reason"]


def test_explicit_range_with_a_frame_without_samples_aborts_a_strict_stitch(tmp_path):
    template = _sequence_with_a_frame_without_samples(tmp_path)

    with pytest.raises(BgeoClipsError, match=r"strict mode.*c\.3\.bgeo\.sc"):
        stitch_bgeo_clips(template, str(tmp_path / "out.usda"), frame_range=(2, 4), strict=True)

    assert not (tmp_path / "out.usda").exists()


def _sequence_with_a_truncated_frame(tmp_path):
    for frame in range(2, 6):
        data = (BGEO_SEQ_DIR / f"configured.{frame}.bgeo.sc").read_bytes()
        (tmp_path / f"configured.{frame}.bgeo.sc").write_bytes(data[:1500] if frame == 4 else data)
    return str(tmp_path / "configured.$F.bgeo.sc")


def test_unreadable_frame_is_reported(tmp_path):
    template = _sequence_with_a_truncated_frame(tmp_path)

    result = stitch_bgeo_clips(template, str(tmp_path / "out.usda"))

    assert result["frame_count"] == 3
    (unusable,) = result["unusable_files"]
    assert unusable["path"].endswith("configured.4.bgeo.sc")
    assert "truncated" in unusable["reason"]


def test_unreadable_frame_aborts_a_strict_stitch(tmp_path):
    template = _sequence_with_a_truncated_frame(tmp_path)

    with pytest.raises(BgeoClipsError, match=r"strict mode.*configured\.4"):
        stitch_bgeo_clips(template, str(tmp_path / "out.usda"), strict=True)
