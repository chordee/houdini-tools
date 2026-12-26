"""
bgeo_clips.py — Stitch per-frame .bgeo.sc caches into a USD Value Clips stage.

Each clip asset path in the output USD points directly to a .bgeo.sc file.
A Houdini environment (or any DCC with a bgeo USD file format plugin) is
required to load the geometry at render / viewport time.

USD structure is derived from bgeo detail attributes embedded in the files:
  usdconfigpathprefix   → primpath on the output stage
  usdconfigsampleframe  → scene frame number for each file
"""

import math
import os
import posixpath
import re
import struct
from collections import Counter
from collections.abc import Iterator
from itertools import count
from typing import NamedTuple

from pxr import Sdf, Usd, UsdGeom, Vt

from bgeo_reader import BgeoAttrib, ParseError, read_bgeo_clip_metadata
from blosc_io import BgeoStream, BloscDecompressError
from usd_clips import (
    FRAME_TOKEN_RE,
    anchor_to_output,
    check_frame_template,
    release_clip_outputs,
    reserve_clip_outputs,
    resolve_filepath,
)

# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

class BgeoClipsError(Exception):
    pass


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _read_meta(path: str, with_parts: bool = True) -> dict:
    """Read the clip configuration from a single .bgeo.sc file."""
    try:
        with BgeoStream(path) as data:
            return read_bgeo_clip_metadata(data, with_parts)
    except (OSError, BloscDecompressError, ParseError, struct.error) as e:
        raise BgeoClipsError(f"could not read {path}: {e}") from e


_NO_SAMPLE_FRAME = "no string detail attribute usdconfigsampleframe"
_NOT_A_FRAME = "usdconfigsampleframe is not a whole frame number"
_SAMPLE_FRAME_FIX = (
    "Houdini's bgeo USD plugin writes time samples only for a cache with a string "
    "detail attribute of that name, and Value Clips read nothing else. Enable "
    "Sample Frame ($F) on a USD Configure SOP and write the caches again."
)


def _template_filename_pattern(filepath_template: str) -> re.Pattern:
    """Build a filename regex for the supported frame-token formats."""
    filename = os.path.basename(filepath_template)
    parts = []
    position = 0
    for match in FRAME_TOKEN_RE.finditer(filename):
        parts.append(re.escape(filename[position:match.start()]))
        parts.append(r"-?\d+")
        position = match.end()
    parts.append(re.escape(filename[position:]))
    return re.compile("^" + "".join(parts) + "$", re.IGNORECASE)


def _scan_template(filepath_template: str, output_path: str) -> str:
    """The template to scan, placed where USD would resolve its files from.

    "./" and "../" templates are output-relative. A bare relative template is
    a search path: USD looks beside the output first, then in the working
    directory. Which of those holds the cache is decided by matching files,
    not by the directory existing, since the output directory always exists
    once the outputs are reserved. Resolver search paths are not scanned.
    """
    if os.path.isabs(filepath_template):
        return filepath_template
    beside = os.path.join(os.path.dirname(os.path.abspath(output_path)), filepath_template)
    if filepath_template.startswith(("./", "../")):
        return beside
    pattern = _template_filename_pattern(filepath_template)
    for candidate in (beside, os.path.abspath(filepath_template)):
        directory = os.path.dirname(candidate)
        if os.path.isdir(directory) and any(pattern.match(n) for n in os.listdir(directory)):
            return candidate
    return beside


