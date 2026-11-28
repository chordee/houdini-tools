"""Hierarchy and camera reads are capped like every other list-returning tool.

Without a cap, one call on a production stage returns every prim in it, which
can exceed what an MCP client is able to hold. The cap keeps the true total
and a truncated flag, so a cut list is never mistaken for a complete one.
"""

import pytest
from pxr import Usd, UsdGeom

from usd_tools import read_cameras, read_composed_hierarchy, read_layer_hierarchy


@pytest.fixture
def stage_path(tmp_path):
    path = tmp_path / "s.usda"
    stage = Usd.Stage.CreateNew(str(path))
    UsdGeom.Xform.Define(stage, "/World")
    for i in range(5):
        UsdGeom.Camera.Define(stage, f"/World/cam{i}")
    stage.GetRootLayer().Save()
    return str(path)


@pytest.mark.parametrize("read", [read_layer_hierarchy, read_composed_hierarchy])
def test_hierarchy_limit_keeps_the_total_and_parents_first(stage_path, read):
    result = read(stage_path, limit=2)

    assert result["prim_count"] == 2
    assert result["total_prim_count"] == 6
    assert result["truncated"] is True
    assert [p["path"] for p in result["prims"]] == ["/World", "/World/cam0"]


@pytest.mark.parametrize("read", [read_layer_hierarchy, read_composed_hierarchy])
def test_hierarchy_under_the_limit_is_not_truncated(stage_path, read):
    result = read(stage_path)

    assert result["prim_count"] == result["total_prim_count"] == 6
    assert result["truncated"] is False


def test_camera_limit_keeps_the_total(stage_path):
    result = read_cameras(stage_path, limit=3)

    assert result["camera_count"] == 3
    assert result["total_camera_count"] == 5
    assert result["truncated"] is True


@pytest.mark.parametrize("read", [read_layer_hierarchy, read_composed_hierarchy, read_cameras])
def test_negative_limit_is_rejected(stage_path, read):
    with pytest.raises(ValueError, match="limit"):
        read(stage_path, limit=-1)
