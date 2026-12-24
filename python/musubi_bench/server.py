"""Local HTTP transport for Musubi Bench."""

import base64
import binascii
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import mimetypes
import time
from pathlib import Path
import socket
from socketserver import TCPServer
from urllib.parse import parse_qs, unquote, urlsplit

from .studio_store import brief
from .log_samples import SAMPLES, sample_bytes
from .log_xray import MAX_LOG, reject_constant

CSP = (
    "default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; "
    "script-src 'self'; connect-src 'self'; font-src 'self' data:"
)
UI_DIR = Path(__file__).with_name("ui")
FALLBACK = b"""<!doctype html><html lang="en"><meta charset="utf-8"><title>Musubi Studio</title>
<h1>Musubi Studio</h1><p>The local Studio API is running.</p>
<a href="/api/v1/state">Inspect the active run</a></html>"""
ROOT = "/api/v1/"
BODY_SIZE = "Content-Length"
POST_PATHS = {"runs/select", "log-drop", "log-sample", "runs/note", "param-audit", "rig-reconstruct", "sim-present"}
GET_PATHS = {"meta", "state", "stream", "agent-brief", "rig-export", "sim-export"}


class HTTPError(ValueError):
    def __init__(self, status, message):
        self.status = status
        super().__init__(message)


def encode(payload):
    return json.dumps(payload, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode()


def static_file(path, root):
    path = unquote(path, errors="strict")
    if "\\" in path or "\0" in path or any(p in (".", "..") for p in path.split("/")):
        raise HTTPError(403, "invalid asset path")
    if not path.startswith("/") or path.startswith("//"):
        raise HTTPError(403, "invalid asset path")
    if path == "/" and not (root / "index.html").exists():
        return "text/html; charset=utf-8", FALLBACK
    rel = "index.html" if path == "/" else path[1:]
    root = root.resolve()
    candidates = [rel]
    if rel.startswith("assets/"):
        candidates.append(rel[7:])
    for candidate in candidates:
        file = (root / candidate).resolve()
        if not file.is_relative_to(root):
            raise HTTPError(403, "asset outside UI directory")
        if file.is_file():
            mime = mimetypes.guess_type(file.name)[0] or "application/octet-stream"
            if file.suffix in (".js", ".mjs"):
                mime = "application/javascript"
            if mime.startswith("text/"):
                mime += "; charset=utf-8"
            return mime, file.read_bytes()
    raise HTTPError(404, "asset not found")


def validate_bind(host, allow_remote_bind):
    host = "127.0.0.1" if host == "localhost" else host
    try:
        ip = ipaddress.ip_address(host)
    except ValueError as exc:
        raise ValueError("bind host must be an IP address or localhost") from exc
    if not ip.is_loopback and not allow_remote_bind:
        raise ValueError("non-loopback bind requires --allow-remote-bind")
    return str(ip)


class Handler(BaseHTTPRequestHandler):
    server_version = "MusubiStudio/0.2"
    timeout = 15

    def end_headers(self):
        self.send_header("Content-Security-Policy", CSP)
        super().end_headers()

    def reply(self, status, mime, body):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header(BODY_SIZE, str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def validate_host(self):
        hosts = self.headers.get_all("Host", [])
        if len(hosts) != 1:
            raise HTTPError(403, "expected one Host header")
        authority = hosts[0]
        port = getattr(self.server, "server_port", 80)
        local = getattr(self.server, "server_address", ("127.0.0.1",))[0]
        if local in ("0.0.0.0", "::"):
            local = self.connection.getsockname()[0]
        allowed = {"[" + local + "]" if ":" in local else local}
        if ipaddress.ip_address(local).is_loopback:
            allowed.add("localhost")
        allowed = {s + ":" + str(port) for s in allowed} | (allowed if port == 80 else set())
        if authority.lower() not in allowed:
            raise HTTPError(403, "unexpected Host authority")
        origins = self.headers.get_all("Origin", [])
        if origins and origins != ["http://" + authority]:
            raise HTTPError(403, "cross-origin request refused")

    def route(self):
        self.validate_host()
        parsed = urlsplit(self.path)
        if parsed.scheme or parsed.netloc:
            raise HTTPError(400, "expected a local path")
        path = parsed.path
        if not path.startswith(ROOT):
            if self.command != "GET":
                raise HTTPError(405, "use GET for assets")
            mime, data = static_file(path, self.server.ui_dir)
            return self.reply(200, mime, data)
        key = path[len(ROOT) :]
        engine = self.server.engine
        if key not in GET_PATHS | POST_PATHS:
            raise HTTPError(404, "unknown API route")
        if self.command == "GET":
            if key not in GET_PATHS:
                raise HTTPError(405, "use POST for this route")
            if key == "stream":
                return self.stream()
            if key == 'sim-export':
                query = parse_qs(parsed.query, keep_blank_values=True, max_num_fields=1)
                if query.keys() - {'run_id'}:
                    raise ValueError('unexpected export parameters')
                result = engine.store.sim_export(query.get('run_id', [None])[0])
            elif key == "rig-export":
                query = parse_qs(parsed.query, keep_blank_values=True, max_num_fields=2)
                if query.keys() - {"target", "run_id"} or any(len(v) != 1 for v in query.values()):
                    raise ValueError("unexpected export parameters")
                result = engine.store.export(**{k: v[0] for k, v in query.items()})
            elif key == "agent-brief":
                query = parse_qs(parsed.query, keep_blank_values=True, max_num_fields=3)
                if query.keys() - {"run_id", "part_id", "event_id"} or any(len(v) != 1 for v in query.values()):
                    raise ValueError("unexpected brief parameters")
                args = {k: v[0] for k, v in query.items()}
                run = engine.store.get(args.pop("run_id", None))
                result = brief(run, engine.store.root, **args)
            else:
                result = engine.meta() if key == "meta" else engine.store.state()
        else:
            if key not in POST_PATHS:
                raise HTTPError(405, "use GET for this route")
            result = self.post(key)
        self.reply(200, "application/json; charset=utf-8", encode(result))

    def post(self, key):
        engine = self.server.engine
        is_json = self.headers.get_content_type() == "application/json"
        limit = 65536
        if key in ("param-audit", "rig-reconstruct", "sim-present"):
            limit = 6 * 1024 * 1024 + 65536
        if key == "log-drop":
            limit = ((MAX_LOG + 2) // 3) * 4 + 65536 if is_json else MAX_LOG
        sizes = self.headers.get_all(BODY_SIZE, [])
        if self.headers.get_all("Transfer-Encoding") or len(sizes) != 1:
            raise HTTPError(400, "expected one fixed body size")
        size = sizes[0]
        if not size.isascii() or not size.isdecimal():
            raise HTTPError(400, "invalid body size")
        if len(size) > 10 or int(size) > limit:
            raise HTTPError(413, "request exceeds size limit")
        body = self.rfile.read(int(size))
        if len(body) != int(size):
            raise HTTPError(400, "incomplete request")
        header = self.headers.get("X-Bind-Rig")
        if header not in (None, "0", "1"):
            raise ValueError("invalid rig binding")
        binding = None if header is None else header == "1"
        if not is_json:
            if key != "log-drop" or self.headers.get_content_type() != "application/octet-stream":
                raise HTTPError(415, "unsupported media type")
            engine.store.import_log(body, self.headers.get("X-Filename", "capture.log"), binding)
            return engine.store.state()
        args = json.loads(body, parse_constant=reject_constant) if body else {}
        if not isinstance(args, dict):
            raise ValueError("expected a JSON object")

        def string(name):
            value = args.get(name)
            if not isinstance(value, str) or not value:
                raise ValueError(f"expected a nonempty {name} string")
            return value

        if key == 'sim-present':
            if args.keys() - {'title','trace_json','run_id','rig_json','scene_sui','sim_engine','save_in_studio'} or 'trace_json' not in args:
                raise ValueError('invalid simulation request')
            string('title')
            return engine.store.sim_present(**args)
        if key == "runs/note":
            engine.store.add_note(string("run_id"), string("text"), args.get("t_s", 0.), args.get("part_id"))
            return engine.store.state()
        if key == "param-audit":
            record = args.get("record_run", True)
            if type(record) is not bool:
                raise ValueError("invalid record flag")
            result = engine.store.audit(string("param_text"), args.get("run_id"), record)
            return engine.store.state() | result if record else result
        if key == "rig-reconstruct":
            if args.keys() - {"param_text", "filename"}:
                raise ValueError("unexpected reconstruction fields")
            filename = args.get("filename", "fc.params")
            if not isinstance(filename, str) or not filename:
                raise ValueError("expected a nonempty filename string")
            return engine.store.reconstruct(string("param_text"), filename=filename)
        if key == "runs/select":
            engine.store.select(string("run_id"), args.get("compare_run_id"))
            return engine.store.state()
        if key == "log-sample":
            ident = string("id")
            data = sample_bytes(ident)
            filename = next(s["filename"] for s in SAMPLES if s["id"] == ident)
        else:
            filename = string("filename")
            encoded = args.get("content_base64")
            if not isinstance(encoded, str):
                raise ValueError("expected base64 content")
            if len(encoded) > 4 * ((MAX_LOG + 2) // 3):
                raise HTTPError(413, "log exceeds 32 MiB")
            data = base64.b64decode(encoded, validate=True)
            if len(data) > MAX_LOG:
                raise HTTPError(413, "log exceeds 32 MiB")
        engine.store.import_log(data, filename, args.get("bind_rig", binding), args.get("baseline_run_id"))
        return engine.store.state()

    def stream(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        engine = self.server.engine
        stamp = revision = None
        last_send = time.monotonic()
        while not engine.stop.is_set():
            stat = engine.store.index.stat()
            latest = stat.st_mtime_ns, stat.st_ino
            if latest != stamp or engine.store.pending.exists():
                state = engine.store.state()
                stamp = latest
                if state["revision"] != revision:
                    self.wfile.write(b"event: state\ndata: " + encode(state) + b"\n\n")
                    self.wfile.flush()
                    revision = state["revision"]
                    last_send = time.monotonic()
            if time.monotonic() - last_send >= 2:
                self.wfile.write(b": keepalive\n\n")
                self.wfile.flush()
                last_send = time.monotonic()
            if engine.stop.wait(min(.04, max(.001, 2 - (time.monotonic() - last_send)))):
                break

    def dispatch(self):
        try:
            self.route()
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True
        except (ValueError, RecursionError, binascii.Error) as exc:
            status = exc.status if isinstance(exc, HTTPError) else 400
            self.reply(status, "application/json", encode({"error": str(exc)}))
        except FileNotFoundError:
            self.reply(404, "application/json", encode({"error": "asset not found"}))

    do_GET = do_POST = dispatch

    # Avoid logging uploaded names, query parameters or sensor data.
    def log_message(self, format, *args):
        pass


class BenchServer(ThreadingHTTPServer):
    daemon_threads = False

    def server_bind(self):
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def server_close(self):
        # Wake streaming handlers before cleaning up their session files.
        self.engine.stop.set()
        super().server_close()
        self.engine.close()


def make_server(engine, host="127.0.0.1", port=8765, *, allow_remote_bind=False, ui_dir=UI_DIR):
    host = validate_bind(host, allow_remote_bind)
    if not 0 <= port <= 65535:
        raise ValueError("port must be between 0 and 65535")

    class Server(BenchServer):
        address_family = socket.AF_INET6 if ":" in host else socket.AF_INET

    server = Server((host, port), Handler, bind_and_activate=False)
    server.loopback_only = ipaddress.ip_address(host).is_loopback
    server.engine = engine
    server.ui_dir = Path(ui_dir)
    try:
        server.server_bind()
        server.server_activate()
        engine.start_polling()
    except BaseException:
        server.server_close()
        raise
    return server
