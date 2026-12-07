"""Musubi MCP server using one UTF-8 JSON-RPC message per line."""
import argparse
import csv
import json
import os
from pathlib import Path
import subprocess
import sys

from .tools import LIMIT, TOOLS, call

VERSION = "2024-11-05"
MAX_FRAME = 6 * LIMIT + 8192


class RpcError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def error(request_id, code, message):
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def reject_constant(value):
    raise ValueError("invalid JSON number")


class Session:
    def __init__(self, root, studio_dir=None):
        self.studio_dir = studio_dir
        self.root = Path(root).resolve(strict=True)
        self.phase = "new"

    def handle(self, message):
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return error(None, -32600, "Invalid request")
        method = message.get("method")
        request_id = message.get("id")
        if not isinstance(method, str) or ("id" in message and type(request_id) not in (int, str)):
            return error(None, -32600, "Invalid request")
        params = message.get("params", {})
        if "id" not in message:
            if (method == "notifications/initialized" and self.phase == "negotiated"
                    and isinstance(params, dict)):
                self.phase = "ready"
            return None
        try:
            if not isinstance(params, dict):
                raise RpcError(-32602, "Expected object parameters")
            result = self.dispatch(method, params)
            return {"jsonrpc": "2.0", "id": request_id, "result": result}
        except RpcError as exc:
            return error(request_id, exc.code, str(exc))
        except Exception:
            return error(request_id, -32603, "Internal error")

    def dispatch(self, method, params):
        if method == "ping":
            return {}
        if method == "initialize":
            if self.phase != "new" or not isinstance(params.get("protocolVersion"), str):
                raise RpcError(-32602, "Expected initial protocolVersion")
            self.phase = "negotiated"
            try:
                call(self.root, "musubi_list_uxv_assets", {}, self.studio_dir)
            except Exception:
                pass
            return {"protocolVersion": VERSION, "capabilities": {"tools": {}},
                    "serverInfo": {"name": "musubi-mcp", "version": "0.1.0a1"}}
        if method not in ("tools/list", "tools/call"):
            raise RpcError(-32601, "Method not found")
        if self.phase != "ready":
            raise RpcError(-32002, "Initialize the session first")
        if method == "tools/list":
            return {"tools": [dict(name=name, **tool) for name, tool in TOOLS.items()]}
        name = params.get("name")
        if not isinstance(name, str) or name not in TOOLS:
            raise RpcError(-32602, "Unknown tool name")
        args = params.get("arguments", {})
        if not isinstance(args, dict):
            raise RpcError(-32602, "Expected arguments object")
        try:
            result = call(self.root, name, args, self.studio_dir)
            return {"content": [{"type": "text", "text": json.dumps(result, allow_nan=False)}]}
        except (ValueError, csv.Error) as exc:
            text = str(exc)[:256]
        except OSError as exc:
            text = f"Local operation failed ({exc.strerror or type(exc).__name__})"
        except subprocess.TimeoutExpired:
            text = "Conformance suite timed out"
        return {"isError": True, "content": [{"type": "text", "text": text}]}


def serve(root, reader, writer, studio_dir=None):
    session = Session(root, studio_dir)
    while line := reader.readline(MAX_FRAME + 1):
        if len(line) > MAX_FRAME:
            while line and not line.endswith(b"\n"):
                line = reader.readline(MAX_FRAME + 1)
            reply = error(None, -32600, "Request exceeds frame limit")
        else:
            try:
                message = json.loads(line.decode("utf-8"), parse_constant=reject_constant)
            except (ValueError, RecursionError):
                reply = error(None, -32700, "Parse error")
            else:
                reply = session.handle(message)
        if reply is not None:
            writer.write(json.dumps(reply, allow_nan=False).encode("utf-8") + b"\n")
            writer.flush()


def default_repo_root():
    """Root used without --repo-root: MUSUBI_ROOT, then the enclosing checkout, then the cwd.

    A wheel in site-packages or an unpacked release archive has no checkout two levels up,
    so only a directory holding Cargo.toml or the UxV asset kit counts as one.
    """
    if os.environ.get("MUSUBI_ROOT"):
        return Path(os.environ["MUSUBI_ROOT"])
    parents = Path(__file__).resolve().parents
    if len(parents) > 2:
        candidate = parents[2]
        if ((candidate / "Cargo.toml").is_file()
                or (candidate / "scripts" / "musubi_uxv_asset.py").is_file()):
            return candidate
    return Path.cwd()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=None)
    parser.add_argument("--studio-dir", type=Path, default=os.environ.get("MUSUBI_STUDIO_DIR"))
    args = parser.parse_args()
    root = args.repo_root or default_repo_root()
    if not root.is_dir():
        parser.error("repo root must be a directory")
    serve(root, sys.stdin.buffer, sys.stdout.buffer, args.studio_dir)


if __name__ == "__main__":
    main()
