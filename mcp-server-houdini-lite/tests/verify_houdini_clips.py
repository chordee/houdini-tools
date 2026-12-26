"""Check bgeo_stitch_usd_clips against Houdini's own bgeo USD plugin.

    hython tests/verify_houdini_clips.py                    stitch and compare values
    hython tests/verify_houdini_clips.py --write-fixtures   regenerate the USD oracle

Run with hython, not the test venv: only Houdini can read .bgeo.sc as USD, so CI
cannot do this. Every sampled attribute the plugin exposes for a single frame
must read the same through the stitched stage at that frame.

The fixtures are one frame of each case plus the attribute names, types and
interpolations the plugin gave it; test_bgeo_usd_mapping.py compares the
generated manifest with them, which does run anywhere.
"""

import json
import os
import subprocess
import sys
import tempfile

import hou
from pxr import Usd, UsdGeom

SERVER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ORACLE = os.path.join(SERVER_DIR, "tests", "fixtures", "bjson_oracle")
FRAMES = range(3, 6)

POINT, PRIM, VERTEX, DETAIL = (
    hou.attribType.Point, hou.attribType.Prim, hou.attribType.Vertex, hou.attribType.Global,
)
ROLES = {"point": (3,), "hpoint": (4,), "vector": (3,), "normal": (3,), "color": (3, 4),
         "quaternion": (4,), "texturecoord": (2, 3)}


def _typed_grid(rows):
    """A grid with one attribute per type info and storage precision."""
    network = hou.node("/obj").createNode("geo")
    grid = network.createNode("grid")
    grid.parm("rows").set(rows)
    grid.parm("cols").set(rows)
    create = network.createNode("attribcreate::2.0")
    create.setInput(0, grid)

    wanted = [(f"plain{size}_{bits}", "float", size, "none", bits)
              for bits in ("16", "32", "64") for size in (1, 2, 3, 4, 5, 9, 16)]
    wanted += [(f"int{size}_{bits}", "int", size, "none", bits)
               for bits in ("8", "16", "32", "64") for size in (1, 2, 3, 4, 5)]
    wanted += [(f"{role}{size}_{bits}", "float", size, "point" if role == "hpoint" else role, bits)
               for role, sizes in ROLES.items() for size in sizes for bits in ("16", "32", "64")]
    create.parm("numattr").set(len(wanted))
    for i, (name, kind, size, role, bits) in enumerate(wanted, 1):
        create.parm(f"name{i}").set(name)
        create.parm(f"type{i}").set(kind)
        create.parm(f"size{i}").set(size)
        create.parm(f"typeinfo{i}").set(role)
        create.parm(f"precision{i}").set(bits)
    geo = hou.Geometry(create.geometry())
    network.destroy()
    return geo


def _animate(geo, frame):
    """Give every attribute values that differ per element and per frame."""
    points = geo.points()
    getters = (
        (geo.pointAttribs(), points), (geo.primAttribs(), geo.prims()),
        (geo.vertexAttribs(), [v for p in geo.prims() for v in p.vertices()]),
    )
    for attribs, elements in getters:
        for attrib in attribs:
            if attrib.name() in ("path", "P") or (attrib.name() == "name" and elements is not points) or attrib.isArrayType() or attrib.dataType() == hou.attribData.Dict:
                continue
            for i, element in enumerate(elements[:200]):
                if attrib.dataType() == hou.attribData.String:
                    value = f"v{(i + frame) % 3}"
                else:
                    value = (i + frame) % 100
                    value = float(value) if attrib.dataType() == hou.attribData.Float else value
                size = attrib.size()
                element.setAttribValue(attrib, value if size == 1 else (value,) * size)
    for i, point in enumerate(points[:200]):
        point.setPosition((i, frame, i % 7))


def _configure(geo, frame, prefix):
    for name, value in (("usdconfigpathprefix", prefix), ("usdconfigsampleframe", str(frame))):
        geo.addAttrib(DETAIL, name, "")
        geo.setGlobalAttribValue(name, value)


