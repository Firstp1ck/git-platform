import re

LABEL = r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
HTTPS_ORIGIN = re.compile(rf"https://({LABEL}(?:\.{LABEL})*)(?::([1-9][0-9]{{0,4}}))?")


def normalize(value):
    match = HTTPS_ORIGIN.fullmatch(value)
    if not match:
        raise ValueError("Expected an HTTPS origin with a DNS hostname and optional port.")
    host, port = match.groups()
    if len(host) > 253 or re.fullmatch(r"[0-9.]+", host) or (port and int(port) > 65535):
        raise ValueError("Invalid hostname or port.")
    authority = host.lower()
    if port and port != "443":
        authority += ":" + port
    return "https://" + authority
