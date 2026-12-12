"""Verify the opt-in HTTPS origin via a temporary loopback Nginx proxy."""

import hashlib
import json
import os
import secrets
import socket
import ssl
import subprocess
import tempfile
import time
from contextlib import contextmanager
from http.client import HTTPSConnection
from pathlib import Path
from urllib.request import HTTPSHandler

from acceptance import BACKEND, MANAGE, PYTHON, ROOT, git_askpass, run, server
from identity import Session


@contextmanager
def proxy(folder, env, port, upstream):
    config = folder / "nginx.conf"
    config.write_text(f"""
daemon off;
master_process off;
error_log stderr;
pid server.pid;
events {{}}
http {{
  access_log off;
  client_max_body_size 65m;
  client_body_temp_path body;
  proxy_temp_path proxy;
  fastcgi_temp_path fcgi;
  scgi_temp_path scgi;
  uwsgi_temp_path uwsgi;
  server {{
    listen 127.0.0.1:{port} ssl;
    server_name localhost;
    ssl_certificate test.pem;
    ssl_certificate_key key.pem;
    location / {{
      proxy_set_header Host $http_host;
      proxy_pass {upstream};
    }}
  }}
}}
""")
    with subprocess.Popen(
        ["nginx", "-p", str(folder) + "/", "-c", "nginx.conf", "-e", "stderr"],
        cwd=folder,
        env=env,
    ) as process:
        try:
            deadline = time.monotonic() + 5
            while process.poll() is None and time.monotonic() < deadline:
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=1):
                        break
                except ConnectionRefusedError:
                    time.sleep(0.05)
            else:
                raise RuntimeError("Local TLS proxy failed to start")
            yield
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
                raise


def push_private(folder, admin, remote):
    env = dict(admin, GIT_ASKPASS=git_askpass(folder), TEST_ACTOR="alice")

    def git(*args):
        return run("git", *args, cwd=folder / "source", env=env)

    run("git", "init", "-b", "main", "source", cwd=folder, env=env)
    git("config", "user.name", "Alice")
    git("config", "user.email", "alice@example.invalid")
    (folder / "source/sample.bin").write_bytes(os.urandom(2 * 1024 * 1024))
    git("add", "sample.bin")
    git("commit", "-m", "Exercise HTTPS upload")
    git("-c", "http.postBuffer=65536", "push", remote, "main")
    return git("rev-parse", "HEAD")


def verify_package(folder, gp, admin, trusted, rid, tip):
    payload = folder / "source/sample.bin"
    published = json.loads(
        run(
            *gp,
            "package",
            "publish",
            rid,
            "example",
            "1.0",
            str(payload),
            "--visibility",
            "private",
            "--kind",
            "branch",
            "--ref",
            "main",
            "--oid",
            tip,
            env=admin,
        )
    )
    command = ("package", "download", rid, str(published["id"]), "--output")
    denied = folder / "guest-private"
    refusal = run(*gp, "--anonymous", *command, str(denied), env=trusted, denied=True)
    assert json.loads(refusal)["code"] == "auth_required" and not denied.exists()
    result = folder / "private-copy"
    meta = json.loads(run(*gp, *command, str(result), env=admin))
    assert result.read_bytes() == payload.read_bytes()
    assert hashlib.sha256(result.read_bytes()).hexdigest() == meta["sha256"]
    return command


def verify(folder):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    origin = f"https://localhost:{port}"
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(folder),
        "GIT_PLATFORM_DATA": str(folder / "data"),
        "GIT_PLATFORM_HTTPS_ORIGIN": origin,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }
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
        "subjectAltName=DNS:localhost",
        "-keyout",
        "key.pem",
        "-out",
        "test.pem",
        cwd=folder,
        env=env,
    )
    run(*MANAGE, "migrate", "--noinput", cwd=BACKEND, env=env)
    password = secrets.token_urlsafe()
    run(
        *MANAGE,
        "create_user",
        "alice",
        "--password-stdin",
        cwd=BACKEND,
        env=env,
        stdin=password + "\n",
    )
    token = run(*MANAGE, "issue_token", "alice", cwd=BACKEND, env=env)
    ca = str(folder / "test.pem")
    trusted = dict(env, SSL_CERT_FILE=ca, GIT_SSL_CAINFO=ca)
    gp = [PYTHON, ROOT / "cli/gp.py", "--json"]
    with server(env) as upstream, proxy(folder, env, port, upstream):
        denied = run(*gp, "--anonymous", "explore", env=env, denied=True)
        assert json.loads(denied)["code"] == "transport_error"
        assert json.loads(run(*gp, "--anonymous", "explore", env=trusted)) == {
            "items": [],
            "next": None,
        }
        admin = dict(trusted, GIT_PLATFORM_TOKEN=token)
        repo = json.loads(run(*gp, "repo", "create", "demo", env=admin))
        assert repo["clone_url"] == origin + "/git/alice/demo.git"
        tip = push_private(folder, admin, repo["clone_url"])
        download = verify_package(folder, gp, admin, trusted, str(repo["id"]), tip)
        run("git", "ls-remote", repo["clone_url"], env=trusted, cwd=folder, denied=True)
        run(
            *gp,
            "repo",
            "visibility",
            str(repo["id"]),
            "public",
            "--confirm",
            "alice/demo",
            env=admin,
        )
        target = folder / "public-copy"
        run(*gp, "--anonymous", *download, str(target), env=trusted)
        assert target.read_bytes() == (folder / "source/sample.bin").read_bytes()
        run("git", "clone", repo["clone_url"], "public", env=trusted, cwd=folder)
        assert (
            run("git", "rev-parse", "HEAD", env=trusted, cwd=folder / "public") == tip
        )
        assert (folder / "public/sample.bin").read_bytes() == (
            folder / "source/sample.bin"
        ).read_bytes()
        context = ssl.create_default_context(cafile=ca)
        client = HTTPSConnection("localhost", port, timeout=5, context=context)
        try:
            client.request("GET", "/api/v1/session", headers={"Host": "localhost"})
            response = client.getresponse()
            assert response.status == 400
            response.read()
        finally:
            client.close()
        browser = Session(origin, HTTPSHandler(context=context))
        browser.login("alice", password)
        assert browser.api("/repos")["items"] == [dict(repo, visibility="public")]
        cookies = {c.name: c.secure for c in browser.cookies.cookiejar}
        assert cookies["sessionid"] and cookies["csrftoken"]
    print(
        "TLS trust, exact Host, secure cookies, CSRF, HTTPS CLI, package transfers and Git passed."
    )


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="gp-https-") as directory:
        verify(Path(directory))
