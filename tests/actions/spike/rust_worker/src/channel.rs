//! ProcessChannel framing matching GitHub Runner's `spawnclient` pipe protocol.
//!
//! Wire format:
//!   - 4-byte little-endian i32 message type (`1` = JobRequest, `2` = CancelRequest)
//!   - 4-byte little-endian i32 body byte length
//!   - UTF-16LE encoded body bytes

#![forbid(unsafe_code)]

use std::io::{self, Read, Write};

pub const MESSAGE_JOB: i32 = 1;
pub const MESSAGE_CANCEL: i32 = 2;

/// Hard ceiling on a single ProcessChannel message body (16 MiB).
const MAX_BODY_BYTES: usize = 16 * 1024 * 1024;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Frame {
    pub message_type: i32,
    pub body: String,
}

/// Read one ProcessChannel frame. Returns `Ok(None)` on clean EOF before the header.
pub fn read_frame<R: Read>(reader: &mut R) -> io::Result<Option<Frame>> {
    let mut header = [0u8; 8];
    let mut read_so_far = 0;
    while read_so_far < header.len() {
        match reader.read(&mut header[read_so_far..])? {
            0 if read_so_far == 0 => return Ok(None),
            0 => {
                return Err(io::Error::new(
                    io::ErrorKind::UnexpectedEof,
                    "truncated ProcessChannel header",
                ));
            }
            n => read_so_far += n,
        }
    }

    let message_type = i32::from_le_bytes(header[0..4].try_into().unwrap());
    let raw_len = i32::from_le_bytes(header[4..8].try_into().unwrap());
    if raw_len < 0 {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            format!("negative ProcessChannel length: {raw_len}"),
        ));
    }
    let len = raw_len as usize;
    if len > MAX_BODY_BYTES {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            format!("ProcessChannel body exceeds limit: {len}"),
        ));
    }
    if len % 2 != 0 {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            format!("odd UTF-16LE byte length: {len}"),
        ));
    }

    let mut raw = vec![0u8; len];
    reader.read_exact(&mut raw)?;

    let units: Vec<u16> = raw
        .chunks_exact(2)
        .map(|c| u16::from_le_bytes([c[0], c[1]]))
        .collect();
    let body = String::from_utf16(&units).map_err(|e| {
        io::Error::new(
            io::ErrorKind::InvalidData,
            format!("invalid UTF-16LE in ProcessChannel frame: {e}"),
        )
    })?;

    Ok(Some(Frame { message_type, body }))
}

/// Encode and write one ProcessChannel frame (used in tests and optional reply frames).
#[allow(dead_code)]
pub fn write_frame<W: Write>(writer: &mut W, message_type: i32, body: &str) -> io::Result<()> {
    let units: Vec<u16> = body.encode_utf16().collect();
    let byte_len = units.len() * 2;
    let len_i32 = i32::try_from(byte_len)
        .map_err(|_| io::Error::new(io::ErrorKind::InvalidInput, "frame too large"))?;
    writer.write_all(&message_type.to_le_bytes())?;
    writer.write_all(&len_i32.to_le_bytes())?;
    for u in units {
        writer.write_all(&u.to_le_bytes())?;
    }
    writer.flush()
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Cursor;

    #[test]
    fn roundtrip_job_and_cancel_frames() {
        let mut buf = Vec::new();
        write_frame(&mut buf, MESSAGE_JOB, "{\"ok\":true,\"sym\":\"✓\"}").unwrap();
        write_frame(&mut buf, MESSAGE_CANCEL, "").unwrap();

        let mut cur = Cursor::new(buf);
        let f1 = read_frame(&mut cur).unwrap().unwrap();
        assert_eq!(f1.message_type, MESSAGE_JOB);
        assert_eq!(f1.body, "{\"ok\":true,\"sym\":\"✓\"}");

        let f2 = read_frame(&mut cur).unwrap().unwrap();
        assert_eq!(f2.message_type, MESSAGE_CANCEL);
        assert_eq!(f2.body, "");

        assert!(read_frame(&mut cur).unwrap().is_none());
    }

    #[test]
    fn rejects_odd_utf16_length() {
        let mut buf = Vec::new();
        buf.extend_from_slice(&MESSAGE_JOB.to_le_bytes());
        buf.extend_from_slice(&3i32.to_le_bytes());
        buf.extend_from_slice(&[0u8; 3]);
        let mut cur = Cursor::new(buf);
        assert!(read_frame(&mut cur).is_err());
    }
}
