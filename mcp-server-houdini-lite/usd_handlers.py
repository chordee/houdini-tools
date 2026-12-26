"""
usd_handlers.py — MCP tool definitions and handlers for USD tools
"""

from typing import Annotated, Literal

import mcp.types as types
from mcp.server import MCPServer
from mcp.shared.exceptions import MCPError
from pydantic import BeforeValidator, Field

from tool_policy import CREATES, EDITS, READS, usd_exclusive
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
    read_composition_arcs,
    read_layer_dependencies,
    read_layer_hierarchy,
    read_layer_metadata,
    read_prim_attributes,
    read_render_settings,
    remove_sublayers,
    replace_anchors,
    write_layer_metadata,
)

# Optional string that treats "" as "not set", preserving the pre-migration
# _optional_str() behaviour these parameters relied on.
OptionalStr = Annotated[str | None, BeforeValidator(lambda v: None if v == "" else v)]


# ---------------------------------------------------------------------------
# @mcp.tool() registrations
# ---------------------------------------------------------------------------


def register(mcp: MCPServer) -> None:
    for annotations, tools in (
        (READS, (
            usd_read_layer_metadata,
            usd_read_hierarchy,
            usd_read_hierarchy_composed,
            usd_read_composition_arcs,
            usd_read_cameras,
            usd_read_prim_attributes,
            usd_read_attribute_value,
            usd_read_asset_paths,
            usd_read_layer_dependencies,
            usd_read_render_settings,
        )),
        (EDITS, (
            usd_write_layer_metadata,
            usd_replace_anchors,
            usd_add_sublayers,
            usd_insert_sublayers,
            usd_remove_sublayers,
        )),
        (CREATES, (
            usd_create_expressions_layer,
            usd_stitch_clips,
        )),
    ):
        for tool in tools:
            mcp.tool(annotations=annotations)(usd_exclusive(tool))


def usd_read_layer_metadata(
    path: Annotated[str, Field(min_length=1, description="Absolute path to a USD file")],
) -> dict:
    """Read layer-level metadata from a single USD layer file (.usd, .usda, .usdc, .usdz) without composition. Returns the file format and all standard layer metadata fields: defaultPrim, startTimeCode, endTimeCode, framesPerSecond, timeCodesPerSecond, metersPerUnit, upAxis, customLayerData, and expressionVariables. A field that has not been authored in the file is reported as null (distinguishing 'unauthored' from a legitimate authored zero / empty value)."""
    try:
        return read_layer_metadata(path)
    except (FileNotFoundError, UsdOpenError) as e:
        raise _usd_error(e) from e


def usd_read_hierarchy(
    path: Annotated[str, Field(min_length=1, description="Absolute path to a USD file")],
    max_depth: Annotated[int, Field(description="Maximum hierarchy depth to return (0 = unlimited, 1 = root prims only, etc.)")] = 0,
    limit: Annotated[int, Field(ge=0, description="Maximum number of prims to return (default 1000). prim_count, total_prim_count and truncated report what was cut.")] = 1000,
) -> dict:
    """Read the prim hierarchy from a single USD layer without composition. References, sublayers, and payloads are NOT resolved — only prims defined directly in this file are returned. Fastest option for a quick structural overview of one file."""
    try:
        return read_layer_hierarchy(path, max_depth=max_depth, limit=limit)
    except (FileNotFoundError, UsdOpenError, ValueError) as e:
        raise _usd_error(e) from e


def usd_read_hierarchy_composed(
    path: Annotated[str, Field(min_length=1, description="Absolute path to a USD file")],
    max_depth: Annotated[int, Field(description="Maximum hierarchy depth to return (0 = unlimited)")] = 0,
    limit: Annotated[int, Field(ge=0, description="Maximum number of prims to return (default 1000). prim_count, total_prim_count and truncated report what was cut.")] = 1000,
) -> dict:
    """Read the fully composed USD prim hierarchy, resolving all references and sublayers. Payloads are intentionally not loaded to keep memory usage low. Use this when you need to see the complete scene structure across multiple referenced files. Instances of one asset share their contents, which are listed under the first; the others name it in contents_listed_under."""
    try:
        return read_composed_hierarchy(path, max_depth=max_depth, limit=limit)
    except (FileNotFoundError, UsdOpenError, ValueError) as e:
        raise _usd_error(e) from e


