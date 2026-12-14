//! Minimal bounded HTTP/1.1 client over std::net::TcpStream for the Worker gateway listener.
//!
//! Only plain loopback HTTP (`http://...`) is supported by design in M0; non-HTTP URLs are
//! rejected explicitly so the Worker never silently speaks an unverified transport.

#![forbid(unsafe_code)]

use std::io::{self, BufRead, BufReader, Read, Write};
use std::net::{TcpStream, ToSocketAddrs};
use std::time::Duration;

const CONNECT_TIMEOUT: Duration = Duration::from_secs(15);
const IO_TIMEOUT: Duration = Duration::from_secs(60);
const MAX_RESPONSE_BYTES: usize = 64 * 1024 * 1024;
const MAX_HEADER_LINES: usize = 128;

#[derive(Debug)]
pub struct HttpResponse {
    pub status: u16,
    pub body: Vec<u8>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct ParsedUrl {
    host: String,
    port: u16,
    path_and_query: String,
}

fn parse_http_url(url: &str) -> io::Result<ParsedUrl> {
    let rest = url.strip_prefix("http://").ok_or_else(|| {
        io::Error::new(
            io::ErrorKind::InvalidInput,
            format!("only http:// gateway URLs are supported, got: {url}"),
        )
    })?;
    let (authority, path_and_query) = match rest.find('/') {
        Some(idx) => (&rest[..idx], &rest[idx..]),
        None => (rest, "/"),
    };
    if authority.is_empty() || authority.contains('@') {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            format!("invalid URL authority: {url}"),
        ));
    }
    let (host, port) = match authority.rsplit_once(':') {
        Some((h, p)) => {
            let port: u16 = p.parse().map_err(|_| {
                io::Error::new(io::ErrorKind::InvalidInput, format!("invalid port: {p}"))
            })?;
            (h.to_string(), port)
        }
        None => (authority.to_string(), 80),
    };
    if host.is_empty() {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            format!("missing host in URL: {url}"),
        ));
    }
    Ok(ParsedUrl {
        host,
        port,
        path_and_query: path_and_query.to_string(),
    })
}

pub fn post_json(url: &str, bearer: Option<&str>, body: &[u8]) -> io::Result<HttpResponse> {
    request("POST", url, bearer, Some(("application/json", body)))
}

pub fn get_bytes(url: &str, bearer: Option<&str>) -> io::Result<HttpResponse> {
    request("GET", url, bearer, None)
}

fn request(
    method: &str,
    url: &str,
    bearer: Option<&str>,
    body: Option<(&str, &[u8])>,
) -> io::Result<HttpResponse> {
    let parsed = parse_http_url(url)?;
    let addr = (parsed.host.as_str(), parsed.port)
        .to_socket_addrs()?
        .next()
        .ok_or_else(|| {
            io::Error::new(
                io::ErrorKind::AddrNotAvailable,
                format!("failed to resolve {}:{}", parsed.host, parsed.port),
            )
        })?;
    let mut stream = TcpStream::connect_timeout(&addr, CONNECT_TIMEOUT)?;
    stream.set_read_timeout(Some(IO_TIMEOUT))?;
    stream.set_write_timeout(Some(IO_TIMEOUT))?;

    let mut head = format!(
        "{method} {} HTTP/1.1\r\nHost: {}:{}\r\nUser-Agent: gp-worker/0.1\r\nAccept: application/json, */*\r\nConnection: close\r\n",
        parsed.path_and_query, parsed.host, parsed.port
    );
    if let Some(tok) = bearer {
        head.push_str(&format!("Authorization: Bearer {tok}\r\n"));
    }
    if let Some((ct, data)) = body {
        head.push_str(&format!(
            "Content-Type: {ct}\r\nContent-Length: {}\r\n\r\n",
            data.len()
        ));
        stream.write_all(head.as_bytes())?;
        stream.write_all(data)?;
    } else {
        head.push_str("\r\n");
        stream.write_all(head.as_bytes())?;
    }
    stream.flush()?;

    read_response(stream)
}

