"""
usd_clips.py — USD Value Clips stitching utilities

Stitches per-frame USD cache files into a single USD Value Clips stage.
Auto-generates topology.usd and manifest.usd alongside the output.

Adapted from stitch_usd_clips.py (standalone CLI tool).
"""

import math
import os
import re
from collections.abc import Sequence

from pxr import Ar, Sdf, Tf, Usd, UsdGeom, UsdShade

# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

class StitchClipsError(Exception):
    pass


# ---------------------------------------------------------------------------
# Path token resolver
# ---------------------------------------------------------------------------

def _validate_fps(fps: float, source: str) -> None:
    """USD writes timeCodesPerSecond verbatim without validating it, so a zero,
    negative or non-finite value yields a stage with a nonsense frame rate and
    no error. Reject it here, whether it was passed in or auto-detected."""
    if not math.isfinite(fps) or fps <= 0:
        raise StitchClipsError(f"{source} must be a finite positive number, got: {fps!r}")


def _validate_range(value: tuple[int, int], name: str) -> None:
    if value[0] > value[1]:
        raise StitchClipsError(
            f"invalid {name}: start ({value[0]}) > end ({value[1]})"
        )


# "$F" followed by a letter is another variable, such as $FPS or $FF.
_HOUDINI_FRAME_RE = re.compile(r'\$F(?:(\d+)|(?![A-Za-z]))')
_PYTHON_FRAME_RE = re.compile(r'\{frame(?::([^}]*))?\}')
FRAME_TOKEN_RE = re.compile(f"{_HOUDINI_FRAME_RE.pattern}|{_PYTHON_FRAME_RE.pattern}")


def resolve_filepath(template: str, frame: int) -> str:
    """
    Supports two frame token formats:
      - Python format:  /cache/sim.{frame:04d}.usd
      - Houdini $F/$F4: /cache/sim.$F4.usd  or  /cache/sim.$F.usd

    Only the {frame} token is substituted, so other braces in the path, such as
    a literal {shot} directory, are left alone instead of aborting the format.
    """
    def replace_houdini(m):
        padding = int(m.group(1)) if m.group(1) else 1
        return f"{frame:0{padding}d}"
    resolved = _HOUDINI_FRAME_RE.sub(replace_houdini, template)
    return _PYTHON_FRAME_RE.sub(lambda m: format(frame, m.group(1) or ""), resolved)


def check_frame_template(template: str, frames: Sequence[int], error: type[Exception]) -> None:
    """Reject a template that does not name a different file for each frame.

    Without a frame token, or with a format that rounds such as {frame:.0e},
    frames share a file and the stitched result looks fine while missing some.
    """
    if len(frames) > 1 and not FRAME_TOKEN_RE.search(template):
        raise error(
            f"filepath_template has no frame token ($F, $F4, {{frame}} or "
            f"{{frame:04d}}), so all {len(frames)} frames would read the same file: {template}"
        )
    first_use: dict[str, int] = {}
    for frame in frames:
        try:
            path = resolve_filepath(template, frame)
        except (ValueError, OverflowError) as e:
            raise error(f"invalid frame token in filepath_template {template!r}: {e}") from e
        other = first_use.setdefault(path, frame)
        if other != frame:
            raise error(
                f"filepath_template names the same file for frames {other} and {frame}: "
                f"{path}. Use a token that writes the whole number, such as {{frame:04d}}"
            )


# ---------------------------------------------------------------------------
# Core stitcher helpers
# ---------------------------------------------------------------------------

def build_clip_frame_lists(
    frame_range: tuple[int, int],
    scene_range: tuple[int, int],
    loop: bool,
) -> tuple[list[int], list[int]]:
    """
    Returns (scene_frame_list, file_frame_list) with equal length.
    When loop=True, the file list is repeated to cover the full scene range.
    """
    file_frames = list(range(frame_range[0], frame_range[1] + 1))
    scene_frames = list(range(scene_range[0], scene_range[1] + 1))

    if loop and len(file_frames) < len(scene_frames):
        mul = len(scene_frames) // len(file_frames) + 1
        file_frames = (file_frames * mul)

    paired = list(zip(scene_frames, file_frames))
    scene_out = [p[0] for p in paired]
    file_out  = [p[1] for p in paired]
    return scene_out, file_out


