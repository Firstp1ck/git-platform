"""Exercise the copyable Node action against a disposable smart HTTP gateway."""

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from django.test import SimpleTestCase

ACTION = Path(__file__).resolve().parents[3] / "scripts/actions/checkout-source"
PAYLOAD = b"independent binary\x00payload\xff"
OID = hashlib.sha256(PAYLOAD).hexdigest()
POINTER = (
    f"version https://git-lfs.github.com/spec/v1\noid sha256:{OID}\nsize {len(PAYLOAD)}\n"
).encode()
MODULE = b'[submodule "dep"]\n\tpath = lib/dep\n\turl = ../child.git\n'
MEDIA = "application/vnd.git-lfs+json"
JOB = "disposable-job-token"
TOKENS = {i: "gpsrc1_" + str(i) * 96 for i in range(1, 7)}
GIT_ENV = {"PATH": "/usr/bin", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}


class Gateway(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, data, status=200, media="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", media)
        self.send_header("Content-Length", str(len(data)))
        if status == 302:
            self.send_header("Location", self.server.origin + "/unexpected")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        fixture = self.server
        url = urlsplit(self.path)
        auth = self.headers.get_all("Authorization")
        fixture.calls.append((self.command, self.path, auth))
        data = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        for number, commit in fixture.pins.items():
            prefix = "/_actions/sources/"
            if self.path == f"{prefix}{number}/{commit}/grant":
                if auth != ["Bearer " + JOB] or self.command != "POST" or data:
                    return self.reply(b"bad grant request", 400)
                if number == fixture.denied:
                    return self.reply(b"private error " + JOB.encode(), 403)
                grant = dict(
                    token=TOKENS[number],
                    approval_id=100 + number,
                    source_repo=number,
                    source_commit=commit,
                )
                grant.update(fixture.override.get(number, {}))
                return self.reply(json.dumps(grant).encode())

            remote = f"{prefix}{100 + number}/snapshot.git"
            if not url.path.startswith(remote + "/"):
                continue
            if auth != ["Bearer " + TOKENS[number]]:
                return self.reply(b"bad snapshot request", 403)
            objects = remote + "/info/lfs/objects/"
            if self.path == objects + "batch":
                if (
                    self.headers.get("Accept") != MEDIA
                    or self.headers.get("Content-Type") != MEDIA
                    or json.loads(data)
                    != {
                        "operation": "download",
                        "transfers": ["basic"],
                        "objects": [{"oid": OID, "size": len(PAYLOAD)}],
                    }
                ):
                    return self.reply(b"bad batch request", 400)
                href = fixture.origin + objects + OID + fixture.suffix
                obj = dict(oid=OID, size=len(PAYLOAD), actions={"download": {"href": href}})
                return self.reply(
                    json.dumps(dict(transfer="basic", objects=[obj])).encode(), media=MEDIA
                )
            if self.path == objects + OID:
                return self.reply(fixture.payload, fixture.status, "application/octet-stream")
            if fixture.redirect_git:
                return self.reply(b"", 302)
            result = subprocess.run(
                ["git", "http-backend"],
                input=data,
                capture_output=True,
                timeout=10,
                check=True,
                env={
                    **GIT_ENV,
                    "GIT_HTTP_EXPORT_ALL": "1",
                    "GIT_PROJECT_ROOT": str(fixture.root),
                    "PATH_INFO": f"/{number}.git" + url.path[len(remote) :],
                    "QUERY_STRING": url.query,
                    "REQUEST_METHOD": self.command,
                    "CONTENT_TYPE": self.headers.get("Content-Type", ""),
                    "CONTENT_LENGTH": str(len(data)),
                    "HTTP_GIT_PROTOCOL": self.headers.get("Git-Protocol", ""),
                },
            )
            headers, body = result.stdout.split(b"\r\n\r\n", 1)
            media = headers.split(b"Content-Type: ")[1].split(b"\r\n")[0].decode()
            return self.reply(body, media=media)
        self.reply(b"unexpected", 404)

    do_POST = do_GET