fn read_response<R: Read>(stream: R) -> io::Result<HttpResponse> {
    let mut reader = BufReader::new(stream);
    let mut status_line = String::new();
    if reader.read_line(&mut status_line)? == 0 {
        return Err(io::Error::new(
            io::ErrorKind::UnexpectedEof,
            "empty HTTP response",
        ));
    }
    let status: u16 = status_line
        .split_whitespace()
        .nth(1)
        .and_then(|s| s.parse().ok())
        .ok_or_else(|| {
            io::Error::new(
                io::ErrorKind::InvalidData,
                format!("malformed HTTP status line: {}", status_line.trim()),
            )
        })?;

    let mut content_length: Option<usize> = None;
    let mut chunked = false;
    for _ in 0..MAX_HEADER_LINES {
        let mut line = String::new();
        let n = reader.read_line(&mut line)?;
        if n == 0 || line == "\r\n" || line == "\n" {
            break;
        }
        if let Some((k, v)) = line.split_once(':') {
            let key = k.trim().to_ascii_lowercase();
            let val = v.trim();
            if key == "content-length" {
                content_length = val.parse::<usize>().ok();
            } else if key == "transfer-encoding"
                && val.to_ascii_lowercase().contains("chunked")
            {
                chunked = true;
            }
        }
    }

    let body = if chunked {
        read_chunked(&mut reader)?
    } else if let Some(len) = content_length {
        if len > MAX_RESPONSE_BYTES {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                format!("response exceeds max size: {len}"),
            ));
        }
        let mut buf = vec![0u8; len];
        reader.read_exact(&mut buf)?;
        buf
    } else {
        let mut buf = Vec::new();
        reader
            .take((MAX_RESPONSE_BYTES + 1) as u64)
            .read_to_end(&mut buf)?;
        if buf.len() > MAX_RESPONSE_BYTES {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "unbounded response exceeded max size",
            ));
        }
        buf
    };

    Ok(HttpResponse { status, body })
}

fn read_chunked<R: BufRead>(reader: &mut R) -> io::Result<Vec<u8>> {
    let mut out = Vec::new();
    loop {
        let mut size_line = String::new();
        if reader.read_line(&mut size_line)? == 0 {
            return Err(io::Error::new(
                io::ErrorKind::UnexpectedEof,
                "truncated chunked stream",
            ));
        }
        let hex = size_line.trim().split(';').next().unwrap_or("");
        let chunk_size = usize::from_str_radix(hex, 16).map_err(|_| {
            io::Error::new(
                io::ErrorKind::InvalidData,
                format!("invalid chunk size: {hex}"),
            )
        })?;
        if chunk_size == 0 {
            break;
        }
        if out.len().saturating_add(chunk_size) > MAX_RESPONSE_BYTES {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "chunked response exceeded max size",
            ));
        }
        let start = out.len();
        out.resize(start + chunk_size, 0);
        reader.read_exact(&mut out[start..])?;
        let mut crlf = [0u8; 2];
        reader.read_exact(&mut crlf)?;
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Cursor;

    #[test]
    fn parses_http_url_variants() {
        let u = parse_http_url("http://127.0.0.1:8081/run/completejob").unwrap();
        assert_eq!(u.host, "127.0.0.1");
        assert_eq!(u.port, 8081);
        assert_eq!(u.path_and_query, "/run/completejob");

        assert!(parse_http_url("https://example.com/").is_err());
    }

    #[test]
    fn decodes_chunked_response() {
        let raw = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n6\r\n world\r\n0\r\n\r\n";
        let resp = read_response(Cursor::new(&raw[..])).unwrap();
        assert_eq!(resp.status, 200);
        assert_eq!(resp.body, b"hello world");
    }
}
