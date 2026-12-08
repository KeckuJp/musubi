#!/usr/bin/env python3
"""Fail-closed verifier and clean-room smoke runner for a public alpha bundle.

A public alpha bundle is one flat directory holding exactly:

* ``musubi-node-<version>[-<platform>].tar.gz``: the ``musubi-node`` binary plus an
  optional ``LICENSE`` and ``NOTICE``. A ``Windows-*`` platform archive carries
  ``musubi-node.exe`` instead, and every other archive must not carry a ``.exe``;
* ``musubi-python-<version>.tar.gz``: ``pyproject.toml`` and the five public Python
  packages under a ``musubi-python-<version>/`` prefix;
* at most one pure-Python ``musubi_python-<pep440>-py3-none-any.whl``;
* ``SHA256SUMS.txt`` covering every archive.

Each check refuses with a stable reason code, and nothing is skipped silently. Restricted
names are matched against one-way SHA-256 digests and structural patterns, never against
plaintext copies, and a refusal over a name cites the entry by position instead of echoing
it. The text guard is loaded from the checkout next to this script, never from the archive
under test.

Usage::

    python3 scripts/verify_public_alpha_bundle.py --dist-dir dist --version 0.1.0-alpha.3

Exit status: 0 verified, 1 refused, 2 usage error.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import stat
import subprocess
import sys
import tarfile
import tempfile
import zipfile

PUBLIC_PACKAGES = ("musubi_py", "musubi_ocean", "musubi_mcp", "musubi_bridges", "musubi_bench")
PYTHON_TOP_FILES = frozenset({"pyproject.toml", "LICENSE", "NOTICE", "PKG-INFO", "README.md", "setup.cfg"})
EGG_INFO_DIR = "musubi_python.egg-info"
NODE_BINARY = "musubi-node"
NODE_BINARY_WINDOWS = "musubi-node.exe"
NODE_MEMBERS = frozenset({NODE_BINARY, NODE_BINARY_WINDOWS, "LICENSE", "NOTICE"})
# The platform label of a Windows node archive, e.g. musubi-node-1.2.3-alpha.4-Windows-X64.tar.gz.
WINDOWS_NODE_ARCHIVE_RE = re.compile(r"-windows-[a-z0-9]+(?:[-_][a-z0-9]+)*\.tar\.gz$", re.IGNORECASE)
DIST_INFO_FILES = frozenset({"METADATA", "WHEEL", "RECORD", "entry_points.txt", "top_level.txt"})
LICENSE_PREFIXES = ("LICENSE", "NOTICE")
REQUIRED_MCP_TOOLS = ("musubi_run_drc", "musubi_compose_uxv")
MIN_MCP_TOOLS = 16
SUMS_NAME = "SHA256SUMS.txt"
MAX_MEMBER_BYTES = 256 * 1024 * 1024
MAX_BUNDLE_BYTES = 1024 * 1024 * 1024
SMOKE_TIMEOUT = 180
MCP_PROTOCOL = "2024-11-05"

VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z]+(?:\.[0-9A-Za-z]+)*)?$")
WHEEL_RE = re.compile(r"^musubi_python-(?P<version>[0-9][0-9A-Za-z.+!]*)-py3-none-any\.whl$")
SUM_LINE_RE = re.compile(r"^(?P<digest>[0-9a-f]{64}) [ *](?P<name>[^/\\\x00]+)$")

# Names of components that stay out of public bundles, matched on canonical bytes
# (ASCII lower case, "_" folded to "-", "\\" folded to "/").
_COMPONENT_RE = re.compile(rb"musubi-control|musubi-sign|release/publication")
# Restricted coordinates: (shape, SHA-256 of the canonical spelling). A shape lists the
# alphanumeric run lengths and separators, so every window of that shape is hashed.
_RESTRICTED_DIGESTS = (
    ("9", "c293ed2e8e15de5640375a877ad33327df6bcb895727ae87a8632c6e96051b5f"),
    ("6-5-1", "5d4480db225609a284fb708c07752c561b669a9cfa8ae19e741f844ca67d7690"),
    ("12-6-6", "c175d5385cba89adeb9aeb5f97b0b1bbfc78f815b729eaa1585215fbeecb8c75"),
    ("12-6", "f08c8b7d05602c70c738ce4760cfa865e63bf00988d469a039aaecf80f937764"),
)
# Absolute home directories of a build host on canonical bytes: /home/<name>, /Users/<name> and
# C:\Users\<name> (folded to c:/users/<name>, also behind a \\?\ prefix).
_HOST_PATH_RE = re.compile(rb"(?:[a-z]:)?/(?:users|home)/[a-z0-9.-]+")
_CANON = bytes.maketrans(b"ABCDEFGHIJKLMNOPQRSTUVWXYZ_\\", b"abcdefghijklmnopqrstuvwxyz-/")


def _shape_regex(shape):
    pieces = []
    for part in re.split(r"([-/])", shape):
        pieces.append(re.escape(part) if part in ("-", "/") else "[a-z0-9]{%d}" % int(part))
    return re.compile(("(?=(" + "".join(pieces) + "))").encode())


def _group_digests():
    grouped = {}
    for shape, digest in _RESTRICTED_DIGESTS:
        grouped.setdefault(shape, set()).add(bytes.fromhex(digest))
    return tuple((_shape_regex(shape), frozenset(digests)) for shape, digests in grouped.items())


_RESTRICTED_WINDOWS = _group_digests()


class Refusal(Exception):
    """A fail-closed verdict with a stable reason code."""

    def __init__(self, code, detail):
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


def canonical(data):
    return bytes(data).translate(_CANON)


def contains_forbidden_component(data):
    """True when ``data`` contains a private component name or coordinate anywhere."""
    text = canonical(data)
    if _COMPONENT_RE.search(text):
        return True
    for regex, digests in _RESTRICTED_WINDOWS:
        for match in regex.finditer(text):
            if hashlib.sha256(match.group(1)).digest() in digests:
                return True
    return False


def contains_host_path(data):
    return _HOST_PATH_RE.search(canonical(data)) is not None


def node_binary_name(archive_name):
    """The executable a node archive must carry: musubi-node.exe for Windows-*, else musubi-node."""
    return NODE_BINARY_WINDOWS if WINDOWS_NODE_ARCHIVE_RE.search(archive_name) else NODE_BINARY


def _host_is_windows():
    return os.name == "nt"


def _check_name(name, where):
    raw = os.fsencode(name) if isinstance(name, str) else bytes(name)
    if contains_forbidden_component(raw):
        raise Refusal("FORBIDDEN_PRIVATE_COMPONENT", f"{where} names a private component")
    if contains_host_path(raw):
        raise Refusal("HOST_PATH_LEAK", f"{where} carries a build host home path")


def load_surface_guard(python_root=None):
    """Load the public-surface text guard from the checkout beside this script."""
    root = Path(python_root) if python_root else Path(__file__).resolve().parents[1] / "python"
    package = root / "musubi_bench"
    if not (package / "catalog_loader.py").is_file():
        raise Refusal("SURFACE_GUARD_UNAVAILABLE", f"no musubi_bench/catalog_loader.py under {root}")
    name = "_public_alpha_surface_guard_" + hashlib.sha256(os.fsencode(package.resolve())).hexdigest()[:12]
    saved = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        if name not in sys.modules:
            spec = importlib.util.spec_from_file_location(
                name, package / "__init__.py", submodule_search_locations=[str(package)])
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            try:
                spec.loader.exec_module(module)
            except Exception:
                del sys.modules[name]
                raise
        guard = getattr(importlib.import_module(name + ".catalog_loader"), "PRIVATE", None)
    except Exception as exc:
        raise Refusal("SURFACE_GUARD_UNAVAILABLE", f"cannot load the text guard ({type(exc).__name__})")
    finally:
        sys.dont_write_bytecode = saved
    if guard is None or not callable(getattr(guard, "search", None)):
        raise Refusal("SURFACE_GUARD_UNAVAILABLE", "catalog_loader has no PRIVATE guard")
    return guard


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def parse_sums(path):
    try:
        text = path.read_bytes().decode("ascii")
    except (OSError, UnicodeDecodeError):
        raise Refusal("SHA256SUMS_MALFORMED", f"{SUMS_NAME} is not ASCII text")
    entries = {}
    for number, line in enumerate(text.splitlines(), 1):
        match = SUM_LINE_RE.match(line)
        if not match:
            raise Refusal("SHA256SUMS_MALFORMED", f"{SUMS_NAME} line {number} is not '<sha256>  <name>'")
        name = match.group("name")
        _check_name(name, f"{SUMS_NAME} line {number}")
        if name in entries or name == SUMS_NAME or name in (".", ".."):
            raise Refusal("SHA256SUMS_MALFORMED", f"{SUMS_NAME} line {number} repeats or lists itself")
        entries[name] = match.group("digest")
    if not entries:
        raise Refusal("SHA256SUMS_MALFORMED", f"{SUMS_NAME} lists no files")
    return entries


def verify_inventory(dist_dir, version):
    """Check the dist listing and SHA256SUMS.txt; return the classified archive names."""
    dist_dir = Path(dist_dir)
    if not VERSION_RE.match(version or ""):
        raise Refusal("INVALID_VERSION", "version must look like 1.2.3 or 1.2.3-alpha.4")
    if not dist_dir.is_dir():
        raise Refusal("DIST_DIR_MISSING", f"{dist_dir} is not a directory")
    names = sorted(os.listdir(dist_dir))
    for index, name in enumerate(names, 1):
        _check_name(name, f"dist entry #{index}")
    node_re = re.compile(r"^musubi-node-" + re.escape(version)
                         + r"(?:-[A-Za-z0-9]+(?:[-_][A-Za-z0-9]+)*)?\.tar\.gz$")
    python_name = f"musubi-python-{version}.tar.gz"
    node, python, wheels = [], [], []
    for name in names:
        if not stat.S_ISREG(os.lstat(dist_dir / name).st_mode):
            raise Refusal("UNEXPECTED_DIST_ENTRY", f"{name!r} is not a regular file")
        if name == SUMS_NAME:
            continue
        if node_re.match(name):
            node.append(name)
        elif name == python_name:
            python.append(name)
        elif WHEEL_RE.match(name):
            wheels.append(name)
        else:
            raise Refusal("UNEXPECTED_DIST_ENTRY", f"{name!r} is not part of a public alpha bundle")
    if SUMS_NAME not in names:
        raise Refusal("MISSING_SHA256SUMS", f"{SUMS_NAME} is missing from {dist_dir}")
    sums = parse_sums(dist_dir / SUMS_NAME)
    for name in sums:
        if name not in names:
            raise Refusal("MISSING_LISTED_FILE", f"{name!r} is listed in {SUMS_NAME} but absent")
    for name in node + python + wheels:
        if name not in sums:
            raise Refusal("UNLISTED_ARCHIVE", f"{name!r} is not covered by {SUMS_NAME}")
    for name, expected in sorted(sums.items()):
        if sha256_file(dist_dir / name) != expected:
            raise Refusal("DIGEST_MISMATCH", f"{name!r} does not match its {SUMS_NAME} digest")
    if not node:
        raise Refusal("MISSING_NODE_ARCHIVE", f"no musubi-node-{version}[-<platform>].tar.gz")
    if not python:
        raise Refusal("MISSING_PYTHON_ARCHIVE", f"no {python_name}")
    if len(node) > 1 or len(wheels) > 1:
        raise Refusal("UNEXPECTED_DIST_ENTRY", "a bundle holds one node archive and at most one wheel")
    return {"node": node[0], "python": python[0], "wheel": wheels[0] if wheels else None,
            "sha256": dict(sorted(sums.items()))}


def _member_path(name, where):
    if not name or "\\" in name or "\x00" in name or name.startswith("/"):
        raise Refusal("UNSAFE_ARCHIVE_MEMBER", f"{where} has an unsafe path")
    parts = [part for part in PurePosixPath(name).parts if part != "."]
    if ".." in parts or re.match(r"^[A-Za-z]:", name):
        raise Refusal("UNSAFE_ARCHIVE_MEMBER", f"{where} escapes the archive root")
    return tuple(parts)


def _is_bytecode(parts):
    return "__pycache__" in parts or (parts and parts[-1].endswith((".pyc", ".pyo")))


def iter_members(path):
    """Yield (parts, kind, mode, data) for every member, refusing links and special files."""
    seen = set()
    total = 0
    label = path.name
    try:
        if path.name.endswith(".whl"):
            with zipfile.ZipFile(path) as archive:
                for index, info in enumerate(archive.infolist(), 1):
                    _check_name(info.filename, f"{label} member #{index}")
                    where = f"{label}!{info.filename}"
                    mode = info.external_attr >> 16
                    kind = "dir" if info.filename.endswith("/") else "file"
                    fmt = stat.S_IFMT(mode)
                    if stat.S_ISLNK(mode) or fmt not in (0, stat.S_IFREG, stat.S_IFDIR) or info.flag_bits & 1:
                        raise Refusal("UNSAFE_ARCHIVE_MEMBER", f"{where} is a link, special or encrypted entry")
                    parts = _member_path(info.filename.rstrip("/"), where)
                    if parts in seen:
                        raise Refusal("UNSAFE_ARCHIVE_MEMBER", f"{where} appears twice")
                    seen.add(parts)
                    if _is_bytecode(parts):
                        raise Refusal("BYTECODE_MEMBER", f"{where} is compiled bytecode")
                    total += info.file_size
                    if info.file_size > MAX_MEMBER_BYTES or total > MAX_BUNDLE_BYTES:
                        raise Refusal("ARCHIVE_TOO_LARGE", f"{where} exceeds the size limit")
                    data = archive.read(info) if kind == "file" else None
                    yield parts, kind, mode & 0o777, data
            return
        with tarfile.open(path, "r:gz") as archive:
            for index, member in enumerate(archive, 1):
                _check_name(member.name, f"{label} member #{index}")
                if member.linkname:
                    _check_name(member.linkname, f"{label} member #{index} link target")
                where = f"{label}!{member.name}"
                if not (member.isreg() or member.isdir()):
                    raise Refusal("UNSAFE_ARCHIVE_MEMBER", f"{where} is a link or special file")
                parts = _member_path(member.name.rstrip("/"), where)
                if parts in seen:
                    raise Refusal("UNSAFE_ARCHIVE_MEMBER", f"{where} appears twice")
                seen.add(parts)
                if _is_bytecode(parts):
                    raise Refusal("BYTECODE_MEMBER", f"{where} is compiled bytecode")
                total += member.size
                if member.size > MAX_MEMBER_BYTES or total > MAX_BUNDLE_BYTES:
                    raise Refusal("ARCHIVE_TOO_LARGE", f"{where} exceeds the size limit")
                data = archive.extractfile(member).read() if member.isreg() else None
                yield parts, "dir" if member.isdir() else "file", member.mode & 0o777, data
    except (tarfile.TarError, zipfile.BadZipFile, EOFError, OSError, ValueError) as exc:
        raise Refusal("ARCHIVE_UNREADABLE", f"{label} cannot be read ({type(exc).__name__})")


def _scan_content(where, data, guard=None, record=False):
    if contains_forbidden_component(data):
        raise Refusal("FORBIDDEN_PRIVATE_COMPONENT", f"{where} mentions a private component")
    if contains_host_path(data):
        raise Refusal("HOST_PATH_LEAK", f"{where} carries a build host home path")
    if guard is not None:
        text = data.decode("utf-8", errors="replace")
        if record:
            # RECORD hashes are random base64; their paths are member names, scanned already.
            text = "\n".join(line.split(",", 1)[0] for line in text.splitlines())
        if guard.search(text):
            raise Refusal("RESTRICTED_SURFACE_TOKEN", f"{where} carries a restricted public-surface token")


def _require_packages(files, base, label):
    for package in PUBLIC_PACKAGES:
        if base + (package, "__init__.py") not in files:
            raise Refusal("MISSING_PUBLIC_PACKAGE", f"{label} lacks {package}/__init__.py")
    bench = base + ("musubi_bench",)
    if bench + ("ui", "index.html") not in files:
        raise Refusal("MISSING_PUBLIC_PACKAGE", f"{label} lacks musubi_bench/ui/index.html")
    for folder in ("chassis", "parts"):
        if not any(p[:-1] == bench + ("catalog", folder) and p[-1].endswith(".json") for p in files):
            raise Refusal("MISSING_PUBLIC_PACKAGE", f"{label} lacks musubi_bench/catalog/{folder}/*.json")


def verify_node_archive(path):
    binary = node_binary_name(path.name)
    files = {}
    for parts, kind, mode, data in iter_members(path):
        where = f"{path.name}!{'/'.join(parts)}"
        if data is not None:
            _scan_content(where, data)
        if kind != "file" or len(parts) != 1 or parts[0] not in NODE_MEMBERS:
            raise Refusal("UNEXPECTED_NODE_MEMBER", f"{where} is not {binary}, LICENSE or NOTICE")
        if parts[0] in (NODE_BINARY, NODE_BINARY_WINDOWS) and parts[0] != binary:
            # A Windows archive runs only musubi-node.exe; a Linux or macOS archive never carries a .exe.
            platform = "a Windows" if binary == NODE_BINARY_WINDOWS else "a Linux or macOS"
            raise Refusal("WRONG_NODE_EXECUTABLE", f"{where} does not belong in {platform} archive (expected {binary})")
        files[parts[0]] = mode
    if binary not in files:
        raise Refusal("MISSING_NODE_BINARY", f"{path.name} has no {binary}")
    # Windows has no executable bit; a POSIX binary must carry one.
    if binary == NODE_BINARY and not files[binary] & 0o111:
        raise Refusal("UNEXPECTED_NODE_MEMBER", f"{path.name}!{binary} is not executable")
    return sorted(files)


def verify_python_archive(path, version, guard):
    prefix = f"musubi-python-{version}"
    files = set()
    for index, (parts, kind, _mode, data) in enumerate(iter_members(path), 1):
        if guard.search("/".join(parts)):
            raise Refusal("RESTRICTED_SURFACE_TOKEN", f"{path.name} member #{index} has a restricted name")
        where = f"{path.name}!{'/'.join(parts)}"
        if data is not None:
            _scan_content(where, data, guard)
        rel = parts[1:]
        allowed = parts[:1] == (prefix,) and (
            not rel and kind == "dir"
            or len(rel) == 1 and kind == "file" and rel[0] in PYTHON_TOP_FILES
            or rel[:1] and rel[0] in PUBLIC_PACKAGES + (EGG_INFO_DIR,))
        if not allowed:
            raise Refusal("UNEXPECTED_PYTHON_MEMBER", f"{where} is outside the public Python packages")
        if kind == "file":
            files.add(parts)
    if (prefix, "pyproject.toml") not in files:
        raise Refusal("MISSING_PUBLIC_PACKAGE", f"{path.name} lacks pyproject.toml")
    _require_packages(files, (prefix,), path.name)
    return len(files)


def verify_wheel(path, guard):
    version = WHEEL_RE.match(path.name).group("version")
    dist_info = f"musubi_python-{version}.dist-info"
    files = {}
    for index, (parts, kind, _mode, data) in enumerate(iter_members(path), 1):
        if guard.search("/".join(parts)):
            raise Refusal("RESTRICTED_SURFACE_TOKEN", f"{path.name} member #{index} has a restricted name")
        where = f"{path.name}!{'/'.join(parts)}"
        if data is not None:
            _scan_content(where, data, guard, record=parts == (dist_info, "RECORD"))
        rest = parts[1:]
        allowed = parts[:1] and parts[0] in PUBLIC_PACKAGES or parts[:1] == (dist_info,) and (
            kind == "dir" and rest in ((), ("licenses",))
            or kind == "file" and (
                len(rest) == 1 and (rest[0] in DIST_INFO_FILES or rest[0].startswith(LICENSE_PREFIXES))
                or len(rest) == 2 and rest[0] == "licenses" and rest[1].startswith(LICENSE_PREFIXES)))
        if not allowed:
            raise Refusal("UNEXPECTED_PYTHON_MEMBER", f"{where} is outside the public Python packages")
        if kind == "file":
            files[parts] = data
    for required in ("METADATA", "WHEEL", "RECORD"):
        if (dist_info, required) not in files:
            raise Refusal("MISSING_PUBLIC_PACKAGE", f"{path.name} lacks {dist_info}/{required}")
    metadata = files[(dist_info, "METADATA")].decode("utf-8", errors="replace").splitlines()
    if "Name: musubi-python" not in metadata:
        raise Refusal("UNEXPECTED_PYTHON_MEMBER", f"{path.name} METADATA does not name musubi-python")
    top_level = files.get((dist_info, "top_level.txt"), b"").decode("utf-8", errors="replace")
    if set(top_level.split()) - set(PUBLIC_PACKAGES):
        raise Refusal("UNEXPECTED_PYTHON_MEMBER", f"{path.name} top_level.txt names a non-public package")
    _require_packages(set(files), (), path.name)
    return len(files)


def verify_contents(dist_dir, inventory, version, guard):
    dist_dir = Path(dist_dir)
    report = {"node_members": verify_node_archive(dist_dir / inventory["node"]),
              "python_files": verify_python_archive(dist_dir / inventory["python"], version, guard)}
    if inventory["wheel"]:
        report["wheel_files"] = verify_wheel(dist_dir / inventory["wheel"], guard)
    return report


def verify_node_binary_identity(dist_dir, inventory, node_binary):
    expected = Path(node_binary).read_bytes()
    binary = node_binary_name(inventory["node"])
    for parts, _kind, _mode, data in iter_members(Path(dist_dir) / inventory["node"]):
        if parts == (binary,) and data == expected:
            return
    raise Refusal("NODE_BINARY_MISMATCH", f"the archived {binary} differs from {node_binary}")


def extract_archive(path, dest):
    """Write the regular files and directories of an already verified archive."""
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    root = dest.resolve()
    for parts, kind, mode, data in iter_members(path):
        target = dest.joinpath(*parts) if parts else dest
        if root not in (target.resolve(), *target.resolve().parents):
            raise Refusal("UNSAFE_ARCHIVE_MEMBER", f"{path.name}!{'/'.join(parts)} escapes the stage")
        if kind == "dir":
            target.mkdir(parents=True, exist_ok=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        target.chmod(0o755 if mode & 0o111 else 0o644)


def _assert_clean_room(root):
    for folder in (root, *root.parents):
        if (folder / ".git").exists() or (folder / "Cargo.toml").is_file():
            raise Refusal("SMOKE_NOT_CLEAN_ROOM", f"{root} sits inside a checkout ({folder})")


def _clean_env(python_dir, studio, home):
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("PYTHON", "MUSUBI_", "VIRTUAL_ENV"))}
    env.update(PYTHONPATH=str(python_dir), PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1",
               PYTHONIOENCODING="utf-8", MUSUBI_STUDIO_DIR=str(studio), HOME=str(home))
    return env


def _run(code, command, **kwargs):
    try:
        return subprocess.run(command, capture_output=True, timeout=SMOKE_TIMEOUT, **kwargs)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Refusal(code, f"{Path(command[0]).name} did not run ({type(exc).__name__})")


def smoke_node(node, qemu_prefix=None, cwd=None):
    command = list(qemu_prefix or ()) + [str(node), "--stdio", "--node-id", "smoke"]
    result = _run("SMOKE_NODE_FAILED", command, input=b'{"op":"health"}\n', cwd=cwd)
    try:
        reply = json.loads(result.stdout.decode("utf-8").splitlines()[0])
    except (UnicodeDecodeError, IndexError, ValueError):
        raise Refusal("SMOKE_NODE_FAILED", f"musubi-node health gave no JSON (exit {result.returncode})")
    if reply.get("ok") is not True or reply.get("node_id") != "smoke":
        raise Refusal("SMOKE_NODE_FAILED", "musubi-node health did not answer ok for node_id smoke")


def smoke_python(python_dir, work, studio, home, python=sys.executable):
    """Import, DRC and MCP checks from a clean directory without any checkout hint."""
    env = _clean_env(python_dir, studio, home)
    base = [python, "-B"]
    probe = ("import json, sys\n"
             "names = " + repr(PUBLIC_PACKAGES + ("musubi_bench.cli", "musubi_mcp.server")) + "\n"
             "for name in names: __import__(name)\n"
             "print(json.dumps({name: sys.modules[name].__file__ for name in names}))\n")
    result = _run("SMOKE_IMPORT_FAILED", base + ["-c", probe], cwd=work, env=env)
    try:
        origins = json.loads(result.stdout.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise Refusal("SMOKE_IMPORT_FAILED", f"public packages did not import (exit {result.returncode})")
    root = Path(python_dir).resolve()
    for name, origin in origins.items():
        if not origin or root not in Path(origin).resolve().parents:
            raise Refusal("SMOKE_IMPORT_FAILED", f"{name} resolved outside the unpacked archive")

    result = _run("SMOKE_BENCH_FAILED", base + ["-m", "musubi_bench.cli", "--help"], cwd=work, env=env)
    if result.returncode != 0 or b"usage" not in result.stdout.lower():
        raise Refusal("SMOKE_BENCH_FAILED", f"musubi_bench.cli --help exited {result.returncode}")

    command = base + ["-m", "musubi_bench.cli", "--studio-dir", str(studio), "--drc", "--json"]
    result = _run("SMOKE_DRC_FAILED", command, cwd=work, env=env)
    try:
        report = json.loads(result.stdout.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        report = {}
    if result.returncode != 0 or not isinstance(report, dict) or report.get("passed") is not True:
        raise Refusal("SMOKE_DRC_FAILED", f"headless DRC did not pass (exit {result.returncode})")

    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": MCP_PROTOCOL, "capabilities": {},
                    "clientInfo": {"name": "public-alpha-smoke", "version": "0"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    ]
    stdin = "".join(json.dumps(message) + "\n" for message in messages).encode()
    command = base + ["-m", "musubi_mcp.server", "--studio-dir", str(studio)]
    result = _run("SMOKE_MCP_FAILED", command, cwd=work, env=env, input=stdin)
    try:
        replies = [json.loads(line) for line in result.stdout.decode("utf-8").splitlines()]
    except (UnicodeDecodeError, ValueError):
        raise Refusal("SMOKE_MCP_FAILED", f"musubi_mcp.server gave non-JSON output (exit {result.returncode})")
    by_id = {reply.get("id"): reply for reply in replies if isinstance(reply, dict)}
    if (result.returncode != 0 or b"Traceback" in result.stderr or len(replies) != 2
            or any("error" in reply for reply in by_id.values()) or set(by_id) != {1, 2}):
        raise Refusal("SMOKE_MCP_FAILED", f"MCP handshake failed (exit {result.returncode})")
    info = by_id[1].get("result", {}).get("serverInfo", {})
    tools = [tool.get("name") for tool in by_id[2].get("result", {}).get("tools", [])]
    if info.get("name") != "musubi-mcp":
        raise Refusal("SMOKE_MCP_FAILED", "initialize did not identify musubi-mcp")
    if len(tools) < MIN_MCP_TOOLS or not set(REQUIRED_MCP_TOOLS) <= set(tools):
        raise Refusal("SMOKE_MCP_FAILED", f"tools/list returned {len(tools)} tools without the required set")
    return {"tools": len(tools), "drc_passed": True}


def run_smoke_checks(dist_dir, inventory, version, *, qemu_prefix=None, skip_node_exec=False,
                     python=sys.executable):
    """Unpack the verified archives outside any checkout and run them offline."""
    dist_dir = Path(dist_dir)
    results = {}
    with tempfile.TemporaryDirectory(prefix="musubi-public-alpha-") as tmp:
        root = Path(tmp).resolve()
        _assert_clean_room(root)
        work, home = root / "work", root / "home"
        for folder in (work, home):
            folder.mkdir()
        extract_archive(dist_dir / inventory["node"], root / "node")
        binary = node_binary_name(inventory["node"])
        if skip_node_exec:
            results["node_exec"] = "skipped (--skip-node-exec)"
        else:
            if not qemu_prefix and (binary == NODE_BINARY_WINDOWS) != _host_is_windows():
                # musubi-node.exe runs natively only where os.name == "nt"; never pass it unexecuted.
                host = "a Windows" if binary == NODE_BINARY_WINDOWS else "a Linux or macOS"
                raise Refusal("SMOKE_NODE_FAILED", f"{binary} needs {host} host, an emulator prefix or --skip-node-exec")
            smoke_node(root / "node" / binary, qemu_prefix, cwd=work)
            results["node_exec"] = "qemu" if qemu_prefix else "native"
        extract_archive(dist_dir / inventory["python"], root / "python")
        results["python_archive"] = smoke_python(
            root / "python" / f"musubi-python-{version}", work, root / "studio-tar", home, python)
        if inventory["wheel"]:
            extract_archive(dist_dir / inventory["wheel"], root / "wheel")
            results["wheel"] = smoke_python(root / "wheel", work, root / "studio-wheel", home, python)
    return results


def verify_bundle(dist_dir, version, *, node_binary=None, qemu_prefix=None, skip_node_exec=False,
                  guard=None, python=sys.executable):
    """Run every gate in order; raise Refusal on the first failure, else return a report."""
    inventory = verify_inventory(dist_dir, version)
    guard = guard if guard is not None else load_surface_guard()
    contents = verify_contents(dist_dir, inventory, version, guard)
    if node_binary:
        verify_node_binary_identity(dist_dir, inventory, node_binary)
    smoke = run_smoke_checks(dist_dir, inventory, version, qemu_prefix=qemu_prefix,
                             skip_node_exec=skip_node_exec, python=python)
    return {"status": "verified", "version": version, "archives": inventory["sha256"],
            "contents": contents, "smoke": smoke}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Verify a public alpha bundle and smoke-test it offline.")
    parser.add_argument("--dist-dir", required=True, type=Path)
    parser.add_argument("--version", required=True)
    parser.add_argument("--node-binary", type=Path,
                        help="build output that the archived musubi-node must match byte for byte")
    node = parser.add_mutually_exclusive_group()
    node.add_argument("--qemu-prefix", help='emulator command for a foreign binary, e.g. "qemu-aarch64 -L /sysroot"')
    node.add_argument("--skip-node-exec", action="store_true", help="do not execute musubi-node (reported)")
    args = parser.parse_args(argv)
    try:
        report = verify_bundle(args.dist_dir, args.version, node_binary=args.node_binary,
                               qemu_prefix=shlex.split(args.qemu_prefix) if args.qemu_prefix else None,
                               skip_node_exec=args.skip_node_exec)
    except Refusal as refusal:
        print(f"REFUSED {refusal.code}: {refusal.detail}", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2, sort_keys=True))
    if args.skip_node_exec:
        print("NOTE musubi-node was not executed (--skip-node-exec)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
