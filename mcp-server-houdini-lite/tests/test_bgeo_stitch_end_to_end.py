"""End-to-end stitching against real Houdini caches, writing a real USD stage.

Every other bgeo test mocks something — _scan_directory, _read_meta, or
_write_clips_layer — so until now no test had ever produced an actual clip
stage from actual .bgeo.sc input. These do.

offset_sparse is the sequence that makes the auto-detection contract visible:
its usdconfigsampleframe values (1001, 1003, ... 1023) do not match the frame
numbers in its filenames (0001-0012). Code that re-resolved the template from a
sample frame would look for offset_sparse.1001.bgeo.sc and find nothing, so the
asset paths below only come out right if the scanned mapping is what is used.
"""

import pytest
from conftest import BGEO_SEQ_DIR
from pxr import Sdf, Usd

from bgeo_clips import BgeoClipsError, stitch_bgeo_clips

EXPECTED_SAMPLE_FRAMES = [1001, 1003, 1005, 1007, 1009, 1011,
                          1013, 1015, 1017, 1019, 1021, 1023]


def _clip_asset_paths(stage_path):
    """Read back the clip asset paths the stitcher authored."""
    stage = Usd.Stage.Open(str(stage_path))
    prim = stage.GetPrimAtPath("/ROOT")
    clips = prim.GetMetadata("clips")
    return [str(p.path) for p in clips["default"]["assetPaths"]]


def test_auto_detected_stitch_uses_scanned_paths_not_the_template(tmp_path):
    output_path = tmp_path / "out.usda"

    result = stitch_bgeo_clips(
        filepath_template=str(BGEO_SEQ_DIR / "offset_sparse.$F4.bgeo.sc"),
        output_path=str(output_path),
        strict=True,
    )

    assert result["status"] == "ok"
    assert result["primpath"] == "/ROOT"          # from usdconfigpathprefix
    assert result["frame_range"] == [1001, 1023]  # from usdconfigsampleframe
    assert result["frame_count"] == 12
    assert result["missing_files"] == []
    assert output_path.exists()

    # The authored assets must be the files that were scanned. Re-resolving
    # 1001..1023 through the template would have produced nonexistent paths.
    asset_paths = _clip_asset_paths(output_path)
    assert len(asset_paths) == 12
    assert [p.split("/")[-1] for p in asset_paths] == [
        f"offset_sparse.{n:04d}.bgeo.sc" for n in range(1, 13)
    ]


def test_auto_detected_stitch_preserves_the_sparse_timeline(tmp_path):
    output_path = tmp_path / "out.usda"

    stitch_bgeo_clips(
        filepath_template=str(BGEO_SEQ_DIR / "offset_sparse.$F4.bgeo.sc"),
        output_path=str(output_path),
        strict=True,
    )

    stage = Usd.Stage.Open(str(output_path))
    clips = stage.GetPrimAtPath("/ROOT").GetMetadata("clips")
    assert [t[0] for t in clips["default"]["times"]] == EXPECTED_SAMPLE_FRAMES
    assert stage.GetStartTimeCode() == 1001
    assert stage.GetEndTimeCode() == 1023


def test_loop_does_not_densify_an_auto_detected_sparse_timeline(tmp_path):
    """Both ranges omitted: the scanned timeline wins and loop is inert."""
    output_path = tmp_path / "out.usda"

    result = stitch_bgeo_clips(
        filepath_template=str(BGEO_SEQ_DIR / "offset_sparse.$F4.bgeo.sc"),
        output_path=str(output_path),
        loop=True,
        strict=True,
    )

    assert result["frame_count"] == 12
    # Each scanned file appears once and in order: looping would repeat them.
    assert [p.split("/")[-1] for p in _clip_asset_paths(output_path)] == [
        f"offset_sparse.{n:04d}.bgeo.sc" for n in range(1, 13)
    ]
    stage = Usd.Stage.Open(str(output_path))
    clips = stage.GetPrimAtPath("/ROOT").GetMetadata("clips")
    assert [t[0] for t in clips["default"]["times"]] == EXPECTED_SAMPLE_FRAMES


def test_topology_and_manifest_are_written_alongside_the_stage(tmp_path):
    output_path = tmp_path / "out.usda"

    result = stitch_bgeo_clips(
        filepath_template=str(BGEO_SEQ_DIR / "offset_sparse.$F4.bgeo.sc"),
        output_path=str(output_path),
        strict=True,
    )

    topology = tmp_path / "out.topology.usda"
    manifest = tmp_path / "out.manifest.usda"
    assert result["topology_path"] == str(topology)
    assert result["manifest_path"] == str(manifest)
    assert topology.exists() and manifest.exists()
    assert Sdf.Layer.FindOrOpen(str(topology)) is not None
    assert Sdf.Layer.FindOrOpen(str(manifest)) is not None


def test_explicit_frame_range_resolves_through_the_template(tmp_path):
    """configured.2-13 has sample frames equal to its filename frames."""
    output_path = tmp_path / "out.usda"

    result = stitch_bgeo_clips(
        filepath_template=str(BGEO_SEQ_DIR / "configured.$F.bgeo.sc"),
        output_path=str(output_path),
        frame_range=(2, 13),
        primpath="/ROOT",
        strict=True,
    )

    assert result["frame_count"] == 12
    assert [p.split("/")[-1] for p in _clip_asset_paths(output_path)] == [
        f"configured.{n}.bgeo.sc" for n in range(2, 14)
    ]


