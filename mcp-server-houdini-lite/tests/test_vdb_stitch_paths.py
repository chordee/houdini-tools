"""A relative VDB template resolves against the output layer, not the cwd."""

from pxr import Usd
from test_vdb_header_parse import _vdb

from vdb_clips import stitch_vdb_volume_usd


def test_relative_template_is_checked_where_usd_resolves_it(tmp_path, monkeypatch):
    cache = tmp_path / "shot" / "cache"
    cache.mkdir(parents=True)
    for f in (1, 2):
        (cache / f"vol.{f}.vdb").write_bytes(_vdb([], ["density"]))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    out = tmp_path / "shot" / "vol.usda"

    result = stitch_vdb_volume_usd(
        filepath_template="./cache/vol.$F.vdb",
        output_path=str(out),
        frame_range=(1, 2),
        volume_name="smoke",
        parent_primpath="/fx",
        strict=True,
    )

    assert result["missing_files"] == []
    stage = Usd.Stage.Open(str(out))
    file_path = stage.GetPrimAtPath("/fx/smoke/density").GetAttribute("filePath").Get(2)
    assert file_path.resolvedPath
