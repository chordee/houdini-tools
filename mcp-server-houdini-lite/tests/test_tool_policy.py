"""How the server registers its tools: annotations, and one USD call at a time."""

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from mcp.client.client import Client
from mcp.shared.exceptions import MCPError
from pxr import Sdf

import server
from tool_policy import usd_exclusive
from usd_handlers import usd_read_attribute_value

SERVER_DIR = Path(__file__).resolve().parent.parent

EDITS_IN_PLACE = {
    "usd_write_layer_metadata", "usd_replace_anchors",
    "usd_add_sublayers", "usd_insert_sublayers", "usd_remove_sublayers",
}
CREATES_FILES = {
    "usd_create_expressions_layer", "usd_stitch_clips",
    "bgeo_stitch_usd_clips", "vdb_stitch_volume_usd",
}


@pytest.mark.anyio
async def test_annotations_say_which_tools_change_files():
    async with Client(server.app) as client:
        tools = {t.name: t.annotations for t in (await client.list_tools()).tools}

    assert {n for n, a in tools.items() if not a.read_only_hint} == EDITS_IN_PLACE | CREATES_FILES
    assert {n for n, a in tools.items() if a.destructive_hint} == EDITS_IN_PLACE


def test_failed_call_lets_go_of_its_layers_before_the_next_one(tmp_path):
    """The exception outlives the lock, and its traceback would keep the stage
    alive to be torn down while another call edits the same layer."""
    path = tmp_path / "a.usda"
    path.write_text('#usda 1.0\ndef "P" {}\n', encoding="utf-8")

    with pytest.raises(MCPError) as failure:
        usd_exclusive(usd_read_attribute_value)(str(path), "/P", "no_such_attribute")

    assert "no_such_attribute" in str(failure.value)
    assert Sdf.Layer.Find(str(path)) is None


def test_parallel_reads_and_writes_of_one_file_do_not_crash(tmp_path):
    """Without the lock this corrupts the heap and kills the process, usually
    within the first few rounds, so it runs in a process of its own."""
    script = textwrap.dedent("""
        import sys
        from concurrent.futures import ThreadPoolExecutor

        import mcp.server

        tools = {}

        class Recorder:
            def tool(self, **_):
                return lambda fn: tools.setdefault(fn.__name__, fn)

        import usd_handlers
        usd_handlers.register(Recorder())
        path = sys.argv[1]

        def expect_error(name, *args):
            try:
                tools[name](*args)
            except Exception:
                return
            raise AssertionError(name)

        calls = [
            lambda i: tools["usd_write_layer_metadata"](path, {"startTimeCode": i}),
            lambda i: tools["usd_read_hierarchy_composed"](path),
            lambda i: tools["usd_read_cameras"](path),
            lambda i: tools["usd_add_sublayers"](path, [f"./s{i}.usda"], "append"),
            lambda i: tools["usd_read_asset_paths"](path),
            lambda i: expect_error("usd_read_attribute_value", path, "/P0", "missing"),
        ]
        with ThreadPoolExecutor(12) as pool:
            for future in [pool.submit(call, i) for i in range(12) for call in calls]:
                future.result()
        print("survived")
    """)
    scene = tmp_path / "scene.usda"
    scene.write_text("#usda 1.0\n" + "".join(
        f'def Xform "P{i}" {{\n    def Camera "c" {{}}\n    asset f = @./x{i}.png@\n}}\n' for i in range(300)
    ), encoding="utf-8")

    done = subprocess.run(
        [sys.executable, "-c", script, str(scene)],
        cwd=SERVER_DIR, capture_output=True, text=True, timeout=120,
    )

    assert (done.returncode, done.stdout.strip()) == (0, "survived"), done.stderr[-2000:]
