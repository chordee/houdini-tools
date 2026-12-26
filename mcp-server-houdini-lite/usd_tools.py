"""
usd_tools.py — USD file inspection and authoring utilities

Read-only functions for inspecting USD files without loading geometry:
  read_layer_metadata       — full layer metadata (custom, time, units, vars)
  read_layer_hierarchy      — prim hierarchy from a single layer (no composition)
  read_composed_hierarchy   — full composed hierarchy (refs/sublayers resolved,
                               payloads deferred)
  read_composition_arcs     — direct sublayers, references, and payloads declared
                               in a single layer (no composition)
  read_cameras              — all Camera prims with lens/projection attributes
  read_prim_attributes      — attribute names/types/time-sample info on a prim
  read_attribute_value      — value of a single named attribute on a prim
  read_render_settings      — RenderSettings / RenderProduct prims and what a
                               render driven by each would actually use
  read_layer_dependencies   — every layer the scene needs, walked transitively
  read_asset_paths          — every asset-valued attribute on a composed stage
                               (textures, light HDRIs, VDB caches), with the
                               absolute path each one resolves to

Write functions:
  write_layer_metadata           — partial update of layer metadata fields
  create_expressions_layer       — create a new USD layer containing only
                                    expressionVariables
  add_sublayers                  — prepend or append sublayer asset paths
  insert_sublayers               — insert sublayer asset paths at an explicit index
  remove_sublayers               — remove sublayer asset paths by exact string
"""

import contextlib
import os
import re
from collections import deque
from collections.abc import Collection
from pathlib import Path

from pxr import Ar, Gf, Sdf, Tf, Usd, UsdLux, UsdRender, UsdShade, UsdUtils, UsdVol, Vt

from usd_clips import rebase_asset_path

# Collect all Gf quaternion types (Quath was added in later USD versions)
_GF_QUAT_TYPES = tuple(
    t for t in (getattr(Gf, n, None) for n in ("Quatf", "Quatd", "Quath"))
    if t is not None
)

# Specifier token → human-readable string
_SPECIFIER_NAMES = {
    Sdf.SpecifierDef:   "def",
    Sdf.SpecifierOver:  "over",
    Sdf.SpecifierClass: "class",
}


class UsdOpenError(Exception):
    pass


# ---------------------------------------------------------------------------
# Public functions
# ---------------------------------------------------------------------------


# Layer metadata fields supported by read_layer_metadata / write_layer_metadata.
# Each entry maps a JSON key to ("kind", spec) where kind is one of:
#   "first_class" — uses HasXxx() / SetXxx() / ClearXxx() methods on Sdf.Layer
#   "generic"     — stored at the pseudo-root via GetField/SetField/EraseField
_LAYER_METADATA_SPEC = {
    "defaultPrim":         ("first_class", "DefaultPrim"),
    "startTimeCode":       ("first_class", "StartTimeCode"),
    "endTimeCode":         ("first_class", "EndTimeCode"),
    "framesPerSecond":     ("first_class", "FramesPerSecond"),
    "timeCodesPerSecond":  ("first_class", "TimeCodesPerSecond"),
    "customLayerData":     ("first_class", "CustomLayerData"),
    "expressionVariables": ("first_class", "ExpressionVariables"),
    "upAxis":              ("generic",     "upAxis"),
    "metersPerUnit":       ("generic",     "metersPerUnit"),
}


def _read_first_class(layer, suffix):
    if not getattr(layer, f"Has{suffix}")():
        return None
    attr_name = suffix[0].lower() + suffix[1:]
    value = getattr(layer, attr_name)
    if isinstance(value, dict):
        return _dictionary_to_json(value)
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)  # TfToken / Sdf.Path → str


def _read_generic(layer, field_name):
    spec = layer.pseudoRoot
    if not spec.HasInfo(field_name):
        return None
    return spec.GetInfo(field_name)


def read_layer_metadata(path: str) -> dict:
    """
    Read layer-level metadata from a single USD layer without composition.

    Returns a dict with keys:
        path            — input file path
        format          — file format id (e.g. "usda", "usdc", "usd")
        plus one key per supported metadata field (defaultPrim, startTimeCode,
        endTimeCode, framesPerSecond, timeCodesPerSecond, metersPerUnit, upAxis,
        customLayerData, expressionVariables). A field that has not been authored
        in the file reports value `None` (distinguishing "unauthored" from a
        legitimate authored zero / empty value).

    Raises:
        FileNotFoundError  — file does not exist
        UsdOpenError       — file could not be opened as a USD layer
    """
    _assert_exists(path)
    layer = _open_layer(path)

    result = {
        "path": path,
        "format": layer.GetFileFormat().formatId,
    }
    for key, (kind, spec) in _LAYER_METADATA_SPEC.items():
        if kind == "first_class":
            result[key] = _read_first_class(layer, spec)
        else:
            result[key] = _read_generic(layer, spec)
    return result


# Allowed leaf value types for expressionVariables (per OpenUSD docs).
# Bool must be checked before int (bool is a subclass of int in Python).
def _is_valid_expr_var_value(v):
    if isinstance(v, bool):
        return True
    if isinstance(v, int):
        return True
    if isinstance(v, str):
        return True
    if isinstance(v, list):
        if not v:
            return True  # empty list is fine
        first = v[0]
        if isinstance(first, bool):
            return all(isinstance(x, bool) for x in v)
        if isinstance(first, int):
            return all(isinstance(x, int) and not isinstance(x, bool) for x in v)
        if isinstance(first, str):
            return all(isinstance(x, str) for x in v)
        return False
    return False


def _validate_expression_variables(value):
    if not isinstance(value, dict):
        raise UsdOpenError(
            f"expressionVariables must be a dict, got {type(value).__name__}"
        )
    for k, v in value.items():
        if not isinstance(k, str):
            raise UsdOpenError(
                f"expressionVariables keys must be strings, got {type(k).__name__}"
            )
        if not _is_valid_expr_var_value(v):
            raise UsdOpenError(
                f"expressionVariables[{k!r}] has unsupported value/type "
                f"{v!r} ({type(v).__name__}); allowed: str, bool, int, "
                f"or homogeneous list of those"
            )


def _same_json(a, b) -> bool:
    """a == b, except that true is not 1."""
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(map(_same_json, a, b))
    return isinstance(a, bool) == isinstance(b, bool) and a == b


def _to_dictionary_value(value, where: str, current=None):
    """Convert a JSON value to one that USD can write inside a dictionary.

    current is what the layer has there now. When it reads as the same JSON it
    is kept, because JSON cannot tell a double3 from a list or an asset path
    from a string, and merging into a dictionary would change their types.

    A Python list assigned into a dictionary turns into a type that no file
    format can write: the save reports success and leaves a file that does not
    open again. Lists therefore become typed arrays, and what has no USD
    equivalent is refused before anything is written.
    """
    if isinstance(value, dict):
        current = current if isinstance(current, dict) else {}
        return {k: _to_dictionary_value(v, f"{where}[{k!r}]", current.get(k)) for k, v in value.items()}
    if current is not None and _same_json(_dictionary_to_json(current), value):
        return current
    if value is None:
        raise UsdOpenError(f"{where} is null, which a USD dictionary cannot hold; leave the key out")
    items = value if isinstance(value, list) else [value]
    if any(isinstance(v, int) and not -2**63 <= v < 2**63 for v in items):
        raise UsdOpenError(f"{where} does not fit a 64-bit integer: {value}")
    if not isinstance(value, list):
        return value

    kinds = {type(v) for v in value}
    if kinds <= {str}:
        return Vt.StringArray(value)
    if kinds == {bool}:
        return Vt.BoolArray(value)
    if kinds == {int}:
        return Vt.Int64Array(value)
    if kinds <= {int, float}:
        inexact = [v for v in value if float(v) != v and v == v]
        if inexact:
            raise UsdOpenError(
                f"{where} mixes integers and decimals, which USD stores as doubles, and "
                f"{inexact[0]} has too many digits for one; keep such integers in a list of their own"
            )
        return Vt.DoubleArray(value)
    raise UsdOpenError(
        f"{where} must be a list of strings, of booleans or of numbers, got: {value}"
    )


def _write_first_class(layer, suffix, value):
    if value is None:
        getattr(layer, f"Clear{suffix}")()
        return
    if suffix == "ExpressionVariables":
        _validate_expression_variables(value)
    elif suffix == "CustomLayerData":
        if not isinstance(value, dict):
            raise UsdOpenError(
                f"customLayerData must be a dict, got {type(value).__name__}"
            )
    attr_name = suffix[0].lower() + suffix[1:]
    if isinstance(value, dict):
        value = _to_dictionary_value(value, attr_name, getattr(layer, attr_name))
    setattr(layer, attr_name, value)


