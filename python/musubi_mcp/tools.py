"""Six developer tools operating on a trusted checkout selected at startup."""
from contextlib import ExitStack, contextmanager
import io
import ipaddress
import json
import os
from pathlib import Path
import re
import runpy
import secrets
import socket
import stat
import subprocess
import time

from musubi_py import MusubiNodeClient

LIMIT = 1024 * 1024
SLUG = r"[a-z][a-z0-9_-]{1,40}"
STRING = {"type": "string", "minLength": 1, "maxLength": 256}
ENDPOINT = {"unix": STRING, "host": STRING, "port": {"type": "integer", "minimum": 1,
                                                    "maximum": 65535}}


def choice(*values):
    return {"type": "string", "enum": list(values)}


def tool(description, properties, required=()):
    return {"description": description, "inputSchema": {
        "type": "object", "properties": properties, "required": list(required),
        "additionalProperties": False}}


TOOLS = {
    "musubi_list_capabilities": tool("List observation formats, adapters and kit paths.", {}),
    "musubi_node_health": tool("Read local node health.", ENDPOINT),
    "musubi_node_stats": tool("Read local node statistics.", ENDPOINT),
    "musubi_bridge_ocean_csv": tool("Seal one saved civil CTD or decoded IMC cast.", {
        "csv": {"type": "string", "maxLength": LIMIT}, "format": choice("civil", "imc"),
        "platform_id": STRING, "profile_id": STRING,
        "vertical_datum": choice("wgs84_ellipsoid", "mean_sea_level", "sea_surface",
                                 "seafloor", "unknown"),
        "received_at_ms": {"type": "integer", "minimum": -(2**63), "maximum": 2**63 - 1},
    }, ["csv", "profile_id", "platform_id"]),
    "musubi_scaffold_adapter": tool("Create a fresh adapter directory under adapters/.", {
        "name": {"type": "string", "pattern": "^" + SLUG + "$"},
        "kind": choice("rust", "ocean-csv"),
        "domain": choice("air", "ground", "surface", "subsurface", "unknown"),
        "target_dir": STRING,
    }, ["name"]),
    "musubi_check_adapter_surface": tool("Scan a src/lib.rs. Optionally run the checkout's "
                                         "built-in conformance suite.", {
        "path": STRING, "run_conformance": {"type": "boolean"},
    }, ["path"]),
}


def validate(name, args):
    schema = TOOLS[name]["inputSchema"]
    fields = schema["properties"]
    if not isinstance(args, dict) or args.keys() - fields.keys() or set(schema["required"]) - args.keys():
        raise ValueError("unknown or missing tool argument")
    for key, value in args.items():
        rule = fields[key]
        expected = {"string": str, "integer": int, "boolean": bool}[rule["type"]]
        if type(value) is not expected:
            raise ValueError(f"invalid type for {key}")
        if expected is str:
            size = len(value.encode("utf-8"))
            if not rule.get("minLength", 0) <= size <= rule.get("maxLength", LIMIT):
                raise ValueError(f"invalid size for {key}")
            if "enum" in rule and value not in rule["enum"]:
                raise ValueError(f"invalid choice for {key}")
            if "pattern" in rule and not re.fullmatch(rule["pattern"], value):
                raise ValueError(f"invalid {key}")
        if expected is int and not rule["minimum"] <= value <= rule["maximum"]:
            raise ValueError(f"{key} out of range")


def relative(root, value):
    path = Path(value)
    if path.is_absolute():
        path = path.relative_to(root)
    if not path.parts or ".." in path.parts or "\x00" in value:
        raise ValueError("expected a path inside the checkout")
    return path