def usd_mesh(frame):
    """Two meshes carrying every attribute class, storage, type info and special name."""
    geo = _typed_grid(3)
    for name, default in (("Cd", (1.0, 1.0, 1.0)), ("Alpha", 1.0), ("v", (0.0,) * 3),
                          ("accel", (0.0,) * 3), ("pscale", 1.0), ("id", 0), ("tag", ""),
                          ("dup", 0.0), ("N", (0.0, 1.0, 0.0)), ("two", ("", ""))):
        geo.addAttrib(POINT, name, default)
    geo.addArrayAttrib(POINT, "floats", hou.attribData.Float, 1)
    geo.addArrayAttrib(POINT, "vectors", hou.attribData.Float, 3)
    geo.addArrayAttrib(POINT, "strings", hou.attribData.String, 1)
    for i, point in enumerate(geo.points()):
        point.setAttribValue("floats", [float(frame + j) for j in range(i % 3)])
        point.setAttribValue("vectors", [float(frame + j) for j in range(3 * (i % 2))])
        point.setAttribValue("strings", [f"s{j}" for j in range(i % 3)])
    geo.addAttrib(POINT, "lookup", {})
    for name, default in (("uv", (0.0,) * 3), ("N", (0.0, 1.0, 0.0)), ("dup", 0.0), ("vtag", "")):
        geo.addAttrib(VERTEX, name, default)
    for name, default in (("material", ""), ("piece", 0), ("dup", 0.0), ("usdkind", ""), ("path", "")):
        geo.addAttrib(PRIM, name, default)
    for i, prim in enumerate(geo.prims()):
        prim.setAttribValue("path", "/Geo/a" if i % 2 else "/Geo/sub/b")
    for name, value in (("gain", float(frame)), ("note", f"n{frame}"), ("take", frame),
                        ("dvec", (1.0, 2.0, float(frame))), ("uv", (0.0, 0.0, float(frame)))):
        geo.addAttrib(DETAIL, name, value)
    return geo


def usd_unnamed(frame):
    """A single mesh without a path attribute, with colour per primitive."""
    geo = _typed_grid(3)
    geo.addAttrib(PRIM, "Cd", (1.0, 1.0, 1.0))
    geo.addAttrib(DETAIL, "Alpha", 1.0)
    return geo


def usd_points(frame):
    """Particles: points and no primitives."""
    geo = hou.Geometry()
    geo.createPoints([(0.0, 0.0, 0.0)] * 40)
    for name, default in (("id", 0), ("pscale", 1.0), ("v", (0.0,) * 3), ("Cd", (1.0,) * 3),
                          ("age", 0.0), ("name", ""), ("width", 1.0)):
        geo.addAttrib(POINT, name, default)
    return geo


def big_mesh(frame):
    """Large enough that the attribute definitions span several chunks."""
    network = hou.node("/obj").createNode("geo")
    grid = network.createNode("grid")
    grid.parmTuple("size").set((frame, frame))
    grid.parm("rows").set(400)
    grid.parm("cols").set(500)
    geo = hou.Geometry(grid.geometry())
    network.destroy()
    for name, default in (("v", (0.0,) * 3), ("heat", 0.0), ("late", 0.0)):
        geo.addAttrib(POINT, name, default)
    geo.setPointFloatAttribValues("heat", [float((i + frame) % 13) for i in range(200_000)])
    geo.addAttrib(PRIM, "path", "/Geo/big")
    return geo


def usd_named(frame):
    """Prims named by 'path', else by 'name', else by default."""
    geo = hou.Geometry()
    points = geo.createPoints([(0.0, 0.0, 0.0)] * 12)
    geo.createPolygons([points[i: i + 3] for i in range(0, 12, 3)])
    geo.addAttrib(PRIM, "path", "")
    geo.addAttrib(PRIM, "name", "")
    for prim, path, name in zip(geo.prims(), ("/Geo/kept", "under/it", "", ""), ("", "", "0 piece-1", "")):
        prim.setAttribValue("path", path)
        prim.setAttribValue("name", name)
    return geo