def _write_generic(layer, field_name, value):
    spec = layer.pseudoRoot
    if value is None:
        spec.ClearInfo(field_name)
    else:
        spec.SetInfo(field_name, value)


def write_layer_metadata(
    path: str,
    metadata: dict,
    output_path: str | None = None,
) -> dict:
    """
    Update layer-level metadata on a USD layer.

    Only fields present in `metadata` are touched. A field value of None means
    "clear back to unauthored". Dict-valued fields (customLayerData /
    expressionVariables) are fully replaced; to merge, read first and pass the
    merged result.

    If `output_path` is None, the file is saved in-place (mode = "in_place").
    If `output_path` is provided, the layer is exported to a new file (mode =
    "export") and the source file is not touched; `output_path` must not exist
    already.

    Returns a dict describing what was applied.

    Raises:
        FileNotFoundError — source file does not exist
        UsdOpenError      — file could not be opened, is read-only, has an
                            unknown field name, or fails value validation
    """
    if not isinstance(metadata, dict):
        raise UsdOpenError(
            f"metadata must be a dict, got {type(metadata).__name__}"
        )

    unknown = [k for k in metadata if k not in _LAYER_METADATA_SPEC]
    if unknown:
        raise UsdOpenError(
            f"unknown metadata field(s): {unknown}; "
            f"allowed: {sorted(_LAYER_METADATA_SPEC.keys())}"
        )

    source, target = _open_layer_for_write(path, output_path)

    applied = []
    try:
        for key, value in metadata.items():
            kind, spec = _LAYER_METADATA_SPEC[key]
            if kind == "first_class":
                _write_first_class(target, spec, value)
            else:
                _write_generic(target, spec, value)
            applied.append({
                "field":  key,
                "action": "clear" if value is None else "set",
                **({} if value is None else {"new": value}),
            })
    except Exception:
        if target is source:
            # Fields before the refused one are already set on USD's cached layer.
            source.Reload(force=True)
        raise

    return {
        "path":        path,
        **_save_or_export(source, target, path, output_path),
        "applied":     applied,
    }