def validate_files(filepaths: list[str], strict: bool = False) -> list[str]:
    """
    Checks whether each path exists.
    strict=True  → raise StitchClipsError on any missing file.
    strict=False → print a warning and continue.
    Returns the list of missing paths.
    """
    missing = [p for p in filepaths if not os.path.exists(p)]
    if missing:
        msg = f"[WARNING] The following {len(missing)} file(s) do not exist:\n"
        for p in missing[:10]:
            msg += f"    {p}\n"
        if len(missing) > 10:
            msg += f"    ... and {len(missing)-10} more\n"
        if strict:
            raise StitchClipsError(f"strict mode: {len(missing)} file(s) missing\n{msg}")
        print(msg)
    return missing


# ---------------------------------------------------------------------------
# Auto-detect animated prims
# ---------------------------------------------------------------------------

def find_all_animated_prims(probe_frame_path: str, root_primpath: str) -> list[str]:
    """
    Starting from root_primpath in the probe frame, recursively traverses all
    child prims and collects paths of prims that have time-sampled attributes.
    Returns all animated prim paths found, or [root_primpath] if none are found.
    """
    src_stage = Usd.Stage.Open(probe_frame_path)
    root = src_stage.GetPrimAtPath(root_primpath)
    if not root.IsValid():
        print(f"[WARNING] auto-detect: root prim {root_primpath} not found — using original path.")
        return [root_primpath]

    animated_prims = []

    def walk(prim):
        animated_attrs = [a for a in prim.GetAttributes() if a.GetNumTimeSamples() > 0]
        if animated_attrs:
            path = str(prim.GetPath())
            animated_prims.append(path)
            print(f"[INFO] Animated prim detected: {path}  "
                  f"attrs: {[a.GetName() for a in animated_attrs[:5]]}"
                  f"{'...' if len(animated_attrs) > 5 else ''}")
        for child in prim.GetChildren():
            walk(child)

    walk(root)

    if not animated_prims:
        print(f"[WARNING] auto-detect: no animated attributes found under {root_primpath} — using original path.")
        return [root_primpath]

    print(f"[INFO] {len(animated_prims)} animated prim(s) detected.")
    return animated_prims


# ---------------------------------------------------------------------------
# Output paths
# ---------------------------------------------------------------------------

def reserve_clip_outputs(
    output_path: str,
    gen_topology: bool,
    gen_manifest: bool,
    error: type[Exception],
) -> tuple[str, str, str, list[str]]:
    """Claim every file this stitch will write, refusing to clobber anything.

    Returns (out_dir, topology_path, manifest_path, reserved).

    Usd.Stage.CreateNew and open(path, "w") both truncate an existing file
    without complaining, so this claim is the only thing between a re-run and
    the caller's previous output. It has to happen before the first write:
    topology and manifest are generated ahead of the output stage, so a guard
    placed any later would already have destroyed two files the caller never
    named.

    The claim is an exclusive create rather than an existence check, because
    the two are not the same under concurrency: sync tool handlers run in
    threads, so two stitches aimed at one output can both clear a
    check-then-write test and the loser truncates the winner. O_EXCL makes the
    test and the claim a single operation.

    Only sidecars this call will actually write are claimed — with gen_topology
    off, an existing topology file is not this call's business. The caller's
    own exception type is raised so its handler still translates the failure
    instead of leaking a traceback.

    The placeholders are empty; the writers truncate them in passing. Hand the
    returned list to release_clip_outputs if the stitch fails, so a failed run
    leaves nothing behind to block the next attempt.
    """
    out_dir = os.path.dirname(os.path.abspath(output_path))
    out_stem = os.path.splitext(os.path.basename(output_path))[0]
    out_ext = os.path.splitext(output_path)[1] or ".usd"
    topology_path = os.path.join(out_dir, f"{out_stem}.topology{out_ext}")
    manifest_path = os.path.join(out_dir, f"{out_stem}.manifest{out_ext}")

    targets = [output_path]
    if gen_topology:
        targets.append(topology_path)
    if gen_manifest:
        targets.append(manifest_path)

    os.makedirs(out_dir, exist_ok=True)

    reserved: list[str] = []
    for path in targets:
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
        except FileExistsError:
            release_clip_outputs(reserved)
            raise error(
                f"refusing to overwrite, already exists: {path}. "
                f"A stitch writes the output stage plus <stem>.topology and "
                f"<stem>.manifest beside it; remove them or pick another output_path."
            ) from None
        reserved.append(path)

    return out_dir, topology_path, manifest_path, reserved


