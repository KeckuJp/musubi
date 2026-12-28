#![forbid(unsafe_code)]
use clap::Parser;
use musubi_core::store_and_forward::{DEFAULT_CAPACITY, DEFAULT_REPLAY_WINDOW};
use musubi_node::{
    durable_store::{Config, DurableStoreAndForward},
    protocol::NodeState,
};
#[cfg(unix)]
use std::{
    fs::{self, File, OpenOptions},
    os::unix::{
        fs::{FileTypeExt, PermissionsExt},
        net::{UnixListener, UnixStream},
    },
    path::Path,
};
use std::{
    io::{self, BufRead, BufReader, BufWriter, Read, Write},
    net::{SocketAddr, TcpListener},
    path::PathBuf,
    sync::{Arc, Mutex},
    thread,
    time::Duration,
};
#[derive(Parser)]
struct Args {
    #[arg(long, conflicts_with = "listen")]
    unix: Option<PathBuf>,
    #[arg(long)]
    listen: Option<SocketAddr>,
    /// Serve newline-delimited requests from the launching process until EOF.
    #[arg(long, conflicts_with_all = ["unix", "listen"])]
    stdio: bool,
    #[arg(long)]
    state_dir: Option<PathBuf>,
    /// Vector clock component for locally originated observations.
    #[arg(long, default_value = "local", value_parser = parse_node_id, allow_hyphen_values = true)]
    node_id: String,
    /// Keep received observations out of the outbound queue by default.
    #[arg(long)]
    no_relay: bool,
    #[arg(long, default_value_t = DEFAULT_CAPACITY)]
    capacity: usize,
    #[arg(long, default_value_t = DEFAULT_REPLAY_WINDOW)]
    replay_window_cap: usize,
    #[arg(long)]
    retention_ms: Option<u64>,
}
fn parse_node_id(id: &str) -> Result<String, String> {
    if id.is_empty()
        || id.len() > 128
        || id
            .chars()
            .any(|c| c == ';' || c.is_control() || c.is_whitespace())
    {
        return Err(
            "node ID must be 1–128 bytes without semicolons, controls or whitespace".into(),
        );
    }
    Ok(id.to_owned())
}

fn local_http_host(value: &str) -> bool {
    if value.eq_ignore_ascii_case("localhost")
        || value
            .strip_prefix("localhost:")
            .is_some_and(|p| p.parse::<u16>().is_ok())
    {
        return true;
    }
    value
        .parse::<SocketAddr>()
        .is_ok_and(|addr| addr.ip().is_loopback())
        || value
            .trim_start_matches('[')
            .trim_end_matches(']')
            .parse::<std::net::IpAddr>()
            .is_ok_and(|ip| ip.is_loopback())
}

fn serve(mut stream: impl Read + Write, state: &Mutex<NodeState>) -> io::Result<()> {
    let mut line = vec![];
    {
        let mut reader = BufReader::new((&mut stream).take(1_048_577));
        reader.read_until(b'\n', &mut line)?;
        if line.starts_with(b"GET ") {
            let after = std::str::from_utf8(&line).ok().and_then(|line| {
                let path = line.strip_prefix("GET ")?.split_once(" HTTP/1.")?.0;
                if path == "/observations" {
                    Some(0)
                } else {
                    path.strip_prefix("/observations?after=")?
                        .parse::<u64>()
                        .ok()
                }
            });
            let mut host = None;
            // Consume the bounded HTTP headers before replying and closing.
            loop {
                line.clear();
                if reader.read_until(b'\n', &mut line)? == 0 {
                    return Ok(());
                }
                if line == b"\r\n" || line == b"\n" {
                    break;
                }
                if let Some((name, value)) = std::str::from_utf8(&line)
                    .ok()
                    .and_then(|s| s.split_once(':'))
                    && name.eq_ignore_ascii_case("host")
                {
                    host = Some(host.is_none() && local_http_host(value.trim()));
                }
            }
            drop(reader);
            let (status, body) = if host != Some(true) {
                ("403 Forbidden", b"{}".to_vec())
            } else if let Some(after) = after {
                let view = state
                    .lock()
                    .map_err(|_| io::Error::other("state unavailable"))?
                    .observations(after);
                ("200 OK", serde_json::to_vec(&view)?)
            } else {
                ("404 Not Found", b"{}".to_vec())
            };
            write!(
                stream,
                "HTTP/1.1 {status}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                body.len()
            )?;
            return stream.write_all(&body);
        }
    }
    let response = response(&line, state)?;
    write_response(stream, &response)
}

fn response(line: &[u8], state: &Mutex<NodeState>) -> io::Result<serde_json::Value> {
    if line.len() > 1_048_576 || !line.ends_with(b"\n") {
        return Ok(
            serde_json::json!({"ok":false,"mark":"INVALID","error":"expected newline within 1 MiB"}),
        );
    }
    Ok(state
        .lock()
        .map_err(|_| io::Error::other("state unavailable"))?
        .handle(line))
}

fn write_response(stream: impl Write, response: &serde_json::Value) -> io::Result<()> {
    let mut output = BufWriter::new(stream);
    serde_json::to_writer(&mut output, response)?;
    output.write_all(b"\n")?;
    output.flush()
}

#[cfg(unix)]
struct SocketLock(File);

#[cfg(unix)]
impl Drop for SocketLock {
    fn drop(&mut self) {
        let _ = self.0.unlock();
    }
}