@contextmanager
def directory(parent, name, *, create=False):
    """Anchor each descent to an open directory, rejecting symbolic links."""
    if create:
        try:
            os.mkdir(name, mode=0o700, dir_fd=parent)
        except FileExistsError:
            pass
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def read_source(root, path):
    with ExitStack() as stack:
        parent = stack.enter_context(directory(None, root))
        for part in path.parts[:-1]:
            parent = stack.enter_context(directory(parent, part))
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as source:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("expected a regular file")
            data = source.read(LIMIT + 1)
    if len(data) > LIMIT:
        raise ValueError("source exceeds 1 MiB")
    return data.decode("utf-8")


def kit(root, script):
    # Only server-owned names select executable code from the trusted checkout.
    path = root / "scripts" / script
    if path.resolve(strict=True) != path or not path.is_file() or path.stat().st_size > LIMIT:
        raise ValueError("invalid checkout helper")
    return runpy.run_path(str(path))


def capabilities():
    return {"tier_1": ["crates/adapter-mavlink", "crates/adapter-usv-json"],
            "observation": "VerticalProfile",
            "formats": ["civil CTD CSV", "decoded IMC CSV", "Argo", "OceanGliders"],
            "ocean": "python/musubi_ocean", "musubi-node": "crates/musubi-node",
            "agent_adapter_kit": ["docs/build-an-adapter-with-ai.md",
                                  "scripts/musubi_adapter_init.py", "crates/conformance"]}


class LocalClient(MusubiNodeClient):
    """Use the client's health/stats interface with a bounded response transport."""

    def request(self, op, **fields):
        if fields or op not in ("health", "stats"):
            raise ValueError("unsupported node operation")
        if self.unix is not None:
            family, address = socket.AF_UNIX, str(self.unix)
        else:
            family = socket.AF_INET6 if ":" in self.listen[0] else socket.AF_INET
            address = self.listen
        deadline = time.monotonic() + self.timeout
        with socket.socket(family, socket.SOCK_STREAM) as conn:
            conn.settimeout(self.timeout)
            conn.connect(address)
            conn.sendall(json.dumps({"op": op}).encode() + b"\n")
            data = bytearray()
            while len(data) <= LIMIT:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("node response timed out")
                conn.settimeout(remaining)
                chunk = conn.recv(min(65536, LIMIT + 1 - len(data)))
                if not chunk:
                    raise ValueError("incomplete node response")
                line, sep, _ = chunk.partition(b"\n")
                data.extend(line)
                if sep:
                    return json.loads(data.decode("utf-8"))
            raise ValueError("node response exceeds 1 MiB")


def socket_path(root, value):
    path = relative(root, value)
    # The server trusts the launching account. Refuse directories where
    # another account could replace a validated socket before connect().
    parent = root
    for part in (Path("."), *path.parts[:-1]):
        parent = parent / part
        info = parent.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid not in (0, os.getuid())
                or info.st_mode & 0o022):
            raise ValueError("socket directory must be owned and writable only by a trusted account")
    endpoint = root / path
    if not stat.S_ISSOCK(endpoint.lstat().st_mode):
        raise ValueError("expected a Unix socket inside the checkout")
    return endpoint


def node(root, args, name):
    if "host" in args or "port" in args:
        if "unix" in args or "port" not in args:
            raise ValueError("provide a TCP port or a Unix socket")
        host = args.get("host", "127.0.0.1")
        ip = ipaddress.ip_address("127.0.0.1" if host == "localhost" else host)
        if not ip.is_loopback:
            raise ValueError("loopback addresses only")
        client = LocalClient(listen=(str(ip), args["port"]), timeout=2)
    else:
        path = socket_path(root, args.get("unix", "musubi-node.sock"))
        client = LocalClient(unix=path, timeout=2)
    result = client.health() if name == "musubi_node_health" else client.stats()
    if not isinstance(result, dict) or result.get("ok") is not True:
        raise ValueError("node did not return a successful response")
    return result


def bridge(root, csv, profile_id, platform_id, format="civil", **metadata):
    convert = kit(root, "ocean_profile_bridge.py")["convert"]
    envelope = convert(io.StringIO(csv.removeprefix("\ufeff"), newline=""), format,
                       profile_id=profile_id, platform_id=platform_id, **metadata)
    return {"envelope": envelope, "mark_status": envelope["claim"]["mark"]["status"]}


