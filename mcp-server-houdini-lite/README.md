# houdini-lite

A lightweight [MCP](https://modelcontextprotocol.io/) server for Houdini pipeline tools. **No Houdini installation required** — reads `.bgeo.sc` files directly via Blosc decompression and BJSON parsing. Inspects `.bgeo.sc` geometry caches (attributes, geometry type, metadata) and USD scene files without loading full geometry into memory.

**Why it reads far more than it writes.** This server was built to support an AI agent *writing* Houdini tools, not to drive Houdini itself. The agent needs to check what the tool it is building actually produced, and it needs that answer in milliseconds without a Houdini session in the loop — so verification is the common operation and most of the surface is read-only. Writing is confined to layer-level composition (sublayers, layer metadata, expression variables) and stitching per-frame caches into Value Clips stages.

---

## Testing

```bash
uv sync --group dev
uv run pytest
```

What the bgeo stitcher writes has to match Houdini's own bgeo USD plugin, which only runs inside Houdini. With an installation at hand, compare the two value by value:

```bash
hython tests/verify_houdini_clips.py
```

`--write-fixtures` regenerates the recorded plugin output that `tests/test_bgeo_usd_mapping.py` checks without Houdini.

---

## Tools

### bgeo

#### `bgeo_read_header`

Reads point and primitive counts from a single `.bgeo.sc` file.

**Input**

| Parameter | Type | Description |
|-----------|------|-------------|
| `path` | string | Absolute path to a `.bgeo.sc` or uncompressed `.bgeo` file |

**Output** (JSON)

```json
{
  "path": "/path/to/file.bgeo.sc",
  "version": -1,
  "npoints": 1500000,
  "nprims": 1
}
```

`version: -1` indicates Houdini Binary JSON format (Houdini 18+), which has no numeric version field.

---

#### `bgeo_inspect`

Reads rich metadata from a single `.bgeo.sc` file without loading geometry.
Point data is skipped and only the Blosc chunks around it are decompressed, so it is fast even for multi-GB files.

**Input**

| Parameter | Type | Description |
|-----------|------|-------------|
| `path` | string | Absolute path to a `.bgeo.sc` or uncompressed `.bgeo` file |

**Output** (JSON)

```json
{
  "path": "/cache/sim.1001.bgeo.sc",
  "complete": true,
  "incomplete_reason": null,
  "fileversion": "21.0.512",
  "npoints": 7954138,
  "nprims": 0,
  "nvertices": 0,
  "info": {
    "software": "Houdini 21.0.512",
    "date": "2026-04-02 18:06:01",
    "timetocook": 36.6,
    "primcount_summary": "4 VDBs",
    "attribute_summary": "11 point attributes:\tv, foam, ..."
  },
  "prim_types": ["VDB"],
  "prim_paths": [],
  "attributes": {
    "point": [
      { "name": "P",    "size": 3, "storage": "fpreal32", "values": null },
      { "name": "foam", "size": 1, "storage": "fpreal16", "values": null }
    ],
    "prim": [
      { "name": "name", "size": 1, "storage": "string", "values": ["density", "flame"] }
    ],
    "vertex": [],
    "detail": [
      { "name": "varmap", "size": 7, "storage": "string", "values": ["dopobject -> DOPOBJECT"] }
    ]
  }
}
```

`values` is a `list[str]` for string-type attributes; `null` for numeric types, whose data is skipped. A string attribute reports `storage: "string"`; the file itself stores it as an `int32` index table.

`complete` says whether the whole file was walked. It is `false` for a cache with too many packed primitives to read them all, for one that is damaged, and for the classic V5 format; `incomplete_reason` says which. Counts come before the attributes and stay exact. Entries with `size` and `storage` both `null` were recovered from `info.attribute_summary`, and `prim_types` / `prim_paths` may be partial. A `.bgeo.sc` cut short, for example by a full disk, is an error.

---

#### `bgeo_list_sequence`

Scans a directory for numbered `.bgeo.sc` files and **groups them into sequences by base name** (the filename portion before the frame number). Multiple coexisting sequences in one directory are returned separately. Files whose frame number cannot be extracted are reported in `unmatched`. Does not open any geometry file.

**Input**

| Parameter | Type | Description |
|-----------|------|-------------|
| `directory` | string | Directory containing the cache files |
| `pattern` | string | Glob pattern (default: `*.bgeo.sc`) |

**Output** (JSON)

```json
{
  "directory": "/path/to/cache",
  "sequence_count": 2,
  "sequences": [
    {
      "base_name": "flip",
      "frame_count": 240,
      "frame_range": { "first": 1001, "last": 1240 },
      "total_size_bytes": 42949672960,
      "frames": [
        { "frame": 1001, "filename": "flip.1001.bgeo.sc", "size_bytes": 178257920 }
      ]
    },
    {
      "base_name": "pyro",
      "frame_count": 120,
      "frame_range": { "first": 1001, "last": 1120 },
      "total_size_bytes": 1234567,
      "frames": [
        { "frame": 1001, "filename": "pyro.1001.bgeo.sc", "size_bytes": 10000 }
      ]
    }
  ],
  "unmatched": []
}
```

---

### VDB

#### `vdb_inspect`

Parses the binary header of an OpenVDB (`.vdb`) file using only the Python standard library — **no `pyopenvdb` and no Houdini required**. Returns each grid's name, raw grid type, a friendly type label, and any instance parent name. Also returns file-level metadata (the standard OpenVDB header `MetaMap`). No voxel data is loaded.

**Input**

| Parameter | Type | Description |
|-----------|------|-------------|
| `path` | string | Absolute path to a `.vdb` file |

**Output** (JSON)

```json
{
  "path": "/cache/sim.1001.vdb",
  "file_version": 224,
  "library_version": [12, 0],
  "uuid": "4B7928FA-C534-A025-7306-DAD9E5618DA5",
  "metadata": [
    { "key": "creator", "type": "string", "value": "Houdini 21.0.559/GEO_VDBTranslator" }
  ],
  "grid_count": 3,
  "grids": [
    { "name": "burn",        "grid_type": "Tree_float_5_4_3",           "friendly_type": "FloatGrid  (32-bit)",            "instance": "" },
    { "name": "temperature", "grid_type": "Tree_float_5_4_3_HalfFloat", "friendly_type": "FloatGrid  (saved as 16-bit half)", "instance": "" },
    { "name": "v",           "grid_type": "Tree_vec3s_5_4_3",           "friendly_type": "Vec3SGrid  (32-bit)",            "instance": "" }
  ]
}
```

Known grid types are mapped to friendly labels (`FloatGrid`, `Vec3SGrid`, etc.); unknown types fall back to the raw `Tree_*` string. File-level metadata values are decoded for common types (`string`, `int32`, `int64`, `float`, `double`, `bool`, `vec3i`, `vec3s`, `vec3d`); other known fixed-width types are skipped with `value: null`.

#### `vdb_stitch_volume_usd`

Stitches a numbered `.vdb` sequence into a single USD file containing a `UsdVol.Volume` with one `UsdVol.OpenVDBAsset` child per grid. The `filePath`, `fieldName`, and `fieldIndex` attributes are time-sampled across `frame_range`. Grids are auto-detected from the probe frame unless an explicit list is given. **No Houdini required. This tool writes files to disk.**

**Input**

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `filepath_template` | string | yes | Per-frame template; supports `{frame:04d}` or `$F4` format. One without a frame token is rejected when the range has more than one frame |
| `output_path` | string | yes | Absolute output path (`.usd` / `.usda` / `.usdc`). Must not already exist. |
| `frame_range` | `[int, int]` | yes | `[start, end]` frame range (inclusive) |
| `volume_name` | string | yes | Name of the `UsdVol.Volume` prim (single path segment) |
| `parent_primpath` | string | yes | Absolute USD path to the parent Xform, e.g. `/scene`. Created if missing. |
| `probe_frame` | integer | no | Frame used to detect grids. Defaults to start of `frame_range` |
| `grids` | string[] | no | Explicit grid names to include. Defaults to all grids from probe |
| `strict` | boolean | no | Abort if any source file is missing. Default: `false` |

**Output** (JSON)

```json
{
  "status": "ok",
  "output_path": "/scene/smoke.usda",
  "volume_primpath": "/scene/smoke",
  "grids": [
    { "grid_name": "burn",        "prim_path": "/scene/smoke/burn" },
    { "grid_name": "temperature", "prim_path": "/scene/smoke/temperature" },
    { "grid_name": "v",           "prim_path": "/scene/smoke/v" }
  ],
  "frame_range": [1, 12],
  "frame_count": 12,
  "probe_frame": 1,
  "probe_path": "/cache/sim.1.vdb",
  "missing_files": []
}
```

The output USD declares `field:<grid_name>` relationships from the Volume to each `OpenVDBAsset`, and writes time samples on the stage's start/end time codes. `filePath` is written exactly as resolved by `filepath_template` — use a relative template if you want a portable output.

#### `vdb_list_sequence`

Scans a directory for numbered `.vdb` files and **groups them into sequences by base name**, same shape as `bgeo_list_sequence`. Useful when a single directory holds multiple coexisting VDB sequences.

**Input**

| Parameter | Type | Description |
|-----------|------|-------------|
| `directory` | string | Directory to scan |
| `pattern` | string | Glob pattern (default: `*.vdb`) |

**Output** (JSON)

```json
{
  "directory": "/cache/vdb",
  "sequence_count": 3,
  "sequences": [
    {
      "base_name": "sphere",
      "frame_count": 12,
      "frame_range": { "first": 1, "last": 12 },
      "total_size_bytes": 2881896,
      "frames": [
        { "frame": 1,  "filename": "sphere.1.vdb",  "size_bytes": 240158 },
        { "frame": 2,  "filename": "sphere.2.vdb",  "size_bytes": 240158 }
      ]
    }
  ],
  "unmatched": []
}
```

Per-sequence `frames` is always fully populated (length equal to `frame_count`); the example above is abridged to a single sequence with two frames.

---

### USD

#### `usd_read_layer_metadata`

Reads **all standard layer-level metadata** from a single USD layer without composition: `defaultPrim`, `startTimeCode`, `endTimeCode`, `framesPerSecond`, `timeCodesPerSecond`, `metersPerUnit`, `upAxis`, `customLayerData`, and `expressionVariables`. Any field that has not been authored in the file is reported as `null` — this distinguishes "unauthored" from an authored zero or empty value.

**Input**

| Parameter | Type | Description |
|-----------|------|-------------|
| `path` | string | Absolute path to a `.usd`, `.usda`, `.usdc`, or `.usdz` file |

**Output** (JSON)

```json
{
  "path": "/path/to/file.usda",
  "format": "usda",
  "defaultPrim": "torus1",
  "startTimeCode": 1.0,
  "endTimeCode": 240.0,
  "framesPerSecond": 24.0,
  "timeCodesPerSecond": 24.0,
  "metersPerUnit": 1.0,
  "upAxis": "Y",
  "customLayerData": { "author": "chordee", "project": "my_project" },
  "expressionVariables": { "PROJECT": "demo", "SHOT": "010", "TAKE": 3 }
}
```

---

#### `usd_write_layer_metadata`

Updates layer-level metadata on a USD layer. **Only fields present in `metadata` are touched**; unmentioned fields are left as-is. A field value of `null` clears the field back to its unauthored state. Dict-valued fields (`customLayerData` / `expressionVariables`) are **fully replaced** — to merge, read first and pass the merged dict. **This tool writes files to disk.**

By default the file is saved in-place. Pass `output_path` to export to a new file instead (source is not touched, and the extension determines format — so this can also convert `.usda` ↔ `.usdc`).

Paths in the layer are relative to where it is saved, so exporting to another directory rewrites them to keep naming the same files: sublayers, references, payloads, Value Clips and asset attributes. `rebased_path_count` and `rebased_paths` (`{old: new}`, the first 50) report what changed. Absolute paths, resolver URIs, variable expressions and search paths found elsewhere are left alone. The sublayer tools do the same when given an `output_path`, except for the strings you pass them, which are stored as given.

**`customLayerData` value types**: `string`, `bool`, `number`, a nested dict, or a list holding only strings, only booleans or only numbers. A `null` inside a dict, a mixed list and a list of lists have no USD equivalent and are rejected before the file is touched.

**`expressionVariables` value-type restriction**: only `string`, `bool`, `int`, or homogeneous list of those. `float`, nested `dict`, and mixed lists are rejected (per OpenUSD Variable Expressions spec).

**Input**

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `path` | string | yes | Absolute path to an existing USD file to edit |
| `metadata` | object | yes | Map of metadata field name to new value. `null` clears the field. |
| `output_path` | string | no | If given, export to this path (must not exist) instead of saving in-place |

Allowed `metadata` fields: `defaultPrim`, `startTimeCode`, `endTimeCode`, `framesPerSecond`, `timeCodesPerSecond`, `metersPerUnit`, `upAxis`, `customLayerData`, `expressionVariables`.

**Output** (JSON)

```json
{
  "path":        "/path/to/file.usda",
  "output_path": "/path/to/file.usda",
  "mode":        "in_place",
  "applied": [
    { "field": "framesPerSecond",     "action": "set",   "new": 30.0 },
    { "field": "endTimeCode",         "action": "clear" },
    { "field": "expressionVariables", "action": "set",   "new": { "shot": "010" } }
  ]
}
```

`mode` is `"in_place"` or `"export"`; `output_path` equals `path` in in-place mode.

---

#### `usd_create_expressions_layer`

Creates a new USD layer at `output_path` containing **only** the given `expressionVariables` metadata (no prims, no other layer metadata). Useful for pipeline config layers that are sublayered or referenced by other USDs to inject variables. **This tool writes files to disk.**

`expression_variables` values are restricted to the same set as `usd_write_layer_metadata` (`str` / `bool` / `int` / homogeneous list of those). `output_path` must not already exist; file format is determined by the extension (`.usd` / `.usda` / `.usdc`).

**Input**

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `output_path` | string | yes | Absolute path to the new USD layer (must not exist) |
| `expression_variables` | object | yes | Non-empty dict of variable name to value |

**Output** (JSON)

```json
{
  "status": "ok",
  "output_path": "/abs/path/to/vars.usda",
  "expression_variables": { "PROJECT": "demo", "SHOT": "010", "TAKE": 3 }
}
```

---

#### `usd_read_hierarchy`

Reads the prim hierarchy from a **single layer only** — references, sublayers, and payloads are not resolved. Fastest option for a quick structural overview.

**Input**

| Parameter | Type | Description |
|-----------|------|-------------|
| `path` | string | Absolute path to a USD file |
| `max_depth` | integer | Max depth to return (0 = unlimited, default: 0) |
| `limit` | integer | Max prims to return (default: 1000). `total_prim_count` and `truncated` report what was cut; prims are listed parents first |

**Output** (JSON)

```json
{
  "path": "/path/to/file.usda",
  "composed": false,
  "prim_count": 2,
  "total_prim_count": 2,
  "truncated": false,
  "prims": [
    { "path": "/World",     "type": "Xform", "specifier": "def", "depth": 1 },
    { "path": "/World/geo", "type": "Mesh",  "specifier": "def", "depth": 2 }
  ]
}
```

---

#### `usd_read_hierarchy_composed`

Reads the fully composed prim hierarchy, resolving all references and sublayers. Payloads are deferred to keep memory usage low.

**Input**

| Parameter | Type | Description |
|-----------|------|-------------|
| `path` | string | Absolute path to a USD file |
| `max_depth` | integer | Max depth to return (0 = unlimited, default: 0) |
| `limit` | integer | Max prims to return (default: 1000). `total_prim_count` and `truncated` report what was cut; prims are listed parents first |

**Output** (JSON)

```json
{
  "path": "/path/to/assembly.usda",
  "composed": true,
  "prim_count": 45,
  "total_prim_count": 45,
  "truncated": false,
  "prims": [
    { "path": "/World",        "type": "Xform", "is_active": true, "depth": 1 },
    { "path": "/World/car",    "type": "Xform", "is_active": true, "depth": 2 },
    { "path": "/World/car/body","type": "Mesh",  "is_active": true, "depth": 3 }
  ]
}
```

Instances of one asset share their contents. These are listed once, under the first instance; every other instance is a single entry with `"contents_listed_under": "/path/of/the/first"`. `usd_read_cameras`, `usd_read_asset_paths` and `usd_read_render_settings` look inside instances the same way and report what they find there once.

---

#### `usd_read_composition_arcs`

Lists the direct composition arcs (sublayers, references, payloads) declared in a single USD layer, without performing composition.

**Input**

| Parameter | Type | Description |
|-----------|------|-------------|
| `path` | string | Absolute path to a USD file |

**Output** (JSON)

```json
{
  "path": "/path/to/file.usda",
  "sublayers": [
    "./lighting.usda"
  ],
  "sublayers_resolved": [
    { "asset_path": "./lighting.usda", "resolved_path": "/path/to/lighting.usda", "resolved": "ok" }
  ],
  "references": [
    { "prim_path": "/World/car", "asset_path": "./assets/car.usda", "target_prim_path": "",
      "resolved_path": "/path/to/assets/car.usda", "resolved": "ok" }
  ],
  "payloads": [
    { "prim_path": "/World/env", "asset_path": "omniverse://server/env.usda",
      "target_prim_path": "/Environment", "resolved_path": null, "resolved": "uri" }
  ]
}
```

`target_prim_path` is an empty string when the arc targets the default prim.

**Where an asset path points**

`asset_path` is always the string exactly as authored — that is what `usd_replace_anchors`, `usd_add_sublayers` and `usd_remove_sublayers` match on, so it is never rewritten. Alongside it, `resolved_path` says where that string leads and `resolved` says how confident that is:

| `resolved` | Meaning | `resolved_path` |
|---|---|---|
| `ok` | Anchored to the layer, and a file is there — a directory does not count | absolute path |
| `missing` | Anchored, but nothing at that location — usually why an arc fails to load | absolute path, so you can see where it looked |
| `unresolved` | A bare relative name that USD's search did not find; there is no single place it would have come from | `null` |
| `uri` | An asset-resolver scheme such as `omniverse://…` or `asset:…`; resolution belongs to the resolver, not to path arithmetic. A Windows drive letter is not a scheme | `null` |
| `expression` | Contains an unexpanded expression variable, so it is not a path yet | `null` |
| `internal` | An empty `asset_path`: the arc targets a prim in this layer stack, so there is no asset to locate | `null` |

An asset path may carry decorations that are not part of the filename — `:SDF_FORMAT_ARGS:fps=24` passes options to the file format, and `bundle.usdz[inner/mesh.usd]` names a layer inside a package. Those are stripped before resolution, so `resolved_path` points at the file on disk (`bundle.usdz`) while `asset_path` keeps the string as authored.

`sublayers` remains a plain list of authored strings; `sublayers_resolved` carries the same entries in the same order with the resolution attached.

`uri`, `expression` and `internal` are decided before any path arithmetic runs — those strings are not filesystem paths to begin with. USD's own `ComputeAbsolutePath` turns `omniverse://server/a.usd` into `omniverse:/server/a.usd`, a corrupted string rather than an answer, so reporting nothing is the honest result.

`unresolved` is different: the path arithmetic does run, and a bare relative name comes back unchanged because USD's search did not find it. There is no single location to report, so that case also yields `null`.

---

#### `usd_read_cameras`

Finds all Camera prims in a fully composed USD scene and reads their lens and projection attributes. Payloads are deferred to keep memory usage low.

**Input**

| Parameter | Type | Description |
|-----------|------|-------------|
| `path` | string | Absolute path to a USD file |
| `frame` | number | Time code for time-sampled attributes. Omit for the static/default value, or the first sample of an attribute that has nothing but samples |
| `limit` | integer | Max cameras to return (default: 200). `total_camera_count` and `truncated` report what was cut |

**Output** (JSON)

```json
{
  "path": "/path/to/shot.usd",
  "frame": 1001.0,
  "camera_count": 1,
  "total_camera_count": 1,
  "truncated": false,
  "cameras": [
    {
      "prim_path": "/World/cam_main",
      "is_active": true,
      "projection": "perspective",
      "focal_length": 50.0,
      "horizontal_aperture": 36.0,
      "vertical_aperture": 20.25,
      "horizontal_aperture_offset": 0.0,
      "vertical_aperture_offset": 0.0,
      "clipping_range": [0.1, 100000.0],
      "f_stop": 0.0,
      "focus_distance": 5.0,
      "shutter_open": -0.25,
      "shutter_close": 0.25,
      "frames_used": {}
    }
  ]
}
```

`frames_used` maps each field that was read at its first time sample, because no `frame` was given and it has no static value, to that frame: `{"focal_length": 1001.0}`. Pass `frame` to read an animated camera anywhere else.

---

#### `usd_read_prim_attributes`

Lists attributes on a USD prim with progressive disclosure. Stage is opened with payloads deferred by default — use `load_payloads: true` if the target prim lives inside a payload.

**Input**

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `path` | string | yes | Absolute path to a USD file |
| `prim_path` | string | yes | USD scene path of the prim (e.g. `/Geo/mesh`) |
| `detail` | string | no | `"names"` / `"types"` (default) / `"samples"` — controls how much info is returned per attribute |
| `filter` | string | no | Return only attributes whose name starts with this prefix (e.g. `"primvars:"`) |
| `limit` | integer | no | Maximum number of attributes to return (default: `200`) |
| `frame` | number | no | Time code used to evaluate `array_size`. Omit for default time. |
| `load_payloads` | boolean | no | Load USD payloads (default: `false`) |

**`detail` levels**

| Value | Fields returned per attribute |
|-------|-------------------------------|
| `"names"` | `name` |
| `"types"` | `name`, `type_name`, `variability`, `is_array`, `array_size` |
| `"samples"` | all of the above + `has_time_samples`, `time_sample_count` |

**Output** (JSON, `detail="samples"` example)

```json
{
  "path": "/cache/geo.usd",
  "prim_path": "/torus1/mesh_0",
  "detail": "samples",
  "attribute_count": 25,
  "total_attribute_count": 25,
  "truncated": false,
  "attributes": [
    {
      "name": "points",
      "type_name": "point3f[]",
      "variability": "varying",
      "is_array": true,
      "array_size": 1234,
      "has_time_samples": true,
      "time_sample_count": 100
    },
    {
      "name": "subdivisionScheme",
      "type_name": "token",
      "variability": "uniform",
      "is_array": false,
      "array_size": null,
      "has_time_samples": false,
      "time_sample_count": 0
    }
  ]
}
```

`array_size` is `null` if the attribute has no value (e.g. authored but never set). When `frame` is omitted and the attribute is time-sampled only, `array_size` is evaluated at the first available time sample. `total_attribute_count` reflects the untruncated count after filtering.

---

#### `usd_read_attribute_value`

Reads the value of a single named attribute on a USD prim. Stage is opened with payloads deferred by default.

**Input**

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `path` | string | yes | Absolute path to a USD file |
| `prim_path` | string | yes | USD scene path of the prim (e.g. `/Geo/mesh`) |
| `attribute_name` | string | yes | Attribute name (e.g. `"points"`, `"xformOp:translate"`) |
| `frame` | number | no | Time code to evaluate. Omit to use default time (falls back to first time sample if no default value exists). |
| `max_elements` | integer | no | Maximum array elements to return (default: `100`) |
| `load_payloads` | boolean | no | Load USD payloads (default: `false`) |

**Output** (JSON)

```json
{
  "path": "/cache/geo.usd",
  "prim_path": "/torus1/mesh_0",
  "attribute_name": "points",
  "type_name": "point3f[]",
  "frame": null,
  "frame_used": 1001.0,
  "array_total": 5000,
  "array_truncated": true,
  "value": [
    [0.1, 0.2, 0.3],
    [0.4, 0.5, 0.6]
  ]
}
```

`frame` reflects the requested input (`null` = default time). `frame_used` is the time actually evaluated — it differs from `frame` when the fallback to the first time sample fires. `array_total` and `array_truncated` are `null` for non-array attributes.

**Supported value types**

| USD / Gf type | JSON representation |
|---------------|---------------------|
| `bool`, `int`, `float`, `string`, `token` | native JSON scalar |
| `Gf.Vec*` | `[x, y, z, ...]` |
| `Gf.Matrix*` | nested list, row-major |
| `Gf.Quat*` | `[real, ix, iy, iz]` |
| `Gf.Range*` | `[min, max]` |
| `Sdf.AssetPath` | resolved path string |
| `Sdf.ValueBlock` | `null` |
| `Vt.Array` | list of elements (truncated to `max_elements`) |
---

#### `usd_read_asset_paths`

Finds every file a USD scene points at — shader textures, light HDRIs, VDB caches — and reports whether each one is actually on disk. Use this to audit a scene for broken paths; the alternative is one `usd_read_prim_attributes` plus one `usd_read_attribute_value` per shader.

The scan is by **attribute type**, not by prim type: any attribute typed `asset` or `asset[]` is reported. This matters because a `DomeLight` is not a `UsdShade.Shader`, so a shader-only walk would silently omit the HDRI of a lighting scene. Each record carries a `kind` so callers can narrow to just the textures.

Resolution goes through the composed stage, so a texture referenced from another layer anchors against **that layer**, not the root — matching what a renderer will do.

**Input**

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `path` | string | yes | Absolute path to a USD file |
| `prim_path` | string | no | Absolute prim path to walk from (default: `/`, the whole stage) |
| `kind` | string | no | Keep only `"texture"`, `"light"`, `"volume"` or `"other"`. Omit for all. |
| `limit` | integer | no | Maximum records returned (default: `500`) |
| `load_payloads` | boolean | no | Load USD payloads. Required when materials live inside a payload (default: `false`) |

**Output** (JSON)

```json
{
  "path": "/shots/sh010/look.usda",
  "prim_path": "/",
  "asset_count": 3,
  "truncated": false,
  "assets": [
    {
      "prim_path": "/mtl/surface/diffuse",
      "attribute": "inputs:file",
      "frame": null,
      "asset_path": "./tex/albedo.<UDIM>.exr",
      "resolved_path": null,
      "resolved": "udim",
      "kind": "texture"
    },
    {
      "prim_path": "/lights/dome",
      "attribute": "inputs:texture:file",
      "frame": null,
      "asset_path": "./hdri/studio.exr",
      "resolved_path": "/shots/sh010/hdri/studio.exr",
      "resolved": "ok",
      "kind": "light"
    },
    {
      "prim_path": "/vol/density",
      "attribute": "filePath",
      "frame": 1001.0,
      "asset_path": "./cache/smoke.1001.vdb",
      "resolved_path": null,
      "resolved": "missing",
      "kind": "volume"
    }
  ]
}
```

**`resolved` states**

| State | Meaning | `resolved_path` |
|-------|---------|-----------------|
| `ok` | The resolver found the file | absolute path |
| `missing` | Authored, but nothing resolves — the usual sign of a broken path | `null` |
| `udim` | A `<UDIM>` template. The resolver never expands the token, so this is **not** a missing file; the tiles are not checked individually. | `null` |
| `uri` | A resolver scheme such as `omniverse://`, left to the resolver | `null` |
| `expression` | An unexpanded expression variable, so not a path yet | `null` |

**`kind` values**

| Kind | What declares it |
|------|------------------|
| `texture` | An `inputs:*` attribute on a `UsdShade.Shader` |
| `light` | Any asset attribute on a prim with `UsdLux.LightAPI` — a DomeLight HDRI is the common case |
| `volume` | A `UsdVol.OpenVDBAsset` prim |
| `other` | Any remaining asset-valued attribute |

`asset_path` is always the string exactly as authored. `asset_count` is the total found before `limit` was applied.

An attribute's default value and its time samples are both reported — one record each, with `frame` holding the sample time and `null` marking the default. A cache sequence authors a different path per frame, so reading only the default would report one file for a sequence of hundreds; and where an attribute carries both, the default is still an authored path whose file can be missing, even though the samples shadow it at every numeric time code.

---

#### `usd_read_layer_dependencies`

Follows sublayers, references, payloads and Value Clips (each clip layer and the manifest) **transitively**, including arcs authored inside variants, and lists every USD layer the scene needs. Template clips (`templateAssetPath`) name a pattern rather than files and are not expanded. Use this for packaging, transfer, or auditing broken paths.

**How this differs from `usd_read_composition_arcs`.** They overlap on the direct dependencies and neither replaces the other:

| | `usd_read_composition_arcs` | `usd_read_layer_dependencies` |
|---|---|---|
| Depth | the given layer only | the whole tree |
| Grouping | by arc type (sublayer / reference / payload) | one flat, de-duplicated list |
| Paths | authored string **and** resolved path, per arc | authored string **and** resolved path, per layer — `null` for a resolver URI |
| Use it for | rewriting anchors — the authored strings are what `usd_replace_anchors` matches on | collecting files — a layer reachable only through another layer appears only here |

**Input**

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `path` | string | yes | Absolute path to a USD file |
| `limit` | integer | no | Maximum records returned (default: `500`) |

**Output** (JSON)

```json
{
  "path": "/shots/sh010/shot.usda",
  "dependency_count": 3,
  "missing_count": 1,
  "truncated": false,
  "dependencies": [
    {
      "asset_path": "./layers/anim.usda",
      "resolved_path": "/shots/sh010/layers/anim.usda",
      "resolved": "ok",
      "depth": 1,
      "introduced_by": "/shots/sh010/shot.usda"
    },
    {
      "asset_path": "../../assets/hero/hero.usda",
      "resolved_path": "/assets/hero/hero.usda",
      "resolved": "ok",
      "depth": 2,
      "introduced_by": "/shots/sh010/layers/anim.usda"
    },
    {
      "asset_path": "./groom_v3.usda",
      "resolved_path": "/assets/hero/groom_v3.usda",
      "resolved": "missing",
      "depth": 3,
      "introduced_by": "/assets/hero/hero.usda"
    }
  ]
}
```

| `resolved` | Meaning | `resolved_path` |
|------------|---------|-----------------|
| `ok` | The layer opened | absolute path |
| `missing` | Nothing at that location | absolute path, so you can see where it looked |
| `unreadable` | A file is there but USD cannot open it — a `.bgeo.sc` referenced without Houdini's file format plugin, or a corrupt layer. Not recursed into, not counted in `missing_count` | absolute path |
| `uri` | A resolver scheme such as `omniverse://`, left to the resolver and not recursed into | `null` |
| `expression` | An unexpanded expression variable, so not a path yet | `null` |

`asset_path` is the string exactly as authored; `depth` is `1` for a direct dependency of `path` and counts the shortest route to anything deeper. `introduced_by` names the layer that declares the dependency — for a `missing` entry that is the file you have to edit, which a flat list of paths cannot tell you.

A resolver URI is classified **before** any path arithmetic, and `missing_count` does not include one. `Sdf.Layer.ComputeAbsolutePath` rewrites `omniverse://server/a.usd` as `omniverse:/server/a.usd`, dropping a slash; reporting that would name a location the resolver never gave, and opening it fails, so the layer would also be blamed as missing.

Cycles terminate: each layer is visited once, and the root never appears as its own dependency. Every path is reported with forward slashes, including on Windows — USD reports an opened layer's `realPath` and a computed path for one it could not open, and those two disagree on the separator.

---

#### `usd_read_render_settings`

Finds the `RenderSettings` and `RenderProduct` prims in a scene and reports what a render driven by each would actually use — resolution, camera, output paths, AOVs, and whatever renderer-specific settings the scene authored (`karma:global:*` and friends).

**Why every value carries a source.** USD does not resolve render inheritance for you. A `RenderProduct` that does not author its own resolution returns the *schema fallback* of `2048x1080`, not the resolution of the `RenderSettings` that targets it:

```python
product.GetResolutionAttr().Get()          # (2048, 1080)  -- the fallback
product.GetResolutionAttr().HasAuthoredValue()  # False
settings.GetResolutionAttr().Get()         # (1920, 1080)  -- what actually renders
```

A number that looks like a real setting and is not one. Each attribute therefore reports `authored`, `inherited` or `fallback`. One that has nothing but time samples reports its first, with the frame in `frame_used`.

**Input**

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `path` | string | yes | Absolute path to a USD file |
| `load_payloads` | boolean | no | Load USD payloads. Required when the render prims live inside one (default: `false`) |

**Output** (JSON)

```json
{
  "path": "/shots/sh010/shot.usda",
  "default_render_settings_prim": "/Render/rendersettings",
  "render_settings": [
    {
      "prim_path": "/Render/rendersettings",
      "camera": "/cameras/shotcam",
      "attributes": {
        "resolution": { "value": [1920, 1080], "source": "authored" },
        "pixelAspectRatio": { "value": 1.0, "source": "fallback" },
        "karma:global:samplesperpixel": { "value": 9, "source": "authored" }
      },
      "products": [
        {
          "prim_path": "/Render/Products/beauty",
          "product_name": "render/beauty.exr",
          "product_type": "raster",
          "camera": "/cameras/shotcam",
          "camera_source": "inherited",
          "attributes": {
            "resolution": { "value": [1920, 1080], "source": "inherited" }
          },
          "vars": [
            { "prim_path": "/Render/Vars/Ci", "data_type": "color3f",
              "source_name": "Ci", "source_type": "raw" }
          ],
          "missing_var_targets": []
        }
      ],
      "missing_product_targets": []
    }
  ],
  "orphan_products": []
}
```

**`source` values**

| Source | Meaning |
|--------|---------|
| `authored` | Set on this prim |
| `inherited` | Not set here; taken from the `RenderSettings` that targets this product |
| `fallback` | Set nowhere — this is the schema default, not scene data |

**Which attributes appear.** The attributes a product inherits — everything `RenderSettings` and `RenderProduct` have in common — are always present, because their fallbacks are what the renderer will use. Everything else appears only when authored, which surfaces renderer-specific settings without padding the result with defaults nobody set. The inheritable set is derived from the schema at runtime rather than hardcoded, so it stays correct across USD releases.

Prims are matched by schema type rather than by an exact type name, so a renderer shipping its own type derived from `RenderSettings` or `RenderProduct` is still found. A relationship target that cannot be used — either no prim is there, or the prim is not a `RenderProduct` / `RenderVar` — is reported in `missing_product_targets` / `missing_var_targets` rather than read as one or silently dropped.

**Nesting, and products nothing targets.** Products are listed under the settings that target them. This is not presentation: a product's unauthored values come from the settings, so a product targeted by two settings prims genuinely has two resolutions and appears under each with the right one — a flat list would have to discard a correct answer. A product no settings targets is listed in `orphan_products`, where every unauthored value reports `fallback` because there is nothing to inherit from. Such products are found by prim type, so they cannot be missed by following relationships alone.

**Payloads are not loaded by default.** Render prims defined inside a payload are simply absent from the result, which is indistinguishable from a scene that declares no render settings — set `load_payloads` when the render prims may live inside one.

Array values are reported as `{"_array_total": n, "_truncated": bool, "values": [...]}`, capped at 100 elements so one long authored array cannot dominate the response.

`default_render_settings_prim` is the stage's `renderSettingsPrimPath` metadata — which settings a render uses by default — and is `null` when unauthored rather than guessed.

---

#### `usd_replace_anchors`

Replaces multiple anchor asset paths (sublayers, references, payloads) in a single USD layer file in one operation. **Edits the file in-place.** Use `usd_read_composition_arcs` first to inspect existing anchor strings.

The `replacements` map is applied as-is — the tool performs a pure string substitution, all of it at once, so `{"a.usd": "b.usd", "b.usd": "a.usd"}` swaps two paths. A map that would list one sublayer twice is rejected. Whether the new paths are absolute or relative (and relative to what) is entirely up to the caller.

**Input**

| Parameter | Type | Description |
|-----------|------|-------------|
| `path` | string | Absolute path to a USD file to modify |
| `replacements` | object | `{old_asset_path: new_asset_path}`. Keys must match the exact strings stored in the file (as returned by `usd_read_composition_arcs`) |

**Output** (JSON)

```json
{
  "path": "/path/to/shot.usda",
  "replaced": [
    { "type": "sublayer",   "old": "./lighting.usda",      "new": "./lighting_v2.usda" },
    { "type": "reference",  "prim_path": "/World/car",     "old": "./assets/car.usda",  "new": "/abs/assets/car_v2.usda" },
    { "type": "payload",    "prim_path": "/World/env",     "old": "./env.usda",          "new": "./env_v2.usda" }
  ],
  "total_replaced": 3
}
```

`type` is one of `"sublayer"`, `"reference"`, or `"payload"`. Reference and payload entries include `prim_path` indicating where in the layer the arc is declared. Anchors whose `old` key is not found in the file are silently skipped and do not appear in `replaced`.

---

#### `usd_add_sublayers`

Adds one or more sublayer asset paths to a USD layer's `subLayerPaths` list. **This tool writes files to disk.**

USD `subLayerPaths` is **strongest-first**:

- `position: "prepend"` puts new entries at the top — for input `["A","B","C"]` the final list is `["A","B","C", ...existing]`, so `A` becomes the strongest.
- `position: "append"` puts them at the bottom — final `= [...existing, "A","B","C"]`, with `A` stronger than `B` and `C` but all weaker than the existing entries.

Entries whose string is already present in `subLayerPaths` are skipped (no-op) and reported in `skipped` — including duplicates within the input list itself. Anonymous layer identifiers (strings starting with `anon:`) are rejected.

By default the file is saved in-place. Pass `output_path` to export to a new file instead (source is not touched; extension decides format).

**Input**

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `path` | string | yes | Absolute path to an existing USD file to edit |
| `sublayers` | string[] | yes | Non-empty list of sublayer asset path strings to add (stored as-is) |
| `position` | string | yes | `"prepend"` (strongest first) or `"append"` (weakest last) |
| `output_path` | string | no | If given, export to this path (must not exist) instead of saving in-place |

**Output** (JSON)

```json
{
  "path":        "/path/to/main.usd",
  "output_path": "/path/to/main.usd",
  "mode":        "in_place",
  "position":    "prepend",
  "added":       ["./vars.usda", "./override.usda"],
  "skipped":     [],
  "final_sublayers": ["./vars.usda", "./override.usda", "./existing.usda"]
}
```

`final_sublayers` is the complete `subLayerPaths` list after the write (strongest-first).

---

#### `usd_insert_sublayers`

Inserts one or more sublayer asset paths at an explicit position in a USD layer's `subLayerPaths`. Use this when `prepend` / `append` aren't enough — e.g. you need a new layer to sit between two existing entries. **This tool writes files to disk.**

`index` is 0-based against the current `subLayerPaths` length:

- `index = 0` → top (strongest, equivalent to `usd_add_sublayers` with `position: "prepend"`)
- `index = len(existing)` → bottom (weakest, equivalent to `position: "append"`)
- `0 < index < len(existing)` → between existing entries

Values outside `[0, len(existing)]` — including **any negative value** — raise. There is no Python-style negative indexing.

Multiple entries inserted at index `i` preserve input order: they land at indices `i`, `i+1`, `i+2`, ... and entries originally at `i` and beyond shift down. So inserting `["A","B","C"]` at index 1 of `["X","Y","Z"]` produces `["X","A","B","C","Y","Z"]`.

Same dedup behavior as `usd_add_sublayers`: strings already present are skipped (`skipped`), and `anon:` identifiers are rejected.

By default the file is saved in-place. Pass `output_path` to export to a new file instead.

**Input**

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `path` | string | yes | Absolute path to an existing USD file to edit |
| `sublayers` | string[] | yes | Non-empty list of sublayer asset path strings to insert |
| `index` | integer | yes | 0-based insertion position in `[0, len(existing)]` inclusive |
| `output_path` | string | no | If given, export to this path (must not exist) instead of saving in-place |

**Output** (JSON)

```json
{
  "path":        "/path/to/main.usd",
  "output_path": "/path/to/main.usd",
  "mode":        "in_place",
  "index":       1,
  "added":       ["./middle.usda"],
  "skipped":     [],
  "final_sublayers": ["./top.usda", "./middle.usda", "./bottom.usda"]
}
```

---

#### `usd_remove_sublayers`

Removes one or more sublayer asset paths from a USD layer's `subLayerPaths` list. Matches the exact stored strings — same strings returned by `usd_read_composition_arcs`. **This tool writes files to disk.**

Entries not found in `subLayerPaths` are silently skipped and reported in `not_found` — no error is raised, so a single call can mix existing and possibly-existing entries without aborting.

By default the file is saved in-place. Pass `output_path` to export to a new file instead.

**Input**

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `path` | string | yes | Absolute path to an existing USD file to edit |
| `sublayers` | string[] | yes | Non-empty list of sublayer asset path strings to remove (exact match) |
| `output_path` | string | no | If given, export to this path (must not exist) instead of saving in-place |

**Output** (JSON)

```json
{
  "path":        "/path/to/main.usd",
  "output_path": "/path/to/main.usd",
  "mode":        "in_place",
  "removed":     ["./override.usda"],
  "not_found":   ["./temp.usda"],
  "final_sublayers": ["./existing.usda"]
}
```

---

#### `usd_stitch_clips`

Stitches per-frame USD cache files into a single USD Value Clips stage. Automatically generates `topology.usd` and `manifest.usd` alongside the output. **This tool writes files to disk.**

**Input**

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `filepath_template` | string | yes | Per-frame path template. Supports `{frame:04d}` or `$F4` format. A template without a frame token is rejected when the range has more than one frame |
| `primpath` | string | yes | Target prim path on the output stage, e.g. `/Geometry` |
| `output_path` | string | yes | Absolute output path (`.usd` / `.usda` / `.usdc`). Must not already exist — nor may `<stem>.topology` / `<stem>.manifest`, each checked only when `gen_topology` / `gen_manifest` is enabled. |
| `frame_range` | [int, int] | yes | Source file frame range `[start, end]` (inclusive) |
| `scene_range` | [int, int] | no | Scene timeline range (defaults to `frame_range`) |
| `loop` | boolean | no | Loop file frames to fill `scene_range` (default: `false`) |
| `clip_set` | string | no | USD Clip Set name (default: `"default"`) |
| `clip_primpath` | string | no | Prim path inside clip files (defaults to `primpath`) |
| `strict` | boolean | no | Abort if any source file is missing (default: `false`) |
| `gen_topology` | boolean | no | Auto-generate `*.topology.usd` (default: `true`) |
| `gen_manifest` | boolean | no | Auto-generate `*.manifest.usd` (default: `true`) |
| `probe_frame` | integer | no | Frame used to build topology/manifest (default: first frame) |
| `auto_detect_prim` | boolean | no | Report the animated child prims under `primpath` in `animated_prims`. Informational only: the clips always target `primpath` / `clip_primpath` (default: `true`) |
| `fps` | number | no | Output stage FPS, must be finite and positive (default: auto-detected from the probe frame's `timeCodesPerSecond`) |

The probe frame must contain both `primpath` and `clip_primpath` (when specified). Missing prims are rejected before any output, topology, or manifest file is written.

`fps` is written to the output stage as `timeCodesPerSecond` and `framesPerSecond`. USD stores whatever it is given without validating it, so a zero, negative or non-finite value would produce a stage declaring a nonsense frame rate while the call reported success — clip playback timing would be wrong in any consumer, even though the geometry itself still resolves. Such values are rejected instead, whether passed explicitly or auto-detected from a probe frame whose own `timeCodesPerSecond` is invalid.

**Output** (JSON)

```json
{
  "status": "ok",
  "output_path": "/cache/stitched.usd",
  "topology_path": "/cache/stitched.topology.usd",
  "manifest_path": "/cache/stitched.manifest.usd",
  "clip_set": "default",
  "primpath": "/Geometry",
  "fps": 24.0,
  "frame_range": [1, 50],
  "scene_range": [1, 50],
  "loop": false,
  "frame_count": 50,
  "scene_frame_count": 50,
  "missing_files": [],
  "animated_prims": ["/Geometry/mesh_0"],
  "auto_detect_prim": true,
  "probe_frame": 1
}
```

---

#### `bgeo_stitch_usd_clips`

Stitches per-frame `.bgeo.sc` cache files into a USD Value Clips stage. The clip asset paths in the output USD point directly to the original `.bgeo.sc` files — a Houdini environment (or a DCC with a bgeo USD file format plugin) is required to load geometry at render / viewport time. **This tool writes files to disk.**

Automatically reads `usdconfigpathprefix` and `usdconfigsampleframe` detail attributes embedded in the `.bgeo.sc` files to configure the primpath and frame mapping without requiring the user to specify them.

**Every cache needs a string detail attribute `usdconfigsampleframe`**, which the USD Configure SOP writes with *Sample Frame* set to `$F`. Without it Houdini's plugin gives the file no time samples, and Value Clips read nothing else, so such caches are rejected. A value that is not a whole number only rules out auto-detection: pass a `frame_range` that covers only those files.

When `frame_range` is omitted, only filenames matching `filepath_template` are scanned. The scanned file paths are preserved even when `usdconfigsampleframe` differs from the frame number in the filename. If two matching files declare the same `usdconfigsampleframe`, the operation is rejected instead of choosing one silently.

A scan that finds nothing reports which of the four causes applies — the directory holds no `.bgeo.sc` at all; it holds some but none match `filepath_template`, which the message quotes; every matching file failed to parse, with the reason for the first; or matching files parsed but carry no usable `usdconfigsampleframe`. The template case means the template and the filenames disagree; only the last two are a reason to look at the caches themselves. When some files are usable and others are not, the rest are stitched and `unusable_files` lists the others.

With an explicit `frame_range` every frame stays in the clips, as a missing file does, and `unusable_files` lists those that cannot be read or have no `usdconfigsampleframe`: their frames show nothing. `strict` rejects unusable files either way.

**Prim paths and attributes**

The generated layers declare what Houdini's plugin will read from the cache, because clips supply values only where the names match.

| Cache | Prims |
|---|---|
| polygons with a `path` or `name` primitive attribute | One Mesh per value. Each polygon uses its `path`, or its `name` when `path` is empty, and the attributes named in `usdconfigpathattr` replace both |
| polygons without either, or where both are empty | A Mesh at `<usdconfigpathprefix>/mesh_0` |
| points and no primitives | The same rules on the point attributes, giving Points prims and `points_0` |

A relative value is placed under `usdconfigpathprefix` (`/Geometry` when the cache has none, the root when it is not a valid prim path, such as `/Geo/`), and characters USD does not allow become `_`. Parts that end up with the same path, such as `a-b` and `a_b`, or polygons and curves with one `path`, are numbered `a_b_0`, `a_b_1`. Attributes follow the plugin as well: `Cd` becomes `primvars:displayColor`, `v` becomes `velocities`, `pscale` on points becomes `widths`, and anything without a USD name becomes `primvars:<name>`.

Every stitched prim must be `primpath` or a descendant of it. Otherwise the tool raises `BgeoClipsError`: clip samples would not reach it, so the mismatch is surfaced instead of producing a broken stage. `primpath` itself (whether passed explicitly or auto-detected from `usdconfigpathprefix`) must also be an absolute path, and `fps` must be finite and positive.

**Input**

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `filepath_template` | string | yes | Per-frame path template. Supports `{frame:04d}` or `$F4` format. A template without a frame token is rejected when the range has more than one frame |
| `output_path` | string | yes | Absolute output path (`.usd` / `.usda` / `.usdc`). Must not already exist — nor may `<stem>.topology` / `<stem>.manifest`, each checked only when `gen_topology` / `gen_manifest` is enabled. |
| `frame_range` | [int, int] | no | Source file frame range `[start, end]`. Auto-detected from `usdconfigsampleframe` if omitted |
| `primpath` | string | no | Prim path on the output stage. Auto-detected from `usdconfigpathprefix` if omitted |
| `scene_range` | [int, int] | no | Scene timeline range (defaults to `frame_range`) |
| `loop` | boolean | no | Loop file frames to fill `scene_range`. When both ranges are omitted, the scanned timeline is preserved and `loop` has no effect (default: `false`) |
| `clip_set` | string | no | USD Clip Set name (default: `"default"`) |
| `strict` | boolean | no | Abort if any source file is missing or unusable (default: `false`) |
| `gen_topology` | boolean | no | Auto-generate `*.topology.usd` (default: `true`) |
| `gen_manifest` | boolean | no | Auto-generate `*.manifest.usd` (default: `true`) |
| `probe_frame` | integer | no | Frame used to build topology/manifest (default: first frame) |
| `probe_file` | string | no | Absolute path to a specific `.bgeo.sc` to use as probe, overrides `probe_frame` |
| `fps` | number | no | Output stage FPS — bgeo has no FPS metadata, so the caller specifies it (default: `24`) |

**Output** (JSON)

```json
{
  "status": "ok",
  "output_path": "/cache/sim.usd",
  "topology_path": "/cache/sim.topology.usd",
  "manifest_path": "/cache/sim.manifest.usd",
  "clip_set": "default",
  "primpath": "/Geometry",
  "fps": 24.0,
  "frame_range": [1001, 1100],
  "scene_range": [1001, 1100],
  "frame_count": 100,
  "missing_files": [],
  "unusable_files": [
    { "path": "/cache/sim.1057.bgeo.sc", "reason": "could not read ...: file is truncated: ..." }
  ],
  "unsupported_geometry": [],
  "unsupported_options": []
}
```

`unsupported_geometry` lists what the probe frame holds that the generated topology leaves out: primitive types such as `PolygonCurve` or `PackedGeometry`, and `loose points` next to primitives. Loose points are reported only when there are more points than vertices, which proves that some exist. A cache with nothing but unsupported primitives is rejected; for those, stitch with `gen_topology: false` and `gen_manifest: false` and sublayer a topology of your own. `unsupported_options` names the `usdconfig*` attributes in the cache that change what Houdini reads and are not taken into account.

---

## Error Behaviour

Failures reach the caller through one of two channels, and which one carries a given failure is worth knowing when writing a client.

**JSON-RPC error** — the tool recognised the problem and translated it deliberately. The response has no result; it carries a code and a message.

| Code | Meaning | Example |
|------|---------|---------|
| `-32602` `INVALID_PARAMS` | The caller pointed at something unusable — a path that does not exist, a directory that is not a directory | `{"code": -32602, "message": "file not found: /cache/missing.bgeo.sc"}` |
| `-32600` `INVALID_REQUEST` | The file was found but is not what it claims to be, or the operation was rejected | `{"code": -32600, "message": "not a valid VDB file (magic mismatch): /cache/broken.vdb"}`<br>`{"code": -32600, "message": "could not open USD layer: /scene/broken.usda"}` |

**Error result** — a `CallToolResult` with `is_error: true` and the detail in its text content. Three things arrive this way:

- **Argument validation.** Types, required parameters and value bounds are checked against each tool's schema before the tool body runs, and a failure is reported by the validator:
  ```text
  Error executing tool usd_read_hierarchy: 1 validation error for usd_read_hierarchyArguments
  path
    Field required [type=missing, input_value={}, input_type=dict]
  ```
- **An unknown tool name** — `Unknown tool: no_such_tool`.
- **Anything a tool did not translate.** Exceptions the tool does not recognise are not converted to a code; the raw message is returned instead.

A file that exists but cannot be read as what it claims to be lands on the JSON-RPC channel as `-32600`, whether it is a VDB or a USD layer — the two readers agree.

Treat `is_error: true` and a JSON-RPC error as equally fatal. Do not infer from the channel whether a retry is worthwhile — infer that from the message.

---

## Known Limitations — `bgeo_stitch_usd_clips`

- **Prims come from the probe frame only.** A prim or attribute that first appears in a later frame is not declared and does not show. Pass a `probe_frame` that has everything.
- **Polygon meshes and points only.** Curves, tetrahedra, packed primitives, volumes and quadrics are reported in `unsupported_geometry`, not stitched.
- **Two rare name clashes are numbered differently from Houdini**, and the polygons involved show nothing: polygons with the same `path` or `name` as loose points, and polygons whose name only equals that of several quadrics or packed primitives after `_` is filled in (`a_b` next to spheres named `a-b`).
- **Topology layer authors typeless ancestor prims.** `DefinePrim("/Geo/mesh_0", "Mesh")` creates `/Geo` as `def "Geo"` (no specifier). The main USD layer defines it as `def Xform "Geo"`, so composed typeName is correct — but `usdchecker` may flag the typeless declaration in the topology layer alone.

---

## Supported bgeo Formats

| Format | Magic | Houdini version |
|--------|-------|-----------------|
| Binary JSON (BJSON) inside scf1 container | `scf1` + `\x7fNSJ` | 18+ |
| Binary JSON, uncompressed `.bgeo` | `\x7fNSJ` | 18+ |
| Classic V5 binary | `Bgeo` | older |

---

## Requirements

- Python 3.11+
- [uv](https://docs.astral.sh/uv/)

---

## Installation

```bash
git clone https://github.com/chordee/mcp-server-houdini-lite.git
cd mcp-server-houdini-lite
uv sync
```

---

## Claude Desktop Configuration

Add the following to your `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "houdini-lite": {
      "command": "uv",
      "args": [
        "run",
        "--no-dev",
        "--directory",
        "/path/to/mcp-server-houdini-lite",
        "server.py"
      ]
    }
  }
}
```

---

## License

[MIT](LICENSE)
