use std::io::{self, Read, Write};
use std::net::TcpStream;
use std::time::Duration;

use serde_json::Value;

pub fn parse_host_port(url: &str) -> String {
    url.trim()
        .trim_start_matches("http://")
        .trim_start_matches("https://")
        .trim_end_matches('/')
        .split('/')
        .next()
        .unwrap_or("127.0.0.1:8766")
        .to_owned()
}

pub fn http_request(
    arena_url: &str,
    method: &str,
    path: &str,
    body: Option<&[u8]>,
    timeout_s: u64,
) -> io::Result<(u16, Vec<u8>)> {
    let host_port = parse_host_port(arena_url);
    let mut stream = TcpStream::connect(&host_port)
        .map_err(|e| io::Error::other(format!("connect {host_port} failed: {e}")))?;
    let dur = Some(Duration::from_secs(timeout_s));
    let _ = stream.set_read_timeout(dur);
    let _ = stream.set_write_timeout(dur);

    let header = match body {
        Some(b) => format!(
            "{method} {path} HTTP/1.1\r\nHost: {host_port}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
            b.len()
        ),
        None => {
            format!("{method} {path} HTTP/1.1\r\nHost: {host_port}\r\nConnection: close\r\n\r\n")
        }
    };
    stream.write_all(header.as_bytes())?;
    if let Some(b) = body {
        stream.write_all(b)?;
    }

    let mut raw = Vec::new();
    stream.read_to_end(&mut raw)?;
    let sep = raw
        .windows(4)
        .position(|w| w == b"\r\n\r\n")
        .ok_or_else(|| io::Error::other("malformed HTTP response"))?;
    let head = std::str::from_utf8(&raw[..sep]).unwrap_or("");
    let status = head
        .lines()
        .next()
        .and_then(|l| l.split_whitespace().nth(1))
        .and_then(|s| s.parse::<u16>().ok())
        .unwrap_or(500);
    Ok((status, raw[sep + 4..].to_vec()))
}

pub fn http_json(
    arena_url: &str,
    method: &str,
    path: &str,
    payload: Option<&Value>,
) -> io::Result<Value> {
    let body = payload
        .map(|v| serde_json::to_vec(v).map_err(io::Error::other))
        .transpose()?;
    let (status, bytes) = http_request(arena_url, method, path, body.as_deref(), 90)?;
    if status >= 400 {
        let msg = String::from_utf8_lossy(&bytes);
        return Err(io::Error::other(format!(
            "Arena {method} {path} HTTP {status}: {msg}"
        )));
    }
    serde_json::from_slice(&bytes).map_err(|e| {
        io::Error::other(format!(
            "Invalid JSON from {method} {path}: {e} ({})",
            String::from_utf8_lossy(&bytes[..bytes.len().min(200)])
        ))
    })
}

pub fn http_bytes(arena_url: &str, path: &str) -> io::Result<Vec<u8>> {
    let (status, bytes) = http_request(arena_url, "GET", path, None, 30)?;
    if status >= 400 {
        return Err(io::Error::other(format!("Arena GET {path} HTTP {status}")));
    }
    Ok(bytes)
}
