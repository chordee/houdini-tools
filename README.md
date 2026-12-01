# houdini-tools

Houdini toolkit plugin for Claude Code, Codex, and Antigravity (CLI & IDE). Bundles six skills plus a lightweight MCP server for inspecting `.bgeo.sc` caches and USD scene files without loading geometry.

## Contents

### Skills

| Skill | Purpose |
| --- | --- |
| `houdini-cli` | Drive Houdini's command-line tools (`ginfo`, `gconvert`, `hrender`, `husk`, `usdrecord`, `hython`, …) for geometry analysis, format conversion, and batch rendering. Detailed per-tool references live under `skills/houdini-cli/references/`. |
| `houdini-env` | Houdini environment variables, `houdini.env` syntax, and JSON package configuration. Covers `HOUDINI_PATH`, `HOUDINI_DSO_PATH`, `HOUDINI_USER_PREF_DIR`, package scan order, expression grammar, and best practices. |
| `houdini-locator` | Detect every Houdini installation on Windows or Linux and return the full path to `hython` / `houdinifx` for direct execution. Scans the official default install directories; for an install anywhere else, set `HFS` to its root. |
| `houdini-lite` | Companion guide for the bundled MCP server: bgeo header / metadata / attribute inspection, frame-sequence scans, USD hierarchy and composition arcs, camera reads, prim-attribute queries, asset-path and layer-dependency audits, render settings and products, and Value Clip stitching. |
| `houdini-node-help` | Write help documentation for a node or digital asset in Houdini's wiki markup — where the help lives, the file-naming rules the help server enforces, and the details agents get wrong when writing from memory. |
| `houdini-docs-local` | Read Houdini's documentation from the local install instead of sidefx.com — the URL-to-archive mapping, which archive holds what, and how to search when a path guess misses. For blocked networks, and for answers that match the installed version. |

### MCP Server

| Server | Purpose |
| --- | --- |
| `houdini-lite` | Reads `.bgeo.sc` files directly via Blosc decompression and BJSON parsing — **no Houdini installation required**. Inspects USD stages via a bundled `pxr`. |

See [`mcp-server-houdini-lite/README.md`](mcp-server-houdini-lite/README.md) for the full tool reference (inputs, outputs, JSON examples).

## Requirements

- Python 3.11+
- [uv](https://docs.astral.sh/uv/) — used by the bundled MCP server.
- A Houdini installation is **not required** for `houdini-lite`. It is required for `houdini-cli` (which drives real Houdini binaries) and is auto-detected by `houdini-locator`.

## Installation

The repo is a plugin marketplace that holds one plugin, `houdini-tools`. Install it from GitHub or from a local clone; both register it as `houdini-tools@houdini-tools`. Enable only one install of the plugin at a time, or the MCP server starts twice and every tool is listed twice.

The MCP server pulls its own Python dependencies on first run via `uv` — no manual `uv sync` required. The first launch downloads them, so it takes longer than later ones.

### From GitHub

**Claude Code**

```text
/plugin marketplace add chordee/houdini-tools
/plugin install houdini-tools@houdini-tools
```

**Codex**

```bash
codex plugin marketplace add chordee/houdini-tools
codex plugin add houdini-tools@houdini-tools
```

To update later, run `/plugin marketplace update houdini-tools` in Claude Code, or `codex plugin marketplace upgrade houdini-tools`.

### From a local clone

Clone the repo anywhere convenient. Paths below assume the clone lives at `<repo-root>` (e.g. `~/houdini-tools` or `C:\dev\houdini-tools`).

```bash
git clone https://github.com/chordee/houdini-tools.git
```

#### Claude Code

Add the repo as a marketplace in `~/.claude/settings.json`, then enable the plugin:

```json
"extraKnownMarketplaces": {
  "houdini-tools": {
    "source": {
      "source": "directory",
      "path": "<repo-root>"
    }
  }
},
"enabledPlugins": {
  "houdini-tools@houdini-tools": true
}
```

Or run `/plugin marketplace add <repo-root>` inside Claude Code. Reload with `/reload-plugins` (or restart Claude Code) — `houdini-lite` MCP server starts automatically.

#### Codex

```bash
codex plugin marketplace add "<repo-root>"
codex plugin add houdini-tools@houdini-tools
```

Codex reads `.mcp.json` to launch the bundled MCP server. A local install copies the whole working tree, including any `.venv` and caches under `mcp-server-houdini-lite/`.

#### Antigravity (CLI & IDE)

Add the repo's parent directory as a marketplace in `~/.gemini/config/config.json` (or `~/.gemini/settings.json`), then enable the plugin:

```json
"extraKnownMarketplaces": {
  "houdini-tools": {
    "source": {
      "source": "directory",
      "path": "<parent-of-repo-root>"
    }
  }
},
"enabledPlugins": {
  "houdini-tools@houdini-tools": true
}
```

Reload plugins (or restart your session) — the staged plugin and its MCP servers will load automatically.

### Manifest reference

| File | Purpose |
| --- | --- |
| `.claude-plugin/marketplace.json` | Claude Code marketplace catalog |
| `.claude-plugin/plugin.json` | Claude Code plugin manifest |
| `.agents/plugins/marketplace.json` | Codex marketplace catalog |
| `.codex-plugin/plugin.json` | Codex plugin manifest |
| `.mcp.json` | Codex MCP server configuration |
| `plugin.json` | Antigravity plugin manifest |
| `mcp_config.json` | Antigravity MCP server configuration |

## Testing

```bash
cd mcp-server-houdini-lite
uv sync --group dev
uv run pytest
```

## Layout

```text
houdini-tools/
├── .claude-plugin/marketplace.json # Claude Code marketplace catalog
├── .claude-plugin/plugin.json     # Claude Code plugin manifest (with MCP server)
├── .agents/plugins/marketplace.json # Codex marketplace catalog
├── .codex-plugin/plugin.json      # Codex plugin manifest
├── .mcp.json                      # Codex MCP server config
├── plugin.json                    # Antigravity plugin manifest
├── mcp_config.json                # Antigravity MCP server config (with MCP server)
├── mcp-server-houdini-lite/       # Bundled MCP server (uv project)
└── skills/
    ├── houdini-cli/               # CLI tool reference + workflows
    │   └── references/            # Per-tool deep dives (husk, usdrecord, …)
    ├── houdini-env/               # Environment variables & package configuration
    ├── houdini-locator/           # Houdini install detection scripts
    ├── houdini-lite/              # MCP tool usage guide
    ├── houdini-node-help/         # Node help authoring format
    └── houdini-docs-local/        # Offline documentation lookup
```

## License

[MIT](LICENSE)