#[cfg(unix)]
fn socket_listener(path: &Path) -> io::Result<(SocketLock, UnixListener)> {
    let mut lock = path.as_os_str().to_owned();
    lock.push(".lock");
    let lock = OpenOptions::new().create(true).append(true).open(lock)?;
    lock.try_lock().map_err(io::Error::other)?;
    let lock = SocketLock(lock);
    if let Ok(meta) = fs::symlink_metadata(path) {
        if !meta.file_type().is_socket() {
            return Err(io::Error::other("socket path occupied"));
        }
        match UnixStream::connect(path) {
            Err(e) if e.kind() == io::ErrorKind::ConnectionRefused => fs::remove_file(path)?,
            _ => return Err(io::Error::other("socket in use")),
        }
    }
    let listener = UnixListener::bind(path)?;
    fs::set_permissions(path, fs::Permissions::from_mode(0o600))?;
    Ok((lock, listener))
}
fn main() -> io::Result<()> {
    let args = Args::parse();
    if args.listen.is_some_and(|a| !a.ip().is_loopback()) {
        return Err(io::Error::other("loopback addresses only"));
    }
    let store = DurableStoreAndForward::open(
        args.state_dir.as_deref(),
        Config {
            capacity: args.capacity,
            replay_window_cap: args.replay_window_cap,
            retention_ms: args.retention_ms,
        },
    )?;
    let state = NodeState::configured(store, args.node_id, !args.no_relay);
    let state = Arc::new(Mutex::new(state));
    if args.stdio {
        let mut input = io::stdin().lock();
        let mut output = io::stdout().lock();
        let mut line = Vec::new();
        loop {
            line.clear();
            if (&mut input).take(1_048_577).read_until(b'\n', &mut line)? == 0 {
                return Ok(());
            }
            write_response(&mut output, &response(&line, &state)?)?;
            if !line.ends_with(b"\n") || line.len() > 1_048_576 {
                return Ok(());
            }
        }
    }
    let timeout = Some(Duration::from_secs(30));
    macro_rules! accept {
        ($listener:expr) => {
            for conn in $listener.incoming() {
                let Ok(conn) = conn else {
                    thread::sleep(Duration::from_millis(20));
                    continue;
                };
                if conn.set_read_timeout(timeout).is_err()
                    || conn.set_write_timeout(timeout).is_err()
                {
                    continue;
                }
                let state = Arc::clone(&state);
                let _ = thread::Builder::new().spawn(move || {
                    let _ = serve(conn, &state);
                });
            }
        };
    }
    if let Some(addr) = args.listen {
        let listener = TcpListener::bind(addr)?;
        if addr.port() == 0 {
            eprintln!("listening on {}", listener.local_addr()?);
        }
        accept!(listener);
    } else {
        #[cfg(unix)]
        {
            let path = args
                .unix
                .unwrap_or_else(|| std::env::temp_dir().join("musubi-node.sock"));
            let (_lock, listener) = socket_listener(&path)?;
            accept!(listener);
        }
        #[cfg(not(unix))]
        {
            let msg = if args.unix.is_some() {
                "Unix domain sockets (--unix) are not supported on this platform; use --listen 127.0.0.1:<port> or --stdio"
            } else {
                "pass --listen 127.0.0.1:<port> or --stdio on this platform"
            };
            return Err(io::Error::new(io::ErrorKind::Unsupported, msg));
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn local_http_feed_uses_the_same_readonly_state() -> io::Result<()> {
        struct Exchange {
            request: io::Cursor<Vec<u8>>,
            reply: Vec<u8>,
        }
        impl Read for Exchange {
            fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
                self.request.read(buf)
            }
        }
        impl Write for Exchange {
            fn write(&mut self, buf: &[u8]) -> io::Result<usize> {
                self.reply.write(buf)
            }
            fn flush(&mut self) -> io::Result<()> {
                Ok(())
            }
        }
        let store = DurableStoreAndForward::open(
            None,
            Config {
                capacity: 4,
                replay_window_cap: 4,
                retention_ms: None,
            },
        )?;
        let mut node = NodeState::new(store);
        let result = node.handle(
            br#"{"op":"ingest","platform_id":"station","lat_deg":1,"lon_deg":2,"sigma_m":1}"#,
        );
        assert_eq!(result["ok"], true);
        let reference = node.observations(0);
        let state = Mutex::new(node);
        for (host, status) in [
            ("localhost:8766", "200 OK"),
            ("[::1]", "200 OK"),
            ("other.invalid", "403 Forbidden"),
        ] {
            let mut exchange = Exchange {
                request: io::Cursor::new(
                    format!("GET /observations?after=0 HTTP/1.1\r\nHost: {host}\r\n\r\n")
                        .into_bytes(),
                ),
                reply: vec![],
            };
            serve(&mut exchange, &state)?;
            let text = std::str::from_utf8(&exchange.reply).map_err(io::Error::other)?;
            assert!(text.starts_with(&format!("HTTP/1.1 {status}")));
            if status == "200 OK" {
                let (_, body) = text
                    .split_once("\r\n\r\n")
                    .ok_or_else(|| io::Error::other("missing headers"))?;
                assert_eq!(serde_json::from_str::<serde_json::Value>(body)?, reference);
            }
        }
        Ok(())
    }

    #[test]
    fn cli_validates_utf8_node_id() {
        let limit = "é".repeat(64);
        for invalid in [
            "",
            ";",
            "two words",
            "n\u{0001}",
            "n\u{2003}",
            &format!("{limit}a"),
        ] {
            assert!(Args::try_parse_from(["node", "--node-id", invalid]).is_err());
        }
        assert!(Args::try_parse_from(["node", "--node-id", &limit]).is_ok());
    }
}