def usd_split(frame):
    """Prims the plugin has to rename, in a cache that mixes primitive types.

    Long enough for the names to span several pages, some of them constant.
    """
    geo = hou.Geometry()
    for name in ("path", "name"):
        geo.addAttrib(PRIM, name, "")
    parts = [
        ("both", "", 2, True), ("", "", 1, True), ("both", "", 3, False), ("", "both", 1, True),
        ("/Geo/mesh_0", "/Outside/unused", 1, True), ("a-b", "", 1, True), ("a_b", "", 1, True),
        ("\u77f3\u982d", "", 1, True), ("/Outside/curve", "", 1, False), ("long", "", 3000, True),
        ("", "tail", 700, True),
    ]
    points = geo.createPoints([(0.0, 0.0, 0.0)] * 11)
    for path, name, count, closed in parts:
        prims = geo.createPolygons([points[i % 9: i % 9 + 3] for i in range(count)], closed)
        for prim in prims:
            prim.setAttribValue("path", path)
            prim.setAttribValue("name", name)
    return geo


def usd_anchor(frame):
    """A mesh at the path prefix itself, which the clips are attached to."""
    geo = hou.Geometry()
    geo.createPolygons([geo.createPoints([(0.0, 0.0, 0.0)] * 3)])
    geo.addAttrib(PRIM, "path", "")
    geo.prims()[0].setAttribValue("path", "/Geo")
    return geo


def usd_clashes(frame):
    """Attributes whose own name is what another one is called in USD."""
    geo = hou.Geometry()
    geo.createPolygons([geo.createPoints([(0.0, 0.0, 0.0)] * 3)])
    vector = (0.0,) * 3
    for scope, name, default in (
        (POINT, "v", vector), (POINT, "velocities", vector), (POINT, "normals", vector), (POINT, "N", vector),
        (VERTEX, "points", vector), (POINT, "accelerations", 0.0), (POINT, "accel", vector),
        (VERTEX, "Cd", vector), (POINT, "displayColor", vector), (POINT, "Alpha", 1.0), (PRIM, "displayOpacity", 1.0),
    ):
        geo.addAttrib(scope, name, default)
    return geo


def usd_particles(frame):
    """Points that carry the USD names for widths and ids themselves."""
    geo = hou.Geometry()
    geo.createPoints([(0.0, 0.0, 0.0)] * 5)
    for name, default in (("pscale", 1.0), ("widths", 1.0), ("ids", 0), ("id", 0)):
        geo.addAttrib(POINT, name, default)
    return geo


def _curve(geo, points):
    curve = geo.createPolygon(is_closed=False)
    for point in points:
        curve.addVertex(point)


def usd_curves(frame):
    """Nothing the stitcher can describe."""
    geo = hou.Geometry()
    _curve(geo, geo.createPoints([(0.0, 0.0, 0.0)] * 4))
    return geo


def usd_mixed(frame):
    """A mesh beside a curve and points no primitive uses."""
    geo = hou.Geometry()
    points = geo.createPoints([(0.0, 0.0, 0.0)] * 20)
    geo.createPolygons([points[:3]])
    _curve(geo, points[3:6])
    geo.addAttrib(DETAIL, "usdconfigpolygonsassubd", 1)
    return geo


FIXTURE_CASES = (
    usd_mesh, usd_unnamed, usd_points, usd_named, usd_split, usd_anchor, usd_clashes, usd_particles,
)
REFUSED_OR_PARTIAL = (usd_curves, usd_mixed)


def _save(case, frame, path):
    geo = case(frame)
    _animate(geo, frame)
    _configure(geo, frame, "/Geo/nested" if case is usd_unnamed else "/Geo")
    geo.saveToFile(path)


def _geometry_prims(stage):
    return [p for p in stage.Traverse() if p.IsA(UsdGeom.PointBased)]


def _sampled(prim):
    return [a for a in prim.GetAuthoredAttributes() if a.GetNumTimeSamples()]