def usd_read_composition_arcs(
    path: Annotated[str, Field(min_length=1, description="Absolute path to a USD file")],
) -> dict:
    """List the direct composition arcs declared in a single USD layer: sublayers, references, and payloads. No composition is performed — only arcs explicitly written in this file are returned. Use this to understand which other USD files this layer depends on."""
    try:
        return read_composition_arcs(path)
    except (FileNotFoundError, UsdOpenError) as e:
        raise _usd_error(e) from e


def usd_read_cameras(
    path: Annotated[str, Field(min_length=1, description="Absolute path to a USD file (.usd, .usda, .usdc, .usdz)")],
    frame: Annotated[float | None, Field(description="Time code (frame number) at which to evaluate time-sampled attributes. Omit to use the default (static) value, or the first sample of an attribute that has nothing but time samples; frames_used names those.")] = None,
    limit: Annotated[int, Field(ge=0, description="Maximum number of cameras to return (default 200). camera_count, total_camera_count and truncated report what was cut.")] = 200,
) -> dict:
    """Find all Camera prims in a USD scene and read their lens and projection attributes (focalLength, aperture, clippingRange, fStop, focusDistance, projection, shutter). The stage is fully composed — references and sublayers are resolved — but payloads are not loaded. A camera inside an instanced asset is listed once, under its first instance. Use this to inspect camera settings from any USD file."""
    try:
        return read_cameras(path, frame=frame, limit=limit)
    except (FileNotFoundError, UsdOpenError, ValueError) as e:
        raise _usd_error(e) from e


def usd_read_prim_attributes(
    path: Annotated[str, Field(min_length=1, description="Absolute path to a USD file")],
    prim_path: Annotated[str, Field(min_length=1, description="USD scene path of the prim to inspect (e.g. /Geo/mesh)")],
    detail: Annotated[Literal["names", "types", "samples"], Field(description="'names' → attribute names only; 'types' → add type_name, variability, is_array, array_size; 'samples' → also add has_time_samples, time_sample_count")] = "types",
    filter: Annotated[OptionalStr, Field(description="Return only attributes whose name starts with this prefix (e.g. 'primvars:')")] = None,
    limit: Annotated[int, Field(ge=0, description="Maximum number of attributes to return (default 200)")] = 200,
    frame: Annotated[float | None, Field(description="Time code used to evaluate array_size. Omit for default time.")] = None,
    load_payloads: Annotated[bool, Field(description="Load USD payloads. Required if the target prim is defined inside a payload. Default: false.")] = False,
) -> dict:
    """List attributes on a USD prim with progressive disclosure. Use detail='names' for a fast attribute name overview, 'types' (default) to add type info and array sizes, or 'samples' to also include time sample counts. Use filter to narrow by name prefix (e.g. 'primvars:'), and limit to cap the number of attributes returned."""
    try:
        return read_prim_attributes(path, prim_path, detail=detail, filter_prefix=filter, limit=limit, frame=frame, load_payloads=load_payloads)
    except (FileNotFoundError, UsdOpenError, ValueError) as e:
        raise _usd_error(e) from e


def usd_read_attribute_value(
    path: Annotated[str, Field(min_length=1, description="Absolute path to a USD file")],
    prim_path: Annotated[str, Field(min_length=1, description="USD scene path of the prim (e.g. /Geo/mesh)")],
    attribute_name: Annotated[str, Field(min_length=1, description="Name of the attribute to read (e.g. 'points', 'xformOp:translate')")],
    frame: Annotated[float | None, Field(description="Time code at which to evaluate the attribute. Omit for default time, or the first sample when the attribute has nothing but time samples; frame_used says which.")] = None,
    max_elements: Annotated[int, Field(ge=0, description="Maximum array elements to return (default 100)")] = 100,
    load_payloads: Annotated[bool, Field(description="Load USD payloads. Required if the target prim is defined inside a payload. Default: false.")] = False,
) -> dict:
    """Read the value of a single named attribute on a USD prim. For array attributes, results are truncated to max_elements (default 100) to avoid large payloads; check array_total and array_truncated in the response."""
    try:
        return read_attribute_value(path, prim_path, attribute_name, frame=frame, max_elements=max_elements, load_payloads=load_payloads)
    except (FileNotFoundError, UsdOpenError) as e:
        raise _usd_error(e) from e


