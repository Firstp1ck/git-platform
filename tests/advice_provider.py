"""Exercise direct API adapters against disposable loopback TLS receivers."""

import json
import os
import runpy
import secrets
import socket
import ssl
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlsplit

DESTINATIONS = {
    "openai-api": (
        "api.openai.com",
        "/v1/responses",
        "OPENAI_API_KEY",
        "authorization",
    ),
    "google-api": (
        "generativelanguage.googleapis.com",
        "/v1beta/models/example-model:generateContent",
        "GEMINI_API_KEY",
        "x-goog-api-key",
    ),
    "anthropic-api": (
        "api.anthropic.com",
        "/v1/messages",
        "ANTHROPIC_API_KEY",
        "x-api-key",
    ),
}


def local_client():
    # Inject only in this isolated CLI process. Production has no test endpoint.
    _, host, port, *args = sys.argv
    service = ("127.0.0.1", int(port))
    git = ("127.0.0.1", urlsplit(os.environ["GIT_PLATFORM_URL"]).port)
    original = socket.getaddrinfo

    def resolve(name, number, *options, **kwargs):
        if (name, number) == (host, 443):
            return original(*service, *options, **kwargs)
        if (name, number) == git:
            return original(*git, *options, **kwargs)
        raise AssertionError("Unexpected address lookup")

    def check(event, values):
        if event == "socket.connect" and values[1] not in (service, git):
            raise AssertionError("Non-test connection")
        if event == "socket.getaddrinfo" and values[0] != "127.0.0.1":
            raise AssertionError("Unexpected DNS request")

    sys.addaudithook(check)
    socket.getaddrinfo = resolve
    cli = Path(__file__).resolve().parents[1] / "cli"
    sys.path.insert(0, str(cli))
    sys.argv = [str(cli / "gp.py"), "--json", *args]
    runpy.run_path(sys.argv[0], run_name="__main__")


def certificate(folder, env):
    from acceptance import run

    names = ",".join("DNS:" + row[0] for row in DESTINATIONS.values())
    run(
        "openssl",
        "req",
        "-x509",
        "-newkey",
        "rsa:2048",
        "-noenc",
        "-days",
        "1",
        "-subj",
        "/CN=localhost",
        "-addext",
        "subjectAltName=" + names,
        "-keyout",
        "service.key",
        "-out",
        "service.pem",
        cwd=folder,
        env=env,
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(folder / "service.pem", folder / "service.key")
    return context


def exercise_provider(context, env, entry, preview, digest, args, disclosure):
    from acceptance import run
    from advice import compact

    route = preview["route"]
    host, path, variable, header = DESTINATIONS[route]
    credential = secrets.token_urlsafe()
    result = Path(env["HOME"]) / (route + ".txt")
    requests = []

    class Receiver(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            size = int(self.headers["Content-Length"])
            assert 0 < size <= 512 * 1024
            requests.append((self.path, self.headers, self.rfile.read(size)))
            data = compact(entry["response"]).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    class Service(HTTPServer):
        def get_request(self):
            conn, address = super().get_request()
            conn.settimeout(5)
            return context.wrap_socket(conn, server_side=True), address

    with Service(("127.0.0.1", 0), Receiver) as service:
        worker = threading.Thread(target=service.serve_forever, args=(0.05,))
        worker.start()
        try:
            output = run(
                sys.executable,
                "-B",
                __file__,
                host,
                str(service.server_port),
                "advice",
                "run",
                *args,
                "--confirm",
                digest,
                "--output",
                str(result),
                env={**env, variable: credential},
                warnings=disclosure,
            )
        finally:
            service.shutdown()
            worker.join(timeout=6)
            assert not worker.is_alive()
    assert json.loads(output) == {
        "route": route,
        "model": preview["model"],
        "kind": "answer",
        "sha256": digest,
        "text": "Check the wording.",
    }
    assert result.read_bytes() == b"Check the wording."
    assert result.stat().st_mode & 0o777 == 0o600
    (request,) = requests
    endpoint, headers, payload = request
    assert endpoint == path and headers["Host"] == host
    assert entry["url"].replace("MODEL", preview["model"]) == f"https://{host}{path}"
    for key, value in entry["headers"].items():
        assert headers.get_all(key) == [value.replace("KEY", credential)]
    assert (
        headers[header] == ("Bearer " if header == "authorization" else "") + credential
    )
    assert headers.get_content_type() == "application/json"
    if route == "anthropic-api":
        assert headers["anthropic-version"] == "2023-06-01"
    prompt = preview["instruction"] + "\n" + compact(preview["files"])
    expected = compact(entry["request"]).replace('"MODEL"', compact(preview["model"]))
    assert payload == expected.replace('"PROMPT"', compact(prompt)).encode()
    assert env["GIT_PLATFORM_TOKEN"] not in str(headers)


if __name__ == "__main__":
    local_client()
