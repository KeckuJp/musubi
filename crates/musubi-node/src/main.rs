#![forbid(unsafe_code)]
use clap::Parser;
use musubi_core::store_and_forward::{DEFAULT_CAPACITY, DEFAULT_REPLAY_WINDOW};
use musubi_node::{
    durable_store::{Config, DurableStoreAndForward},
    protocol::NodeState,
};
use std::{
    fs::{self, File, OpenOptions},
    io::{self, BufRead, BufReader, BufWriter, Read, Write},
    net::{SocketAddr, TcpListener},
    os::unix::{
        fs::{FileTypeExt, PermissionsExt},
        net::{UnixListener, UnixStream},
    },
    path::{Path, PathBuf},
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
    #[arg(long)]
    state_dir: Option<PathBuf>,
    /// Vector clock component for locally originated observations.
    #[arg(long, default_value = "local", value_parser = parse_node_id, allow_hyphen_values = true)]
    node_id: String,
    /// Keep received observations out of the outbound queue by default.
    #[arg(long)]
    no_relay: bool,
    #[arg(long,default_value_t=DEFAULT_CAPACITY)]
    capacity: usize,
    #[arg(long,default_value_t=DEFAULT_REPLAY_WINDOW)]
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

fn serve(mut stream: impl Read + Write, state: &Mutex<NodeState>) -> io::Result<()> {
    let mut line = vec![];
    BufReader::new((&mut stream).take(1_048_577)).read_until(b'\n', &mut line)?;
    let response = if line.len() > 1_048_576 || !line.ends_with(b"\n") {
        serde_json::json!({"ok":false,"mark":"INVALID","error":"expected newline within 1 MiB"})
    } else {
        state
            .lock()
            .map_err(|_| io::Error::other("state unavailable"))?
            .handle(&line)
    };
    let mut output = BufWriter::new(stream);
    serde_json::to_writer(&mut output, &response)?;
    output.write_all(b"\n")?;
    output.flush()
}
fn socket_listener(path: &Path) -> io::Result<(File, UnixListener)> {
    let mut lock = path.as_os_str().to_owned();
    lock.push(".lock");
    let lock = OpenOptions::new().create(true).append(true).open(lock)?;
    lock.try_lock().map_err(io::Error::other)?;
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
    let timeout = Some(Duration::from_secs(30));
    macro_rules! accept {
        ($listener:expr) => {
            for conn in $listener.incoming() {
                let conn = conn?;
                conn.set_read_timeout(timeout)?;
                conn.set_write_timeout(timeout)?;
                let state = Arc::clone(&state);
                thread::Builder::new().spawn(move || {
                    let _ = serve(conn, &state);
                })?;
            }
        };
    }
    if let Some(addr) = args.listen {
        accept!(TcpListener::bind(addr)?);
    } else {
        let path = args
            .unix
            .unwrap_or_else(|| std::env::temp_dir().join("musubi-node.sock"));
        let (_lock, listener) = socket_listener(&path)?;
        accept!(listener);
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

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
