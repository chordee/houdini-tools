import pytest
from pxr import Usd, UsdGeom

import bgeo_clips
from bgeo_clips import BgeoClipsError, stitch_bgeo_clips
from usd_clips import StitchClipsError, stitch_clips


def test_bgeo_scan_only_uses_files_matching_the_template(tmp_path, monkeypatch):
    target = tmp_path / "target.0001.bgeo.sc"
    unrelated = tmp_path / "zzz.0001.bgeo.sc"
    target.touch()
    unrelated.touch()

    monkeypatch.setattr(
        bgeo_clips,
        "_read_meta",
        lambda path, with_parts: {"sample_frame": 1001},
    )

    frame_map, _ = bgeo_clips._scan_directory(
        str(tmp_path / "target.{frame:04d}.bgeo.sc")
    )

    assert frame_map == {1001: str(target)}


def test_bgeo_scan_rejects_duplicate_sample_frames(tmp_path, monkeypatch):
    first = tmp_path / "target.0001.bgeo.sc"
    second = tmp_path / "target.0002.bgeo.sc"
    first.touch()
    second.touch()

    monkeypatch.setattr(
        bgeo_clips,
        "_read_meta",
        lambda path, with_parts: {"sample_frame": 1001},
    )

    with pytest.raises(BgeoClipsError, match="duplicate usdconfigsampleframe"):
        bgeo_clips._scan_directory(str(tmp_path / "target.$F4.bgeo.sc"))


def test_bgeo_auto_detection_uses_sparse_scanned_timeline_even_with_loop(
    tmp_path, monkeypatch
):
    first_path = tmp_path / "target.0001.bgeo.sc"
    second_path = tmp_path / "target.0002.bgeo.sc"
    first_path.touch()
    second_path.touch()
    captured = {}

    monkeypatch.setattr(
        bgeo_clips,
        "_scan_directory",
        lambda template: ({1001: str(first_path), 1003: str(second_path)}, []),
    )
    monkeypatch.setattr(
        bgeo_clips,
        "_read_meta",
        lambda path: {"path_prefix": "/Geometry", "parts": [("", "Polygon")], "other_options": []},
    )
    monkeypatch.setattr(
        bgeo_clips,
        "_write_clips_layer",
        lambda **kwargs: captured.update(kwargs),
    )

    result = stitch_bgeo_clips(
        filepath_template=str(tmp_path / "target.{frame:04d}.bgeo.sc"),
        output_path=str(tmp_path / "out.usda"),
        gen_topology=False,
        gen_manifest=False,
        strict=True,
        loop=True,
    )

    assert captured["asset_paths"] == [str(first_path), str(second_path)]
    assert captured["scene_frames"] == [1001, 1003]
    assert result["missing_files"] == []


@pytest.mark.parametrize(
    ("frame_range", "scene_range", "message"),
    [
        ((2, 1), None, "frame_range"),
        ((1, 2), (2, 1), "scene_range"),
    ],
)
def test_usd_stitch_rejects_reversed_ranges_before_writing(
    tmp_path, frame_range, scene_range, message
):
    with pytest.raises(StitchClipsError, match=message):
        stitch_clips(
            filepath_template=str(tmp_path / "cache.{frame}.usda"),
            primpath="/root",
            output_path=str(tmp_path / "out.usda"),
            frame_range=frame_range,
            scene_range=scene_range,
            fps=24.0,
        )

    assert list(tmp_path.glob("out*")) == []


def test_usd_stitch_rejects_missing_probe_prim_before_writing(tmp_path):
    probe_path = tmp_path / "cache.1.usda"
    stage = Usd.Stage.CreateNew(str(probe_path))
    UsdGeom.Xform.Define(stage, "/Other")
    stage.GetRootLayer().Save()

    with pytest.raises(StitchClipsError, match="primpath.*not found"):
        stitch_clips(
            filepath_template=str(tmp_path / "cache.{frame}.usda"),
            primpath="/Missing",
            output_path=str(tmp_path / "out.usda"),
            frame_range=(1, 1),
            fps=24.0,
        )

    assert list(tmp_path.glob("out*")) == []


def test_usd_stitch_translates_malformed_probe_error_before_writing(tmp_path):
    probe_path = tmp_path / "cache.1.usda"
    probe_path.write_text("this is not usd\n", encoding="utf-8")

    with pytest.raises(StitchClipsError, match="could not open probe stage"):
        stitch_clips(
            filepath_template=str(tmp_path / "cache.{frame}.usda"),
            primpath="/root",
            output_path=str(tmp_path / "out.usda"),
            frame_range=(1, 1),
            fps=24.0,
        )

    assert list(tmp_path.glob("out*")) == []


def test_frame_token_resolves_beside_other_braces_in_the_path():
    """str.format raised KeyError on {shot}, and the frame token went unresolved."""
    from usd_clips import resolve_filepath

    assert resolve_filepath("D:/cache/{shot}/sim.{frame:04d}.bgeo.sc", 7) == (
        "D:/cache/{shot}/sim.0007.bgeo.sc"
    )
    assert resolve_filepath("D:/cache/sim.{frame}.usd", 7) == "D:/cache/sim.7.usd"
    assert resolve_filepath("D:/cache/sim.$F4.usd", 7) == "D:/cache/sim.0007.usd"


def test_usd_stitch_writes_a_relative_manifest_path(tmp_path):
    """The topology sublayer was relative and the manifest absolute, so moving
    the output directory broke only the manifest."""
    for frame in (1, 2):
        stage = Usd.Stage.CreateNew(str(tmp_path / f"cache.{frame}.usda"))
        UsdGeom.Xform.Define(stage, "/root")
        stage.GetRootLayer().Save()

    stitch_clips(
        filepath_template=str(tmp_path / "cache.{frame}.usda"),
        primpath="/root",
        output_path=str(tmp_path / "out.usda"),
        frame_range=(1, 2),
        fps=24.0,
    )

    out = Usd.Stage.Open(str(tmp_path / "out.usda"))
    clips = Usd.ClipsAPI(out.GetPrimAtPath("/root"))
    assert clips.GetClipManifestAssetPath("default").path == "out.manifest.usda"


def test_bgeo_stitch_rejects_a_clip_set_name_usda_cannot_hold(tmp_path):
    """The clip set name is written into USDA text verbatim."""
    from conftest import BGEO_SEQ_DIR

    with pytest.raises(BgeoClipsError, match="clip_set"):
        stitch_bgeo_clips(
            filepath_template=str(BGEO_SEQ_DIR / "offset_sparse.$F4.bgeo.sc"),
            output_path=str(tmp_path / "out.usda"),
            clip_set="my set",
        )

    assert list(tmp_path.glob("out*")) == []
