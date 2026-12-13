import os
import runpy
from pathlib import Path
from unittest.mock import patch

from django.test import Client, override_settings

from hosting.origin import normalize

from .base import BackendCase
from .test_accounts import LOGIN, PASSWORD, SESSION


class OriginTests(BackendCase):
    def configure(self, origin):
        with patch.dict(
            os.environ,
            GIT_PLATFORM_HTTPS_ORIGIN=origin,
            GIT_PLATFORM_DATA=str(self.root / "origin-settings"),
        ):
            settings = runpy.run_path(
                str(Path(__file__).resolve().parents[1] / "settings.py"),
                run_name="hosting.test_settings",
            )
        return override_settings(
            **{
                name: settings[name]
                for name in (
                    "HTTPS_ORIGIN",
                    "ALLOWED_HOSTS",
                    "SESSION_COOKIE_SECURE",
                    "CSRF_COOKIE_SECURE",
                )
            }
        )

    def test_origin_grammar(self):
        longest = ".".join(["a" * 63] * 3 + ["z" * 61])
        self.assertEqual(
            normalize("https://" + longest + ":65535"), "https://" + longest + ":65535"
        )
        self.assertEqual(normalize("https://LOCALHOST:443"), "https://localhost")
        self.assertEqual(normalize("https://A-1.org:1"), "https://a-1.org:1")
        for value in (
            "",
            "https://",
            "http://lab",
            "https://lab/",
            "https://a@lab",
            "https://lab#",
            "https://lab?",
            "https://lab:",
            "https://lab:0",
            "https://lab:0443",
            "https://lab:65536",
            "https://lab:443 ",
            " https://lab",
            "https://lab\n",
            "https://-lab",
            "https://lab-",
            "https://ex..com",
            "https://lab.",
            "https://127.0.0.1",
            "https://127.1",
            "https://123",
            "https://[::1]",
            "https://é.com",
            "https://bad_name",
            "https://" + "a" * 64,
            "https://" + longest + "a",
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                normalize(value)
        with self.assertRaisesRegex(RuntimeError, "GIT_PLATFORM_HTTPS_ORIGIN"):
            self.configure("http://localhost")

    def test_default_tls_port_and_origin_normalization(self):
        with self.configure("https://Git.Example:443"):
            for host, origin in (
                ("git.example", "https://git.example:443"),
                ("Git.Example:443", "https://GIT.EXAMPLE"),
            ):
                client = Client(
                    enforce_csrf_checks=True,
                    HTTP_HOST=host,
                    HTTP_ORIGIN=origin,
                    HTTP_X_FORWARDED_PROTO="http",
                    HTTP_X_FORWARDED_HOST="wrong.example",
                )
                initial = client.get(SESSION)
                self.assertTrue(initial.cookies["csrftoken"]["secure"])
                client.defaults["HTTP_X_CSRFTOKEN"] = initial.json()["csrf"]
                logged = self.post(client, LOGIN, username="lab", password=PASSWORD)
                self.assertEqual(logged.status_code, 200)
                self.assertTrue(logged.cookies["sessionid"]["secure"])
                self.assertEqual(
                    client.get(self.url).json()["clone_url"],
                    "https://git.example/git/lab/relay.git",
                )
            for host in (
                "git.example:8443",
                "git.example:0443",
                "git.example.",
                "localhost",
                "127.0.0.1",
                "other",
                "",
            ):
                self.error(
                    self.owner.get(self.url, HTTP_HOST=host, HTTP_X_FORWARDED_HOST="git.example"),
                    400,
                    "invalid_input",
                )

    def test_referer_fallback_checks_the_same_https_authority(self):
        with self.configure("https://git.example"):
            client = Client(enforce_csrf_checks=True, HTTP_HOST="git.example:443")
            csrf = client.get(SESSION).json()["csrf"]
            client.defaults["HTTP_REFERER"] = "https://git.example:443/login"
            self.error(
                self.post(client, LOGIN, username="lab", password=PASSWORD), 403, "csrf_failed"
            )
            client.defaults["HTTP_X_CSRFTOKEN"] = csrf
            for source in (
                "https://git.example:8443",
                "http://git.example",
                "https://git.example:443.other",
            ):
                client.defaults["HTTP_REFERER"] = source + "/login"
                self.error(
                    self.post(client, LOGIN, username="lab", password=PASSWORD), 403, "csrf_failed"
                )
            for referer in (
                "https://git.example:443/login",
                "https://Git.Example:443/login",
                "https://git.example:443?view=home",
            ):
                with self.subTest(referer=referer):
                    client = Client(
                        enforce_csrf_checks=True, HTTP_HOST="git.example:443", HTTP_REFERER=referer
                    )
                    client.defaults["HTTP_X_CSRFTOKEN"] = client.get(SESSION).json()["csrf"]
                    self.assertEqual(
                        self.post(client, LOGIN, username="lab", password=PASSWORD).status_code, 200
                    )

    def test_nondefault_tls_port_and_csrf(self):
        with self.configure("https://localhost:8443"):
            host = "localhost:8443"
            for bad in ("localhost", "localhost:443", "localhost:8000"):
                self.error(self.owner.get(self.url, HTTP_HOST=bad), 400, "invalid_input")
            client = Client(enforce_csrf_checks=True, HTTP_HOST=host)
            client.defaults["HTTP_X_CSRFTOKEN"] = client.get(SESSION).json()["csrf"]
            for origin in (
                None,
                "http://localhost:8443",
                "https://localhost",
                "https://localhost:8443/",
            ):
                if origin:
                    client.defaults["HTTP_ORIGIN"] = origin
                self.error(
                    self.post(client, LOGIN, username="lab", password=PASSWORD), 403, "csrf_failed"
                )
            client.defaults["HTTP_ORIGIN"] = "https://localhost:8443"
            self.assertEqual(
                self.post(client, LOGIN, username="lab", password=PASSWORD).status_code, 200
            )
            self.assertEqual(
                client.get(self.url).json()["clone_url"], "https://localhost:8443/git/lab/relay.git"
            )

    def test_loopback_ignores_forwarding_headers(self):
        self.assertEqual(
            self.owner.get(
                self.url, HTTP_X_FORWARDED_PROTO="https", HTTP_X_FORWARDED_HOST="other"
            ).json(),
            self.repo,
        )