def _scan_directory(filepath_template: str) -> tuple[dict[int, str], list[dict]]:
    """
    Scan the directory implied by filepath_template for all .bgeo.sc files and
    read their usdconfigsampleframe.

    Returns ({frame: path}, unusable), where unusable lists the files that match
    the template but cannot be placed on the timeline, as {path, reason}.
    """
    directory = os.path.dirname(os.path.abspath(filepath_template))
    if not os.path.isdir(directory):
        raise BgeoClipsError(f"directory not found: {directory}")

    filename_pattern = _template_filename_pattern(filepath_template)
    frame_map: dict[int, str] = {}
    bgeo_count = 0
    matched_count = 0
    unreadable_count = 0
    unusable: list[dict] = []
    for fname in sorted(os.listdir(directory)):
        if not fname.lower().endswith(".bgeo.sc"):
            continue
        bgeo_count += 1
        if not filename_pattern.match(fname):
            continue
        matched_count += 1
        fpath = os.path.join(directory, fname)
        try:
            meta = _read_meta(fpath, with_parts=False)
        except Exception as e:
            unusable.append({"path": fpath, "reason": str(e)})
            unreadable_count += 1
            continue

        sample_frame = meta["sample_frame"]
        if sample_frame is None:
            text = meta["sample_frame_text"]
            unusable.append({"path": fpath, "reason": (
                _NO_SAMPLE_FRAME if text is None
                else f"{_NOT_A_FRAME}: {text!r}"
            )})
            continue
        if sample_frame in frame_map:
            raise BgeoClipsError(
                f"duplicate usdconfigsampleframe {sample_frame}: "
                f"{frame_map[sample_frame]} and {fpath}"
            )
        frame_map[sample_frame] = fpath

    if not frame_map:
        # Each cause needs a different fix, so each one says which it is.
        if bgeo_count == 0:
            raise BgeoClipsError(f"no .bgeo.sc files in: {directory}")
        if matched_count == 0:
            raise BgeoClipsError(
                f"{bgeo_count} .bgeo.sc file(s) in {directory}, but none match the "
                f"template: {os.path.basename(filepath_template)}"
            )
        if unreadable_count == matched_count:
            raise BgeoClipsError(
                f"all {matched_count} file(s) matching the template in {directory} "
                f"are unreadable (first: {unusable[0]['reason']})"
            )
        message = f"none of the {matched_count} file(s) matching the template in {directory} can be placed by frame."
        if missing := [u["path"] for u in unusable if u["reason"] == _NO_SAMPLE_FRAME]:
            message += f" {len(missing)} with {_NO_SAMPLE_FRAME} (first: {missing[0]}): {_SAMPLE_FRAME_FIX}"
        if misnumbered := [u for u in unusable if u["reason"].startswith(_NOT_A_FRAME)]:
            message += (
                f" {len(misnumbered)} where {misnumbered[0]['reason']} (first: {misnumbered[0]['path']}): "
                f"Pass a frame_range that covers only these, to take the frame numbers from the file names."
            )
        if unreadable_count:
            message += f" {unreadable_count} could not be read."
        raise BgeoClipsError(message)
    return frame_map, unusable


def _without_samples(paths: list[str]) -> list[dict]:
    """The files among paths that give the clips no values, as {path, reason}.

    A usdconfigsampleframe that is not a frame number is fine here. Houdini
    still gives such a cache one sample, at 0, and a clip holds it for its frame.
    """
    unusable = []
    for path in paths:
        try:
            if _read_meta(path, with_parts=False)["sample_frame_text"] is None:
                unusable.append({"path": path, "reason": _NO_SAMPLE_FRAME})
        except BgeoClipsError as e:
            unusable.append({"path": path, "reason": str(e)})
    return unusable


# ---------------------------------------------------------------------------
# USD type helpers
# ---------------------------------------------------------------------------

# The tables below reproduce what Houdini's bgeo USD file format plugin does with
# a SOP attribute. Clips supply values only to attributes whose name matches, so a
# name that differs here silently drops the animation. tests/fixtures/bjson_oracle
# records the plugin's own output for comparison.

class _UsdAttrib(NamedTuple):
    name: str
    type: Sdf.ValueTypeName
    interpolation: str
    element_size: int = 1


# Attribute class → interpolation, in the order the plugin prefers them when one
# name exists on several.
_SCOPES = {
    "vertex": UsdGeom.Tokens.faceVarying,
    "point":  UsdGeom.Tokens.vertex,
    "prim":   UsdGeom.Tokens.uniform,
    "detail": UsdGeom.Tokens.constant,
}

