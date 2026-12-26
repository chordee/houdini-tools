"""Layer reads and edits that must see every place USD can author an arc.

Each case here reported success while silently doing less than it claimed:
an anchor edit that dropped the sublayer's time offset, arcs on a variant
that neither the read nor the rewrite saw, clip layers missing from the
dependency walk, and forwarded relationships read as their own path.
"""

import pytest
from pxr import Sdf, Usd, UsdGeom, UsdRender

import usd_tools
from usd_clips import stitch_clips
from usd_tools import (
    UsdOpenError,
    read_composition_arcs,
    read_layer_dependencies,
    read_render_settings,
    replace_anchors,
)

VARIANT_LAYER = """#usda 1.0
def "P" (
    variants = {
        string v = "a"
    }
    prepend variantSets = "v"
)
{
    variantSet "v" = {
        "a" (
            prepend references = @./a.usda@
        ) {
        }
    }
}
"""


def test_replace_anchors_keeps_the_sublayer_time_offset(tmp_path):
    Sdf.Layer.CreateNew(str(tmp_path / "a.usda")).Save()
    root = Sdf.Layer.CreateNew(str(tmp_path / "root.usda"))
    root.subLayerPaths.append("./a.usda")
    root.subLayerOffsets[0] = Sdf.LayerOffset(100, 2)
    root.Save()
    del root

    replace_anchors(str(tmp_path / "root.usda"), {"./a.usda": "./b.usda"})

    saved = Sdf.Layer.OpenAsAnonymous(str(tmp_path / "root.usda"))
    assert list(saved.subLayerPaths) == ["./b.usda"]
    assert saved.subLayerOffsets[0] == Sdf.LayerOffset(100, 2)


def _variant_layer(tmp_path):
    Sdf.Layer.CreateNew(str(tmp_path / "a.usda")).Save()
    path = tmp_path / "var.usda"
    path.write_text(VARIANT_LAYER, encoding="utf-8")
    return str(path)


def test_composition_arcs_include_references_on_a_variant(tmp_path):
    arcs = read_composition_arcs(_variant_layer(tmp_path))

    assert [(r["prim_path"], r["asset_path"]) for r in arcs["references"]] == [
        ("/P{v=a}", "./a.usda")
    ]


def test_replace_anchors_rewrites_references_on_a_variant(tmp_path):
    path = _variant_layer(tmp_path)

    result = replace_anchors(path, {"./a.usda": "./b.usda"})

    assert result["total_replaced"] == 1
    assert [r["asset_path"] for r in read_composition_arcs(path)["references"]] == ["./b.usda"]


def test_dependencies_include_clip_layers_and_manifest(tmp_path):
    for f in (1, 2):
        stage = Usd.Stage.CreateNew(str(tmp_path / f"c.{f}.usda"))
        UsdGeom.Mesh.Define(stage, "/Geo").GetPointsAttr().Set([(0.0, 0.0, 0.0)], f)
        stage.GetRootLayer().Save()
    stitch_clips(
        filepath_template=str(tmp_path / "c.{frame}.usda"),
        primpath="/Geo",
        output_path=str(tmp_path / "out.usda"),
        frame_range=(1, 2),
        fps=24.0,
    )

    deps = read_layer_dependencies(str(tmp_path / "out.usda"))["dependencies"]

    names = {d["resolved_path"].rsplit("/", 1)[-1] for d in deps}
    assert names == {"out.topology.usda", "out.manifest.usda", "c.1.usda", "c.2.usda"}
    assert all(d["resolved"] == "ok" for d in deps)


def test_render_settings_follow_forwarded_relationships(tmp_path):
    path = tmp_path / "r.usda"
    stage = Usd.Stage.CreateNew(str(path))
    UsdGeom.Camera.Define(stage, "/cam")
    product = UsdRender.Product.Define(stage, "/Render/prod")
    UsdRender.Var.Define(stage, "/Render/beauty")
    settings = UsdRender.Settings.Define(stage, "/Render/settings")
    fwd = stage.DefinePrim("/Render/fwd")
    fwd.CreateRelationship("cam").AddTarget("/cam")
    fwd.CreateRelationship("prods").AddTarget("/Render/prod")
    fwd.CreateRelationship("vars").AddTarget("/Render/beauty")
    settings.GetCameraRel().AddTarget("/Render/fwd.cam")
    settings.GetProductsRel().AddTarget("/Render/fwd.prods")
    product.GetOrderedVarsRel().AddTarget("/Render/fwd.vars")
    stage.GetRootLayer().Save()

    result = read_render_settings(str(path))

    rs = result["render_settings"][0]
    assert rs["camera"] == "/cam"
    assert rs["missing_product_targets"] == []
    assert [p["prim_path"] for p in rs["products"]] == ["/Render/prod"]
    prod = rs["products"][0]
    assert prod["camera"] == "/cam"
    assert [v["prim_path"] for v in prod["vars"]] == ["/Render/beauty"]
    assert result["orphan_products"] == []


def test_export_claims_the_output_path_at_write_time(tmp_path):
    """The early existence check and the write are separate steps, so a second
    caller can create the file in between; the write itself must refuse."""
    source = Sdf.Layer.CreateNew(str(tmp_path / "src.usda"))
    source.Save()
    taken = tmp_path / "out.usda"
    taken.write_text("#usda 1.0\n", encoding="utf-8")

    with pytest.raises(UsdOpenError, match="already exists"):
        usd_tools._save_or_export(source, source, str(tmp_path / "src.usda"), str(taken))

    assert taken.read_text(encoding="utf-8") == "#usda 1.0\n"


def test_dependency_with_format_arguments_is_a_layer_not_a_uri(tmp_path):
    Sdf.Layer.CreateNew(str(tmp_path / "a.usda")).Save()
    root = Sdf.Layer.CreateNew(str(tmp_path / "root.usda"))
    root.subLayerPaths.append("a.usda:SDF_FORMAT_ARGS:foo=bar")
    root.Save()

    deps = read_layer_dependencies(str(tmp_path / "root.usda"))["dependencies"]

    assert [(d["asset_path"], d["resolved"]) for d in deps] == [
        ("a.usda:SDF_FORMAT_ARGS:foo=bar", "ok")
    ]
    # resolved_path is the file to copy, not a layer identifier.
    assert deps[0]["resolved_path"].endswith("/a.usda")