def scaffold(root, name, kind="rust", domain="unknown", target_dir=None):
    dest = relative(root, target_dir or f"adapters/{name}")
    if dest.parent != Path("adapters") or not re.fullmatch(SLUG, dest.name):
        raise ValueError("target_dir must be adapters/<slug>")
    generator = kit(root, "musubi_adapter_init.py")
    base = Path("../..")
    if kind == "rust":
        files = generator["rust_files"](name, domain, base)
        commands = ["cargo test --lib", "cargo test --test conformance"]
    else:
        files = generator["ocean_files"](name, base)
        commands = ["python3 test_profile_bridge.py"]
    with directory(None, root) as repo, directory(repo, "adapters", create=True) as output:
        try:
            os.stat(dest.name, dir_fd=output, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise ValueError("target directory already exists")
        stage = ".scaffold-" + secrets.token_hex(16)
        with ExitStack() as handles, ExitStack() as rollback:
            os.mkdir(stage, mode=0o700, dir_fd=output)
            rollback.callback(os.rmdir, stage, dir_fd=output)
            target = handles.enter_context(directory(output, stage))
            parents = {Path("."): target}
            for filename, content in files.items():
                path = Path(filename)
                if path.parent not in parents:
                    os.mkdir(path.parent, dir_fd=target)
                    rollback.callback(os.rmdir, path.parent, dir_fd=target)
                    parents[path.parent] = handles.enter_context(directory(target, path.parent))
                parent = parents[path.parent]
                fd = os.open(path.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                             0o600, dir_fd=parent)
                rollback.callback(os.unlink, path.name, dir_fd=parent)
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    stream.write(content)
            os.rename(stage, dest.name, src_dir_fd=output, dst_dir_fd=output)
            rollback.pop_all()
    return {"directory": dest.as_posix(), "files": sorted(str(dest / f) for f in files),
            "next_steps": commands}


FORBIDDEN = set("""
execute dispatch arm disarm send connect ack land send_command put_object delete_object actuate takeoff goto
command set_mode write tasking assign upload_mission fire launch release engage jam
deploy_payload override_control inject_command transmit_command broadcast_command terminate
kill_switch
""".split())


def scan(root, path, run_conformance=False):
    path = relative(root, path)
    if path.parts[-2:] != ("src", "lib.rs"):
        raise ValueError("expected an adapter src/lib.rs")
    source = read_source(root, path)
    findings = []
    offset, line_number = 0, 1
    for match in re.finditer(r"\bunsafe\b|\b(?:r#)?(\w+)\s*(?:::\s*<|[<(])", source):
        if match.group() == "unsafe" or match[1] in FORBIDDEN:
            line_number += source.count("\n", offset, match.start())
            offset = match.start()
            findings.append({"token": match[1] or "unsafe", "line": line_number})
    for required in ("derive_mark", "quarantine_payload_size"):
        if not re.search(r"\b" + required + r"\s*\(", source):
            findings.append({"missing": required})
    report = {"passed": not findings, "findings": findings}
    if run_conformance:
        # Caller-selected source is data only. Never run Cargo in its directory.
        result = subprocess.run(["cargo", "test", "--manifest-path", "Cargo.toml", "--frozen",
                                 "-p", "musubi-conformance"],
                                cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, timeout=180, check=False)
        report["checkout_conformance"] = {"passed": result.returncode == 0,
                                         "exit_code": result.returncode}
    return report


def call(root, name, args):
    validate(name, args)
    if name == "musubi_list_capabilities":
        return capabilities()
    if name in ("musubi_node_health", "musubi_node_stats"):
        return node(root, args, name)
    if name == "musubi_bridge_ocean_csv":
        return bridge(root, **args)
    if name == "musubi_scaffold_adapter":
        return scaffold(root, **args)
    return scan(root, **args)