# Houdini attribute → (USD attribute, value type), whatever its storage.
_RENAMED = {
    "P":     ("points",                  "point3f"),
    "N":     ("normals",                 "normal3f"),
    "v":     ("velocities",              "vector3f"),
    "accel": ("accelerations",           "vector3f"),
    "Cd":    ("primvars:displayColor",   "color3f"),
    "Alpha": ("primvars:displayOpacity", "float"),
    "uv":    ("primvars:st",             "texCoord2f"),
    "displayColor": ("primvars:displayColor", "color3f"),
}
# With the first of a pair in the cache, the plugin does not export the second.
_OVERRIDES = {"displayColor": "Cd", "displayOpacity": "Alpha"}
# Only the first of these a cache has becomes the widths of a Points prim.
_WIDTH_ATTRIBS = ("widths", "width", "pscale")


def _renamed_attribs(names: set[str], on_points: bool) -> dict[str, tuple[str, str]]:
    renamed = dict(_RENAMED)
    if "st" in names:
        del renamed["uv"]
    if on_points:
        renamed["id"] = ("ids", "int64")
        for name in _WIDTH_ATTRIBS:
            if name in names:
                renamed[name] = ("widths", "float")
                break
    return renamed


# (type info, tuple size) → role type, completed by the precision suffix.
_ROLE_TYPES: dict[tuple[str | None, int], str] = {
    ("point", 3):        "point3",
    ("hpoint", 4):       "point3",
    ("vector", 3):       "vector3",
    ("normal", 3):       "normal3",
    ("color", 3):        "color3",
    ("color", 4):        "color4",
    ("quaternion", 4):   "quat",
    ("texturecoord", 2): "texCoord2",
    ("texturecoord", 3): "texCoord3",
}
_FLOAT_STORAGE = {"fpreal16": ("half", "h"), "fpreal32": ("float", "f"), "fpreal64": ("double", "d")}
_MATRIX_TYPES = {9: "matrix3d", 16: "matrix4d"}


def _value_type_name(attrib: BgeoAttrib) -> tuple[str, int]:
    """The scalar USD type of one element, and how many make up a value."""
    if attrib.storage == "string":
        return "string", attrib.size
    is_float = attrib.storage in _FLOAT_STORAGE
    base, suffix = _FLOAT_STORAGE.get(attrib.storage, ("int64" if attrib.storage == "int64" else "int", ""))
    if attrib.kind == "arraydata" or base == "int64":
        return base, attrib.size
    if is_float and (attrib.role, attrib.size) in _ROLE_TYPES:
        return _ROLE_TYPES[attrib.role, attrib.size] + suffix, 1
    if base in ("float", "double") and attrib.size in _MATRIX_TYPES:
        return _MATRIX_TYPES[attrib.size], 1
    if attrib.size in (2, 3, 4):
        return f"{base}{attrib.size}", 1
    return base, attrib.size


def _usd_attribs(meta: dict, on_points: bool) -> Iterator[_UsdAttrib]:
    """The USD attributes the bgeo plugin exposes for a cache's attributes."""
    names = {a.name for scope in _SCOPES for a in meta[f"{scope}_attribs"]}
    renames = _renamed_attribs(names, on_points)
    seen = {overridden for name, overridden in _OVERRIDES.items() if name in names}
    for scope, interpolation in _SCOPES.items():
        for attrib in meta[f"{scope}_attribs"]:
            # usd* attributes configure the plugin; dictionaries are not exported.
            if attrib.name in seen or attrib.name.startswith("usd") or attrib.kind == "dict":
                continue
            seen.add(attrib.name)

            renamed = renames.get(attrib.name)
            if renamed and not (scope == "detail" and attrib.name == "uv"):
                name, type_name = renamed
                yield _UsdAttrib(name, _array_type(type_name), interpolation)
                continue

            name = f"primvars:{attrib.name}"
            type_name, element_size = _value_type_name(attrib)
            if attrib.kind in ("arraydata", "stringarray"):
                yield _UsdAttrib(name, _array_type(type_name), UsdGeom.Tokens.constant, element_size)
                yield _UsdAttrib(f"{name}:lengths", _array_type("int"), interpolation)
            elif scope == "detail":
                yield _UsdAttrib(name, Sdf.ValueTypeNames.Find(type_name), interpolation)
                continue
            else:
                yield _UsdAttrib(name, _array_type(type_name), interpolation, element_size)
            if attrib.storage == "string":
                # Strings are written once each and indexed. Without the
                # indices the primvar reads as its table of unique values.
                yield _UsdAttrib(f"{name}:indices", _array_type("int"), "")


