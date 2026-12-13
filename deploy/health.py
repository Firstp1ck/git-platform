"""Check the built website through the same Host validation as the proxy."""

import http.client
import os

port = int(os.environ.get("GIT_PLATFORM_PORT", "8000"))
origin = os.environ.get("GIT_PLATFORM_HTTPS_ORIGIN", f"http://127.0.0.1:{port}")
connection = http.client.HTTPConnection("127.0.0.1", port, timeout=4)
connection.request("HEAD", "/", headers={"Host": origin.split("://", 1)[1]})
if connection.getresponse().status != 200:
    raise SystemExit("Git Platform web check failed.")