def release_clip_outputs(reserved: list[str]) -> None:
    """Drop the files a failed stitch reserved, and nothing else.

    Only paths this call created are passed in, so the caller's pre-existing
    files are never at risk. Removal failures are swallowed deliberately: this
    runs while an exception is propagating, and the original failure is the one
    worth reporting.
    """
    for path in reserved:
        try:
            os.remove(path)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Topology generator
# ---------------------------------------------------------------------------

_URI_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]+:")


def anchor_to_output(path: str, output_path: str) -> str:
    """Where USD will find a clip path once it is written into output_path.

    The asset resolver decides, so it is asked directly: "./" and "../" paths
    anchor at the output layer's directory; a bare relative path is a search
    path, found beside the output if it exists there and otherwise through the
    working directory and resolver search paths. The string written into the
    output stays as the caller gave it; only the existence check and the probe
    use this. An unresolved path comes back as the identifier USD would try.
    """
    resolver = Ar.GetResolver()
    identifier = resolver.CreateIdentifier(path, Ar.ResolvedPath(os.path.abspath(output_path)))
    resolved = resolver.Resolve(identifier)
    return str(resolved) if resolved else identifier


def rebase_asset_path(path: str, layer: Sdf.Layer, dst_dir: str) -> str:
    """The string that names, from dst_dir, the file `path` names from layer.

    "./" and "../" paths are always anchored at the authoring layer, and a bare
    search path is too when the file sits beside that layer; the resolver says
    which. Absolute paths, resolver URIs, expressions and search paths found
    elsewhere mean the same thing from any layer and are left alone.
    """
    # Options for the file format, "a.usd:SDF_FORMAT_ARGS:x=y", are not part of
    # the path, and with them on a bare "a.usd" looks like a URI scheme.
    outer, marker, format_args = path.partition(":SDF_FORMAT_ARGS:")
    if (not outer or os.path.isabs(outer) or _URI_SCHEME_RE.match(outer)
            or "`" in path or "${" in path):
        return path
    # No file has <UDIM> in its name, so one of the tiles is looked up instead.
    tiles = UsdShade.UdimUtils.ResolveUdimTilePaths(outer, layer) if "<UDIM>" in outer else []
    file = outer.replace("<UDIM>", tiles[0][1]) if tiles else outer
    resolver = Ar.GetResolver()
    anchored = resolver.CreateIdentifier(file, Ar.ResolvedPath(layer.realPath))
    # Compared with the unanchored identifier, as SdfAnchorAssetPaths does,
    # so a merely normalized search path is not mistaken for an anchored one.
    if anchored == resolver.CreateIdentifier(file):
        return path
    if tiles:
        anchored = os.path.join(os.path.dirname(layer.realPath), outer)
    try:
        rebased = os.path.relpath(anchored, dst_dir).replace("\\", "/")
        if not rebased.startswith("../"):
            rebased = "./" + rebased
    except ValueError:
        # Different drives on Windows: no relative path exists.
        rebased = anchored.replace("\\", "/")
    return rebased + marker + format_args


def _rebased_asset_value(value, attr, dst_dir: str):
    """Rewrite asset paths that depend on the probe layer's location so they
    still resolve from dst_dir: the topology layer lives beside the output, not
    beside the probe frame."""
    authoring = next((s.layer for s in attr.GetPropertyStack() if s.HasDefaultValue()), None)

    def rebase(asset):
        if authoring is None:
            return asset
        path = rebase_asset_path(asset.path, authoring, dst_dir)
        return asset if path == asset.path else Sdf.AssetPath(path)

    if isinstance(value, Sdf.AssetPath):
        return rebase(value)
    if isinstance(value, Sdf.AssetPathArray):
        return Sdf.AssetPathArray([rebase(a) for a in value])
    return value


# Metadata the AttributeSpec constructor already authors.
_ATTR_METADATA_SKIP = {"custom", "typeName", "variability"}


def _define_prim_spec(layer, path: Sdf.Path, type_name: str):
    """A def prim spec at path, its ancestors def as well, as DefinePrim does."""
    for prefix in path.GetPrefixes()[:-1]:
        ancestor = layer.GetPrimAtPath(prefix) or Sdf.CreatePrimInLayer(layer, prefix)
        ancestor.specifier = Sdf.SpecifierDef
    spec = layer.GetPrimAtPath(path) or Sdf.CreatePrimInLayer(layer, path)
    spec.specifier = Sdf.SpecifierDef
    if type_name:
        spec.typeName = type_name
    return spec