def _array_type(type_name: str) -> Sdf.ValueTypeName:
    return Sdf.ValueTypeNames.Find(f"{type_name}[]")


# ---------------------------------------------------------------------------
# Output layer writer
# ---------------------------------------------------------------------------

def _write_clips_layer(
    output_path: str,
    start_tc: int,
    end_tc: int,
    fps: float,
    topology_rel: str | None,
    manifest_rel: str | None,
    clip_set: str,
    primpath: str,
    asset_paths: list[str],
    scene_frames: list[int],
    file_frames: list[int],
    primpath_is_geometry: bool,
) -> None:
    """Write the Value Clips stage through Sdf, in the format output_path names.

    Authoring the clips metadata on a layer never opens the clip assets, so
    .bgeo.sc paths are fine here; it is composing a stage over them that needs
    the bgeo file format plugin. Going through Sdf rather than writing text
    gives .usdc output a real crate file and escapes asset paths that contain
    '@'.

    The clips sit on the primpath prim with primPath equal to it, so stage and
    clip namespaces coincide at every depth. Authoring them on the top-level
    prim instead maps /Top/x in the stage to <primpath>/x in the clip, which is
    only right when primpath is itself top-level.
    """
    layer = Sdf.Layer.CreateAnonymous(os.path.splitext(output_path)[1] or ".usd")
    layer.startTimeCode = start_tc
    layer.endTimeCode = end_tc
    layer.timeCodesPerSecond = fps
    layer.framesPerSecond = fps
    if topology_rel:
        layer.subLayerPaths.append(topology_rel)

    path = Sdf.Path(primpath)
    for prefix in path.GetPrefixes():
        spec = Sdf.CreatePrimInLayer(layer, prefix)
        spec.specifier = Sdf.SpecifierDef
        # A type here would win over the one the topology gives a geometry prim.
        if prefix != path or not primpath_is_geometry:
            spec.typeName = "Xform"
    layer.defaultPrim = path.GetPrefixes()[0].name

    clips: dict = {
        "assetPaths": Sdf.AssetPathArray([Sdf.AssetPath(p.replace("\\", "/")) for p in asset_paths]),
        "primPath": primpath,
        "active": Vt.Vec2dArray([(float(s), float(i)) for i, s in enumerate(scene_frames)]),
        "times": Vt.Vec2dArray([(float(s), float(f)) for s, f in zip(scene_frames, file_frames)]),
    }
    if manifest_rel:
        clips["manifestAssetPath"] = Sdf.AssetPath(manifest_rel)
    layer.GetPrimAtPath(path).SetInfo("clips", {clip_set: clips})

    if not layer.Export(output_path):
        raise BgeoClipsError(f"failed to write output layer: {output_path}")


# ---------------------------------------------------------------------------
# Topology / manifest generation
# ---------------------------------------------------------------------------

# Primitive types the plugin turns into a Mesh. "Poly" is what older versions
# wrote for "Polygon".
_MESH_PRIM_TYPES = ("Polygon", "Poly", "PolySoup")

# What the plugin calls elements without a name, when not the type in lower case.
_DEFAULT_NAMES = {
    "Point": "points", "Polygon": "mesh", "Poly": "mesh", "PolySoup": "mesh",
    "PolygonCurve": "curve", "BezierCurve": "curve", "NURBCurve": "curve", "Tetrahedron": "tetmesh",
    "Tube": "mesh", "Circle": "mesh",
}
_VOLUME_PRIM_TYPES = ("Volume", "VDB")


def _unsupported_prim_types(meta: dict, probe_path: str) -> list[str]:
    """Primitive types in the probe that the generated layers do not cover.

    Raises when nothing in it is covered: the prims declared for such a cache
    would match nothing in the clips.
    """
    if meta["npoints"] == 0:
        raise BgeoClipsError(
            f"the probe file has no geometry to describe: {probe_path}. "
            f"Pass probe_frame for a frame that has some."
        )
    if meta["nprims"] == 0:
        return []
    unsupported = [t for t in meta["prim_types"] if t not in _MESH_PRIM_TYPES]
    if len(unsupported) == len(meta["prim_types"]):
        raise BgeoClipsError(
            f"cannot generate topology for {probe_path}: it holds {unsupported}, and only "
            f"polygon meshes and points without primitives are supported"
        )
    if meta["nvertices"] < meta["npoints"]:
        # A vertex uses one point, so some points are certainly loose. Telling
        # whether any are in the other case would take reading the topology.
        unsupported.append("loose points")
    return unsupported


