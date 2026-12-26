"""USD tools that used to report success and leave out, or damage, scene data."""

import json
import os
import stat

import pytest
from pxr import Gf, Sdf, Usd, UsdGeom, UsdShade, Vt

import usd_clips
import vdb_clips
from bgeo_clips import BgeoClipsError, stitch_bgeo_clips
from usd_clips import StitchClipsError, stitch_clips
from usd_tools import (
    UsdOpenError,
    add_sublayers,
    create_expressions_layer,
    insert_sublayers,
    read_asset_paths,
    read_attribute_value,
    read_cameras,
    read_composed_hierarchy,
    read_layer_metadata,
    read_render_settings,
    remove_sublayers,
    replace_anchors,
    write_layer_metadata,
)
from vdb_clips import VdbStitchError, stitch_vdb_volume_usd


def _write(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#usda 1.0\n" + body, encoding="utf-8")
    return str(path)


def _from_disk(path):
    """The layer as a new process would read it, bypassing USD's cache."""
    return Sdf.Layer.OpenAsAnonymous(str(path))


# --- Lists and nulls inside dictionaries ------------------------------------

_VALUES = {
    "strings": ["a", "b"], "ints": [1, 2**40], "bools": [True, False], "floats": [1, 2.5],
    "empty": [], "nested": {"deep": ["x"], "n": 3}, "text": "t",
}


@pytest.mark.parametrize("extension", ["usda", "usdc"])
@pytest.mark.parametrize("export", [False, True])
def test_lists_in_custom_layer_data_survive_the_file(tmp_path, extension, export):
    path = tmp_path / f"a.{extension}"
    Sdf.Layer.CreateNew(str(path)).Save()
    out = tmp_path / f"b.{extension}" if export else None

    write_layer_metadata(str(path), {"customLayerData": _VALUES}, output_path=out and str(out))

    written = str(out or path)
    assert set(_from_disk(written).customLayerData) == set(_VALUES)
    assert read_layer_metadata(written)["customLayerData"] == _VALUES


def test_expression_variable_lists_survive_and_evaluate(tmp_path):
    path = tmp_path / "vars.usda"

    create_expressions_layer(str(path), {"SHOTS": ["a", "b"], "IDS": [1, 2], "ON": [True]})

    variables = _from_disk(path).expressionVariables
    expression = Sdf.VariableExpression('`if(contains(${SHOTS}, "b"), "yes", "no")`')
    assert expression.Evaluate(variables).value == "yes"
    assert read_layer_metadata(str(path))["expressionVariables"] == {
        "SHOTS": ["a", "b"], "IDS": [1, 2], "ON": [True],
    }


@pytest.mark.parametrize("value", [
    {"a": None}, {"a": {"b": None}}, {"a": [1, "x"]}, {"a": [[1], [2]]}, {"a": [True, 1]},
    {"a": [None]}, {"a": 2**70},
])
def test_values_usd_cannot_store_are_refused_before_writing(tmp_path, value):
    path = tmp_path / "a.usda"
    before = _write(path, '(\n    customLayerData = { string keep = "me" }\n)\n') and path.read_bytes()

    with pytest.raises(UsdOpenError, match="customLayerData"):
        write_layer_metadata(str(path), {"startTimeCode": 5, "customLayerData": value})

    assert path.read_bytes() == before


def test_merging_into_custom_layer_data_keeps_the_types_of_the_rest(tmp_path):
    """JSON has one kind of list, so a read and write used to turn a double3
    into double[] and an asset path into a string, and to refuse a matrix."""
    path = str(tmp_path / "a.usda")
    layer = Sdf.Layer.CreateNew(path)
    layer.customLayerData = {
        "vector": Gf.Vec3d(1, 2, 3), "asset": Sdf.AssetPath("./x.png"), "matrix": Gf.Matrix4d(1),
        "floats": Vt.FloatArray([1, 2]), "ints": Vt.IntArray([1, 2]), "flag": True,
        "nested": {"color": Gf.Vec3f(1, 0, 0), "edited": Gf.Vec2d(1, 2)},
    }
    layer.Save()
    before = _from_disk(path).customLayerData

    merged = json.loads(json.dumps(read_layer_metadata(path)["customLayerData"]))
    merged["nested"]["edited"] = [3, 4]
    merged["flag"] = False
    merged["added"] = [1, 2]
    write_layer_metadata(path, {"customLayerData": merged})

    after = _from_disk(path).customLayerData
    assert after.pop("added") == Vt.Int64Array([1, 2])
    assert after["nested"].pop("edited") == Vt.Int64Array([3, 4])
    assert after.pop("flag") is False
    del before["nested"]["edited"], before["flag"]
    assert after == before
    assert {k: type(v) for k, v in after.items()} == {k: type(v) for k, v in before.items()}


def test_booleans_do_not_pass_for_the_numbers_they_replace(tmp_path):
    path = str(tmp_path / "a.usda")
    layer = Sdf.Layer.CreateNew(path)
    layer.customLayerData = {"list": Vt.IntArray([1, 0]), "scalar": 1}
    layer.Save()

    with pytest.raises(UsdOpenError, match="list of strings, of booleans or of numbers"):
        write_layer_metadata(path, {"customLayerData": {"list": [True, 0]}})
    write_layer_metadata(path, {"customLayerData": {"list": [True, False], "scalar": True}})

    data = _from_disk(path).customLayerData
    assert data["list"] == Vt.BoolArray([True, False]) and isinstance(data["list"], Vt.BoolArray)
    assert data["scalar"] is True


@pytest.mark.parametrize("exact", [[2**53, 0.5], [-(2**60), 0.5], [1, 2.5], [float("nan"), 1]])
def test_mixed_numbers_are_stored_when_a_double_holds_them(tmp_path, exact):
    path = _write(tmp_path / "a.usda", "")

    write_layer_metadata(path, {"customLayerData": {"a": exact}})

    assert str(list(_from_disk(path).customLayerData["a"])) == str([float(v) for v in exact])


def test_mixed_numbers_that_a_double_would_change_are_refused(tmp_path):
    path = _write(tmp_path / "a.usda", "")

    with pytest.raises(UsdOpenError, match="9007199254740993"):
        write_layer_metadata(path, {"customLayerData": {"a": [9007199254740993, 0.5]}})

    assert not _from_disk(path).customLayerData


def test_refused_field_undoes_the_ones_before_it(tmp_path):
    path = _write(tmp_path / "a.usda", "")
    cached = Sdf.Layer.FindOrOpen(path)

    with pytest.raises(UsdOpenError):
        write_layer_metadata(path, {"startTimeCode": 5, "customLayerData": {"a": None}})

    assert not cached.HasStartTimeCode()
    assert not cached.dirty


def test_read_only_file_is_reported_in_plain_words(tmp_path):
    path = tmp_path / "a.usda"
    _write(path, "")
    os.chmod(path, stat.S_IREAD)
    try:
        with pytest.raises(UsdOpenError, match="read-only"):
            write_layer_metadata(str(path), {"startTimeCode": 5})
        with pytest.raises(UsdOpenError, match="read-only"):
            replace_anchors(str(path), {"a": "b"})
    finally:
        os.chmod(path, stat.S_IREAD | stat.S_IWRITE)


# --- Attributes with nothing but time samples -------------------------------

_CAMERA = """def Camera "cam" {
    float focalLength.timeSamples = { 5: 86, 9: 90 }
    float fStop = 2.8
}
"""


def test_animated_camera_does_not_report_schema_defaults(tmp_path):
    path = _write(tmp_path / "cam.usda", _CAMERA)

    (camera,) = read_cameras(path)["cameras"]
    (at_nine,) = read_cameras(path, frame=9)["cameras"]

    assert camera["focal_length"] == 86
    assert camera["frames_used"] == {"focal_length": 5}
    assert camera["f_stop"] == pytest.approx(2.8)
    assert (at_nine["focal_length"], at_nine["frames_used"]) == (90, {})


def test_attribute_value_names_the_sample_it_read(tmp_path):
    path = _write(tmp_path / "cam.usda", _CAMERA)

    animated = read_attribute_value(path, "/cam", "focalLength")
    static = read_attribute_value(path, "/cam", "fStop")

    assert (animated["value"], animated["frame_used"]) == (86, 5)
    assert static["frame_used"] is None


def test_animated_render_setting_reports_its_first_sample(tmp_path):
    path = _write(tmp_path / "r.usda", """def RenderSettings "s" {
    int2 resolution.timeSamples = { 3: (640, 480) }
    rel products = </p>
}
def RenderProduct "p" {
    token productName.timeSamples = { 3: "beauty.0003.exr" }
}
""")

    (settings,) = read_render_settings(path)["render_settings"]
    product = settings["products"][0]

    assert settings["attributes"]["resolution"] == {
        "value": [640, 480], "source": "authored", "frame_used": 3,
    }
    assert product["attributes"]["resolution"]["value"] == [640, 480]
    assert product["product_name"] == "beauty.0003.exr"


# --- Instances --------------------------------------------------------------

@pytest.fixture
def instanced_scene(tmp_path):
    _write(tmp_path / "leaf.usda", """(
    defaultPrim = "leaf"
)
def Xform "leaf" {
    def Camera "cam" {}
    def Shader "tex" {
        asset inputs:file = @./tex.png@
    }
}
""")
    _write(tmp_path / "group.usda", """(
    defaultPrim = "group"
)
def Xform "group" {
    def "a" (
        instanceable = true
        references = @./leaf.usda@
    ) {}
    def "b" (
        instanceable = true
        references = @./leaf.usda@
    ) {}
}
""")
    return _write(tmp_path / "scene.usda", "".join(f"""def "i{i}" (
    instanceable = true
    references = @./group.usda@
) {{}}
""" for i in range(3)))


def test_instanced_contents_are_listed_once(instanced_scene):
    prims = {p["path"]: p for p in read_composed_hierarchy(instanced_scene)["prims"]}

    assert set(prims) == {
        "/i0", "/i0/a", "/i0/a/cam", "/i0/a/tex", "/i0/b", "/i1", "/i2",
    }
    assert prims["/i0/b"]["contents_listed_under"] == "/i0/a"
    assert prims["/i1"]["contents_listed_under"] == prims["/i2"]["contents_listed_under"] == "/i0"
    assert "contents_listed_under" not in prims["/i0"]


def _nested_instances(tmp_path):
    """One asset two levels deep, instanced at depth 3 and then twice at depth 1."""
    _write(tmp_path / "i.usda", """(
    defaultPrim = "I"
)
def Xform "I" {
    def Xform "c1" {
        def Xform "c2" {}
    }
}
""")
    arc = "(\n    instanceable = true\n    references = @./i.usda@\n) {}\n"
    return _write(tmp_path / "s.usda", (
        f'def "A" {{\n def "B" {{\n def "deep" {arc} }}\n}}\ndef "Y" {arc}def "Z" {arc}'
    ))


@pytest.mark.parametrize(("max_depth", "expected"), [
    (0, {"/A": None, "/A/B": None, "/A/B/deep": None, "/A/B/deep/c1": None, "/A/B/deep/c1/c2": None,
         "/Y": "/A/B/deep", "/Z": "/A/B/deep"}),
    (1, {"/A": None, "/Y": None, "/Z": None}),
    (2, {"/A": None, "/A/B": None, "/Y": None, "/Y/c1": None, "/Z": "/Y"}),
    (4, {"/A": None, "/A/B": None, "/A/B/deep": None, "/A/B/deep/c1": None,
         "/Y": None, "/Y/c1": None, "/Y/c1/c2": None, "/Z": "/Y"}),
])
def test_depth_limit_never_points_at_contents_it_cut(tmp_path, max_depth, expected):
    result = read_composed_hierarchy(_nested_instances(tmp_path), max_depth=max_depth)

    assert {p["path"]: p.get("contents_listed_under") for p in result["prims"]} == expected


def test_cameras_and_textures_inside_instances_are_found(instanced_scene):
    assert [c["prim_path"] for c in read_cameras(instanced_scene)["cameras"]] == ["/i0/a/cam"]
    assert [a["prim_path"] for a in read_asset_paths(instanced_scene)["assets"]] == ["/i0/a/tex"]
    assert [a["prim_path"] for a in read_asset_paths(instanced_scene, prim_path="/i2")["assets"]] == [
        "/i2/a/tex"
    ]


@pytest.mark.parametrize("target", ["/A", "/B"])
def test_render_product_is_found_through_any_instance(tmp_path, target):
    _write(tmp_path / "p.usda", """(
    defaultPrim = "P"
)
def Scope "P" {
    def RenderProduct "Product" {
    }
    def RenderProduct "Unused" {
    }
}
""")
    arc = "(\n    instanceable = true\n    references = @./p.usda@\n) {}\n"
    scene = _write(tmp_path / "s.usda", f"""def "A" {arc}def "B" {arc}
def RenderSettings "S" {{
    rel products = [<{target}/Product>, </A>, </nowhere>]
}}
""")

    result = read_render_settings(scene)

    (settings,) = result["render_settings"]
    assert [p["prim_path"] for p in settings["products"]] == [f"{target}/Product"]
    assert settings["missing_product_targets"] == ["/A", "/nowhere"]
    assert [p["prim_path"] for p in result["orphan_products"]] == ["/A/Unused"]


# --- Exporting to another directory -----------------------------------------

@pytest.fixture
def scene_with_relative_paths(tmp_path):
    for name in ("sub.usda", "ref.usda", "pay.usda", "clips/c.1.usda", "searched.usda"):
        _write(tmp_path / "src" / name, 'def "X" {}\n')
    (tmp_path / "src" / "tex.png").touch()
    return _write(tmp_path / "src" / "main.usda", """(
    subLayers = [
        @./sub.usda@ (offset = 10; scale = 2),
        @searched.usda@
    ]
)
def "inside" {}
def "P" (
    references = [
        @./ref.usda@</X> (offset = 3; customData = { int keep = 1 }),
        </inside>
    ]
    payload = @./pay.usda@</X>
    clips = {
        dictionary default = {
            asset[] assetPaths = [@./clips/c.1.usda@]
            string templateAssetPath = "./clips/c.#.usda"
        }
    }
)
{
    asset file = @./tex.png@
    asset[] files = [@./tex.png@, @@, @./tex.png@]
    asset udim = @./tex.<UDIM>.png@
    asset uri = @omniverse://host/a.usd@
    asset expression = @`"./${X}.png"`@
    asset elsewhere = @not_beside_the_layer.png@
}
""")


def test_export_elsewhere_keeps_naming_the_same_files(scene_with_relative_paths, tmp_path):
    out = tmp_path / "deliver" / "main.usda"

    result = write_layer_metadata(scene_with_relative_paths, {"startTimeCode": 1}, output_path=str(out))

    layer = _from_disk(out)
    prim = layer.GetPrimAtPath("/P")
    values = {a.name: a.default for a in prim.attributes}
    assert list(layer.subLayerPaths) == ["../src/sub.usda", "../src/searched.usda"]
    assert layer.subLayerOffsets[0] == Sdf.LayerOffset(10, 2)
    external, internal = prim.referenceList.GetAppliedItems()
    assert (external.assetPath, external.layerOffset.offset) == ("../src/ref.usda", 3)
    assert external.customData == {"keep": 1}
    assert (internal.assetPath, internal.primPath) == ("", "/inside")
    assert prim.payloadList.GetAppliedItems()[0].assetPath == "../src/pay.usda"
    clips = prim.GetInfo("clips")["default"]
    assert [p.path for p in clips["assetPaths"]] == ["../src/clips/c.1.usda"]
    assert clips["templateAssetPath"] == "../src/clips/c.#.usda"
    assert values["file"].path == "../src/tex.png"
    assert [p.path for p in values["files"]] == ["../src/tex.png", "", "../src/tex.png"]
    assert values["udim"].path == "../src/tex.<UDIM>.png"
    assert values["uri"].path == "omniverse://host/a.usd"
    assert values["expression"].path == '`"./${X}.png"`'
    assert values["elsewhere"].path == "not_beside_the_layer.png"
    assert result["rebased_paths"]["./sub.usda"] == "../src/sub.usda"
    assert result["rebased_path_count"] == len(result["rebased_paths"]) == 8
    assert Usd.Stage.Open(str(out)).GetPrimAtPath("/X")


def test_export_beside_the_source_changes_no_path(scene_with_relative_paths, tmp_path):
    out = tmp_path / "src" / "copy.usda"

    result = write_layer_metadata(scene_with_relative_paths, {"startTimeCode": 1}, output_path=str(out))

    assert result["rebased_paths"] == {}
    layer = _from_disk(out)
    assert list(layer.subLayerPaths) == ["./sub.usda", "searched.usda"]


def test_sublayers_the_caller_passes_are_stored_as_given(scene_with_relative_paths, tmp_path):
    added = tmp_path / "deliver" / "added.usda"
    inserted = tmp_path / "deliver" / "inserted.usda"
    removed = tmp_path / "deliver" / "removed.usda"

    add_sublayers(scene_with_relative_paths, ["./new.usda"], "prepend", output_path=str(added))
    insert_sublayers(scene_with_relative_paths, ["./new.usda"], 1, output_path=str(inserted))
    remove_sublayers(scene_with_relative_paths, ["searched.usda"], output_path=str(removed))

    old, searched = "../src/sub.usda", "../src/searched.usda"
    layers = [_from_disk(path) for path in (added, inserted, removed)]
    assert [list(layer.subLayerPaths) for layer in layers] == [
        ["./new.usda", old, searched], [old, "./new.usda", searched], [old],
    ]
    assert layers[0].subLayerOffsets[1] == Sdf.LayerOffset(10, 2)


def test_paths_with_file_format_arguments_are_rebased(tmp_path):
    _write(tmp_path / "src" / "sub.usda", "")
    source = _write(tmp_path / "src" / "a.usda", """(
    subLayers = [
        @sub.usda:SDF_FORMAT_ARGS:fps=24@,
        @./sub.usda:SDF_FORMAT_ARGS:a=x/../y@
    ]
)
""")
    out = tmp_path / "dst" / "a.usda"

    write_layer_metadata(source, {"startTimeCode": 1}, output_path=str(out))

    layer = _from_disk(out)
    assert list(layer.subLayerPaths) == [
        "../src/sub.usda:SDF_FORMAT_ARGS:fps=24", "../src/sub.usda:SDF_FORMAT_ARGS:a=x/../y",
    ]


def test_bare_udim_paths_are_rebased_when_a_tile_is_beside_the_layer(tmp_path):
    (tmp_path / "src" / "maps").mkdir(parents=True)
    (tmp_path / "src" / "tex.1001.png").touch()
    (tmp_path / "src" / "maps" / "b.1012.png").touch()
    source = _write(tmp_path / "src" / "a.usda", """def "P" {
    asset found = @tex.<UDIM>.png@
    asset deeper = @maps/b.<UDIM>.png@
    asset elsewhere = @not_here.<UDIM>.png@
}
""")
    out = tmp_path / "dst" / "a.usda"

    write_layer_metadata(source, {"startTimeCode": 1}, output_path=str(out))

    layer = Sdf.Layer.FindOrOpen(str(out))
    values = {a.name: a.default.path for a in layer.GetPrimAtPath("/P").attributes}
    assert values == {
        "found": "../src/tex.<UDIM>.png", "deeper": "../src/maps/b.<UDIM>.png",
        "elsewhere": "not_here.<UDIM>.png",
    }
    assert [tile for _, tile in UsdShade.UdimUtils.ResolveUdimTilePaths(values["found"], layer)] == ["1001"]


def test_export_that_would_repeat_a_sublayer_is_refused(tmp_path):
    _write(tmp_path / "src" / "sub.usda", "")
    _write(tmp_path / "dst" / "b.usda", "")
    twice = _write(tmp_path / "src" / "twice.usda", "(\n    subLayers = [@./sub.usda@, @sub.usda@]\n)\n")
    other = _write(tmp_path / "src" / "other.usda", "(\n    subLayers = [@../dst/b.usda@]\n)\n")
    out = tmp_path / "dst" / "out.usda"

    with pytest.raises(UsdOpenError, match="listing one twice"):
        write_layer_metadata(twice, {"startTimeCode": 1}, output_path=str(out))
    with pytest.raises(UsdOpenError, match="listing one twice"):
        add_sublayers(other, ["./b.usda"], "append", output_path=str(out))

    assert not out.exists()


# --- Replacing anchors ------------------------------------------------------

def test_two_anchors_can_be_swapped(tmp_path):
    path = _write(tmp_path / "a.usda", """(
    subLayers = [
        @x.usda@ (offset = 5),
        @y.usda@
    ]
)
def "P" (
    prepend references = [@x.usda@</A>, @y.usda@</B>]
    prepend payload = [@x.usda@, @y.usda@]
) {}
""")

    result = replace_anchors(path, {"x.usda": "y.usda", "y.usda": "x.usda"})

    layer = _from_disk(path)
    prim = layer.GetPrimAtPath("/P")
    assert result["total_replaced"] == 6
    assert list(layer.subLayerPaths) == ["y.usda", "x.usda"]
    assert layer.subLayerOffsets[0] == Sdf.LayerOffset(5)
    assert [(r.assetPath, r.primPath) for r in prim.referenceList.prependedItems] == [
        ("y.usda", "/A"), ("x.usda", "/B"),
    ]
    assert [p.assetPath for p in prim.payloadList.prependedItems] == ["y.usda", "x.usda"]


def test_replacement_that_repeats_a_sublayer_is_refused(tmp_path):
    path = _write(tmp_path / "a.usda", "(\n    subLayers = [@x.usda@, @y.usda@]\n)\n")
    before = (tmp_path / "a.usda").read_bytes()

    with pytest.raises(UsdOpenError, match="twice"):
        replace_anchors(path, {"x.usda": "y.usda"})

    assert (tmp_path / "a.usda").read_bytes() == before


# --- Stitching --------------------------------------------------------------

def _usd_sequence(tmp_path, header=""):
    for frame in (1, 2):
        _write(tmp_path / f"c.{frame}.usda", f"""{header}
def Xform "Geo" {{
    def Mesh "m" {{
        float3[] extent.timeSamples = {{ {frame}: [(0, 0, 0), (1, 1, {frame})] }}
    }}
}}
""")
    return str(tmp_path / "c.{frame}.usda")


def test_stitched_stage_keeps_the_units_of_its_clips(tmp_path):
    template = _usd_sequence(tmp_path, '(\n    metersPerUnit = 1\n    upAxis = "Z"\n)')

    stitch_clips(template, "/Geo", str(tmp_path / "out.usda"), (1, 2))

    stage = Usd.Stage.Open(str(tmp_path / "out.usda"))
    assert UsdGeom.GetStageMetersPerUnit(stage) == 1
    assert UsdGeom.GetStageUpAxis(stage) == "Z"


def test_units_nobody_authored_stay_unauthored(tmp_path):
    stitch_clips(_usd_sequence(tmp_path), "/Geo", str(tmp_path / "out.usda"), (1, 2))

    stage = Usd.Stage.Open(str(tmp_path / "out.usda"))
    assert not UsdGeom.StageHasAuthoredMetersPerUnit(stage)
    assert not stage.HasAuthoredMetadata("upAxis")


def test_template_naming_one_file_for_every_frame_is_refused(tmp_path):
    out = str(tmp_path / "out.usda")
    for name in ("cache.0001.usda", "cache.0001.vdb", "cache.0001.bgeo.sc"):
        (tmp_path / name).touch()

    with pytest.raises(StitchClipsError, match="frame"):
        stitch_clips(str(tmp_path / "cache.0001.usda"), "/Geo", out, (1, 5))
    with pytest.raises(VdbStitchError, match="frame"):
        stitch_vdb_volume_usd(str(tmp_path / "cache.0001.vdb"), out, (1, 5), "v", "/w")
    with pytest.raises(BgeoClipsError, match="frame"):
        stitch_bgeo_clips(str(tmp_path / "cache.0001.bgeo.sc"), out, frame_range=(1, 5))

    assert not os.path.exists(out)


def test_template_that_rounds_frames_together_is_refused(tmp_path):
    out = str(tmp_path / "out.usda")
    template = str(tmp_path / "cache.{frame:.0e}")

    with pytest.raises(StitchClipsError, match="frames 1001 and 1002"):
        stitch_clips(template + ".usda", "/Geo", out, (1001, 1002))
    with pytest.raises(VdbStitchError, match="frames 1001 and 1002"):
        stitch_vdb_volume_usd(template + ".vdb", out, (1001, 1002), "v", "/w")
    with pytest.raises(BgeoClipsError, match="frames 1001 and 1002"):
        stitch_bgeo_clips(template + ".bgeo.sc", out, frame_range=(1001, 1002))

    assert not os.path.exists(out)


@pytest.mark.parametrize(("template", "path"), [
    ("$FOO/a.$F.usd", "$FOO/a.7.usd"), ("$FPS/a.$F4.usd", "$FPS/a.0007.usd"),
    ("a.$F_b.usd", "a.7_b.usd"), ("a.$Fb.usd", "a.$Fb.usd"),
])
def test_only_houdini_frame_tokens_are_expanded(template, path):
    assert usd_clips.resolve_filepath(template, 7) == path
    assert vdb_clips.resolve_filepath(template, 7) == path