class SourceCheckoutTests(SimpleTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        shutil.copytree(ACTION, self.workspace / "action")
        self.dest = self.workspace / "result"
        server = self.server = HTTPServer(("127.0.0.1", 0), Gateway)
        server.root = self.root
        server.origin = f"http://127.0.0.1:{server.server_port}"
        server.calls = []
        server.pins = {}
        server.override = {}
        server.denied = None
        server.redirect_git = False
        server.payload = PAYLOAD
        server.suffix = ""
        server.status = 200
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        self.names = ["org/root", "org/child", "other/leaf", "org/four", "org/five"]

    def repo(self, number, files, child=None, mode="100644", *, copies=1):
        directory = self.root / f"{number}.git"
        directory.mkdir(exist_ok=True)

        def git(*args, data=b""):
            return (
                subprocess.run(
                    ["git", *args],
                    cwd=directory,
                    input=data,
                    capture_output=True,
                    check=True,
                    timeout=10,
                    env=GIT_ENV,
                )
                .stdout.strip()
                .decode()
            )

        git("init", "--bare", "-b", "snapshot")
        entries = []
        blobs = {}
        for name, content in files.items():
            if content not in blobs:
                blobs[content] = git("hash-object", "-w", "--stdin", data=content)
            oid = blobs[content]
            entries.append(f"{mode} blob {oid}\t{name}\n")
        if child:
            links = ["dep"] + [f"copy{i}" for i in range(1, copies)]
            data = "".join(f"160000 commit {child}\t{name}\n" for name in links)
            subtree = git("mktree", data=data.encode())
            entries.append(f"040000 tree {subtree}\tlib\n")
        tree = git("mktree", data="".join(entries).encode())
        commit = git(
            "-c", "user.name=test", "-c", "user.email=a@b", "commit-tree", tree, "-m", "pin"
        )
        git("update-ref", "refs/heads/snapshot", commit)
        (directory / "shallow").write_text(commit + "\n")
        self.server.pins[number] = commit
        return commit

    def action(self, success=False, **inputs):
        sources = [dict(repository=name, id=i) for i, name in enumerate(self.names, 1)]
        self.server.calls.clear()
        result = subprocess.run(
            ["node", "action/main.cjs"],
            cwd=self.workspace,
            capture_output=True,
            timeout=20,
            env={
                "PATH": os.environ["PATH"],
                "GITHUB_WORKSPACE": str(self.workspace),
                "GITHUB_API_URL": self.server.origin + "/_actions/api/v3",
                "GITHUB_TOKEN": JOB,
                "INPUT_REPOSITORY": self.names[0],
                "INPUT_PATH": "result",
                "INPUT_COMMIT": self.server.pins[1],
                "INPUT_SOURCES": json.dumps(sources),
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "http.extraHeader",
                "GIT_CONFIG_VALUE_0": "Authorization: Bearer " + JOB,
                **inputs,
            },
        )
        output = result.stdout + result.stderr
        for secret in [JOB, *TOKENS.values(), "private error"]:
            self.assertNotIn(secret.encode(), output)
        self.assertEqual(result.returncode, 0 if success else 1, output)
        self.assertEqual(
            sorted(p.name for p in self.workspace.iterdir()),
            ["action", "result"] if success else ["action"],
        )

    def test_nested_credentials_and_hydration(self):
        leaf = self.repo(3, {"binary": POINTER}, mode="100755")
        child = self.repo(2, {".gitmodules": MODULE.replace(b"../child", b"/git/other/leaf")}, leaf)
        self.repo(1, {".gitmodules": MODULE, "raw": b"root\x00"}, child)
        self.action(True, INPUT_SUBMODULES="recursive", INPUT_LFS="true")
        self.assertEqual((self.dest / "raw").read_bytes(), b"root\x00")
        binary = self.dest / "lib/dep/lib/dep/binary"
        self.assertEqual(binary.read_bytes(), PAYLOAD)
        self.assertTrue(binary.stat().st_mode & 0o100)
        self.assertFalse(list(self.dest.rglob(".git")))
        self.assertEqual(self.server.calls[-1][2], ["Bearer " + TOKENS[3]])

    def test_repeated_pin_uses_a_fresh_request_and_counts_each_checkout(self):
        child = self.repo(2, {"raw": PAYLOAD})
        for count in (16, 2):
            declarations = MODULE + b"".join(
                MODULE.replace(b"dep", f"copy{i}".encode()) for i in range(1, count)
            )
            self.repo(1, {".gitmodules": declarations}, child, copies=count)
            self.action(count == 2, INPUT_SUBMODULES="recursive")
            requests = [url for _, url, _ in self.server.calls if url.endswith("/grant")]
            self.assertEqual(requests[1:], [f"/_actions/sources/2/{child}/grant"] * min(count, 15))
        for name in ("dep", "copy1"):
            self.assertEqual((self.dest / "lib" / name / "raw").read_bytes(), PAYLOAD)

    def test_disabled_preserves_pointer_and_skips_gitlink(self):
        self.repo(1, {"file": POINTER, ".gitmodules": MODULE}, "a" * 40)
        self.action(True)
        self.assertEqual((self.dest / "file").read_bytes(), POINTER)
        self.assertFalse((self.dest / "lib").exists())
        self.assertEqual(sum(url.endswith("/grant") for _, url, _ in self.server.calls), 1)

    def test_denied_child_and_invalid_grants_remove_partial_tree(self):
        child = self.repo(2, {"file": PAYLOAD})
        self.repo(1, {".gitmodules": MODULE}, child)
        self.server.denied = 2
        self.action(INPUT_SUBMODULES="recursive")
        self.assertEqual(
            self.server.calls[-1],
            (
                "POST",
                f"/_actions/sources/2/{child}/grant",
                ["Bearer " + JOB],
            ),
        )
        self.server.denied = None
        for invalid in (
            dict(source_repo=1),
            dict(source_commit="0" * 40),
            dict(approval_id=101),
            dict(token=TOKENS[1]),
            dict(token=JOB),
        ):
            self.server.override[2] = invalid
            self.action(INPUT_SUBMODULES="recursive")
            self.assertTrue(self.server.calls[-1][1].endswith("/grant"))

    def test_unsafe_or_unmapped_modules_never_request_child(self):
        for module in (
            MODULE + b"update = !touch unsafe\n",
            MODULE + MODULE,
            MODULE.replace(b"lib/dep", b"../dep"),
            MODULE.replace(b"lib/dep", b"other"),
            MODULE.replace(b"../child", b"https://other/child"),
            MODULE.replace(b"../child", b"//other/child"),
            MODULE.replace(b"../child", b"../root"),
            MODULE.replace(b"../child", b"../missing"),
            b"",
        ):
            with self.subTest(module=module):
                self.repo(1, {".gitmodules": module}, "b" * 40)
                self.action(INPUT_SUBMODULES="recursive")
                self.assertEqual(sum(url.endswith("/grant") for _, url, _ in self.server.calls), 1)

    def test_repeated_blobs_count_per_path_across_repositories(self):
        for count, size in ((4095, 0), (4094, 16400)):
            with self.subTest(count=count, size=size):
                child = self.repo(2, {str(i): b"x" * size for i in range(count)})
                self.repo(1, {".gitmodules": MODULE}, child)
                self.action(INPUT_SUBMODULES="recursive")
                self.assertTrue(
                    self.server.calls[-1][1].endswith("/102/snapshot.git/git-upload-pack")
                )

    def test_depth_limit_before_fifth_grant(self):
        pin = "1" * 40
        for number in range(4, 0, -1):
            url = ("/git/" + self.names[number]).encode()
            pin = self.repo(number, {".gitmodules": MODULE.replace(b"../child", url)}, pin)
        self.action(INPUT_SUBMODULES="recursive")
        self.assertEqual(sum(url.endswith("/grant") for _, url, _ in self.server.calls), 4)

    def test_lfs_refuses_corruption_redirects_and_wrong_href(self):
        self.repo(1, {"file": POINTER})
        for self.server.payload in (PAYLOAD[:-1], b"x" * len(PAYLOAD), PAYLOAD + b"!"):
            self.action(INPUT_LFS="true")
            self.assertTrue(self.server.calls[-1][1].endswith(OID))
        self.server.payload = PAYLOAD
        self.server.status = 302
        self.action(INPUT_LFS="true")
        self.assertTrue(self.server.calls[-1][1].endswith(OID))
        self.server.status = 200
        self.server.suffix = "?query"
        self.action(INPUT_LFS="true")
        self.assertTrue(self.server.calls[-1][1].endswith("/batch"))

    def test_malformed_and_oversized_lfs(self):
        for pointer in (
            POINTER[:-1],
            POINTER.split(b"\n", 1)[1],
            POINTER.replace(b"oid ", b"ext-0-test value\noid "),
            POINTER.split(b"size ")[0] + b"size 33554433\n",
        ):
            self.repo(1, {"file": pointer})
            self.action(INPUT_LFS="true")
            self.assertFalse(any("/lfs/" in url for _, url, _ in self.server.calls))

    def test_invalid_inputs_and_existing_target(self):
        self.repo(1, {})
        for kwargs in (
            dict(INPUT_PATH="../outside"),
            dict(INPUT_PATH="nested/name"),
            dict(INPUT_COMMIT="A" * 40),
            dict(GITHUB_API_URL="http://localhost:1234"),
            dict(INPUT_SOURCES='[{"repository":"org/root","id":1},{"repository":"org/c","id":1}]'),
            dict(
                INPUT_SOURCES='[{"repository":"org/root","id":1},{"repository":"org/root","id":2}]'
            ),
            dict(INPUT_PATH="action"),
        ):
            self.action(**kwargs)
            self.assertEqual(self.server.calls, [])
            self.assertTrue((self.workspace / "action/main.cjs").is_file())

    def test_git_redirect_symlink_and_wrong_head(self):
        self.repo(1, {"link": b"../outside"}, mode="120000")
        self.action()
        self.server.redirect_git = True
        self.action()
        self.assertEqual(len(self.server.calls), 2)
        self.server.redirect_git = False
        self.repo(1, {"file": b"other"})
        self.server.pins[1] = "3" * 40
        self.action()
