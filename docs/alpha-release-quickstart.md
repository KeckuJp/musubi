# Alpha release quickstart

Musubi alpha releases ship prebuilt archives. With them you can run the 3D Musubi Studio, the `musubi-mcp` server and the read-only `musubi-node` without a Rust toolchain or a source checkout.

## What a release contains

| File | Contents |
|---|---|
| `musubi-node-<version>-<platform>.tar.gz` | The `musubi-node` binary with `LICENSE` and `NOTICE`. Platforms: `Linux-X64`, `Linux-ARM64` (glibc 2.31 or newer), `macOS-ARM64`, `Windows-X64` (the binary is `musubi-node.exe`). |
| `musubi-python-<version>.tar.gz` | `pyproject.toml` and the five public packages `musubi_py`, `musubi_ocean`, `musubi_mcp`, `musubi_bridges` and `musubi_bench`. The Studio UI and the UxV catalog are inside `musubi_bench`. |
| `musubi_python-<pep440>-py3-none-any.whl` | The same five packages as a pure-Python wheel, with the `musubi-studio`, `musubi-bench`, `musubi-mcp` and `musubi-bridge` commands. |
| `SHA256SUMS.txt` | The SHA-256 digest of every archive. |

You need Python 3.10 or newer. The packages have no third-party dependencies. The wheel name carries the Python package version (for example `0.1.0a1`), which can differ from the release label; `SHA256SUMS.txt` lists the exact name.

Download the files from the project's GitHub Releases page into one empty folder.

## Option A: zero-clone Studio and MCP with `uvx` or the wheel (30 seconds)

Check the wheel against the published digests, then start Studio with [`uvx`](https://docs.astral.sh/uv/):

```sh
shasum -a 256 -c --ignore-missing SHA256SUMS.txt
WHEEL="$PWD/$(ls musubi_python-*-py3-none-any.whl)"
uvx --from "$WHEEL" musubi-studio --studio-dir "$HOME/.musubi-studio" --open-browser
```

Without `uv`, install the wheel into a virtual environment instead:

```sh
python3 -m venv .venv
.venv/bin/python3 -m pip install "$WHEEL"
.venv/bin/musubi-studio --studio-dir "$HOME/.musubi-studio" --open-browser
```

Studio serves on `127.0.0.1:8765` and opens the curated sample runs. The same command runs the headless UxV ERC/DRC:

```sh
uvx --from "$WHEEL" musubi-studio --studio-dir "$HOME/.musubi-studio" --drc --json
```

Connect Claude Code or Codex to the 19-tool MCP server over stdio:

```sh
claude mcp add --transport stdio musubi -- uvx --from "$WHEEL" musubi-mcp --studio-dir "$HOME/.musubi-studio"
codex mcp add musubi -- uvx --from "$WHEEL" musubi-mcp --studio-dir "$HOME/.musubi-studio"
```

Outside a source checkout, `musubi-mcp` uses the directory it starts in as its root, so scaffolded assets and imported captures stay in that folder. Pass `--repo-root <folder>` to pin another one. The ocean CSV bridge, adapter scaffold and adapter conformance tools need a source checkout as the root.

## Option B: prebuilt `musubi-node` and the Python bundle, no Rust toolchain (3 minutes)

Download `musubi-node-<version>-<platform>.tar.gz` for your platform, `musubi-python-<version>.tar.gz` and `SHA256SUMS.txt`. Verify them and unpack them side by side. `--ignore-missing` skips the listed files you did not download; with every release file in the folder, `shasum -a 256 -c SHA256SUMS.txt` checks them all.

```sh
shasum -a 256 -c --ignore-missing SHA256SUMS.txt
mkdir musubi
tar -xzf musubi-node-<version>-<platform>.tar.gz -C musubi
tar -xzf musubi-python-<version>.tar.gz -C musubi
cd musubi
```

The alpha binary is not notarized. If macOS refuses to run it, clear the download quarantine flag after the checksum passes:

```sh
xattr -d com.apple.quarantine musubi-node
```

Smoke-check the node over stdio. It answers one JSON line with `"ok":true` and `"node_id":"local"`:

```sh
echo '{"op":"health"}' | ./musubi-node --stdio --node-id local
```

On Windows, use PowerShell. `shasum` is not built in, so compare each digest with its line in `SHA256SUMS.txt` (`certutil -hashfile <file> SHA256` prints the same digest), then unpack with the built-in `tar` and run `musubi-node.exe`:

```powershell
Get-FileHash musubi-node-<version>-Windows-X64.tar.gz, musubi-python-<version>.tar.gz -Algorithm SHA256
Get-Content SHA256SUMS.txt
mkdir musubi
tar -xzf musubi-node-<version>-Windows-X64.tar.gz -C musubi
tar -xzf musubi-python-<version>.tar.gz -C musubi
cd musubi
'{"op":"health"}' | .\musubi-node.exe --stdio --node-id local
```

`Get-FileHash` prints upper-case hex and `SHA256SUMS.txt` lower case; the digits must match. Option A works the same way on Windows: `uvx --from (Resolve-Path musubi_python-*-py3-none-any.whl) musubi-studio --studio-dir "$HOME\.musubi-studio" --open-browser`.

Launch Studio from the unpacked Python bundle:

```sh
export PYTHONPATH="$PWD/musubi-python-<version>"
python3 -m musubi_bench.cli --studio-dir "$HOME/.musubi-studio" --open-browser
```

To watch a live vehicle next to QGroundControl, keep QGC as the primary ground station, enable *Application Settings -> MAVLink -> MAVLink Forwarding* to `127.0.0.1:14445`, and run each command in its own terminal (with `PYTHONPATH` exported as above):

```sh
./musubi-node --unix /tmp/musubi-node.sock
python3 -m musubi_bridges.cli mavlink-udp --qgc-forwarding --node-unix /tmp/musubi-node.sock
python3 -m musubi_bench.cli --node /tmp/musubi-node.sock
```

`musubi-bridge` with `--qgc-forwarding` only receives on `127.0.0.1:14445` (`egress=0`) and prints `egress_packets_sent=0` when it stops. Studio shows the vehicle pose from the node journal; it cannot arm, change modes or write parameters.

To use the MCP server from this bundle, pass the package path explicitly:

```sh
claude mcp add --transport stdio musubi -- env PYTHONPATH="$PWD/musubi-python-<version>" python3 -m musubi_mcp.server --studio-dir "$HOME/.musubi-studio"
```

## Scope and release gate

- Release scope is `SOURCE_AND_ALPHA_PREVIEW`. Public alpha archives ship only the read-only (`egress=0`) observation node and the Studio, MCP, bridge and codec packages, under the Apache-2.0 license. They carry no control or command components and send nothing to a device.
- An alpha archive is a preview. It is not a hardware certification, an airworthiness or safety qualification, or a statement that any vehicle configuration is fit to fly.
- Each archive set passes a fail-closed bundle verifier before upload. The verifier checks every digest, refuses any file outside `musubi-node` and the five public packages (and any link, path traversal or compiled bytecode), and runs an offline clean-room smoke test: node health, the headless DRC and an MCP `tools/list` handshake from a folder outside any checkout.
- A passing build is not a release. Every public release needs an explicit human release sign-off over the pinned `SHA256SUMS.txt`, and the build workflow never publishes a GitHub Release by itself.
