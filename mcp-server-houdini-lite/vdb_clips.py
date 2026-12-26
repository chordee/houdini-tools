"""
vdb_clips.py — Stitch a per-frame .vdb sequence into a USD Volume.

Creates a single USD file containing one UsdVol.Volume with one
UsdVol.OpenVDBAsset child per grid; the filePath / fieldName / fieldIndex
attributes are time-sampled across the supplied frame range. No Houdini
required — works with only usd-core.
"""

import contextlib
import os
from pathlib import Path

from pxr import Sdf, Usd, UsdGeom, UsdVol

from usd_clips import anchor_to_output, check_frame_template, resolve_filepath
from vdb_tools import VdbParseError, read_vdb_inspect


class VdbStitchError(Exception):
    """Raised when the stitch operation cannot proceed."""


def stitch_vdb_volume_usd(
    filepath_template: str,
    output_path: str,
    frame_range: tuple[int, int],
    volume_name: str,
    parent_primpath: str,
    probe_frame: int | None = None,
    grids: list[str] | None = None,
    strict: bool = False,
) -> dict:
    try:
        start, end = int(frame_range[0]), int(frame_range[1])
    except (IndexError, TypeError, ValueError) as e:
        raise VdbStitchError(
            f"invalid frame_range, expected [start, end] integers, "
            f"got {frame_range!r}"
        ) from e
    if start > end:
        raise VdbStitchError(
            f"invalid frame_range: start ({start}) > end ({end})"
        )
    if not Sdf.Path.IsValidPathString(parent_primpath):
        raise VdbStitchError(
            f"parent_primpath is not a valid USD path string: "
            f"{parent_primpath!r}"
        )
    parent_path = Sdf.Path(parent_primpath)
    if not (parent_path.IsAbsolutePath() and parent_path.IsPrimPath()):
        raise VdbStitchError(
            f"parent_primpath must be an absolute USD prim path "
            f"(e.g. '/scene'), got {parent_primpath!r}"
        )
    if not volume_name or not Sdf.Path.IsValidIdentifier(volume_name):
        raise VdbStitchError(
            f"volume_name must be a valid USD prim identifier "
            f"(letters, digits, underscores; cannot start with a digit), "
            f"got {volume_name!r}"
        )

    # Paths are written as given; existence and the probe are checked where
    # USD will resolve them from the output layer.
    file_frames = list(range(start, end + 1))
    check_frame_template(filepath_template, len(file_frames), VdbStitchError)
    file_paths  = [resolve_filepath(filepath_template, f) for f in file_frames]
    missing = [
        {"frame": f, "path": anchor_to_output(p, output_path)}
        for f, p in zip(file_frames, file_paths)
        if not Path(anchor_to_output(p, output_path)).exists()
    ]
    if missing and strict:
        raise VdbStitchError(
            f"strict mode: {len(missing)} source file(s) missing "
            f"(first: {missing[0]['path']})"
        )

    if probe_frame is None:
        probe_frame = start
    try:
        probe_frame = int(probe_frame)
    except (TypeError, ValueError) as e:
        raise VdbStitchError(
            f"invalid probe_frame, expected integer, got {probe_frame!r}"
        ) from e
    if not (start <= probe_frame <= end):
        raise VdbStitchError(
            f"probe_frame {probe_frame} is outside frame_range "
            f"[{start}, {end}]"
        )
    probe_path = anchor_to_output(resolve_filepath(filepath_template, probe_frame), output_path)
    if not Path(probe_path).exists():
        raise VdbStitchError(
            f"probe file does not exist: {probe_path}"
        )

    try:
        probe_info = read_vdb_inspect(probe_path)
    except (FileNotFoundError, VdbParseError) as e:
        raise VdbStitchError(f"could not inspect probe file: {e}") from e

    probe_grid_names = [g["name"] for g in probe_info["grids"]]
    if grids is not None:
        unknown = [g for g in grids if g not in probe_grid_names]
        if unknown:
            raise VdbStitchError(
                f"requested grids not present in probe ({probe_path}): "
                f"{unknown}; probe contains {probe_grid_names}"
            )
        target_grids = list(grids)
    else:
        target_grids = probe_grid_names

    if not target_grids:
        raise VdbStitchError(
            f"no grids to write (probe file {probe_path} has no grids)"
        )

    invalid = [g for g in target_grids if not Sdf.Path.IsValidIdentifier(g)]
    if invalid:
        raise VdbStitchError(
            f"grid names are not valid USD prim identifiers: {invalid}. "
            f"USD prim names must start with a letter or underscore and "
            f"contain only letters, digits, and underscores."
        )

    out_path = Path(output_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    # Claim the path with an exclusive create, so two concurrent calls cannot
    # both pass an existence check and have the second truncate the first.
    try:
        os.close(os.open(out_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except FileExistsError:
        raise VdbStitchError(
            f"output_path already exists, refusing to overwrite: {output_path}"
        ) from None

    try:
        stage = Usd.Stage.CreateNew(output_path)

        UsdGeom.Xform.Define(stage, parent_primpath)
        vol_path = f"{parent_primpath.rstrip('/')}/{volume_name}"
        UsdGeom.Xform.Define(stage, vol_path)
        vol = UsdVol.Volume.Define(stage, vol_path)

        grid_summaries = []
        for grid_name in target_grids:
            grid_path = f"{vol_path}/{grid_name}"
            vdb = UsdVol.OpenVDBAsset.Define(stage, grid_path)
            vol.CreateFieldRelationship(grid_name, grid_path)

            filepath_attr   = vdb.CreateFilePathAttr()
            fieldname_attr  = vdb.CreateFieldNameAttr()
            fieldindex_attr = vdb.CreateFieldIndexAttr()

            for f, p in zip(file_frames, file_paths):
                filepath_attr.Set(p, f)
                fieldname_attr.Set(grid_name, f)
                fieldindex_attr.Set(0, f)

            grid_summaries.append({
                "grid_name": grid_name,
                "prim_path": grid_path,
            })

        stage.SetStartTimeCode(start)
        stage.SetEndTimeCode(end)
        stage.GetRootLayer().Save()
    except BaseException:
        # A cleanup failure must not replace the error worth reporting.
        with contextlib.suppress(OSError):
            out_path.unlink(missing_ok=True)
        raise

    return {
        "status":          "ok",
        "output_path":     str(out_path),
        "volume_primpath": vol_path,
        "grids":           grid_summaries,
        "frame_range":     [start, end],
        "frame_count":     len(file_frames),
        "probe_frame":     probe_frame,
        "probe_path":      probe_path,
        "missing_files":   missing,
    }
