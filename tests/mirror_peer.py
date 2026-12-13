"""Disposable Smart HTTP peer and a loopback-only launcher for the real worker."""

import base64
import os
import runpy
import socket
import ssl
import subprocess
import sys
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlsplit

from acceptance import BACKEND, MANAGE, run

HOST = "git.example.org"
ADDRESS = "1.1.1.1"
PATH = "/org/relay.git"


def loopback(port):
    target = ("127.0.0.1", port)
    connect = socket.socket.connect

    def local(sock, address):
        assert address == (ADDRESS, 443)
        return connect(sock, target)

    def check(event, values):
        if event == "socket.connect" and values[1] != target:
            raise AssertionError("Unexpected network connection")
        if event == "socket.getaddrinfo":
            raise AssertionError("Unexpected DNS request")

    sys.addaudithook(check)
    socket.socket.connect = local


def worker():
    loopback(int(sys.argv[1]))
    sys.path.insert(0, str(BACKEND))
    sys.argv = [str(MANAGE[1]), "sync_mirrors", sys.argv[2]]
    runpy.run_path(sys.argv[0], run_name="__main__")


class Peer(BaseHTTPRequestHandler):
    timeout = 5

    def log_message(self, *args):
        pass

    def do_GET(self):
        peer = self.server
        path = urlsplit(self.path)
        assert self.headers["Host"] == HOST
        assert self.headers.get("Authorization") == peer.auth
        assert path.path in {
            PATH + "/info/refs",
            PATH + "/git-upload-pack",
            PATH + "/git-receive-pack",
        }
        peer.calls.append((self.command, self.path))
        request = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        headers, payload = subprocess.run(
            ["git", "http-backend"],
            check=True,
            input=request,
            capture_output=True,
            timeout=10,
            cwd=peer.folder,
            env={
                "PATH": os.defpath,
                "HOME": str(peer.folder),
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_PROJECT_ROOT": str(peer.folder),
                "GIT_HTTP_EXPORT_ALL": "1",
                "PATH_INFO": path.path,
                "QUERY_STRING": path.query,
                "REQUEST_METHOD": self.command,
                "REMOTE_USER": "example",
                "CONTENT_TYPE": self.headers.get("Content-Type", ""),
                "CONTENT_LENGTH": str(len(request)),
            },
        ).stdout.split(b"\r\n\r\n", 1)
        content = next(
            line[14:]
            for line in headers.decode().splitlines()
            if line.startswith("Content-Type: ")
        )
        if self.command == "POST":
            if path.path.endswith("/git-upload-pack"):
                peer.fetches.append((request, len(payload)))
            else:
                peer.pushes.append(len(request))
        self.send_response(200)
        self.send_header("Content-Type", content)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_POST = do_GET


@contextmanager
def peer(folder, env, secret, handler=Peer):
    cert, key = folder / "test.pem", folder / "test.key"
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
        "/CN=" + HOST,
        "-addext",
        "subjectAltName=DNS:" + HOST,
        "-keyout",
        key,
        "-out",
        cert,
        env=env,
        cwd=folder,
    )
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, key)
    repo = folder / PATH.lstrip("/")
    run("git", "init", "--bare", "-b", "main", repo, env=env, cwd=folder)
    with HTTPServer(("127.0.0.1", 0), handler) as http:
        http.socket = tls.wrap_socket(http.socket, server_side=True)
        http.folder = folder
        http.auth = "Basic " + base64.b64encode(("example:" + secret).encode()).decode()
        http.calls = []
        http.fetches = []
        http.pushes = []
        thread = threading.Thread(target=http.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            yield http, repo
        finally:
            http.shutdown()
            thread.join(timeout=5)
            assert not thread.is_alive()


if __name__ == "__main__":
    worker()