def _geometry_paths(meta: dict) -> dict[str, str]:
    """The prims the plugin splits a cache into, as {path: primitive type}.

    Elements with one name and type make up one prim, and names are compared as
    stored: "a-b" and "a_b" stay apart although both become a_b.

    Quadrics and packed primitives make a prim each but count as one here, and
    loose points beside primitives are not seen. Either can only matter to the
    numbers of polygons that share a path with them.
    """
    prefix = _path_prefix(meta)
    groups: dict[tuple[str, bool], list[str]] = {}
    for name, kind in meta["parts"]:
        is_volume = kind in _VOLUME_PRIM_TYPES
        # A volume goes under a Volume prim of its own unless its name is absolute.
        if not is_volume or name.startswith("/"):
            groups.setdefault((name, is_volume), []).append(kind)

    wanted: list[tuple[str, str]] = []
    unnamed: Counter[str] = Counter()
    for (name, _), kinds in groups.items():
        # Polygons come first and polygon soups next, whatever the file order.
        for kind in sorted(kinds, key=lambda k: (k not in _MESH_PRIM_TYPES, k == "PolySoup")):
            if name:
                absolute = posixpath.normpath(posixpath.join(prefix, name))
                path = "".join(f"/{_identifier(n)}" for n in absolute.split("/") if n)
            else:
                default = _DEFAULT_NAMES.get(kind, kind.lower())
                path = posixpath.join(prefix, f"{default}_{unnamed[default]}")
                unnamed[default] += 1
            if path:  # The plugin drops what a name of "/" would put on the root.
                wanted.append((path, kind))
    return dict(zip(_number_duplicates([path for path, _ in wanted]), [kind for _, kind in wanted]))


def _identifier(name: str) -> str:
    """name with "_" for what USD does not allow. Unlike Tf.MakeValidIdentifier
    this keeps letters outside ASCII, as the plugin does."""
    return "".join(c if f"{'_' if i else ''}{c}".isidentifier() else "_" for i, c in enumerate(name))


def _number_duplicates(paths: list[str]) -> list[str]:
    """Rename paths that occur more than once the way the plugin does.

    The second "a" makes the first a_0 and becomes a_1, unless those are taken:
    the first then moves on to the next free number, while the second counts as
    a duplicate of what has that name and turns into a_1_1.

    The name the first moves to is not reserved, so a later "a_0" repeats it.
    The plugin writes both to one prim as well, and only the later one is left.
    """
    result = list(paths)
    owners: dict[str, int] = {}
    numbers: dict[str, int] = {}
    for i, path in enumerate(paths):
        while path in owners:
            if path not in numbers:
                numbers[path] = next(n for n in count() if f"{path}_{n}" not in owners)
                result[owners[path]] = f"{path}_{numbers[path]}"
            numbers[path] += 1
            path = f"{path}_{numbers[path]}"
        owners[path] = i
        result[i] = path
    return result


def _path_prefix(meta: dict) -> str:
    """The prim the plugin puts relative paths under: the root when
    usdconfigpathprefix is not a valid prim path, as with a trailing slash."""
    if meta["path_prefix"] is None:
        return "/Geometry"
    prefix = "/" + meta["path_prefix"].removeprefix("/")
    return prefix if Sdf.Path.IsValidPathString(prefix) else "/"