def test_primpath_inconsistent_with_the_cache_is_rejected(tmp_path):
    """offset_sparse declares /ROOT/mesh, so /Elsewhere cannot hold its samples."""
    with pytest.raises(BgeoClipsError, match="not descendants"):
        stitch_bgeo_clips(
            filepath_template=str(BGEO_SEQ_DIR / "offset_sparse.$F4.bgeo.sc"),
            output_path=str(tmp_path / "out.usda"),
            primpath="/Elsewhere",
            strict=True,
        )

    assert list(tmp_path.glob("out*")) == []


def test_usdc_output_is_a_real_crate_file(tmp_path):
    """The output used to be USDA text whatever the extension, so a .usdc
    reported ok and then could not be reopened."""
    output_path = tmp_path / "out.usdc"

    stitch_bgeo_clips(
        filepath_template=str(BGEO_SEQ_DIR / "offset_sparse.$F4.bgeo.sc"),
        output_path=str(output_path),
        gen_topology=False,
        gen_manifest=False,
    )

    assert output_path.read_bytes()[:8] == b"PXR-USDC"
    layer = Sdf.Layer.FindOrOpen(str(output_path))
    clips = layer.GetPrimAtPath("/ROOT").GetInfo("clips")["default"]
    assert len(clips["assetPaths"]) == len(EXPECTED_SAMPLE_FRAMES)


def test_asset_path_containing_at_sign_survives(tmp_path):
    src = tmp_path / "we@ird"
    src.mkdir()
    for f in (2, 3):
        (src / f"configured.{f}.bgeo.sc").write_bytes(
            (BGEO_SEQ_DIR / f"configured.{f}.bgeo.sc").read_bytes()
        )
    output_path = tmp_path / "out.usda"

    stitch_bgeo_clips(
        filepath_template=str(src / "configured.$F.bgeo.sc"),
        output_path=str(output_path),
        gen_topology=False,
        gen_manifest=False,
    )

    layer = Sdf.Layer.FindOrOpen(str(output_path))
    paths = [a.path for a in layer.GetPrimAtPath("/ROOT").GetInfo("clips")["default"]["assetPaths"]]
    assert all("we@ird/configured." in p for p in paths)


def test_nested_primpath_carries_the_clips_itself(tmp_path):
    """Clips on the top prim with primPath set deeper map /ROOT/x in the stage
    to /ROOT/grid/x in the clip; the namespaces only line up when the clips
    sit on the primpath prim."""
    output_path = tmp_path / "out.usda"

    stitch_bgeo_clips(
        filepath_template=str(BGEO_SEQ_DIR / "configured.$F.bgeo.sc"),
        output_path=str(output_path),
        frame_range=(2, 3),
        primpath="/ROOT/grid",
        gen_topology=False,
        gen_manifest=False,
    )

    layer = Sdf.Layer.FindOrOpen(str(output_path))
    assert not layer.GetPrimAtPath("/ROOT").HasInfo("clips")
    clips = layer.GetPrimAtPath("/ROOT/grid").GetInfo("clips")["default"]
    assert clips["primPath"] == "/ROOT/grid"
    assert layer.defaultPrim == "ROOT"


def test_explicit_probe_frame_uses_the_scanned_sample_frame(tmp_path):
    """offset_sparse.0001 carries sample frame 1001; the template would look
    for offset_sparse.1001, which does not exist."""
    result = stitch_bgeo_clips(
        filepath_template=str(BGEO_SEQ_DIR / "offset_sparse.$F4.bgeo.sc"),
        output_path=str(tmp_path / "out.usda"),
        probe_frame=1001,
    )

    assert result["status"] == "ok"


def test_relative_template_is_checked_against_the_output(tmp_path, monkeypatch):
    shot = tmp_path / "shot"
    (shot / "cache").mkdir(parents=True)
    for f in (2, 3):
        (shot / "cache" / f"configured.{f}.bgeo.sc").write_bytes(
            (BGEO_SEQ_DIR / f"configured.{f}.bgeo.sc").read_bytes()
        )
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    result = stitch_bgeo_clips(
        filepath_template="./cache/configured.$F.bgeo.sc",
        output_path=str(shot / "out.usda"),
        frame_range=(2, 3),
        strict=True,
    )

    assert result["missing_files"] == []
    layer = Sdf.Layer.FindOrOpen(str(shot / "out.usda"))
    paths = [a.path for a in layer.GetPrimAtPath("/ROOT").GetInfo("clips")["default"]["assetPaths"]]
    assert paths == ["./cache/configured.2.bgeo.sc", "./cache/configured.3.bgeo.sc"]


def test_bare_template_scan_finds_the_cache_in_the_working_directory(tmp_path, monkeypatch):
    """The output directory always exists once outputs are reserved, so a bare
    template must be placed by where matching files are, not by which
    directory exists."""
    cache = tmp_path / "cache"
    cache.mkdir()
    for f in (2, 3):
        (cache / f"configured.{f}.bgeo.sc").write_bytes(
            (BGEO_SEQ_DIR / f"configured.{f}.bgeo.sc").read_bytes()
        )
    monkeypatch.chdir(cache)

    result = stitch_bgeo_clips(
        filepath_template="configured.$F.bgeo.sc",
        output_path=str(tmp_path / "shot" / "out.usda"),
        strict=True,
    )

    assert result["frame_range"] == [2, 3]
