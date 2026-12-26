"""
tool_policy.py — How the tools are registered

The annotations tell a client what a tool does to files, so that it can run the
read tools without asking for each one.

usd_exclusive lets one USD operation run at a time. The MCP server runs sync
tools in worker threads, and an agent may issue several calls at once. USD
allows concurrent reads, but not reading a layer while another thread edits it:
both go through the process-wide layer cache, so two calls naming the same file
share one layer, and the clash corrupts the heap and takes the server down.
"""

import functools
import threading
import traceback

from mcp.types import ToolAnnotations

READS = ToolAnnotations(read_only_hint=True, open_world_hint=False)
# Refuses to overwrite: it only ever adds files.
CREATES = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
EDITS = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)

_LOCK = threading.Lock()


def usd_exclusive(fn):
    """Run fn while no other wrapped function is running."""

    @functools.wraps(fn)
    def locked(*args, **kwargs):
        with _LOCK:
            try:
                return fn(*args, **kwargs)
            except Exception as e:
                # The traceback keeps the stages and layers of the failed call
                # alive. Drop them here, not after the lock is released.
                error: BaseException | None = e
                while error is not None:
                    traceback.clear_frames(error.__traceback__)
                    error = error.__cause__ or error.__context__
                raise

    return locked