def generate_topology(
    probe_frame_path: str,
    clip_primpath: str,
    topology_path: str,
    stage_primpath: str,
) -> None:
    """
    Copies the prim hierarchy and attribute definitions under clip_primpath in
    the probe frame to stage_primpath in the topology layer, stripping all time
    samples to retain only static structure.

    The topology is a sublayer of the output stage, so it lives in the stage's
    namespace: clip_primpath is where the data sits inside the clip files,
    stage_primpath is where the output stage exposes it. Attribute metadata
    such as primvar interpolation is copied with the value, since a primvar
    without it reads back as constant.
    """
    src_stage = Usd.Stage.Open(probe_frame_path)
    topo_layer = Sdf.Layer.CreateNew(topology_path)
    topo_dir = os.path.dirname(os.path.abspath(topology_path))

    src_root = src_stage.GetPrimAtPath(clip_primpath)
    if not src_root.IsValid():
        print(f"[WARNING] Topology: prim {clip_primpath} not found — skipping topology generation.")
        return

    src_root_path = Sdf.Path(clip_primpath)
    dst_root_path = Sdf.Path(stage_primpath)

    # Authored as specs inside one change block. Going through the Usd API
    # instead runs change processing on every attribute, which made the cost
    # grow to seconds per thousand prims.
    def copy_prim(src_prim, dst_path):
        dst_spec = _define_prim_spec(topo_layer, dst_path, src_prim.GetTypeName())
        # Applied API schemas carry their own fallbacks; with them in place,
        # an attribute nobody authored resolves the same as in the source.
        applied = src_prim.GetAppliedSchemas()
        if applied:
            dst_spec.SetInfo("apiSchemas", Sdf.TokenListOp.CreateExplicit(applied))

        # Authored attributes only: a schema attribute nobody set reads back
        # its fallback, and copying that would author an opinion the source
        # never had.
        for attr in src_prim.GetAuthoredAttributes():
            attr_spec = Sdf.AttributeSpec(
                dst_spec,
                attr.GetName(),
                attr.GetTypeName(),
                attr.GetVariability(),
                declaresCustom=attr.IsCustom(),
            )
            for key, value in attr.GetAllAuthoredMetadata().items():
                if key not in _ATTR_METADATA_SKIP:
                    attr_spec.SetInfo(key, value)
            default_val = attr.Get()
            if default_val is not None:
                attr_spec.default = _rebased_asset_value(default_val, attr, topo_dir)

        for rel in src_prim.GetRelationships():
            rel_spec = Sdf.RelationshipSpec(dst_spec, rel.GetName(), rel.IsCustom())
            # Targets inside the copied subtree move with it; targets outside
            # it are left alone.
            targets = [t.ReplacePrefix(src_root_path, dst_root_path) for t in rel.GetTargets()]
            if targets:
                rel_spec.targetPathList.explicitItems = targets

        for child in src_prim.GetChildren():
            copy_prim(child, dst_path.AppendChild(child.GetName()))

    with Sdf.ChangeBlock():
        copy_prim(src_root, dst_root_path)

    topo_layer.defaultPrim = dst_root_path.GetPrefixes()[0].name
    topo_layer.Save()
    print(f"[INFO] Topology written → {topology_path}")


# ---------------------------------------------------------------------------
# Manifest generator
# ---------------------------------------------------------------------------

def generate_manifest(
    probe_frame_path: str,
    clip_primpath: str,
    manifest_path: str,
) -> None:
    """
    Scans the specified frame for attributes that have time samples and
    generates a lightweight manifest USD containing only those attribute paths.

    A manifest is read in the clips' namespace, like a clip itself, so the
    attributes are declared at their paths in the probe frame.
    """
    src_stage = Usd.Stage.Open(probe_frame_path)
    mfst_layer = Sdf.Layer.CreateNew(manifest_path)

    src_root = src_stage.GetPrimAtPath(clip_primpath)
    if not src_root.IsValid():
        print(f"[WARNING] Manifest: prim {clip_primpath} not found — skipping manifest generation.")
        return

    animated_count = 0

    def scan_prim(src_prim):
        nonlocal animated_count
        dst_spec = _define_prim_spec(mfst_layer, src_prim.GetPath(), src_prim.GetTypeName())

        # All attributes, not only authored ones: samples supplied by value
        # clips have no property spec in the layer stack.
        for attr in src_prim.GetAttributes():
            if attr.GetNumTimeSamples() > 0:
                Sdf.AttributeSpec(
                    dst_spec,
                    attr.GetName(),
                    attr.GetTypeName(),
                    declaresCustom=attr.IsCustom(),
                )
                animated_count += 1

        for child in src_prim.GetChildren():
            scan_prim(child)

    with Sdf.ChangeBlock():
        scan_prim(src_root)

    mfst_layer.Save()
    print(f"[INFO] Manifest written → {manifest_path}  ({animated_count} animated attribute(s))")


