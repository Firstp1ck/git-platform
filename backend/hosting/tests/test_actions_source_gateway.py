"""Worker boundaries for credentials issued after a job starts."""

import base64
import json
import sys
import threading
from contextlib import closing
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from django.test import SimpleTestCase

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from workers.actions import actions_runtime, executor  # noqa: E402

TOKEN = "gpsrc1_" + "abcdef01" * 12
SOURCE = "/_actions/sources/42/"


class SourceGatewayTests(SimpleTestCase):
    def setUp(self):
        case = self
        self.requests = []
        self.status = 200
        self.payload = b"PACK\x00\xff"
        self.location = None
        self.length = None

        class Upstream(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                case.requests.append((self.command, self.path, self.headers, body))
                self.send_response(case.status)
                self.send_header("X-Content-SHA256", "a" * 64)
                if case.length is not None:
                    self.send_header("Content-Length", str(case.length))
                if case.location:
                    self.send_header("Location", case.location)
                self.end_headers()
                self.wfile.write(case.payload)

            do_POST = do_GET

        server = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.origin = f"http://127.0.0.1:{server.server_port}"
        self.gateway = actions_runtime.JobEgressGateway(self.origin)
        self.local = self.gateway.start()
        self.addCleanup(self.gateway.stop)

    def request(self, target, auth="Bearer " + TOKEN, body=None):
        with closing(HTTPConnection("127.0.0.1", self.gateway.port, timeout=5)) as client:
            headers = {"Authorization": auth, "Git-Protocol": "version=2"}
            client.request("GET" if body is None else "POST", target, body, headers)
            with client.getresponse() as response:
                return response.status, response.headers, response.read()

    def test_grant_archive_and_git_use_configured_origin(self):
        basic = "Basic " + base64.b64encode(f"git:{TOKEN}".encode()).decode()
        for route, auth, body, origin in (
            ("grant", "Bearer job", b"{}", ""),
            ("archive", "Bearer " + TOKEN, None, self.origin.replace("http:", "https:")),
            ("snapshot.git/info/refs?service=git-upload-pack", basic, None, self.local),
            ("snapshot.git/git-upload-pack", basic, b"0000\x00", self.origin),
        ):
            with self.subTest(route=route):
                path = SOURCE + route
                if route == "grant":
                    self.payload = json.dumps({"token": TOKEN}).encode()
                else:
                    self.payload = b"PACK\x00\xff"
                status, headers, data = self.request(origin + path, auth, body)
                self.assertEqual((status, data), (200, self.payload))
                method, received, sent, content = self.requests[-1]
                self.assertEqual((method, received, content), ("POST" if body else "GET", path, body or b""))
                self.assertEqual(sent["Authorization"], auth)
                self.assertEqual(sent["Git-Protocol"], "version=2")
                self.assertEqual(headers["X-Content-SHA256"], "a" * 64)

    def test_redirects_never_leave_the_first_request(self):
        self.payload = b"private redirect body"
        for status, path, destination in (
            (302, SOURCE + "grant", "/_actions/runtime/blob/signed"),
            (307, "/_actions/%73ources/42/archive", "/_actions/runtime/cache/signed"),
            (301, self.origin + "/_actions/sources%2F42/archive", "/other"),
            (304, SOURCE + "archive", "/other"),
            (399, SOURCE + "archive", "/other"),
        ):
            with self.subTest(status=status):
                self.requests.clear()
                self.status = status
                self.location = self.origin + destination
                code, headers, data = self.request(path, body=b"{}" if status == 302 else None)
                self.assertEqual(len(self.requests), 1)
                self.assertEqual(code, 502)
                self.assertNotIn("Location", headers)
                self.assertNotIn(self.payload, data)
                self.assertNotIn(destination.encode(), data)
                self.assertEqual(json.loads(data)["code"], "gateway_error")

    def test_ordinary_transfer_redirect_still_reaches_client(self):
        self.status = 302
        self.location = self.origin + "/_actions/runtime/blob/signed"
        status, headers, _ = self.request("/_actions/runtime/download", "Bearer job")
        self.assertEqual(status, 302)
        self.assertEqual(headers["Location"], self.local + "/_actions/runtime/blob/signed")

    def test_truncated_reply_is_a_generic_failure(self):
        self.length = len(self.payload) + 1
        code, _, data = self.request(SOURCE + "archive")
        self.assertEqual(code, 502)
        self.assertNotIn(self.payload, data)
        self.assertEqual(json.loads(data)["code"], "gateway_error")

    def test_bound_applies_to_success_and_error_without_content_length(self):
        self.assertEqual(actions_runtime.MAX_SOURCE_REPLY_BYTES, 64 * 1024 * 1024)
        with patch.object(actions_runtime, "MAX_SOURCE_REPLY_BYTES", 8):
            for self.status in (200, 403):
                self.payload = b"12345678"
                code, _, data = self.request(SOURCE + "archive")
                self.assertEqual((code, data), (self.status, self.payload))
                self.payload += b"9"
                code, _, data = self.request(SOURCE + "archive")
                self.assertEqual(code, 502)
                self.assertNotIn(self.payload, data)


class SourceMaskTests(SimpleTestCase):
    def test_log_and_annotation_text(self):
        proc = actions_runtime.WorkflowCommandProcessor(masks={"existing"})
        raw = f"existing a{TOKEN}b\n::warning file={TOKEN},title=x{TOKEN}y::msg{TOKEN}!"
        log = executor.process_log_and_commands(raw, set(), processor=proc)
        self.assertIn("*** a***b", log)
        self.assertNotIn(TOKEN, log)
        annotation = proc.annotations[0]
        self.assertEqual(annotation["file"], "***")
        self.assertEqual(annotation["title"], "x***y")
        self.assertEqual(annotation["message"], "msg***!")

    def test_explicit_masks_containing_a_grant_still_cover_the_whole_value(self):
        secret = "private-" + TOKEN
        proc = actions_runtime.WorkflowCommandProcessor(masks={secret})
        self.assertEqual(proc.mask_text(secret + " " + TOKEN), "*** ***")

    def test_explicit_masks_overlapping_a_grant_are_redacted_together(self):
        proc = actions_runtime.WorkflowCommandProcessor(masks={"private-gpsrc1_", TOKEN[-7:] + "-hidden"})
        self.assertEqual(proc.mask_text("a private-" + TOKEN + "-hidden b"), "a *** b")

    def test_matcher_owner_is_masked_in_serialized_observations(self):
        matcher = {"owner": "lint-" + TOKEN, "pattern": [{"regexp": "^issue (.*)$", "message": 1}]}
        proc = actions_runtime.WorkflowCommandProcessor(
            file_reader=lambda _: json.dumps({"problemMatcher": [matcher]})
        )
        proc.process_output("::add-matcher::lint.json\nissue warning")
        observed = executor.observed_step_outputs({}, set(), proc.annotations)
        annotation, = observed["_annotations"]
        self.assertEqual(annotation["message"], "warning")
        self.assertNotIn(TOKEN, json.dumps(observed))
        self.assertEqual(annotation["matcher"], "lint-***")

    def test_outputs_and_urls_keep_only_unrelated_values(self):
        safe = {"short": TOKEN[:-1], "upper": "gpsrc1_" + "A" * 96, "plain": "ok"}
        values = {**safe, TOKEN: "key", "private": "x" + TOKEN + "y"}
        ctx = {"failed": False, "cancelled": False, "steps": {"s": {"outputs": values}}}
        ref = "${{ steps.s.outputs.private }}"
        self.assertEqual(executor.observed_step_outputs(values, set()), safe)
        self.assertEqual(executor.interpolate_template(ref, ctx), "x" + TOKEN + "y")
        self.assertEqual(executor.evaluate_job_outputs({**values, "alias": ref}, ctx, set()), safe)
        self.assertIsNone(executor.evaluate_environment_url("https://x.test/" + ref, ctx, set()))
        proc = actions_runtime.WorkflowCommandProcessor()
        for value in safe.values():
            self.assertEqual(proc.mask_text(value), value)
            url = "https://x.test/" + value
            self.assertEqual(executor.evaluate_environment_url(url, ctx, set()), url)
