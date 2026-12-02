# Musubi MCP server

From a trusted Musubi checkout, install the three Python packages into a Python 3.10+ environment. The server uses only the standard library at runtime.

```sh
python3 -m venv .venv
.venv/bin/python3 -m pip install -e python/
# With uv, use: uv pip install --python .venv/bin/python3 -e python/
```

## Register the local server

Run the command for your client from the checkout. Using the environment's absolute Python path also works when the client starts in another directory.

```sh
codex mcp add musubi -- "$PWD/.venv/bin/python3" -m musubi_mcp.server --repo-root "$PWD"
claude mcp add --transport stdio musubi -- "$PWD/.venv/bin/python3" -m musubi_mcp.server --repo-root "$PWD"
```

For Cursor, put this entry in the project's `.cursor/mcp.json`, replacing both example paths.

```json
{
  "mcpServers": {
    "musubi": {
      "command": "/path/to/musubi/.venv/bin/python3",
      "args": ["-m", "musubi_mcp.server", "--repo-root", "/path/to/musubi"]
    }
  }
}
```

The installed `musubi-mcp` entry point accepts the same flag. Root selection uses `--repo-root`, then `MUSUBI_ROOT`, then the checkout containing the editable installation. Keep the checkout available for its bridge and scaffold helpers.

## Tools

| Tool | Inputs and result |
|---|---|
| `musubi_list_capabilities` | Lists Tier-1 adapters, profile formats, node and adapter kit paths. |
| `musubi_node_health` | Reads health from a running node. Supply a checkout-local `unix` socket (default `musubi-node.sock`), or a TCP `port` and optional loopback `host`. |
| `musubi_node_stats` | Reads counters from the same endpoint choices. |
| `musubi_bridge_ocean_csv` | Supply `csv` (up to 1 MiB UTF-8), `profile_id`, and `platform_id`. Choose `format` (`civil` or decoded `imc`), and declare `vertical_datum` if known. Returns a VerticalProfile envelope with a SHA-256 digest and its MARK status. |
| `musubi_scaffold_adapter` | Supply a lowercase `name`, optional `kind` (`rust` or `ocean-csv`) and `domain`. Creates a fresh directory at `adapters/<name>` or `target_dir` under `adapters/`. Returns paths and commands to run from the generated directory. |
| `musubi_check_adapter_surface` | Supply `path` to an adapter's `src/lib.rs` (up to 1 MiB). Reports lexical findings for unsafe code, actuation names and missing MARK/quarantine calls. Optional `run_conformance: true` runs the trusted checkout's built-in suite with `cargo test --manifest-path Cargo.toml --frozen -p musubi-conformance`. Its exit status is reported separately from the source scan. |

Try “List the supported ocean formats”, “Read node stats on loopback port 7878”, or “Scaffold a subsurface Rust adapter named survey-probe and scan its source”.

## Scope

The MCP transport is local stdio using protocol version `2024-11-05`. Node access requires an already-running local service and exposes only health and stats. Device command transmission and arbitrary shell execution have no tool entry points. Unix socket directories must be owned by the launching user or root and disallow group and other writes. Use a trusted node endpoint and checkout, including its scripts, Rust dependencies and build configuration.

Scaffolding writes new files. The optional conformance run requires the pinned Rust toolchain and cached dependencies, and Cargo may write build outputs. The scan reads the selected source without compiling it. To exercise a generated adapter's own conformance tests, review its code and use the returned next-step command. A lexical scan can miss indirect behaviour. The profile digest supports change detection against a known digest. Origin authentication requires separate evidence.
