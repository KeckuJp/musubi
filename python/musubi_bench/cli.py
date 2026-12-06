"""Open the local 3D Studio or verify a saved run."""

import argparse
import json
import os
import webbrowser

from .server import make_server, validate_bind
from .studio import Studio


def main(argv=None):
    parser = argparse.ArgumentParser(prog="musubi-bench", description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--sample", action="store_true", help="open the curated runs (default)")
    modes.add_argument("--node", help="local Unix socket path or loopback HTTP URL")
    modes.add_argument("--verify-run", metavar="RUN_ID", help="exit 0 for a nominal result")
    parser.add_argument("--studio-dir", default=os.environ.get("MUSUBI_STUDIO_DIR"))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--allow-remote-bind", "--allow-ssh-bind", action="store_true")
    parser.add_argument("--open-browser", action="store_true")
    args = parser.parse_args(argv)
    try:
        host = validate_bind(args.host, args.allow_remote_bind)
        engine = Studio(args.studio_dir, args.node)
        if args.verify_run is not None:
            try:
                run = engine.store.get(args.verify_run)
                print(json.dumps({k: run[k] for k in ("run_id", "verdict", "summary")}))
                return int(run["verdict"] != "NOMINAL")
            except ValueError as exc:
                print(json.dumps(dict(error=str(exc))))
                return 1
            finally:
                engine.close()
        server = make_server(engine, host, args.port, allow_remote_bind=args.allow_remote_bind)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    with server:
        addr, port = server.server_address[:2]
        url = f"http://{'[' + addr + ']' if ':' in addr else addr}:{port}/"
        print(f"Musubi Studio {url}", flush=True)
        if args.open_browser:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
