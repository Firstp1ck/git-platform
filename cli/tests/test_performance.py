import http.server
import json
import subprocess
import sys
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CLI_DIR = ROOT / "cli"
CLI = CLI_DIR / "gp.py"


class KeepAliveHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    connections_seen = set()
    fail_once_on_second = False
    request_count = 0

    def log_message(self, format, *args):
        pass

    def do_GET(self):
        type(self).request_count += 1
        type(self).connections_seen.add(self.client_address)
        if type(self).fail_once_on_second and type(self).request_count == 2:
            type(self).fail_once_on_second = False
            self.close_connection = True
            self.connection.close()
            return
        body = json.dumps({"ok": True, "n": type(self).request_count}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        if self.path == "/api/v1/last":
            self.close_connection = True

    def do_POST(self):
        type(self).connections_seen.add(self.client_address)
        length = int(self.headers.get("Content-Length", 0))
        _ = self.rfile.read(length)
        type(self).request_count += 1
        if type(self).fail_once_on_second and type(self).request_count == 2:
            type(self).fail_once_on_second = False
            self.close_connection = True
            self.connection.close()
            return
        body = json.dumps({"ok": True}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class CliPerformanceInvariantTests(unittest.TestCase):
    def test_lazy_parser_top_level_help_and_unknown_command(self):
        help_run = subprocess.run(
            [sys.executable, str(CLI), "--help"], capture_output=True, text=True, check=True
        )
        for token in ("library", "feed", "recent", "code-search", "hook", "contribution", "advice"):
            self.assertIn(token, help_run.stdout)
        bad_run = subprocess.run(
            [sys.executable, str(CLI), "not-a-command"], capture_output=True, text=True
        )
        self.assertEqual(bad_run.returncode, 2)
        self.assertIn("invalid choice", bad_run.stderr)
        sub_help = subprocess.run(
            [sys.executable, str(CLI), "library", "--help"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("repos", sub_help.stdout)
        self.assertIn("stars", sub_help.stdout)

    def test_option_separator_still_selects_the_full_command(self):
        result = subprocess.run(
            [sys.executable, str(CLI), "--", "repo", "list", "--help"],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        self.assertIn("gp repo list", result.stdout)

    def test_client_keep_alive_reuse_and_safe_get_reconnect_only(self):
        sys.path.insert(0, str(CLI_DIR))
        try:
            import gp_http

            KeepAliveHandler.connections_seen = set()
            KeepAliveHandler.request_count = 0
            KeepAliveHandler.fail_once_on_second = False
            srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), KeepAliveHandler)
            port = srv.server_address[1]
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            try:
                client = gp_http.Client(f"http://127.0.0.1:{port}", "A" * 43)
                try:
                    r1 = client.api("/one")
                    r2 = client.api("/two")
                    r3 = client.api("/three")
                    self.assertEqual([r1["n"], r2["n"], r3["n"]], [1, 2, 3])
                    self.assertEqual(len(KeepAliveHandler.connections_seen), 1)
                finally:
                    client.close()
                self.assertIsNone(client._conn)

                # GET recovers transparently from a stale keep-alive disconnect
                KeepAliveHandler.request_count = 0
                KeepAliveHandler.fail_once_on_second = True
                client2 = gp_http.Client(f"http://127.0.0.1:{port}", "A" * 43)
                try:
                    self.assertEqual(client2.api("/a")["n"], 1)
                    self.assertEqual(client2.api("/b")["n"], 3)
                finally:
                    client2.close()

                # The server may retire a pooled connection without warning after a GET.
                KeepAliveHandler.connections_seen.clear()
                KeepAliveHandler.request_count = 0
                writer = gp_http.Client(f"http://127.0.0.1:{port}", "A" * 43)
                try:
                    self.assertEqual(writer.api("/last")["n"], 1)
                    self.assertEqual(writer.api("/submit", b'{"x":"1"}'), {"ok": True})
                    self.assertEqual(KeepAliveHandler.request_count, 2)
                    self.assertEqual(len(KeepAliveHandler.connections_seen), 2)
                finally:
                    writer.close()

                # POST must never silently auto-retry on disconnect
                KeepAliveHandler.request_count = 0
                KeepAliveHandler.fail_once_on_second = True
                client3 = gp_http.Client(f"http://127.0.0.1:{port}", "A" * 43)
                try:
                    self.assertEqual(client3.api("/a")["n"], 1)
                    with self.assertRaises(gp_http.Failure) as ctx:
                        client3.api("/submit", b'{"x":"1"}')
                    self.assertEqual(ctx.exception.code, "transport_error")
                    self.assertEqual(KeepAliveHandler.request_count, 2)
                finally:
                    client3.close()
            finally:
                srv.shutdown()
                srv.server_close()
        finally:
            if str(CLI_DIR) in sys.path:
                sys.path.remove(str(CLI_DIR))
