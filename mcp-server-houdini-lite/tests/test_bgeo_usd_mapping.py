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

from bgeo_clips import BgeoClipsError, stitch_bgeo_clips

ORACLE = Path(__file__).parent / "fixtures" / "bjson_oracle"
CASES = ["usd_mesh", "usd_unnamed", "usd_points", "usd_named"]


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


def _sequence_with_a_truncated_frame(tmp_path):
    for frame in range(2, 6):
        data = (BGEO_SEQ_DIR / f"configured.{frame}.bgeo.sc").read_bytes()
        (tmp_path / f"configured.{frame}.bgeo.sc").write_bytes(data[:1500] if frame == 4 else data)
    return str(tmp_path / "configured.$F.bgeo.sc")


def test_unreadable_frame_is_reported(tmp_path):
    template = _sequence_with_a_truncated_frame(tmp_path)

    result = stitch_bgeo_clips(template, str(tmp_path / "out.usda"))

    assert result["frame_count"] == 3
    (skipped,) = result["skipped_files"]
    assert skipped["path"].endswith("configured.4.bgeo.sc")
    assert "truncated" in skipped["reason"]


def test_unreadable_frame_aborts_a_strict_stitch(tmp_path):
    template = _sequence_with_a_truncated_frame(tmp_path)

    with pytest.raises(BgeoClipsError, match=r"strict mode.*configured\.4"):
        stitch_bgeo_clips(template, str(tmp_path / "out.usda"), strict=True)