# ---------------------------------------------------------------------------
# Main stitcher
# ---------------------------------------------------------------------------

def stitch_clips(
    filepath_template: str,
    primpath: str,
    output_path: str,
    frame_range: tuple[int, int],
    scene_range: tuple[int, int] | None = None,
    loop: bool = False,
    clip_set: str = "default",
    clip_primpath: str | None = None,
    strict: bool = False,
    gen_topology: bool = True,
    gen_manifest: bool = True,
    probe_frame: int | None = None,
    auto_detect_prim: bool = True,
    fps: float | None = None,
) -> dict:
    """
    Stitch per-frame USD files into a USD Value Clips stage.

    Returns a dict summary with output paths, frame counts, and settings.

    Raises:
        FileNotFoundError  — probe frame file does not exist
        StitchClipsError   — invalid arguments or USD operation failed
    """
    _validate_range(frame_range, "frame_range")
    if scene_range is not None:
        _validate_range(scene_range, "scene_range")

    if fps is not None:
        _validate_fps(fps, "fps")
    check_frame_template(filepath_template, range(frame_range[0], frame_range[1] + 1), StitchClipsError)

    out_dir, topology_path, manifest_path, reserved = reserve_clip_outputs(
        output_path, gen_topology, gen_manifest, StitchClipsError
    )

    try:

        if scene_range is None:
            scene_range = frame_range

        if clip_primpath is None:
            clip_primpath = primpath

        # --- 1. Build frame lists ---
        scene_frames, file_frames = build_clip_frame_lists(frame_range, scene_range, loop)
        print(f"[INFO] Scene frames : {scene_frames[0]} – {scene_frames[-1]}  ({len(scene_frames)} frames)")
        print(f"[INFO] File frames  : {file_frames[0]} – {file_frames[-1]}  (loop={loop})")

        # --- 2. Expand per-frame paths ---
        # The authored strings go into the output as given; existence and the
        # probe are checked where USD will look for them, relative to the output.
        filepaths = [resolve_filepath(filepath_template, f) for f in range(frame_range[0], frame_range[1] + 1)]
        checked_paths = [anchor_to_output(p, output_path) for p in filepaths]
        missing = validate_files(checked_paths, strict=strict)

        # --- 3. Determine probe frame path ---
        if probe_frame is not None:
            if not (frame_range[0] <= probe_frame <= frame_range[1]):
                raise StitchClipsError(
                    f"probe_frame {probe_frame} is outside frame_range "
                    f"{frame_range[0]}–{frame_range[1]}."
                )
            probe_path = anchor_to_output(resolve_filepath(filepath_template, probe_frame), output_path)
            if not os.path.exists(probe_path):
                raise FileNotFoundError(f"probe frame file does not exist: {probe_path}")
            print(f"[INFO] Probe frame  : {probe_frame}  ({probe_path})")
        else:
            probe_frame = frame_range[0]
            probe_path = checked_paths[0]
            print(f"[INFO] Probe frame  : {probe_frame} (default — first frame)")

        if not os.path.exists(probe_path):
            raise FileNotFoundError(f"probe frame file does not exist: {probe_path}")

        try:
            probe_stage = Usd.Stage.Open(probe_path)
        except Tf.ErrorException as e:
            raise StitchClipsError(f"could not open probe stage: {probe_path}") from e
        if probe_stage is None:
            raise StitchClipsError(f"could not open probe stage: {probe_path}")

        # --- 3b. Resolve fps now, before anything is written ---
        # Auto-detection needs the probe frame, but validating it after topology,
        # manifest and the output stage exist would leave that partial output behind.
        if fps is None:
            fps = probe_stage.GetTimeCodesPerSecond()
            _validate_fps(fps, f"fps auto-detected from timeCodesPerSecond of probe frame {probe_path}")
            print(f"[INFO] FPS auto-detected : {fps} (from probe frame)")
        else:
            print(f"[INFO] FPS (manual)      : {fps}")

        # Only clip_primpath has to exist in the clips; primpath is where the
        # output stage exposes that data and may be any path.
        if not probe_stage.GetPrimAtPath(clip_primpath).IsValid():
            name = "primpath" if clip_primpath == primpath else "clip_primpath"
            raise StitchClipsError(f"{name} not found in probe frame: {clip_primpath}")

        # --- 4. Auto-detect animated child prims ---
        if auto_detect_prim:
            target_primpaths = find_all_animated_prims(probe_path, clip_primpath)
        else:
            target_primpaths = [clip_primpath]

        # --- 6. Generate topology ---
        if gen_topology:
            generate_topology(probe_path, clip_primpath, topology_path, primpath)

        # --- 7. Generate manifest ---
        if gen_manifest:
            generate_manifest(probe_path, clip_primpath, manifest_path)

        # --- 8. Create output stage ---
        stage = Usd.Stage.CreateNew(output_path)
        stage.SetStartTimeCode(scene_frames[0])
        stage.SetEndTimeCode(scene_frames[-1])

        stage.SetTimeCodesPerSecond(fps)
        stage.SetFramesPerSecond(fps)
        # Root layer metadata does not compose from sublayers or clips.
        if probe_stage.HasAuthoredMetadata(UsdGeom.Tokens.upAxis):
            UsdGeom.SetStageUpAxis(stage, UsdGeom.GetStageUpAxis(probe_stage))
        if UsdGeom.StageHasAuthoredMetersPerUnit(probe_stage):
            UsdGeom.SetStageMetersPerUnit(stage, UsdGeom.GetStageMetersPerUnit(probe_stage))

        # --- 9. Ensure root prim exists ---
        root_prim = stage.DefinePrim(primpath)
        if not root_prim.IsValid():
            raise StitchClipsError(f"failed to define prim on stage: {primpath}")

        top_name = Sdf.Path(primpath).GetPrefixes()[0]
        top_prim = stage.GetPrimAtPath(top_name)
        if not top_prim.IsValid():
            top_prim = stage.DefinePrim(top_name)
        stage.SetDefaultPrim(top_prim)
        print(f"[INFO] defaultPrim       : {top_name}")

        # --- 10. Set Clips API ---
        asset_paths = [Sdf.AssetPath(p) for p in filepaths]
        times = [(float(s), float(f)) for s, f in zip(scene_frames, file_frames)]

        clip_api = Usd.ClipsAPI(root_prim)
        clip_api.SetClipAssetPaths(asset_paths, clip_set)
        clip_api.SetClipPrimPath(clip_primpath, clip_set)
        clip_api.SetClipTimes(times, clip_set)
        active = [(float(s), float(ff - frame_range[0])) for s, ff in zip(scene_frames, file_frames, strict=True)]
        clip_api.SetClipActive(active, clip_set)
        if gen_manifest:
            manifest_rel = os.path.relpath(manifest_path, out_dir).replace("\\", "/")
            clip_api.SetClipManifestAssetPath(Sdf.AssetPath(manifest_rel), clip_set)

        if gen_topology:
            layer = stage.GetRootLayer()
            topo_rel = os.path.relpath(topology_path, out_dir).replace("\\", "/")
            layer.subLayerPaths.append(topo_rel)

        # --- 11. Save ---
        stage.GetRootLayer().Save()
        print(f"[INFO] Output written → {output_path}")

        # --- 12. Summary ---
        print("\n=== Clip Settings Summary ===")
        print(f"  Clip Set           : {clip_set}")
        print(f"  Root Prim          : {primpath}")
        print(f"  Animated Prims     : {len(target_primpaths)}")
        for tp in target_primpaths:
            print(f"                       {tp}")
        print(f"  Asset Paths        : {len(asset_paths)} file(s)")
        print(f"  FPS                : {fps}")
        print(f"  Topology           : {topology_path if gen_topology else '(skipped)'}")
        print(f"  Manifest           : {manifest_path if gen_manifest else '(skipped)'}")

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
            "loop": loop,
            "frame_count": len(file_frames),
            "scene_frame_count": len(scene_frames),
            "missing_files": missing,
            "animated_prims": target_primpaths,
            "auto_detect_prim": auto_detect_prim,
            "probe_frame": probe_frame,
        }
    except BaseException:
        release_clip_outputs(reserved)
        raise
