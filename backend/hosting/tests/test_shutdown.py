import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path


class ShutdownTests(unittest.TestCase):
    def test_server_waits_for_spooled_git_operation(self):
        # Stand in for an in-flight receive-pack with a real Git process
        # that finishes updating its files after the server gets SIGTERM.
        script = """
import django, threading, time
django.setup()
from hosting.git import git
from hosting.management.commands import serve

def slow_request(*args, **kwargs):
    def worker():
        git("-c", "alias.finish=!touch started && sleep 1 && touch complete", "finish")
    threading.Thread(target=worker, daemon=True).start()
    time.sleep(10)

serve.serve = slow_request
serve.Command().handle(port=8000)
"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = dict(
                os.environ, GIT_PLATFORM_DATA=directory, DJANGO_SETTINGS_MODULE="hosting.settings"
            )
            with subprocess.Popen([sys.executable, "-c", script], env=env) as server:
                try:
                    deadline = time.monotonic() + 5
                    while not (root / "started").exists() and time.monotonic() < deadline:
                        self.assertIsNone(server.poll())
                        time.sleep(0.02)
                    self.assertTrue((root / "started").exists())
                    server.send_signal(signal.SIGTERM)
                    server.wait(timeout=5)
                    self.assertTrue((root / "complete").exists())
                    self.assertEqual(server.returncode, 0)
                finally:
                    if server.poll() is None:
                        server.kill()
                        server.wait(timeout=3)
