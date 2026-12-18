"""Supervisor record lines: encoding, signing and verification.

Used by the guest supervisor (signing) and by the host validator
(verification). Standard library only, because the guest runs the stock
Python of the verified ISO.

A record line is

    GPC1 <run_id> <seq> <payload> <mac>

where payload is base64url (no padding) of the canonical JSON object and mac
is HMAC-SHA256, in hex, over "GPC1|<run_id>|<seq>|<payload>" with the per-run
key. The host never trusts a line it cannot verify.
"""

import base64
import hashlib
import hmac
import json
import re

PREFIX = "GPC1"
MAX_PAYLOAD_CHARS = 65536
LINE = re.compile(r"GPC1 ([0-9a-f]{32}) ([0-9]{1,9}) ([A-Za-z0-9_-]{1,%d}) ([0-9a-f]{64})" % MAX_PAYLOAD_CHARS)
MAX_CHANNEL_BYTES = 4 * 1024 * 1024


class RecordTooLarge(ValueError):
    """The encoded payload would exceed what verify() accepts."""


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def mac(key, run_id, seq, payload):
    message = f"{PREFIX}|{run_id}|{seq}|{payload}".encode("ascii")
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def encode(key, run_id, seq, record):
    """Return one signed record line without the trailing newline.

    Raises RecordTooLarge instead of producing a line verify() would reject.
    """
    payload = _b64(canonical(record).encode("ascii"))
    if len(payload) > MAX_PAYLOAD_CHARS:
        raise RecordTooLarge(f"payload of {len(payload)} characters exceeds {MAX_PAYLOAD_CHARS}")
    return f"{PREFIX} {run_id} {seq} {payload} {mac(key, run_id, seq, payload)}"


def scan(data):
    """Yield (offset, line_text) for every GPC1-shaped line in channel bytes.

    Console noise or carriage returns around a record are tolerated; a line
    that does not match the strict shape is reported by verify() as malformed.
    """
    text = data[:MAX_CHANNEL_BYTES].decode("ascii", errors="replace")
    offset = 0
    for raw in text.split("\n"):
        line = raw.strip("\r ")
        if PREFIX in line:
            yield offset, line[line.index(PREFIX):]
        offset += len(raw) + 1


def verify(data, key, run_id):
    """Verify channel bytes; return (records, problems).

    records is the ordered list of decoded records with seq; problems is a
    list of reason strings. Identical duplicate lines are dropped. A second
    line with the same seq and different content is a conflict.
    """
    problems = []
    if len(data) > MAX_CHANNEL_BYTES:
        problems.append(f"channel_truncated:{len(data)}")
    by_seq = {}
    for offset, line in scan(data):
        match = LINE.fullmatch(line)
        if not match:
            problems.append(f"malformed_line:{offset}")
            continue
        line_run, seq_text, payload, line_mac = match.groups()
        seq = int(seq_text)
        if not hmac.compare_digest(mac(key, line_run, seq, payload), line_mac):
            problems.append(f"bad_hmac:{offset}")
            continue
        if line_run != run_id:
            problems.append(f"run_id_mismatch:{offset}")
            continue
        try:
            record = json.loads(_unb64(payload))
        except (ValueError, UnicodeDecodeError):
            problems.append(f"malformed_payload:{offset}")
            continue
        if not isinstance(record, dict) or record.get("seq") != seq or record.get("run_id") != run_id:
            problems.append(f"run_id_mismatch:{offset}" if isinstance(record, dict) and record.get("run_id") != run_id
                            else f"malformed_payload:{offset}")
            continue
        if seq in by_seq:
            if by_seq[seq][0] != payload:
                problems.append(f"conflicting_record:{seq}")
            continue
        by_seq[seq] = (payload, record)
    records = [by_seq[seq][1] for seq in sorted(by_seq)]
    for expected, record in enumerate(records):
        if record["seq"] != expected:
            problems.append(f"sequence_gap:{expected}")
            break
    if not records or records[-1].get("kind") != "end":
        problems.append("incomplete:no_end")
    elif records[-1].get("records") != len(records):
        problems.append("incomplete:end_count")
    return records, problems
