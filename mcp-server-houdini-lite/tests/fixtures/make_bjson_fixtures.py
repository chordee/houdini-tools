"""Generate the BJSON oracle fixtures. Run with hython, not the test venv.

    hython tests/fixtures/make_bjson_fixtures.py

Each case writes <name>.bgeo.sc into tests/fixtures/bjson_oracle/ together with
<name>.expected.json: what Houdini itself reports for the same geometry. The
tests compare bgeo_reader against those files, so they run anywhere, while
the expectations come from the real implementation rather than from the
reader's own assumptions.

The cases target what a hand-written BJSON reader is most likely to get
wrong: interned-token ids and string lengths past one byte, string tables
with many entries, every attribute class and storage kind, and geometry big
enough that the first Blosc chunk ends before the attribute definitions do.
"""

import json
import os

import hou

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bjson_oracle")

_KIND = {
    hou.attribData.Float: "float",
    hou.attribData.Int: "int",
    hou.attribData.String: "string",
}


def _grid(geo, n):
    points = geo.createPoints([(float(i), 0.0, 0.0) for i in range(n)])
    return points


def _triangles(geo, points):
    return geo.createPolygons([
        (points[i], points[i + 1], points[i + 2]) for i in range(0, len(points) - 2, 3)
    ])


def many_attribs():
    """300 point attributes: their names are interned tokens with ids past 255."""
    geo = hou.Geometry()
    _triangles(geo, _grid(geo, 30))
    for i in range(300):
        geo.addAttrib(hou.attribType.Point, f"attr_{i:03d}", 0.0)
    return geo


def long_paths():
    """400 primitives, each with a unique path longer than 255 characters."""
    geo = hou.Geometry()
    prims = _triangles(geo, _grid(geo, 1200))
    geo.addAttrib(hou.attribType.Prim, "path", "")
    segment = "segment_" + "x" * 40
    paths = [
        "/root/" + "/".join(f"{segment}_{d}" for d in range(6)) + f"/mesh_{i:04d}"
        for i in range(len(prims))
    ]
    geo.setPrimStringAttribValues("path", paths)
    return geo


def all_classes():
    """Every attribute class and storage kind, plus point and primitive groups."""
    geo = hou.Geometry()
    points = _grid(geo, 60)
    prims = _triangles(geo, points)
    geo.addAttrib(hou.attribType.Point, "id", 0)
    geo.addAttrib(hou.attribType.Point, "Cd", (1.0, 1.0, 1.0))
    geo.addAttrib(hou.attribType.Point, "orient", (0.0, 0.0, 0.0, 1.0))
    geo.addAttrib(hou.attribType.Point, "name", "")
    geo.setPointStringAttribValues("name", [f"pt{i % 7}" for i in range(len(points))])
    geo.addAttrib(hou.attribType.Vertex, "uv", (0.0, 0.0, 0.0))
    geo.addAttrib(hou.attribType.Prim, "shop_materialpath", "")
    geo.setPrimStringAttribValues(
        "shop_materialpath", [f"/mat/m{i % 3}" for i in range(len(prims))]
    )
    geo.addAttrib(hou.attribType.Prim, "piece", 0)
    geo.addAttrib(hou.attribType.Global, "frame", 1001)
    geo.addAttrib(hou.attribType.Global, "scale", 0.5)
    geo.addAttrib(hou.attribType.Global, "note", "detail string")
    group = geo.createPointGroup("even")
    group.add(points[::2])
    prim_group = geo.createPrimGroup("first_half")
    prim_group.add(prims[: len(prims) // 2])
    return geo


def large():
    """Enough data that the first Blosc chunk ends inside the attribute section."""
    geo = hou.Geometry()
    points = geo.createPoints([(float(i), float(i % 97), 0.0) for i in range(400_000)])
    geo.createPolygons([(points[i], points[i + 1], points[i + 2]) for i in range(0, 3000, 3)])
    for name, default in (("v", (0.0, 0.0, 0.0)), ("Cd", (1.0, 1.0, 1.0)), ("pscale", 1.0)):
        geo.addAttrib(hou.attribType.Point, name, default)
    geo.setPointFloatAttribValues("pscale", [float(i % 13) for i in range(len(points))])
    geo.addAttrib(hou.attribType.Point, "late_attr", 0)
    return geo


def _attribs(attribs):
    return sorted(
        ({"name": a.name(), "size": a.size(), "kind": _KIND[a.dataType()]} for a in attribs),
        key=lambda a: a["name"],
    )


def _expected(geo):
    prim_paths = []
    if geo.findPrimAttrib("path") is not None:
        prim_paths = list(dict.fromkeys(geo.primStringAttribValues("path")))
    return {
        "npoints": len(geo.points()),
        "nprims": len(geo.prims()),
        "nvertices": geo.intrinsicValue("vertexcount"),
        "prim_paths": prim_paths,
        "attributes": {
            "point": _attribs(geo.pointAttribs()),
            "prim": _attribs(geo.primAttribs()),
            "vertex": _attribs(geo.vertexAttribs()),
            "detail": _attribs(geo.globalAttribs()),
        },
        "houdini_version": hou.applicationVersionString(),
    }


def main():
    os.makedirs(OUT, exist_ok=True)
    for case in (many_attribs, long_paths, all_classes, large):
        geo = case()
        path = os.path.join(OUT, f"{case.__name__}.bgeo.sc")
        geo.saveToFile(path)
        # Read back from disk so the expectation describes the file, not the
        # in-memory geometry that produced it.
        written = hou.Geometry()
        written.loadFromFile(path)
        with open(os.path.join(OUT, f"{case.__name__}.expected.json"), "w", encoding="utf-8") as fh:
            json.dump(_expected(written), fh, indent=1)
            fh.write("\n")
        print(f"{case.__name__}: {os.path.getsize(path)} bytes")


main()