def _write_geometry_layer(layer_path: str, meta: dict, primpath: str, is_manifest: bool) -> None:
    """
    Declare the prims and attributes the clips carry, without any values.

    The topology layer is sublayered by the output, so the prims exist there
    and attribute metadata such as interpolation takes part in composition.
    The manifest tells USD which attributes to look for in the clips; one it
    does not list is never read.
    """
    on_points = meta["nprims"] == 0
    attribs = list(_usd_attribs(meta, on_points))

    stage = Usd.Stage.CreateNew(layer_path)
    for path, kind in _geometry_paths(meta).items():
        if not on_points and kind not in _MESH_PRIM_TYPES:
            continue
        prim = stage.DefinePrim(path, "Points" if on_points else "Mesh")
        primvars = UsdGeom.PrimvarsAPI(prim)
        for attrib in attribs:
            if attrib.name.startswith("primvars:") and attrib.interpolation:
                primvar = primvars.CreatePrimvar(
                    attrib.name.removeprefix("primvars:"), attrib.type, attrib.interpolation
                )
                if attrib.element_size > 1:
                    primvar.SetElementSize(attrib.element_size)
                continue
            attr = prim.CreateAttribute(attrib.name, attrib.type, custom=False)
            # vertex is what USD assumes for the schema attributes.
            if attrib.interpolation not in ("", UsdGeom.Tokens.vertex):
                attr.SetMetadata("interpolation", attrib.interpolation)

        if is_manifest:
            prim.CreateAttribute("extent", Sdf.ValueTypeNames.Float3Array, custom=False)
            if not on_points:
                for name in ("faceVertexCounts", "faceVertexIndices"):
                    prim.CreateAttribute(name, Sdf.ValueTypeNames.IntArray, custom=False)
        elif not on_points:
            # The plugin writes these as defaults, which clips do not carry.
            mesh = UsdGeom.Mesh(prim)
            mesh.CreateOrientationAttr(UsdGeom.Tokens.leftHanded)
            mesh.CreateSubdivisionSchemeAttr(UsdGeom.Tokens.none)

    stage.GetRootLayer().defaultPrim = Sdf.Path(primpath).GetPrefixes()[0].name
    stage.GetRootLayer().Save()


# ---------------------------------------------------------------------------
# Main stitcher
# ---------------------------------------------------------------------------

