"""usd_stitch_clips output must read back the animation it claims to carry.

The sidecars live in two namespaces: the topology is a sublayer of the output,
so it uses the stage path (primpath); the manifest is read like a clip, so it
uses the clip path (clip_primpath). Writing either one at the wrong path still
reports success, so these tests read values back instead of trusting status.
"""

from pxr import Sdf, Usd, UsdGeom

from usd_clips import stitch_clips


def _frames(directory, prim_path, frames=(1, 2)):
    directory.mkdir(parents=True, exist_ok=True)
    for f in frames:
        stage = Usd.Stage.CreateNew(str(directory / f"c.{f}.usda"))
        mesh = UsdGeom.Mesh.Define(stage, prim_path)
        mesh.GetPointsAttr().Set([(float(f), 0.0, 0.0)], f)
        stage.GetRootLayer().Save()


def _points(output, prim_path, frame):
    stage = Usd.Stage.Open(str(output))
    return stage.GetPrimAtPath(prim_path).GetAttribute("points").Get(frame)


def test_nested_primpath_keeps_its_animation(tmp_path):
    _frames(tmp_path, "/Asset/Geo")
    out = tmp_path / "out.usda"

    stitch_clips(
        filepath_template=str(tmp_path / "c.{frame}.usda"),
        primpath="/Asset/Geo",
        output_path=str(out),
        frame_range=(1, 2),
        fps=24.0,
    )

    assert _points(out, "/Asset/Geo", 2)[0][0] == 2.0


def test_clip_primpath_different_from_primpath(tmp_path):
    _frames(tmp_path, "/Src/Geo")
    out = tmp_path / "out.usda"

    stitch_clips(
        filepath_template=str(tmp_path / "c.{frame}.usda"),
        primpath="/Shot/Geo",
        clip_primpath="/Src/Geo",
        output_path=str(out),
        frame_range=(1, 2),
        fps=24.0,
    )

    assert _points(out, "/Shot/Geo", 1)[0][0] == 1.0
    assert _points(out, "/Shot/Geo", 2)[0][0] == 2.0


def test_topology_keeps_primvar_interpolation_and_texture_paths(tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "texture.png").write_bytes(b"")
    for f in (1, 2):
        stage = Usd.Stage.CreateNew(str(cache / f"c.{f}.usda"))
        mesh = UsdGeom.Mesh.Define(stage, "/Geo")
        mesh.GetPointsAttr().Set([(float(f), 0.0, 0.0)], f)
        pv = UsdGeom.PrimvarsAPI(mesh).CreatePrimvar(
            "st", Sdf.ValueTypeNames.TexCoord2fArray, UsdGeom.Tokens.vertex
        )
        pv.Set([(0.0, 0.0)])
        tex = mesh.GetPrim().CreateAttribute("inputs:file", Sdf.ValueTypeNames.Asset)
        tex.Set(Sdf.AssetPath("./texture.png"))
        stage.GetRootLayer().Save()
    out = tmp_path / "shot" / "out.usda"

    stitch_clips(
        filepath_template=str(cache / "c.{frame}.usda"),
        primpath="/Geo",
        output_path=str(out),
        frame_range=(1, 2),
        fps=24.0,
    )

    stage = Usd.Stage.Open(str(out))
    prim = stage.GetPrimAtPath("/Geo")
    assert UsdGeom.PrimvarsAPI(prim).GetPrimvar("st").GetInterpolation() == UsdGeom.Tokens.vertex
    assert prim.GetAttribute("inputs:file").Get().resolvedPath


def test_relative_template_is_checked_where_usd_resolves_it(tmp_path, monkeypatch):
    """A relative clip path resolves against the output layer, so strict mode
    must check it there, not against the server's working directory."""
    _frames(tmp_path / "shot" / "cache", "/Geo")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    out = tmp_path / "shot" / "out.usda"

    result = stitch_clips(
        filepath_template="./cache/c.{frame}.usda",
        primpath="/Geo",
        output_path=str(out),
        frame_range=(1, 2),
        strict=True,
        fps=24.0,
    )

    assert result["missing_files"] == []
    assert _points(out, "/Geo", 2)[0][0] == 2.0