def write_fixtures():
    for case in (*FIXTURE_CASES, *REFUSED_OR_PARTIAL):
        path = os.path.join(ORACLE, f"{case.__name__}.bgeo.sc")
        _save(case, FRAMES[0], path)
        stage = Usd.Stage.Open(path)
        prims = {}
        for prim in _geometry_prims(stage):
            prims[str(prim.GetPath())] = {"type": str(prim.GetTypeName()), "attributes": {
                a.GetName(): [str(a.GetTypeName()), a.GetMetadata("interpolation"), a.GetMetadata("elementSize")]
                for a in _sampled(prim)
            }}
        with open(os.path.join(ORACLE, f"{case.__name__}.usd.json"), "w", encoding="utf-8", newline="\n") as fh:
            json.dump({"houdini_version": hou.applicationVersionString(), "prims": prims}, fh, indent=1, sort_keys=True)
        print("wrote", path)


def _stitch(directory, case, manifest):
    python = os.path.join(SERVER_DIR, ".venv", "Scripts" if os.name == "nt" else "bin", "python")
    out = os.path.join(directory, f"{case}.{manifest}.usda")
    call = (f"from bgeo_clips import stitch_bgeo_clips; "
            f"stitch_bgeo_clips({os.path.join(directory, case + '.$F4.bgeo.sc')!r}, {out!r}, "
            f"gen_manifest={manifest}, strict=True)")
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
    subprocess.run([python, "-X", "utf8", "-c", call], cwd=SERVER_DIR, env=env, check=True,
                   stdout=subprocess.DEVNULL)
    return out


def verify():
    compared, problems = 0, []
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
        for case in (*FIXTURE_CASES, big_mesh):
            name = case.__name__
            files = {f: os.path.join(directory, f"{name}.{f:04d}.bgeo.sc") for f in FRAMES}
            for frame, path in files.items():
                _save(case, frame, path)
            for manifest in (True, False):
                stitched = Usd.Stage.Open(_stitch(directory, name, manifest))
                for frame, path in files.items():
                    direct = Usd.Stage.Open(path)
                    for prim in _geometry_prims(direct):
                        if prim.IsA(UsdGeom.Curves):
                            continue  # reported in unsupported_geometry
                        other = stitched.GetPrimAtPath(prim.GetPath())
                        where = f"{name} manifest={manifest} frame {frame} {prim.GetPath()}"
                        if not other or other.GetTypeName() != prim.GetTypeName():
                            problems.append(f"{where}: prim is missing or has another type")
                            continue
                        for attr in prim.GetAuthoredAttributes():
                            if attr.GetResolveInfo(frame).ValueIsBlocked():
                                continue
                            got = other.GetAttribute(attr.GetName())
                            compared += 1
                            if not got or got.Get(frame) != attr.Get(frame):
                                problems.append(f"{where}: {attr.GetName()} differs")
                            elif got.GetTypeName() != attr.GetTypeName():
                                problems.append(f"{where}: {attr.GetName()} is {got.GetTypeName()}, not {attr.GetTypeName()}")
                        for primvar in UsdGeom.PrimvarsAPI(prim).GetPrimvarsWithAuthoredValues():
                            got = UsdGeom.PrimvarsAPI(other).GetPrimvar(primvar.GetPrimvarName())
                            if not got:
                                continue  # reported above
                            if got.ComputeFlattened(frame) != primvar.ComputeFlattened(frame):
                                problems.append(f"{where}: {primvar.GetName()} flattens differently")
                            if got.GetInterpolation() != primvar.GetInterpolation():
                                problems.append(f"{where}: {primvar.GetName()} is {got.GetInterpolation()}")
    print(f"Houdini {hou.applicationVersionString()}: {compared} values compared, {len(problems)} differ")
    for problem in problems[:40]:
        print("  ", problem)
    return not problems and compared > 0


if __name__ == "__main__":
    if "--write-fixtures" in sys.argv:
        write_fixtures()
    else:
        sys.exit(0 if verify() else 1)