def stitch_bgeo_clips(
    filepath_template: str,
    output_path: str,
    frame_range: tuple[int, int] | None = None,
    primpath: str | None = None,
    scene_range: tuple[int, int] | None = None,
    loop: bool = False,
    clip_set: str = "default",
    strict: bool = False,
    gen_topology: bool = True,
    gen_manifest: bool = True,
    probe_frame: int | None = None,
    probe_file: str | None = None,
    fps: float = 24.0,
) -> dict:
    """
    Stitch per-frame .bgeo.sc files into a USD Value Clips stage.

    The clip asset paths in the output USD point directly to the .bgeo.sc files.
    Requires Houdini (or a bgeo USD plugin) to load geometry at runtime.

    Auto-detects primpath (from usdconfigpathprefix) and frame_range
    (from usdconfigsampleframe) when those arguments are omitted.

    Raises:
        FileNotFoundError   — probe file does not exist
        BgeoClipsError      — invalid arguments or USD operation failed
    """
    if not math.isfinite(fps) or fps <= 0:
        raise BgeoClipsError(f"fps must be a finite positive number, got: {fps!r}")
    # Clip set names are dictionary keys in the clips metadata; keep them identifiers.
    if not Sdf.Path.IsValidIdentifier(clip_set):
        raise BgeoClipsError(
            f"clip_set must be a valid USD identifier (letters, digits, "
            f"underscores; cannot start with a digit), got: {clip_set!r}"
        )

    out_dir, topology_path, manifest_path, reserved = reserve_clip_outputs(
        output_path, gen_topology, gen_manifest, BgeoClipsError
    )

    try:

        # --- 1. Build frame map {scene_frame: bgeo_path} ---
        auto_detected_frame_range = frame_range is None
        frame_map: dict[int, str] = {}
        unusable: list[dict] = []
        if frame_range is None:
            # _scan_directory raises with a cause-specific message when it finds
            # nothing, so frame_map is non-empty here.
            frame_map, unusable = _scan_directory(_scan_template(filepath_template, output_path))
            sorted_frames = sorted(frame_map.keys())
            frame_range = (sorted_frames[0], sorted_frames[-1])
            filepaths = [frame_map[f] for f in sorted_frames]
            file_frames = sorted_frames
            print(f"[INFO] Auto-detected {len(file_frames)} frame(s): "
                  f"{frame_range[0]}–{frame_range[1]}")
        else:
            if frame_range[0] > frame_range[1]:
                raise BgeoClipsError(
                    f"invalid frame_range: start ({frame_range[0]}) > end ({frame_range[1]})"
                )
            all_frames = list(range(frame_range[0], frame_range[1] + 1))
            check_frame_template(filepath_template, all_frames, BgeoClipsError)
            filepaths = [resolve_filepath(filepath_template, f) for f in all_frames]
            file_frames = all_frames

        if not file_frames:
            raise BgeoClipsError("no frames resolved from frame_range")

        # --- 2. Validate files ---
        # Paths are written as given; they are checked where USD will resolve
        # them from the output layer.
        located = [anchor_to_output(p, output_path) for p in filepaths]
        missing = [p for p in located if not os.path.exists(p)]
        if missing:
            msg = f"[WARNING] {len(missing)} file(s) missing"
            if strict:
                raise BgeoClipsError(f"strict mode: {msg}")
            print(msg)
        if not auto_detected_frame_range:
            unusable = _without_samples([p for p in located if p not in missing])
        if unusable and strict:
            raise BgeoClipsError(
                f"strict mode: {len(unusable)} file(s) matching the template cannot be "
                f"used (first: {unusable[0]['path']}: {unusable[0]['reason']})"
            )

        # --- 3. Determine probe path ---
        if probe_file is not None:
            if not os.path.exists(probe_file):
                raise FileNotFoundError(f"probe file not found: {probe_file}")
            probe_path = probe_file
            print(f"[INFO] Probe file (explicit): {probe_path}")
        elif probe_frame is not None:
            if auto_detected_frame_range:
                # Scanned frames are sample frames, which need not match the
                # number in the filename; the scan already knows the file.
                if probe_frame not in frame_map:
                    raise BgeoClipsError(
                        f"probe_frame {probe_frame} is not among the scanned sample "
                        f"frames {sorted(frame_map)[0]}–{sorted(frame_map)[-1]}"
                    )
                probe_path = frame_map[probe_frame]
            else:
                probe_path = anchor_to_output(resolve_filepath(filepath_template, probe_frame), output_path)
            if not os.path.exists(probe_path):
                raise FileNotFoundError(f"probe frame file not found: {probe_path}")
            print(f"[INFO] Probe frame: {probe_frame}  ({probe_path})")
        else:
            probe_path = anchor_to_output(filepaths[0], output_path)
            print(f"[INFO] Probe frame: {file_frames[0]} (default — first frame)")

        # --- 4. Auto-detect primpath ---
        probe_meta = _read_meta(probe_path)
        if not auto_detected_frame_range and probe_meta["sample_frame_text"] is None:
            raise BgeoClipsError(
                f"{_NO_SAMPLE_FRAME} in {probe_path}. "
                f"{_SAMPLE_FRAME_FIX}"
            )
        geometry_paths = _geometry_paths(probe_meta)
        if primpath is None:
            primpath = _path_prefix(probe_meta)
            if primpath == "/":
                raise BgeoClipsError(
                    f"usdconfigpathprefix {probe_meta['path_prefix']!r} in {probe_path} is not a prim "
                    f"path, so Houdini puts the prims at the root: {list(geometry_paths)}. "
                    f"Set it to one such as '/Geometry', or pass a primpath that contains them."
                )
            print(f"[INFO] Auto-detected primpath: {primpath}")

        if not (Sdf.Path(primpath).IsAbsolutePath() and Sdf.Path(primpath).IsPrimPath()):
            raise BgeoClipsError(
                f"primpath must be an absolute USD prim path (e.g. '/Geometry'), got: {primpath!r}"
            )

        # --- 4b. Cross-check: every prim in the clips must be a descendant of
        # primpath. The plugin places an absolute 'path' value as it is, outside
        # usdconfigpathprefix too, and clip samples would not reach it there.
        # Surface this loudly instead of producing a broken output. Primitives
        # that are not stitched only matter when the cache has nothing else.
        stitched = [p for p, kind in geometry_paths.items() if kind in ("Point", *_MESH_PRIM_TYPES)]
        misplaced = [
            path for path in stitched or geometry_paths
            if not Sdf.Path(path).HasPrefix(Sdf.Path(primpath))
        ]
        if misplaced:
            raise BgeoClipsError(
                f"Houdini reads {misplaced} from {probe_path}, which are not descendants of "
                f"primpath '{primpath}', so clip samples would not reach them. Pass a "
                f"primpath that contains them all, or make the 'path' attribute and "
                f"usdconfigpathprefix agree."
            )

        # --- 5. Scene range and loop ---
        default_scene_range = scene_range is None
        if scene_range is None:
            scene_range = frame_range

        if scene_range[0] > scene_range[1]:
            raise BgeoClipsError(
                f"invalid scene_range: start ({scene_range[0]}) > end ({scene_range[1]})"
            )

        auto_scene_from_files = auto_detected_frame_range and default_scene_range
        _MAX_SCENE_FRAMES = 100_000
        if (
            loop
            and not auto_scene_from_files
            and len(file_frames) < (scene_range[1] - scene_range[0] + 1)
        ):
            scene_len = scene_range[1] - scene_range[0] + 1
            if scene_len > _MAX_SCENE_FRAMES:
                raise BgeoClipsError(
                    f"scene_range spans {scene_len} frames, exceeds limit of {_MAX_SCENE_FRAMES}"
                )
            mul = scene_len // len(file_frames) + 1
            file_frames = (file_frames * mul)

        if auto_scene_from_files:
            scene_frames = list(file_frames)
        else:
            scene_frames = list(range(scene_range[0], scene_range[1] + 1))
        paired = list(zip(scene_frames, file_frames))
        scene_frames = [p[0] for p in paired]
        file_frames  = [p[1] for p in paired]
        # Rebuild filepaths to match the (possibly looped) file_frames. When the
        # range was auto-detected, the scanned paths are authoritative: a sample
        # frame need not equal the frame number in the filename, so re-resolving
        # the template here would point at the wrong file, or at none at all.
        if auto_detected_frame_range:
            filepaths = [frame_map[f] for f in file_frames]
        else:
            filepaths = [resolve_filepath(filepath_template, f) for f in file_frames]

        print(f"[INFO] Scene frames: {scene_frames[0]}–{scene_frames[-1]}  ({len(scene_frames)} frames)")

        # --- 7. Generate topology and manifest ---
        unsupported: list[str] = []
        if gen_topology or gen_manifest:
            unsupported = _unsupported_prim_types(probe_meta, probe_path)
        if gen_topology:
            _write_geometry_layer(topology_path, probe_meta, primpath, is_manifest=False)
            print(f"[INFO] Topology written → {topology_path}")
        if gen_manifest:
            _write_geometry_layer(manifest_path, probe_meta, primpath, is_manifest=True)
            print(f"[INFO] Manifest written → {manifest_path}")

        # bgeo.sc has no FPS metadata, so the caller must provide it (default 24).
        print(f"[INFO] FPS: {fps}")

        # --- 9. Write the output layer ---
        _write_clips_layer(
            output_path=output_path,
            start_tc=scene_frames[0],
            end_tc=scene_frames[-1],
            fps=fps,
            topology_rel=(
                os.path.relpath(topology_path, out_dir).replace("\\", "/")
                if gen_topology else None
            ),
            manifest_rel=(
                os.path.relpath(manifest_path, out_dir).replace("\\", "/")
                if gen_manifest else None
            ),
            clip_set=clip_set,
            primpath=primpath,
            asset_paths=filepaths,
            scene_frames=scene_frames,
            file_frames=file_frames,
            primpath_is_geometry=primpath in geometry_paths,
        )
        print(f"[INFO] Output written → {output_path}")

        return {
            "status": "ok",
            "output_path": output_path,
            "topology_path": topology_path if gen_topology else None,
            "manifest_path": manifest_path if gen_manifest else None,
            "clip_set": clip_set,
            "primpath": primpath,
            "fps": fps,
            "frame_range": list(frame_range),
            "scene_range": list(scene_range),
            "frame_count": len(scene_frames),
            "missing_files": missing,
            "unusable_files": unusable,
            "unsupported_geometry": unsupported,
            "unsupported_options": probe_meta["other_options"],
        }
    except BaseException:
        release_clip_outputs(reserved)
        raise