def usd_read_asset_paths(
    path: Annotated[str, Field(min_length=1, description="Absolute path to a USD file")],
    prim_path: Annotated[str, Field(min_length=1, description="Absolute USD prim path to walk from (e.g. /mtl). Defaults to the whole stage.")] = "/",
    kind: Annotated[Literal["texture", "light", "volume", "other"] | None, Field(description="Keep only assets of this kind. 'texture' = shader inputs; 'light' = light textures such as a DomeLight HDRI; 'volume' = VDB caches; 'other' = any remaining asset attribute. Omit for all.")] = None,
    limit: Annotated[int, Field(ge=0, description="Maximum number of records to return (default 500)")] = 500,
    load_payloads: Annotated[bool, Field(description="Load USD payloads. Required if the materials are defined inside a payload. Default: false.")] = False,
) -> dict:
    """Find every file a USD scene points at — textures, light HDRIs, VDB caches — and report whether each one is actually on disk. The stage is fully composed, so a texture referenced from another layer resolves against that layer, not the root. Each record carries the authored asset_path, the absolute resolved_path, a resolved state ('ok', 'missing', 'udim', 'uri', 'expression') and a kind. Assets inside an instanced prim are listed once, under its first instance. Use this to audit a scene for broken texture paths instead of reading attributes prim by prim."""
    try:
        return read_asset_paths(path, prim_path=prim_path, kind=kind, limit=limit, load_payloads=load_payloads)
    except (FileNotFoundError, UsdOpenError, ValueError) as e:
        raise _usd_error(e) from e


def usd_read_layer_dependencies(
    path: Annotated[str, Field(min_length=1, description="Absolute path to a USD file")],
    limit: Annotated[int, Field(ge=0, description="Maximum number of records to return (default 500)")] = 500,
) -> dict:
    """List every USD layer a scene depends on, following sublayers, references, payloads and Value Clips (clip layers and manifest) transitively, including arcs authored inside variants. Template clips (templateAssetPath) name a pattern rather than files and are not expanded, so their frame files are not listed. Use this to answer 'which files does this shot need' — for packaging, transfer, or auditing broken paths. Each record gives the authored asset_path, the absolute resolved_path, a resolved state ('ok', 'missing', 'unreadable', 'uri', 'expression'), its depth, and introduced_by: the layer that declares it, which is where a broken path has to be fixed. A resolver URI or an unexpanded expression variable reports resolved_path null and is not recursed into. Differs from usd_read_composition_arcs, which reads only what a single layer declares, grouped by arc type."""
    try:
        return read_layer_dependencies(path, limit=limit)
    except (FileNotFoundError, UsdOpenError) as e:
        raise _usd_error(e) from e


def usd_read_render_settings(
    path: Annotated[str, Field(min_length=1, description="Absolute path to a USD file")],
    load_payloads: Annotated[bool, Field(description="Load USD payloads. Required if the render prims are defined inside a payload. Default: false.")] = False,
) -> dict:
    """Find the RenderSettings and RenderProduct prims in a USD scene and report what a render driven by each would actually use: resolution, camera, product names and paths, AOVs (RenderVars), and any renderer-specific settings such as karma:global:* that the scene authored. Each attribute says where its value came from — 'authored' on the prim, 'inherited' from the RenderSettings that targets the product, or 'fallback' meaning the schema default rather than scene data. That distinction matters because raw USD does not resolve the inheritance: read directly, an unauthored product resolution is 2048x1080 regardless of its settings. This tool resolves it and reports 'inherited'; only 'fallback' means nothing in the scene set the value. An animated attribute reports its first sample, with frame_used naming the frame. Products are nested under the settings targeting them; products nothing targets appear in orphan_products. Payloads are not loaded by default, so render prims defined inside one are absent unless load_payloads is set."""
    try:
        return read_render_settings(path, load_payloads=load_payloads)
    except (FileNotFoundError, UsdOpenError) as e:
        raise _usd_error(e) from e


def usd_write_layer_metadata(
    path: Annotated[str, Field(min_length=1, description="Absolute path to an existing USD file to edit")],
    metadata: Annotated[dict, Field(description="Map of metadata field name to new value. Allowed fields: defaultPrim, startTimeCode, endTimeCode, framesPerSecond, timeCodesPerSecond, metersPerUnit, upAxis, customLayerData, expressionVariables. Value null clears the field.")],
    output_path: Annotated[OptionalStr, Field(description="Optional. If given, export the modified layer to this path (must not already exist) instead of saving in-place. The source file is not touched. Relative asset paths are rewritten to name the same files from there, and listed in rebased_paths.")] = None,
) -> dict:
    """Update layer-level metadata on a USD layer. Only fields present in the 'metadata' argument are touched; unmentioned fields are left as-is. A field value of null clears the field back to its unauthored state. Dict-valued fields (customLayerData / expressionVariables) are fully replaced. By default the file is saved in-place; pass 'output_path' to export to a new file instead (source is not touched, and the extension determines format — so this can also convert .usda <-> .usdc). expressionVariables values are restricted to str / bool / int / homogeneous list of those. Lists in customLayerData must hold only strings, only booleans or only numbers, and null is not allowed inside a dict."""
    try:
        return write_layer_metadata(path, metadata, output_path=output_path)
    except (FileNotFoundError, UsdOpenError) as e:
        raise _usd_error(e) from e