def test_bare_relative_template_is_found_through_the_working_directory(tmp_path, monkeypatch):
    """A path without ./ is a search path: USD tries beside the output, then
    the working directory, so the check must not insist on the output dir."""
    _frames(tmp_path / "cache", "/Geo")
    monkeypatch.chdir(tmp_path / "cache")
    out = tmp_path / "shot" / "out.usda"

    result = stitch_clips(
        filepath_template="c.{frame}.usda",
        primpath="/Geo",
        output_path=str(out),
        frame_range=(1, 2),
        strict=True,
        fps=24.0,
    )

    assert result["missing_files"] == []
    assert _points(out, "/Geo", 2)[0][0] == 2.0


def test_topology_rebases_a_search_path_texture_found_beside_the_probe(tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "texture.png").write_bytes(b"")
    for f in (1, 2):
        stage = Usd.Stage.CreateNew(str(cache / f"c.{f}.usda"))
        mesh = UsdGeom.Mesh.Define(stage, "/Geo")
        mesh.GetPointsAttr().Set([(float(f), 0.0, 0.0)], f)
        tex = mesh.GetPrim().CreateAttribute("inputs:file", Sdf.ValueTypeNames.Asset)
        tex.Set(Sdf.AssetPath("texture.png"))
        stage.GetRootLayer().Save()
    out = tmp_path / "shot" / "out.usda"

    stitch_clips(
        filepath_template=str(cache / "c.{frame}.usda"),
        primpath="/Geo",
        output_path=str(out),
        frame_range=(1, 2),
        fps=24.0,
    )

    stage = Usd.Stage.Open(str(out))
    assert stage.GetPrimAtPath("/Geo").GetAttribute("inputs:file").Get().resolvedPath


def test_topology_moves_internal_relationship_targets_with_the_subtree(tmp_path):
    for f in (1, 2):
        stage = Usd.Stage.CreateNew(str(tmp_path / f"c.{f}.usda"))
        inst = UsdGeom.PointInstancer.Define(stage, "/Src/Geo")
        UsdGeom.Xform.Define(stage, "/Src/Geo/Prototypes/P")
        inst.GetPrototypesRel().AddTarget("/Src/Geo/Prototypes/P")
        inst.GetPositionsAttr().Set([(float(f), 0.0, 0.0)], f)
        UsdGeom.Xform.Define(stage, "/Elsewhere")
        inst.GetPrim().CreateRelationship("external").AddTarget("/Elsewhere")
        stage.GetRootLayer().Save()
    out = tmp_path / "out.usda"

    stitch_clips(
        filepath_template=str(tmp_path / "c.{frame}.usda"),
        primpath="/Shot/Geo",
        clip_primpath="/Src/Geo",
        output_path=str(out),
        frame_range=(1, 2),
        fps=24.0,
    )

    topo = Sdf.Layer.FindOrOpen(str(tmp_path / "out.topology.usda"))
    spec = topo.GetPrimAtPath("/Shot/Geo")
    assert list(spec.relationships["prototypes"].targetPathList.explicitItems) == [
        Sdf.Path("/Shot/Geo/Prototypes/P")
    ]
    assert list(spec.relationships["external"].targetPathList.explicitItems) == [
        Sdf.Path("/Elsewhere")
    ]


def test_topology_keeps_applied_api_schemas_and_their_fallbacks(tmp_path):
    """Only authored attributes are copied, so an applied API schema has to
    come along for its unauthored attributes to read their fallbacks."""
    for f in (1, 2):
        stage = Usd.Stage.CreateNew(str(tmp_path / f"c.{f}.usda"))
        mesh = UsdGeom.Mesh.Define(stage, "/Geo")
        mesh.GetPointsAttr().Set([(float(f), 0.0, 0.0)], f)
        UsdGeom.MotionAPI.Apply(mesh.GetPrim())
        stage.GetRootLayer().Save()
    out = tmp_path / "out.usda"

    stitch_clips(
        filepath_template=str(tmp_path / "c.{frame}.usda"),
        primpath="/Geo",
        output_path=str(out),
        frame_range=(1, 2),
        fps=24.0,
    )

    stage = Usd.Stage.Open(str(out))
    prim = stage.GetPrimAtPath("/Geo")
    assert prim.HasAPI(UsdGeom.MotionAPI)
    assert prim.GetAttribute("motion:blurScale").Get() == 1.0