def create_expressions_layer(
    output_path: str,
    expression_variables: dict,
) -> dict:
    """
    Create a new USD layer at output_path containing only the given
    expressionVariables metadata (no prims, no other layer metadata).

    The file format is inferred from output_path's extension (.usd / .usda /
    .usdc). output_path must not exist.

    Raises:
        UsdOpenError — output_path exists, expression_variables is empty or
                       contains unsupported value types, or layer creation
                       fails.
    """
    if not isinstance(expression_variables, dict) or not expression_variables:
        raise UsdOpenError(
            "expression_variables must be a non-empty dict"
        )
    _validate_expression_variables(expression_variables)

    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    # An exclusive create rather than an existence check: two concurrent calls
    # must not both pass the check and have the second truncate the first.
    try:
        os.close(os.open(out, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except FileExistsError:
        raise UsdOpenError(
            f"output_path already exists, refusing to overwrite: {output_path}"
        ) from None

    try:
        layer = Sdf.Layer.CreateNew(output_path)
        if layer is None:
            raise UsdOpenError(f"could not create USD layer: {output_path}")
        layer.expressionVariables = _to_dictionary_value(expression_variables, "expressionVariables")
        layer.Save()
    except BaseException:
        # A cleanup failure must not replace the error worth reporting.
        with contextlib.suppress(OSError):
            out.unlink(missing_ok=True)
        raise

    return {
        "status":               "ok",
        "output_path":          output_path,
        "expression_variables": dict(expression_variables),
    }


def read_layer_hierarchy(path: str, max_depth: int = 0, limit: int = 1000) -> dict:
    """
    Read the prim hierarchy from a single USD layer without composition.

    References, sublayers, and payloads are NOT resolved — only prims
    defined in this file are returned.

    Args:
        path       — absolute path to a USD file
        max_depth  — maximum hierarchy depth to include (0 = unlimited).
                     Depth 1 = root prims, depth 2 = their children, etc.
        limit      — cap on returned prims; total_prim_count reports the true total

    Returns a dict with keys:
        path             — input file path
        composed         — False
        prim_count       — number of prims returned
        total_prim_count — prims found within max_depth, before `limit`
        truncated        — whether `limit` cut the list short
        prims            — list of {path, type, specifier, depth}

    Raises:
        FileNotFoundError  — file does not exist
        UsdOpenError       — file could not be opened as a USD layer
    """
    _assert_exists(path)
    _validate_limit(limit)
    layer = _open_layer(path)

    prims = []

    def _visit(sdf_path: Sdf.Path) -> None:
        if not sdf_path.IsPrimPath():
            return
        depth = sdf_path.pathElementCount
        if max_depth > 0 and depth > max_depth:
            return
        spec = layer.GetPrimAtPath(sdf_path)
        prims.append({
            "path":      str(sdf_path),
            "type":      spec.typeName if spec else "",
            "specifier": _SPECIFIER_NAMES.get(spec.specifier, "unknown") if spec else "unknown",
            "depth":     depth,
        })

    layer.Traverse(layer.pseudoRoot.path, _visit)

    # Traverse visits children before parents; report parents first.
    prims.sort(key=lambda p: p["path"])
    return _capped_prims(path, False, prims, limit)


def _capped_prims(path: str, composed: bool, prims: list[dict], limit: int) -> dict:
    return {
        "path":             path,
        "composed":         composed,
        "prim_count":       min(len(prims), limit),
        "total_prim_count": len(prims),
        "truncated":        len(prims) > limit,
        "prims":            prims[:limit],
    }


def read_composed_hierarchy(path: str, max_depth: int = 0, limit: int = 1000) -> dict:
    """
    Read the full composed USD hierarchy with references and sublayers resolved.

    Payloads are NOT loaded (LoadNone), so heavy geometry data is never read.

    Args:
        path       — absolute path to a USD file
        max_depth  — maximum hierarchy depth to include (0 = unlimited)
        limit      — cap on returned prims; total_prim_count reports the true total

    Returns a dict with keys:
        path             — input file path
        composed         — True
        prim_count       — number of prims returned
        total_prim_count — prims found within max_depth, before `limit`
        truncated        — whether `limit` cut the list short
        prims            — list of {path, type, is_active, depth}. Instances of
                           one asset share their contents, which are listed
                           under the first; the others name it in
                           contents_listed_under

    Raises:
        FileNotFoundError  — file does not exist
        UsdOpenError       — stage could not be opened
    """
    _assert_exists(path)
    _validate_limit(limit)
    stage = _open_stage(path, load=Usd.Stage.LoadNone)

    prims = []
    for prim, listed_under in _iter_prims(stage.GetPseudoRoot(), Usd.PrimAllPrimsPredicate, max_depth):
        prim_path = prim.GetPath()
        depth = prim_path.pathElementCount
        prims.append({
            "path":      str(prim_path),
            "type":      prim.GetTypeName(),
            "is_active": prim.IsActive(),
            "depth":     depth,
            **({"contents_listed_under": listed_under} if listed_under else {}),
        })

    return _capped_prims(path, True, prims, limit)


def _iter_prims(start, predicate, max_depth: int = 0):
    """Yield (prim, listed_under) for start and its descendants, entering instances.
    The pseudo-root is not a prim anybody authored and is left out, and so is
    whatever lies deeper than max_depth, unless that is 0.

    A plain traversal stops at an instance, so whatever an instanced asset
    holds is invisible to it. The contents are the same for every instance of
    a prototype and a scene can have thousands, so they are visited once, under
    the first instance; for the others listed_under is that instance's path.
    An instance closer to the root than the first is visited as well, because
    max_depth leaves room for more of its contents.
    """
    first_instance: dict = {}
    prims = iter(Usd.PrimRange(start, Usd.TraverseInstanceProxies(predicate)))
    for prim in prims:
        if prim.IsPseudoRoot():
            continue
        path, listed_under = prim.GetPath(), None
        if max_depth and path.pathElementCount >= max_depth:
            prims.PruneChildren()
        elif prim.IsInstance():
            prototype = prim.GetPrototype().GetPath()
            first = first_instance.get(prototype)
            if first is None or (max_depth and path.pathElementCount < first.pathElementCount):
                first_instance[prototype] = path
            else:
                listed_under = str(first)
                prims.PruneChildren()
        yield prim, listed_under


def _get_value(attr, time: Usd.TimeCode):
    """Read an attribute, returning (value, frame).

    An attribute with nothing but time samples reads back its schema fallback
    at the default time: a 50 mm focal length nobody authored. The first sample
    is used instead, and frame says which one; it is None whenever the value was
    read at the time asked for.
    """
    if time.IsDefault() and attr.GetResolveInfo(time).GetSource() != Usd.ResolveInfoSourceDefault:
        # Listing every sample would open every clip of a Value Clips stage.
        earliest = attr.GetBracketingTimeSamples(Usd.TimeCode.EarliestTime().GetValue())
        if earliest:
            return attr.Get(earliest[0]), earliest[0]
    return attr.Get(time), None


# A resolver scheme, e.g. "omniverse://…" or "asset:library/model.usda". USD
# dispatches on the scheme, with or without the double slash. Two or more
# characters before the colon keeps Windows drive letters (C:/…, C:\…) out.
_URI_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]+:")


def _resolve_asset_path(layer, asset_path: str) -> dict:
    """Say where an authored asset path points, or why that cannot be determined.

    Path arithmetic answers this only for filesystem paths. An asset-resolver URI
    is the resolver's business — ComputeAbsolutePath would return
    "omniverse:/server/a.usd" for "omniverse://server/a.usd", a broken string
    rather than an answer — and an unexpanded expression variable is not yet a
    path at all. A bare relative name uses search semantics: USD anchors it when
    the file is found and leaves it alone when it is not, so an unchanged result
    means the search failed, not that the path is already absolute.
    """
    # Strip decorations first: ":SDF_FORMAT_ARGS:…" passes options to the file
    # format and "bundle.usdz[inner.usd]" names a layer inside a package.
    # Classifying before stripping reads "a.usd:SDF_FORMAT_ARGS:fps=24" as a
    # resolver scheme, since everything up to the first colon looks like one.
    outer = Sdf.Layer.SplitIdentifier(asset_path)[0]
    outer = Ar.SplitPackageRelativePathOuter(outer)[0]

    if outer == "":
        # An internal reference or payload: it targets a prim in this layer
        # stack, so there is no asset to locate rather than one that was
        # looked for and missed.
        return {"resolved_path": None, "resolved": "internal"}
    if _URI_SCHEME_RE.match(outer):
        return {"resolved_path": None, "resolved": "uri"}
    if "`" in outer or "${" in outer:
        return {"resolved_path": None, "resolved": "expression"}

    absolute = layer.ComputeAbsolutePath(outer)
    if absolute == outer and not Path(outer).is_absolute():
        return {"resolved_path": None, "resolved": "unresolved"}

    absolute = absolute.replace("\\", "/")
    exists = Path(absolute).is_file()
    return {"resolved_path": absolute, "resolved": "ok" if exists else "missing"}


def _arc_prim_specs(layer) -> list[tuple[Sdf.Path, Sdf.PrimSpec]]:
    """Every prim spec in a layer that can carry composition arcs.

    That includes the prim spec inside each variant (/P{v=a}): arcs authored
    on a variant are real arcs, but its path is a variant selection path, not
    a prim path, so filtering on IsPrimPath() alone skips them.
    """
    found = []

    def _visit(sdf_path: Sdf.Path) -> None:
        if sdf_path.IsPrimPath() or sdf_path.IsPrimVariantSelectionPath():
            spec = layer.GetPrimAtPath(sdf_path)
            if spec is not None:
                found.append((sdf_path, spec))

    layer.Traverse(layer.pseudoRoot.path, _visit)
    return found


def read_composition_arcs(path: str) -> dict:
    """
    List the direct composition arcs declared in a single USD layer:
    sublayers, references, and payloads. No composition is performed —
    only arcs explicitly written in this file are returned.

    Returns a dict with keys:
        path        — input file path
        sublayers   — ordered list of sublayer asset paths as authored (weakest last)
        sublayers_resolved — same order, each {asset_path, resolved_path, resolved}
        references  — list of {prim_path, asset_path, target_prim_path,
                               resolved_path, resolved}
        payloads    — same shape as references

    asset_path is always the string as authored, which is what replace_anchors
    matches on. resolved_path is where it points, or None when that cannot be
    determined by path arithmetic; resolved says which: ok, missing, unresolved,
    uri, expression or internal.

    Raises:
        FileNotFoundError  — file does not exist
        UsdOpenError       — file could not be opened as a USD layer
    """
    _assert_exists(path)
    layer = _open_layer(path)

    sublayers = list(layer.subLayerPaths)
    sublayers_resolved = [
        {"asset_path": a, **_resolve_asset_path(layer, a)} for a in sublayers
    ]

    references: list[dict] = []
    payloads:   list[dict] = []

    for sdf_path, spec in _arc_prim_specs(layer):
        prim_str = str(sdf_path)
        for ref in spec.referenceList.GetAppliedItems():
            references.append({
                "prim_path":        prim_str,
                "asset_path":       ref.assetPath,
                "target_prim_path": str(ref.primPath),
                **_resolve_asset_path(layer, ref.assetPath),
            })
        for pay in spec.payloadList.GetAppliedItems():
            payloads.append({
                "prim_path":        prim_str,
                "asset_path":       pay.assetPath,
                "target_prim_path": str(pay.primPath),
                **_resolve_asset_path(layer, pay.assetPath),
            })

    return {
        "path":       path,
        "sublayers":  sublayers,
        "sublayers_resolved": sublayers_resolved,
        "references": references,
        "payloads":   payloads,
    }


def replace_anchors(path: str, replacements: dict[str, str]) -> dict:
    """
    Replace asset paths for sublayers, references, and payloads in a USD layer.

    Matches anchor strings exactly as stored in the file (the same strings
    returned by read_composition_arcs). Saves the layer in-place.

    Args:
        path         — absolute path to a USD file to modify
        replacements — {old_asset_path: new_asset_path}

    Returns a dict with keys:
        path           — input file path
        replaced       — list of replaced anchor dicts (type, old, new, prim_path)
        total_replaced — count of replaced anchors

    Raises:
        FileNotFoundError — file does not exist
        UsdOpenError      — file could not be opened as a USD layer
    """
    _, layer = _open_layer_for_write(path, None)

    replaced: list[dict] = []

    # Replaced as a whole: one entry at a time, swapping two sublayers passes
    # through a state that lists one of them twice, which USD rejects.
    old_sublayers = list(layer.subLayerPaths)
    new_sublayers = [replacements.get(p, p) for p in old_sublayers]
    if len(set(new_sublayers)) < len(new_sublayers):
        raise UsdOpenError(
            f"these replacements would list a sublayer twice: {new_sublayers}"
        )

    with Sdf.ChangeBlock():
        if new_sublayers != old_sublayers:
            _set_sublayers(layer, new_sublayers, list(layer.subLayerOffsets))
        for old, new in zip(old_sublayers, new_sublayers):
            if old in replacements:
                replaced.append({"type": "sublayer", "old": old, "new": new})

        for sdf_path, spec in _arc_prim_specs(layer):
            prim_str = str(sdf_path)
            for ref in _replace_arc_paths(spec.referenceList, replacements, lambda ref, new: Sdf.Reference(
                assetPath=new,
                primPath=ref.primPath,
                layerOffset=ref.layerOffset,
                customData=ref.customData,
            )):
                replaced.append({"type": "reference", "prim_path": prim_str,
                                 "old": ref.assetPath, "new": replacements[ref.assetPath]})
            for pay in _replace_arc_paths(spec.payloadList, replacements, lambda pay, new: Sdf.Payload(
                assetPath=new,
                primPath=pay.primPath,
                layerOffset=pay.layerOffset,
            )):
                replaced.append({"type": "payload", "prim_path": prim_str,
                                 "old": pay.assetPath, "new": replacements[pay.assetPath]})

    _save_or_export(layer, layer, path, None)
    return {"path": path, "replaced": replaced, "total_replaced": len(replaced)}


def _replace_arc_paths(list_editor, replacements: dict[str, str], rebuild) -> list:
    """Replace the asset paths of a prim's references or payloads in one pass,
    so that two of them can be swapped. Returns the items replaced."""
    matching = [item for item in list_editor.GetAppliedItems() if item.assetPath in replacements]
    if matching:
        list_editor.ModifyItemEdits(
            lambda item: rebuild(item, replacements[item.assetPath]) if item in matching else item
        )
    return matching


_CAMERA_ATTRIBUTES = {
    "projection":                 "projection",
    "focal_length":               "focalLength",
    "horizontal_aperture":        "horizontalAperture",
    "vertical_aperture":          "verticalAperture",
    "horizontal_aperture_offset": "horizontalApertureOffset",
    "vertical_aperture_offset":   "verticalApertureOffset",
    "clipping_range":             "clippingRange",
    "f_stop":                     "fStop",
    "focus_distance":             "focusDistance",
    "shutter_open":               "shutter:open",
    "shutter_close":              "shutter:close",
}


def read_cameras(path: str, frame: float | None = None, limit: int = 200) -> dict:
    """
    Find all Camera prims in a fully composed USD stage and read their
    standard lens and projection attributes.

    The stage is opened with LoadNone — references and sublayers ARE resolved,
    but payload geometry is NOT loaded.

    Args:
        path   — absolute path to a USD file
        frame  — time code to evaluate (e.g. 1001.0). If None, each attribute
                 reads its default value, or its first time sample when it has
                 nothing else; frames_used names those.
        limit  — cap on returned cameras; total_camera_count reports the true total

    Returns a dict with keys:
        path               — input file path
        frame              — the frame used (null if default time was used)
        camera_count       — number of cameras returned
        total_camera_count — Camera prims found, before `limit`
        truncated          — whether `limit` cut the list short
        cameras            — list of camera dicts (see below)

    Each camera dict:
        prim_path                  — USD scene path
        is_active                  — bool
        projection                 — "perspective" | "orthographic" | null
        focal_length               — float (tenths of a scene unit) | null
        horizontal_aperture        — float | null
        vertical_aperture          — float | null
        horizontal_aperture_offset — float | null
        vertical_aperture_offset   — float | null
        clipping_range             — [near, far] | null
        f_stop                     — float (0 = disabled) | null
        focus_distance             — float | null
        shutter_open               — float | null
        shutter_close              — float | null
        frames_used                — {field: frame} for the fields read at their
                                     first time sample because no frame was given

    A camera inside an instanced asset is listed once, under the first instance.

    Raises:
        FileNotFoundError  — file does not exist
        UsdOpenError       — stage could not be opened
    """
    _assert_exists(path)
    _validate_limit(limit)
    stage = _open_stage(path, load=Usd.Stage.LoadNone)

    time = Usd.TimeCode(frame) if frame is not None else Usd.TimeCode.Default()
    cameras: list[dict] = []
    total = 0

    for prim, _ in _iter_prims(stage.GetPseudoRoot(), Usd.PrimAllPrimsPredicate):
        if prim.GetTypeName() != "Camera":
            continue
        total += 1
        if len(cameras) >= limit:
            continue

        fields, frames_used = {}, {}
        for key, name in _CAMERA_ATTRIBUTES.items():
            value, sample = _get_value(prim.GetAttribute(name), time)
            fields[key] = _value_to_json(value)
            if sample is not None:
                frames_used[key] = sample

        cameras.append({
            "prim_path":   str(prim.GetPath()),
            "is_active":   prim.IsActive(),
            **fields,
            "frames_used": frames_used,
        })

    return {
        "path":               path,
        "frame":              frame,
        "camera_count":       len(cameras),
        "total_camera_count": total,
        "truncated":          total > limit,
        "cameras":            cameras,
    }


# Authored arrays go straight into the MCP response. Render attributes are
# normally short — includedPurposes and the like — but nothing stops a scene
# from authoring a long one, so the serialized value is capped the way
# read_attribute_value caps its own.
RENDER_MAX_ARRAY_ELEMENTS = 100


def _render_base_attribute_names() -> tuple[str, ...]:
    """The attributes a RenderProduct takes from the RenderSettings targeting it.

    Derived from the schema rather than written out here: the inheritable set is
    exactly what the two prim types have in common, so a USD release that adds
    or retires one stays correct without an edit. camera is excluded because a
    relationship needs its targets resolved, not its value read.
    """
    registry = Usd.SchemaRegistry()
    settings = registry.FindConcretePrimDefinition("RenderSettings")
    product = registry.FindConcretePrimDefinition("RenderProduct")
    if settings is None or product is None:
        # A USD build without the render schema. Returning an empty set instead
        # would drop the inheritable attributes and read as "nothing was set".
        raise UsdOpenError(
            "this USD build does not provide the render schema "
            "(RenderSettings / RenderProduct); cannot read render settings"
        )
    return tuple(sorted((set(settings.GetPropertyNames())
                         & set(product.GetPropertyNames())) - {"camera"}))


def _render_record(attr, source: str) -> dict:
    value, sample = _get_value(attr, Usd.TimeCode.Default())
    record = {
        "value":  _value_to_json(value, max_elements=RENDER_MAX_ARRAY_ELEMENTS),
        "source": source,
    }
    if sample is not None:
        record["frame_used"] = sample
    return record


def _attribute_record(prim, name: str, inherit_from=None) -> dict | None:
    """One attribute's value plus where that value came from.

    The distinction is the reason this function exists. UsdRenderProduct does
    not consult its RenderSettings, so an unauthored resolution reads back as
    the schema fallback of 2048x1080 — a number that looks like a real setting
    and is not one. Reporting the source makes the difference visible instead
    of leaving the caller to assume.
    """
    attr = prim.GetAttribute(name)
    if attr and attr.HasAuthoredValue():
        return _render_record(attr, "authored")
    if inherit_from is not None:
        parent = inherit_from.GetAttribute(name)
        if parent and parent.HasAuthoredValue():
            return _render_record(parent, "inherited")
    if not attr:
        return None
    return _render_record(attr, "fallback")


def _render_attributes(prim, base_names: tuple[str, ...], inherit_from=None) -> dict:
    """The base set unconditionally, plus everything else actually authored.

    The base set is always present because its fallbacks are meaningful — they
    are what the renderer will use. Everything else is reported only when
    authored, which is what surfaces renderer-specific settings such as
    karma:global:samplesperpixel without padding the result with schema
    defaults nobody set.
    """
    attributes = {}
    for name in base_names:
        record = _attribute_record(prim, name, inherit_from)
        if record is not None:
            attributes[name] = record

    for attr in prim.GetAttributes():
        name = attr.GetName()
        if name in attributes or not attr.HasAuthoredValue():
            continue
        attributes[name] = _render_record(attr, "authored")
    return attributes


def _relationship_target(prim, name: str) -> str | None:
    rel = prim.GetRelationship(name)
    if not rel:
        return None
    # Forwarded, as UsdRender's own spec computation does: a target that is
    # itself a relationship stands for that relationship's targets.
    targets = rel.GetForwardedTargets()
    return str(targets[0]) if targets else None


def _read_render_var(prim) -> dict:
    def _get(name):
        attr = prim.GetAttribute(name)
        return _value_to_json(_get_value(attr, Usd.TimeCode.Default())[0]) if attr else None

    return {
        "prim_path":   str(prim.GetPath()),
        "data_type":   _get("dataType"),
        "source_name": _get("sourceName"),
        "source_type": _get("sourceType"),
    }


def _read_render_product(stage, prim, base_names, inherit_from=None) -> dict:
    camera = _relationship_target(prim, "camera")
    camera_source = "authored" if camera else None
    if camera is None and inherit_from is not None:
        camera = _relationship_target(inherit_from, "camera")
        camera_source = "inherited" if camera else None

    variables, missing_vars = [], []
    rel = prim.GetRelationship("orderedVars")
    for target in (rel.GetForwardedTargets() if rel else []):
        var_prim = stage.GetPrimAtPath(target)
        if var_prim and var_prim.IsA(UsdRender.Var):
            variables.append(_read_render_var(var_prim))
        else:
            # A relationship can name any prim. Reading a non-Var as one yields
            # a record of empty fields under a borrowed identity, which hides
            # the mistake instead of reporting it.
            missing_vars.append(str(target))

    def _get(name):
        attr = prim.GetAttribute(name)
        return _value_to_json(_get_value(attr, Usd.TimeCode.Default())[0]) if attr else None

    return {
        "prim_path":            str(prim.GetPath()),
        "product_name":         _get("productName"),
        "product_type":         _get("productType"),
        "camera":               camera,
        "camera_source":        camera_source,
        "attributes":           _render_attributes(prim, base_names, inherit_from),
        "vars":                 variables,
        "missing_var_targets":  missing_vars,
    }


def read_render_settings(path: str, load_payloads: bool = False) -> dict:
    """
    Find the RenderSettings and RenderProduct prims on a stage and report what
    a render driven by each would actually use.

    Products are nested under the settings that target them. That is not
    presentation: a product's unauthored attributes come from the settings, so
    the same product listed under two settings prims genuinely has two
    resolutions, and a flat list would have to discard one of them. Products no
    settings targets are listed separately, since they have nothing to inherit.

    Args:
        path          — absolute path to a USD file
        load_payloads — load USD payloads. Required when the render prims are
                        defined inside one: without it they are simply absent,
                        and an empty result is indistinguishable from a scene
                        that declares no render settings at all.

    Returns a dict with keys:
        path                          — input file path
        default_render_settings_prim  — the stage's renderSettingsPrimPath
                                        metadata, or null if unauthored
        render_settings               — list of settings dicts (see below)
        orphan_products               — products no settings targets, same shape
                                        as a nested product

    Each settings dict:
        prim_path              — USD scene path
        camera                 — first target of the camera relationship, or null
        attributes             — name -> {value, source}, see below
        products               — list of product dicts
        missing_product_targets — targets of the products relationship that could
                                 not be used: either no prim is there, or the
                                 prim is not a RenderProduct

    Each product dict:
        prim_path, product_name, product_type
        camera / camera_source — resolved target and whether it came from the
                                 product or the settings
        attributes             — name -> {value, source}
        vars                   — ordered RenderVar dicts (prim_path, data_type,
                                 source_name, source_type)
        missing_var_targets    — orderedVars targets that could not be used:
                                 either no prim is there, or it is not a
                                 RenderVar

    Array values are reported as {"_array_total": n, "_truncated": bool,
    "values": [...]}, capped at RENDER_MAX_ARRAY_ELEMENTS.

    `source` is one of:
        authored  — set on this prim
        inherited — set on the RenderSettings that targets this product
        fallback  — neither; this is the schema default, not scene data

    A record whose attribute has nothing but time samples carries frame_used,
    the first sample, which is where its value was read.

    Raises:
        FileNotFoundError  — file does not exist
        UsdOpenError       — stage could not be opened
    """
    _assert_exists(path)
    load = Usd.Stage.LoadAll if load_payloads else Usd.Stage.LoadNone
    stage = _open_stage(path, load=load)
    base_names = _render_base_attribute_names()

    settings_prims = []
    product_prims = {}
    for prim, _ in _iter_prims(stage.GetPseudoRoot(), Usd.PrimAllPrimsPredicate):
        # IsA rather than an exact type-name match, so a schema derived from
        # these — a renderer shipping its own settings type — is still found.
        if prim.IsA(UsdRender.Settings):
            settings_prims.append(prim)
        elif prim.IsA(UsdRender.Product):
            product_prims[str(prim.GetPath())] = prim

    def shared(prim):
        """The prim that every instance of prim's contents shares."""
        return (prim.GetPrimInPrototype() if prim.IsInstanceProxy() else prim).GetPath()

    claimed = set()
    render_settings = []
    for prim in settings_prims:
        products, missing = [], []
        rel = prim.GetRelationship("products")
        for target in (rel.GetForwardedTargets() if rel else []):
            # Not looked up in product_prims, which has the first instance only.
            product_prim = stage.GetPrimAtPath(target)
            if not product_prim or not product_prim.IsA(UsdRender.Product):
                missing.append(str(target))
                continue
            claimed.add(shared(product_prim))
            products.append(_read_render_product(stage, product_prim, base_names, prim))

        render_settings.append({
            "prim_path":               str(prim.GetPath()),
            "camera":                  _relationship_target(prim, "camera"),
            "attributes":              _render_attributes(prim, base_names),
            "products":                products,
            "missing_product_targets": missing,
        })

    orphans = [
        _read_render_product(stage, product_prims[key], base_names)
        for key in sorted(product_prims)
        if shared(product_prims[key]) not in claimed
    ]

    default_prim = stage.GetMetadata("renderSettingsPrimPath") or None
    return {
        "path":                         path,
        "default_render_settings_prim": str(default_prim) if default_prim else None,
        "render_settings":              render_settings,
        "orphan_products":              orphans,
    }


def _validate_limit(limit: int, name: str = "limit") -> None:
    """A negative bound is a slice index, not a cap.

    The MCP schemas reject one, but these functions are also called directly,
    and there `attrs[:-1]` quietly drops the last record instead of failing —
    a result indistinguishable from a genuine one. Zero stays legal: asking for
    none of them is coherent, and the truncation flags say so honestly.
    """
    if limit < 0:
        raise ValueError(f"{name} must be zero or greater, got: {limit}")


_ASSET_TYPES = frozenset({Sdf.ValueTypeNames.Asset, Sdf.ValueTypeNames.AssetArray})

_UDIM_TOKEN = "<UDIM>"


def _asset_kind(prim, attr_name: str) -> str:
    """Label an asset attribute by what declares it.

    The scan itself is by attribute type, so nothing asset-valued escapes it;
    this only says what the path is for. A DomeLight is not a UsdShade.Shader,
    so classifying by prim type alone — the obvious approach — would leave the
    HDRI of a lighting scene out of the "texture" bucket entirely.
    """
    if UsdVol.OpenVDBAsset(prim):
        return "volume"
    if prim.HasAPI(UsdLux.LightAPI):
        return "light"
    if UsdShade.Shader(prim) and attr_name.startswith("inputs:"):
        return "texture"
    return "other"


def _classify_asset(asset_path) -> tuple[str | None, str]:
    """Turn one Sdf.AssetPath into (resolved_path, state).

    resolvedPath is the composed stage's own answer, which is why it is used
    here instead of the layer arithmetic read_composition_arcs performs: a
    shader pulled in through a reference anchors against ITS layer, and
    anchoring against the root would yield a confidently wrong path.

    An empty resolvedPath is not automatically a missing file. The resolver
    never expands <UDIM>, so a templated path always comes back empty and
    calling that "missing" would condemn every UDIM texture in a production
    look. Resolver URIs are likewise not this function's to answer.
    """
    authored = asset_path.path
    resolved = asset_path.resolvedPath
    if resolved:
        return resolved.replace("\\", "/"), "ok"
    if _UDIM_TOKEN in authored:
        return None, "udim"
    if _URI_SCHEME_RE.match(authored):
        return None, "uri"
    if "`" in authored or "${" in authored:
        return None, "expression"
    return None, "missing"


def _asset_values(attr):
    """Yield (frame, Sdf.AssetPath) for every value the attribute holds.

    Both the default and every time sample are read, because an attribute can
    carry both and each is a real authored reference. Time samples shadow the
    default at every numeric time code, so nothing evaluates it on a frame —
    but it is a path in the file, and skipping it hides a broken one. Reading
    the samples matters for the opposite reason: a cache sequence authors one
    path per frame, so the default alone reports one file for a sequence of
    hundreds.

    Get() returns None when only samples are authored, so asking for it
    unconditionally adds no phantom record to a pure sequence.
    """
    def _each(frame, value):
        # An authored blank asset — USD writes it as @@ — is the absence of a
        # reference, not a broken one. Classifying it like a real path makes it
        # "missing", inventing breakage and inflating asset_count.
        if value is None:
            return
        if isinstance(value, Sdf.AssetPath):
            if value.path:
                yield frame, value
            return
        try:
            for item in value:
                if item and item.path:
                    yield frame, item
        except TypeError:
            return

    yield from _each(None, attr.Get())
    for frame in attr.GetTimeSamples():
        yield from _each(frame, attr.Get(frame))


def read_asset_paths(
    path: str,
    prim_path: str = "/",
    kind: str | None = None,
    limit: int = 500,
    load_payloads: bool = False,
) -> dict:
    """
    Find every asset-valued attribute on a composed stage and report where
    each one lands on disk.

    This answers "which textures does this scene use, and are they there?" —
    a question that otherwise needs one usd_read_prim_attributes plus one
    usd_read_attribute_value per shader.

    Args:
        path          — absolute path to a USD file
        prim_path     — subtree to walk; must be an absolute prim path
        kind          — keep only records of this kind (see below)
        limit         — cap on returned records; asset_count reports the true total
        load_payloads — load payloads. Required when materials live inside one.

    Returns a dict with keys:
        path        — input file path
        prim_path   — the subtree that was walked
        asset_count — total records found, before `limit` was applied
        truncated   — whether `limit` cut the list short
        assets      — list of asset dicts (see below)

    Each asset dict:
        prim_path     — USD scene path of the prim holding the attribute
        attribute     — attribute name, e.g. "inputs:file"
        frame         — time sample the value came from, null for the default
        asset_path    — the authored string, exactly as written
        resolved_path — absolute path, or null when it cannot be resolved
        resolved      — "ok" | "missing" | "udim" | "uri" | "expression"
        kind          — "texture" | "light" | "volume" | "other"

    Assets inside an instanced prim are listed once, under the first instance.

    Raises:
        FileNotFoundError  — file does not exist
        UsdOpenError       — stage could not be opened
        ValueError         — prim_path is not absolute, or kind is unknown
    """
    _assert_exists(path)
    _validate_limit(limit)

    if not Sdf.Path(prim_path).IsAbsolutePath():
        raise ValueError(
            f"prim_path must be an absolute USD path (e.g. '/mtl'), got: {prim_path!r}"
        )
    if kind is not None and kind not in ("texture", "light", "volume", "other"):
        raise ValueError(
            f"kind must be one of texture, light, volume, other — got: {kind!r}"
        )

    load = Usd.Stage.LoadAll if load_payloads else Usd.Stage.LoadNone
    stage = _open_stage(path, load=load)

    start = stage.GetPrimAtPath(prim_path)
    if not start:
        raise ValueError(f"prim not found: {prim_path}")

    assets = []
    for prim, _ in _iter_prims(start, Usd.PrimDefaultPredicate):
        for attr in prim.GetAttributes():
            if attr.GetTypeName() not in _ASSET_TYPES:
                continue
            attr_name = attr.GetName()
            attr_kind = _asset_kind(prim, attr_name)
            if kind is not None and attr_kind != kind:
                continue
            for frame, value in _asset_values(attr):
                resolved_path, state = _classify_asset(value)
                assets.append({
                    "prim_path":     str(prim.GetPath()),
                    "attribute":     attr_name,
                    "frame":         frame,
                    "asset_path":    value.path,
                    "resolved_path": resolved_path,
                    "resolved":      state,
                    "kind":          attr_kind,
                })

    return {
        "path":        path,
        "prim_path":   prim_path,
        "asset_count": len(assets),
        "truncated":   len(assets) > limit,
        "assets":      assets[:limit],
    }


def _clip_asset_paths(layer) -> list[str]:
    """Clip layers and manifests a layer names in its Value Clips metadata.

    GetCompositionAssetDependencies does not report them, yet a stage that
    stitches clips reads nothing animated without them. Template clips
    (templateAssetPath) name a pattern rather than files and are not expanded.
    """
    paths = []
    for _, spec in _arc_prim_specs(layer):
        if not spec.HasInfo("clips"):
            continue
        for clip_set in spec.GetInfo("clips").values():
            paths += [a.path for a in clip_set.get("assetPaths", []) if a.path]
            manifest = clip_set.get("manifestAssetPath")
            if manifest is not None and manifest.path:
                paths.append(manifest.path)
    return paths


def read_layer_dependencies(path: str, limit: int = 500) -> dict:
    """
    Walk a layer's composition dependencies, plus the clip layers and manifests
    its Value Clips metadata names, transitively and report every layer
    the scene needs.

    This is the "what files do I have to ship" question. read_composition_arcs
    answers a different one — what a single layer declares, grouped by arc type
    and keeping the authored string that replace_anchors matches on. The two
    agree on the direct dependencies; only this one sees a layer reachable
    solely through another layer.

    Args:
        path  — absolute path to a USD file
        limit — cap on returned records; dependency_count reports the true total

    Returns a dict with keys:
        path             — input file path
        dependency_count — total layers found, before `limit` was applied
        missing_count    — how many of those are not on disk
        truncated        — whether `limit` cut the list short
        dependencies     — list of dependency dicts (see below)

    Each dependency dict:
        asset_path    — the authored string, exactly as written
        resolved_path — absolute path to the layer, or null when the authored
                        string is not a filesystem path
        resolved      — "ok"         layer opened
                        "missing"    nothing at that location
                        "unreadable" a file is there but USD cannot open
                                     it (e.g. .bgeo.sc without Houdini's
                                     plugin); not recursed into
                        "uri"        a resolver scheme; not recursed into
                        "expression" an unexpanded expression variable
        depth         — 1 for a direct dependency of `path`, 2 for its
                        dependencies, and so on
        introduced_by — absolute path of the layer that declares it, which is
                        where a broken path has to be fixed

    Raises:
        FileNotFoundError — file does not exist
        UsdOpenError      — file could not be opened as a USD layer
    """
    _assert_exists(path)
    _validate_limit(limit)
    root = _open_layer(path)

    def _norm(p: str) -> str:
        # A layer USD opened reports realPath; one it could not reports the
        # computed path. On Windows those disagree on the separator, so a
        # caller comparing or joining them would silently mismatch.
        return p.replace("\\", "/")

    root_key = _norm(root.realPath or root.identifier)
    visited = {root_key}
    dependencies = []
    queue = deque([(root, 1)])

    while queue:
        layer, depth = queue.popleft()
        introduced_by = _norm(layer.realPath or layer.identifier)
        for dep in [*layer.GetCompositionAssetDependencies(), *_clip_asset_paths(layer)]:
            # Classify before doing any path arithmetic. ComputeAbsolutePath
            # rewrites "omniverse://server/a.usd" as "omniverse:/server/a.usd",
            # losing a slash — reporting that as a resolved path would invent a
            # location the resolver never named, and opening it fails, so the
            # layer would also be blamed as missing. Format arguments are split
            # off first: "a.usd:SDF_FORMAT_ARGS:x=y" is a layer identifier, and
            # everything up to its first colon would otherwise pass for a scheme.
            outer, format_args = Sdf.Layer.SplitIdentifier(dep)
            if _URI_SCHEME_RE.match(outer) or "`" in outer or "${" in outer:
                state = "uri" if _URI_SCHEME_RE.match(outer) else "expression"
                if dep in visited:
                    continue
                visited.add(dep)
                dependencies.append({
                    "asset_path":    dep,
                    "resolved_path": None,
                    "resolved":      state,
                    "depth":         depth,
                    "introduced_by": introduced_by,
                })
                continue

            absolute = _norm(layer.ComputeAbsolutePath(outer))
            # A file that is there but that USD cannot open — a .bgeo.sc
            # referenced without Houdini's file format plugin, or a corrupt
            # layer — raises instead of returning None. It is neither missing
            # nor walkable, and it must not abort the rest of the walk.
            # A concurrent opener of the same broken layer gets None rather than
            # the parse error, so None is classified by existence as well.
            try:
                sub = Sdf.Layer.FindOrOpen(
                    Sdf.Layer.CreateIdentifier(absolute, format_args) if format_args else absolute
                )
            except Tf.ErrorException:
                sub = None
            if sub is not None:
                state = "ok"
            else:
                state = "unreadable" if Path(absolute).is_file() else "missing"
            file_path = _norm(sub.realPath) if (sub is not None and sub.realPath) else absolute
            # Different format arguments make different layers, so they stay in
            # the visited key; resolved_path is the file a packager has to copy.
            key = Sdf.Layer.CreateIdentifier(file_path, format_args) if format_args else file_path
            if key in visited:
                continue
            visited.add(key)
            dependencies.append({
                "asset_path":    dep,
                "resolved_path": file_path,
                "resolved":      state,
                "depth":         depth,
                "introduced_by": introduced_by,
            })
            if sub is not None:
                queue.append((sub, depth + 1))

    return {
        "path":             path,
        "dependency_count": len(dependencies),
        "missing_count":    sum(1 for d in dependencies if d["resolved"] == "missing"),
        "truncated":        len(dependencies) > limit,
        "dependencies":     dependencies[:limit],
    }


def read_prim_attributes(
    path: str,
    prim_path: str,
    detail: str = "types",
    filter_prefix: str | None = None,
    limit: int = 200,
    frame: float | None = None,
    load_payloads: bool = False,
) -> dict:
    """List attributes on a prim with progressive disclosure via detail level."""
    if detail not in ("names", "types", "samples"):
        raise ValueError(f"detail must be 'names', 'types', or 'samples', got: {detail!r}")
    _validate_limit(limit)
    if not prim_path:
        raise UsdOpenError("prim_path must not be empty")
    _assert_exists(path)
    load = Usd.Stage.LoadAll if load_payloads else Usd.Stage.LoadNone
    stage = _open_stage(path, load=load)

    prim = stage.GetPrimAtPath(Sdf.Path(prim_path))
    if not prim.IsValid():
        raise UsdOpenError(f"prim not found: {prim_path}")

    time = Usd.TimeCode(frame) if frame is not None else Usd.TimeCode.Default()
    attrs = prim.GetAttributes()

    if filter_prefix is not None:
        attrs = [a for a in attrs if a.GetName().startswith(filter_prefix)]

    total = len(attrs)
    attrs = attrs[:limit]
    truncated = total > limit

    result_attrs = []
    for attr in attrs:
        entry = {"name": attr.GetName()}
        if detail in ("types", "samples"):
            type_name = attr.GetTypeName()
            is_array = type_name.isArray
            array_size = None
            if is_array:
                v = attr.Get(time)
                if v is None:
                    samples = attr.GetTimeSamples()
                    if samples:
                        v = attr.Get(Usd.TimeCode(samples[0]))
                array_size = len(v) if v is not None else None
            entry["type_name"] = str(type_name)
            entry["variability"] = (
                "uniform" if attr.GetVariability() == Sdf.VariabilityUniform else "varying"
            )
            entry["is_array"] = is_array
            entry["array_size"] = array_size
        if detail == "samples":
            ts_count = attr.GetNumTimeSamples()
            entry["has_time_samples"] = ts_count > 0
            entry["time_sample_count"] = ts_count
        result_attrs.append(entry)

    return {
        "path": path,
        "prim_path": prim_path,
        "detail": detail,
        "attribute_count": len(result_attrs),
        "total_attribute_count": total,
        "truncated": truncated,
        "attributes": result_attrs,
    }


def read_attribute_value(
    path: str,
    prim_path: str,
    attribute_name: str,
    frame: float | None = None,
    max_elements: int = 100,
    load_payloads: bool = False,
) -> dict:
    """Read the value of a single attribute from a USD prim."""
    if not prim_path:
        raise UsdOpenError("prim_path must not be empty")
    if not attribute_name:
        raise UsdOpenError("attribute_name must not be empty")
    _validate_limit(max_elements, "max_elements")
    _assert_exists(path)
    load = Usd.Stage.LoadAll if load_payloads else Usd.Stage.LoadNone
    stage = _open_stage(path, load=load)

    prim = stage.GetPrimAtPath(Sdf.Path(prim_path))
    if not prim.IsValid():
        raise UsdOpenError(f"prim not found: {prim_path}")

    attr = prim.GetAttribute(attribute_name)
    if not attr.IsValid():
        raise UsdOpenError(f"attribute not found: {attribute_name} on {prim_path}")

    time = Usd.TimeCode(frame) if frame is not None else Usd.TimeCode.Default()
    raw, sample = _get_value(attr, time)
    frame_used = frame if sample is None else sample
    type_name = str(attr.GetTypeName())

    serialized = _value_to_json(raw, max_elements=max_elements)

    array_total = None
    array_truncated = None
    value = serialized

    if isinstance(serialized, dict) and "_array_total" in serialized:
        array_total = serialized["_array_total"]
        array_truncated = serialized["_truncated"]
        value = serialized["values"]

    return {
        "path": path,
        "prim_path": prim_path,
        "attribute_name": attribute_name,
        "type_name": type_name,
        "frame": frame,
        "frame_used": frame_used,
        "array_total": array_total,
        "array_truncated": array_truncated,
        "value": value,
    }


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _dictionary_to_json(value):
    """A USD dictionary as plain JSON, so that it can be merged and written back."""
    if isinstance(value, dict):
        return {k: _dictionary_to_json(v) for k, v in value.items()}
    if type(value).__module__ == "pxr.Vt" and hasattr(value, "__len__"):
        return [_value_to_json(v) for v in value]
    return _value_to_json(value)


def _value_to_json(value, max_elements=None):
    """Serialize a USD/Gf/Vt value to a JSON-friendly Python object."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float, str)):
        return value
    # Blocked attribute — stronger than None, not a missing value
    if isinstance(value, Sdf.ValueBlock):
        return None
    # Gf.Quat* — check before Vec* since Quat has no len()
    if isinstance(value, _GF_QUAT_TYPES):
        im = value.imaginary
        return [value.real, im[0], im[1], im[2]]
    # Gf.Matrix* — has dimension attribute
    if hasattr(value, "dimension") and hasattr(value, "__getitem__"):
        try:
            nrows, ncols = value.dimension
            return [[value[i][j] for j in range(ncols)] for i in range(nrows)]
        except (TypeError, ValueError):
            pass
    # Gf.Vec* — supports len() and __getitem__
    if hasattr(value, "__getitem__") and hasattr(value, "__len__") and type(value).__module__ == "pxr.Gf":
        try:
            return [value[i] for i in range(len(value))]
        except Exception:
            pass
    # Gf.Range*
    if hasattr(value, "min") and hasattr(value, "max") and type(value).__module__ == "pxr.Gf":
        return [_value_to_json(value.min), _value_to_json(value.max)]
    # Sdf.AssetPath
    if isinstance(value, Sdf.AssetPath):
        return value.path
    # Sdf.TimeCode
    if isinstance(value, Sdf.TimeCode):
        return float(value)
    # Vt.Array (any VtArray type — no common base, detect by module)
    if type(value).__module__ == "pxr.Vt" and hasattr(value, "__len__"):
        total = len(value)
        truncated = (max_elements is not None) and (total > max_elements)
        count = min(total, max_elements) if max_elements is not None else total
        return {
            "_array_total": total,
            "_truncated": truncated,
            "values": [_value_to_json(value[i]) for i in range(count)],
        }
    # tuple / list
    if isinstance(value, (tuple, list)):
        return [_value_to_json(x) for x in value]
    return str(value)


def _assert_exists(path: str) -> None:
    if not Path(path).exists():
        raise FileNotFoundError(f"file not found: {path}")


def _open_layer(path: str) -> Sdf.Layer:
    """Open a layer, reporting any failure as UsdOpenError.

    A malformed file makes USD raise Tf.ErrorException rather than return None,
    so the None check alone does not honour the UsdOpenError contract these
    functions document.
    """
    try:
        layer = Sdf.Layer.FindOrOpen(path)
    except Tf.ErrorException as e:
        raise UsdOpenError(f"could not open USD layer: {path}") from e
    if layer is None:
        raise UsdOpenError(f"could not open USD layer: {path}")
    return layer


def _open_stage(path: str, **kwargs) -> Usd.Stage:
    """Open a stage, reporting any failure as UsdOpenError. See _open_layer."""
    try:
        stage = Usd.Stage.Open(path, **kwargs)
    except Tf.ErrorException as e:
        raise UsdOpenError(f"could not open USD stage: {path}") from e
    if stage is None:
        raise UsdOpenError(f"could not open USD stage: {path}")
    return stage


def _validate_sublayers_arg(sublayers) -> list[str]:
    if not isinstance(sublayers, list) or not sublayers:
        raise UsdOpenError("sublayers must be a non-empty list of strings")
    for s in sublayers:
        if not isinstance(s, str) or not s:
            raise UsdOpenError(
                f"sublayers items must be non-empty strings, got {s!r}"
            )
    return list(sublayers)


def _open_layer_for_write(path: str, output_path: str | None):
    """
    Common open + target-layer setup shared by sublayer write tools.

    Returns (source_layer, target_layer). In in-place mode source == target;
    in export mode target is an anonymous copy to avoid polluting the layer
    cache for `path` with edits that never reach disk for that path.
    """
    _assert_exists(path)
    source = _open_layer(path)

    if output_path is not None and Path(output_path).exists():
        raise UsdOpenError(
            f"output_path already exists, refusing to overwrite: {output_path}"
        )

    if output_path is None:
        if not source.permissionToEdit or not os.access(path, os.W_OK):
            raise UsdOpenError(f"layer is read-only and cannot be edited in place: {path}")
        return source, source

    target = Sdf.Layer.CreateAnonymous()
    target.TransferContent(source)
    return source, target


def _set_sublayers(layer, paths: list[str], offsets: list) -> None:
    """Assign the sublayer list, keeping each entry's time offset, which USD
    otherwise ties to the path rather than to the position."""
    layer.subLayerPaths = paths
    for i, offset in enumerate(offsets):
        layer.subLayerOffsets[i] = offset


def _rebase_layer(target, source, output_path: str, keep: Collection[str]) -> dict[str, str]:
    """Make target's relative asset paths name, from output_path, the files they
    name from source. Returns {old: new} for the paths that changed.

    Sublayers in `keep` are the caller's own strings and stay as given.
    """
    dst_dir = os.path.dirname(os.path.abspath(output_path))
    if os.path.normcase(dst_dir) == os.path.normcase(os.path.dirname(os.path.abspath(source.realPath))):
        return {}
    changed: dict[str, str] = {}

    def rebase(path: str) -> str:
        new = rebase_asset_path(path, source, dst_dir)
        if new != path:
            changed[path] = new
        return new

    sublayers, offsets = list(target.subLayerPaths), list(target.subLayerOffsets)
    target.subLayerPaths = []
    UsdUtils.ModifyAssetPaths(target, rebase, keepEmptyPathsInArrays=True)
    rebased = [p if p in keep else rebase(p) for p in sublayers]
    if len(set(rebased)) < len(rebased):
        raise UsdOpenError(
            f"two sublayers name the same file seen from {dst_dir}, and USD does not "
            f"allow listing one twice: {rebased}. Leave one of them out first."
        )
    _set_sublayers(target, rebased, offsets)
    return changed


# A layer that stitches Value Clips names one file per frame.
MAX_REPORTED_REBASED_PATHS = 50


def _save_or_export(source, target, path: str, output_path: str | None, keep: Collection[str] = ()) -> dict:
    """Write target, returning the output_path and mode fields of the response."""
    if output_path is None:
        try:
            target.Save()
        except Tf.ErrorException as e:
            # The layer stays in USD's cache; unsaved edits must not show up in
            # later reads of the file.
            target.Reload(force=True)
            raise UsdOpenError(f"could not save layer: {path}") from e
        return {"output_path": path, "mode": "in_place"}

    rebased = _rebase_layer(target, source, output_path, keep)
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    # The callers' early existence check only saves wasted work. Two calls can
    # both pass it, so the write itself claims the path with an exclusive create.
    try:
        os.close(os.open(out, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except FileExistsError:
        raise UsdOpenError(
            f"output_path already exists, refusing to overwrite: {output_path}"
        ) from None
    try:
        if not target.Export(output_path):
            raise UsdOpenError(f"failed to export layer to: {output_path}")
    except BaseException:
        with contextlib.suppress(OSError):
            out.unlink(missing_ok=True)
        raise
    return {
        "output_path":        output_path,
        "mode":               "export",
        "rebased_path_count": len(rebased),
        "rebased_paths":      dict(list(rebased.items())[:MAX_REPORTED_REBASED_PATHS]),
    }


def add_sublayers(
    path: str,
    sublayers: list[str],
    position: str,
    output_path: str | None = None,
) -> dict:
    """
    Add one or more sublayer asset paths to a USD layer's subLayerPaths.

    The order of the input list is preserved. With position="prepend", the
    first item ends up at index 0 (strongest), so `final = sublayers + existing`.
    With position="append", `final = existing + sublayers`.

    Entries whose string is already present in subLayerPaths are skipped
    (no-op), and reported in `skipped`. Internal duplicates within `sublayers`
    are treated the same way — only the first occurrence is added.

    Anonymous layer identifiers (starting with "anon:") are rejected — USD
    does not allow writing them into a saved layer.

    If `output_path` is None, the file is saved in-place. Otherwise the layer
    is exported to a new file (must not exist), with format inferred from the
    extension; the source file is not touched.

    Raises:
        FileNotFoundError — source file does not exist
        UsdOpenError      — invalid arguments, layer not editable, or write fails
    """
    to_add = _validate_sublayers_arg(sublayers)
    if position not in ("prepend", "append"):
        raise UsdOpenError(
            f"position must be 'prepend' or 'append', got {position!r}"
        )
    for s in to_add:
        if s.startswith("anon:"):
            raise UsdOpenError(
                f"refusing to add anonymous layer identifier: {s!r}"
            )

    source, target = _open_layer_for_write(path, output_path)

    existing = list(target.subLayerPaths)
    added: list[str] = []
    skipped: list[str] = []
    seen = set(existing)
    for s in to_add:
        if s in seen:
            skipped.append(s)
        else:
            added.append(s)
            seen.add(s)

    if added:
        with Sdf.ChangeBlock():
            if position == "prepend":
                for i, s in enumerate(added):
                    target.subLayerPaths.insert(i, s)
            else:
                for s in added:
                    target.subLayerPaths.append(s)

    written = _save_or_export(source, target, path, output_path, keep=set(added))

    return {
        "path":            path,
        **written,
        "position":        position,
        "added":           added,
        "skipped":         skipped,
        "final_sublayers": list(target.subLayerPaths),
    }


def insert_sublayers(
    path: str,
    sublayers: list[str],
    index: int,
    output_path: str | None = None,
) -> dict:
    """
    Insert one or more sublayer asset paths at an explicit position in a USD
    layer's subLayerPaths.

    `index` is 0-based against the existing subLayerPaths length. `index=0`
    inserts at the top (strongest, equivalent to add_sublayers prepend);
    `index=len(existing)` inserts at the bottom (weakest, equivalent to
    append). Values outside `[0, len(existing)]` — including any negative
    value — raise UsdOpenError.

    When multiple sublayers are inserted at index i, input order is preserved:
    new entries occupy indices i, i+1, i+2, ... and the entry originally at
    index i shifts down accordingly.

    Entries whose string is already present in subLayerPaths are skipped
    (no-op) and reported in `skipped`. Internal duplicates within `sublayers`
    are deduplicated the same way. Anonymous identifiers (starting with
    "anon:") are rejected.

    If `output_path` is None, the file is saved in-place; otherwise the layer
    is exported to a new file (must not exist), source untouched.

    Raises:
        FileNotFoundError — source file does not exist
        UsdOpenError      — invalid arguments, layer not editable, or write fails
    """
    to_add = _validate_sublayers_arg(sublayers)
    if not isinstance(index, int) or isinstance(index, bool):
        raise UsdOpenError(
            f"index must be a non-negative integer, got {index!r}"
        )
    for s in to_add:
        if s.startswith("anon:"):
            raise UsdOpenError(
                f"refusing to add anonymous layer identifier: {s!r}"
            )

    source, target = _open_layer_for_write(path, output_path)

    existing_len = len(target.subLayerPaths)
    if index < 0 or index > existing_len:
        raise UsdOpenError(
            f"index out of range: {index} (must be 0..{existing_len} inclusive)"
        )

    seen = set(target.subLayerPaths)
    added: list[str] = []
    skipped: list[str] = []
    for s in to_add:
        if s in seen:
            skipped.append(s)
        else:
            added.append(s)
            seen.add(s)

    if added:
        with Sdf.ChangeBlock():
            for j, s in enumerate(added):
                target.subLayerPaths.insert(index + j, s)

    written = _save_or_export(source, target, path, output_path, keep=set(added))

    return {
        "path":            path,
        **written,
        "index":           index,
        "added":           added,
        "skipped":         skipped,
        "final_sublayers": list(target.subLayerPaths),
    }


def remove_sublayers(
    path: str,
    sublayers: list[str],
    output_path: str | None = None,
) -> dict:
    """
    Remove one or more sublayer asset paths from a USD layer's subLayerPaths.

    Matches the exact stored strings (same strings returned by
    read_composition_arcs). Entries not found in subLayerPaths are silently
    skipped and reported in `not_found`.

    If `output_path` is None, the file is saved in-place. Otherwise the layer
    is exported to a new file (must not exist); the source file is not touched.

    Raises:
        FileNotFoundError — source file does not exist
        UsdOpenError      — invalid arguments, layer not editable, or write fails
    """
    to_remove = _validate_sublayers_arg(sublayers)

    source, target = _open_layer_for_write(path, output_path)

    existing = list(target.subLayerPaths)
    removed: list[str] = []
    not_found: list[str] = []
    to_remove_set: set[str] = set()
    for s in to_remove:
        if s in to_remove_set:
            continue
        to_remove_set.add(s)
        if s in existing:
            removed.append(s)
        else:
            not_found.append(s)

    if removed:
        with Sdf.ChangeBlock():
            for s in removed:
                # subLayerPaths may legitimately contain duplicates; clear all
                while s in target.subLayerPaths:
                    target.subLayerPaths.remove(s)

    written = _save_or_export(source, target, path, output_path)

    return {
        "path":            path,
        **written,
        "removed":         removed,
        "not_found":       not_found,
        "final_sublayers": list(target.subLayerPaths),
    }