def usd_create_expressions_layer(
    output_path: Annotated[str, Field(min_length=1, description="Absolute path to the new USD layer (must not exist)")],
    expression_variables: Annotated[dict, Field(description="Non-empty dict of variable name to value")],
) -> dict:
    """Create a new USD layer at output_path containing ONLY the given expressionVariables metadata (no prims, no other layer metadata). Useful for pipeline config layers that are sublayered or referenced by other USDs to inject variables. expression_variables values are restricted to str / bool / int / homogeneous list of those. output_path must not already exist; file format is determined by the extension (.usd / .usda / .usdc)."""
    try:
        return create_expressions_layer(output_path, expression_variables)
    except (FileNotFoundError, UsdOpenError) as e:
        raise _usd_error(e) from e


def usd_replace_anchors(
    path: Annotated[str, Field(min_length=1, description="Absolute path to a USD file to modify")],
    replacements: Annotated[dict[str, str], Field(description="Map of {old_asset_path: new_asset_path}. Keys must match the exact strings stored in the USD file (as returned by usd_read_composition_arcs).")],
) -> dict:
    """Replace multiple anchor asset paths (sublayers, references, payloads) in a single USD layer file in one operation. Edits the file in-place. Use usd_read_composition_arcs first to inspect existing anchors."""
    try:
        return replace_anchors(path, replacements)
    except (FileNotFoundError, UsdOpenError) as e:
        raise _usd_error(e) from e


def usd_add_sublayers(
    path: Annotated[str, Field(min_length=1, description="Absolute path to an existing USD file to edit")],
    sublayers: Annotated[list[str], Field(min_length=1, description="Non-empty list of sublayer asset path strings to add. Stored as-is — pass the exact string you want to appear in subLayerPaths.")],
    position: Annotated[Literal["prepend", "append"], Field(description="'prepend' = insert at the top of subLayerPaths (strongest); 'append' = insert at the bottom (weakest).")],
    output_path: Annotated[OptionalStr, Field(description="Optional. If given, export the modified layer to this path (must not already exist) instead of saving in-place. The source file is not touched. Relative asset paths are rewritten to name the same files from there, and listed in rebased_paths.")] = None,
) -> dict:
    """Add one or more sublayer asset paths to a USD layer's subLayerPaths list. position='prepend' puts the new entries at the top (strongest), so for input ['A','B','C'] the final list is ['A','B','C', ...existing]. position='append' puts them at the bottom (weakest), so final = [...existing, 'A','B','C']. Entries whose string is already present are skipped (no-op) and reported in 'skipped'; anonymous identifiers (starting with 'anon:') are rejected. By default the file is saved in-place; pass 'output_path' to export to a new file instead (source is not touched, must not already exist; extension decides format)."""
    try:
        return add_sublayers(path, sublayers, position, output_path=output_path)
    except (FileNotFoundError, UsdOpenError) as e:
        raise _usd_error(e) from e


def usd_insert_sublayers(
    path: Annotated[str, Field(min_length=1, description="Absolute path to an existing USD file to edit")],
    sublayers: Annotated[list[str], Field(min_length=1, description="Non-empty list of sublayer asset path strings to insert (stored as-is).")],
    index: Annotated[int, Field(ge=0, strict=True, description="0-based insertion index. Must be in [0, len(existing_subLayerPaths)] inclusive.")],
    output_path: Annotated[OptionalStr, Field(description="Optional. If given, export the modified layer to this path (must not already exist) instead of saving in-place. The source file is not touched. Relative asset paths are rewritten to name the same files from there, and listed in rebased_paths.")] = None,
) -> dict:
    """Insert one or more sublayer asset paths at an explicit position in a USD layer's subLayerPaths. 'index' is 0-based against the current list length: 0 = top (strongest, same as usd_add_sublayers prepend), len(existing) = bottom (weakest, same as append). Values outside [0, len] — including negatives — raise. Multiple entries inserted at index i preserve input order and land at i, i+1, i+2, ... Same dedup and anonymous-identifier rejection as usd_add_sublayers. By default saves in-place; pass 'output_path' to export to a new file instead."""
    try:
        return insert_sublayers(path, sublayers, index, output_path=output_path)
    except (FileNotFoundError, UsdOpenError) as e:
        raise _usd_error(e) from e


