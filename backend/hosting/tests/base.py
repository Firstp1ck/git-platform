import io
import os
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.core.management import call_command
from django.test import Client, TestCase, override_settings


def issue(username):
    output = io.StringIO()
    call_command("issue_token", username, stdout=output)
    return output.getvalue().strip()


def client_for(username):
    return Client(
        enforce_csrf_checks=True,
        HTTP_AUTHORIZATION="Bearer " + issue(username),
        HTTP_HOST="127.0.0.1:8000",
    )


def git(directory, *args, env=None, success=True):
    result = subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.org",
            "-c",
            "credential.helper=",
            "-c",
            "core.hooksPath=/dev/null",
            *args,
        ],
        cwd=directory,
        check=False,
        env={
            "PATH": os.defpath,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "LC_ALL": "C",
            **(env or {}),
        },
        capture_output=True,
        timeout=20,
    )
    if success != (result.returncode == 0):
        raise AssertionError(result.stderr.decode(errors="replace"))
    return result.stdout.strip().decode()


class BackendCase(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(
            override_settings(
                DATA=self.root,
                WEB_ROOT=self.root / "dist",
                PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
            )
        )
        for name in ("lab", "alex"):
            with patch("sys.stdin", io.StringIO("local-test\n")):
                call_command("create_user", name, "--password-stdin")
        self.owner = client_for("lab")
        self.member = client_for("alex")
        self.repo = self.post(self.owner, "/api/v1/repos", name="relay").json()
        self.url = f"/api/v1/repos/{self.repo['id']}"
        self.bare = self.root / "repos" / f"{self.repo['id']}.git"

    def post(self, client, path, /, **fields):
        return client.post(path, data=fields, content_type="application/json")

    def error(self, response, status, code):
        self.assertEqual(response.status_code, status, response.content[:300])
        self.assertEqual(set(response.json()), {"code", "detail"})
        self.assertEqual(response.json()["code"], code)
        self.assertIn("no-store", response["Cache-Control"])