def usd_remove_sublayers(
    path: Annotated[str, Field(min_length=1, description="Absolute path to an existing USD file to edit")],
    sublayers: Annotated[list[str], Field(min_length=1, description="Non-empty list of sublayer asset path strings to remove (exact string match).")],
    output_path: Annotated[OptionalStr, Field(description="Optional. If given, export the modified layer to this path (must not already exist) instead of saving in-place. The source file is not touched. Relative asset paths are rewritten to name the same files from there, and listed in rebased_paths.")] = None,
) -> dict:
    """Remove one or more sublayer asset paths from a USD layer's subLayerPaths list. Matches the exact stored strings (same strings returned by usd_read_composition_arcs). Entries not found are silently skipped and reported in 'not_found' — no error is raised, so partial removals always succeed. By default the file is saved in-place; pass 'output_path' to export to a new file instead (source is not touched)."""
    try:
        return remove_sublayers(path, sublayers, output_path=output_path)
    except (FileNotFoundError, UsdOpenError) as e:
        raise _usd_error(e) from e


def usd_stitch_clips(
    filepath_template: Annotated[str, Field(min_length=1, description="Per-frame path template. Supports {frame:04d} or $F4 format.")],
    primpath: Annotated[str, Field(min_length=1, description="Target prim path on the stage, e.g. /Geometry")],
    output_path: Annotated[str, Field(min_length=1, description="Absolute output path (.usd / .usda / .usdc)")],
    frame_range: Annotated[tuple[int, int], Field(description="Source file frame range [start, end] (inclusive)")],
    scene_range: Annotated[tuple[int, int] | None, Field(description="Scene timeline frame range [start, end]. Defaults to frame_range.")] = None,
    loop: Annotated[bool, Field(description="Loop file frames to fill scene_range. Default: false")] = False,
    clip_set: Annotated[str, Field(description='USD Clip Set name. Default: "default"')] = "default",
    clip_primpath: Annotated[OptionalStr, Field(description="Prim path inside clip files. Defaults to primpath.")] = None,
    strict: Annotated[bool, Field(description="Abort if any source file is missing. Default: false")] = False,
    gen_topology: Annotated[bool, Field(description="Auto-generate topology.usd. Default: true")] = True,
    gen_manifest: Annotated[bool, Field(description="Auto-generate manifest.usd. Default: true")] = True,
    probe_frame: Annotated[int | None, Field(description="Frame used to generate topology/manifest. Defaults to first frame of frame_range.")] = None,
    auto_detect_prim: Annotated[bool, Field(description="Report the animated child prims under primpath in 'animated_prims'. Informational only: the clips always target primpath / clip_primpath. Default: true")] = True,
    fps: Annotated[float | None, Field(gt=0, allow_inf_nan=False, description="Output stage FPS. Auto-detected from probe frame if omitted.")] = None,
) -> dict:
    """Stitch per-frame USD cache files into a single USD Value Clips stage. Automatically generates topology.usd and manifest.usd alongside the output. Supports frame looping, custom clip sets, and reports which child prims are animated."""
    try:
        return stitch_clips(
            filepath_template=filepath_template,
            primpath=primpath,
            output_path=output_path,
            frame_range=frame_range,
            scene_range=scene_range,
            loop=loop,
            clip_set=clip_set,
            clip_primpath=clip_primpath,
            strict=strict,
            gen_topology=gen_topology,
            gen_manifest=gen_manifest,
            probe_frame=probe_frame,
            auto_detect_prim=auto_detect_prim,
            fps=fps,
        )
    except (FileNotFoundError, StitchClipsError) as e:
        raise _usd_error(e) from e


# ---------------------------------------------------------------------------
# Error helper
# ---------------------------------------------------------------------------

def _usd_error(e: Exception) -> MCPError:
    code = types.INVALID_PARAMS if isinstance(e, FileNotFoundError) else types.INVALID_REQUEST
    return MCPError(code, str(e))
