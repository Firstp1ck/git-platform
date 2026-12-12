import base64
from unittest.mock import patch

from django.core.management import CommandError, call_command
from django.test import Client

from hosting.errors import JSON_LIMIT, Limit, Unavailable
from hosting.git import git as server_git
from hosting.models import Repository, Token

from .base import BackendCase, client_for, git, issue


class AccessTests(BackendCase):
    def test_browser_session(self):
        browser = Client(enforce_csrf_checks=True, HTTP_HOST="127.0.0.1:8000")
        initial = browser.get("/api/v1/session")
        self.assertIsNone(initial.json()["user"])
        self.assertIn("no-store", initial["Cache-Control"])
        self.error(browser.get(self.url), 401, "auth_required")
        credentials = {"username": "lab", "password": "local-test"}
        self.error(self.post(browser, "/api/v1/login", **credentials), 403, "csrf_failed")
        browser.defaults["HTTP_X_CSRFTOKEN"] = initial.json()["csrf"]
        self.error(
            self.post(browser, "/api/v1/login", username="lab", password="wrong"),
            401,
            "invalid_credentials",
        )
        logged = self.post(browser, "/api/v1/login", **credentials).json()
        self.assertEqual(logged["user"], "lab")
        self.assertEqual(browser.get(self.url).json(), self.repo)
        self.error(self.post(browser, "/api/v1/repos", name="extra"), 403, "csrf_failed")
        browser.defaults["HTTP_X_CSRFTOKEN"] = logged["csrf"]
        self.assertEqual(self.post(browser, "/api/v1/repos", name="extra").json()["owner"], "lab")
        self.error(
            browser.get(self.url, HTTP_AUTHORIZATION="Bearer invalid"), 401, "invalid_credentials"
        )
        self.assertIsNone(self.post(browser, "/api/v1/logout").json()["user"])
        self.error(browser.get(self.url), 401, "auth_required")

    def test_host_origin_and_route_boundaries(self):
        self.error(self.owner.get(self.url, HTTP_HOST="bad.example"), 400, "invalid_input")
        self.error(
            self.owner.get(self.url, HTTP_ORIGIN="http://localhost:9999"), 403, "csrf_failed"
        )
        dist = self.root / "dist"
        (dist / "assets").mkdir(parents=True)
        (dist / "index.html").write_bytes(b"app")
        (dist / "assets" / "build.js").write_bytes(b"bundle")
        (dist / "assets" / "outside").symlink_to(dist / "index.html")
        for route, expected in [
            ("/", b"app"),
            ("/repos/1/pulls/12", b"app"),
            ("/assets/build.js", b"bundle"),
        ]:
            response = self.client.get(route)
            self.assertEqual(b"".join(response.streaming_content), expected)
            self.assertIn("no-store", response["Cache-Control"])
        for route in (
            "/assets/../index.html",
            "/assets/outside",
            "/api",
            "/api/v1/repos/",
            "/git/lab/relay.git/HEAD",
            "/assets/missing",
        ):
            self.error(self.client.get(route), 404, "not_found")

    def test_repo_reservation_survives_failure(self):
        self.assertEqual(
            self.repo,
            {
                "id": 1,
                "name": "relay",
                "owner": "lab",
                "role": "owner",
                "visibility": "private",
                "can_collaborate": True,
                "can_push": True,
                "can_administer": True,
                "can_request_access": False,
                "clone_url": "http://127.0.0.1:8000/git/lab/relay.git",
            },
        )
        self.assertEqual(git(self.bare, "symbolic-ref", "HEAD"), "refs/heads/main")
        self.error(self.post(self.owner, "/api/v1/repos", name="relay"), 409, "repo_exists")
        with patch("hosting.api.initialize", side_effect=Unavailable("init")):
            self.error(
                self.post(self.owner, "/api/v1/repos", name="second"), 503, "service_unavailable"
            )
        pending = Repository.objects.get(name="second")
        self.assertEqual(self.owner.get("/api/v1/repos").json(), {"items": [self.repo]})
        self.error(self.owner.get(f"/api/v1/repos/{pending.pk}"), 404, "repository_not_found")
        other = self.post(self.member, "/api/v1/repos", name="second").json()
        self.assertNotEqual(other["id"], pending.pk)
        path = self.bare.parent / f"{pending.pk}.git"
        git(self.root, "init", "--bare", "--initial-branch=main", str(path))
        (path / "marker").touch()
        self.assertEqual(
            self.post(self.owner, "/api/v1/repos", name="second").json()["id"], pending.pk
        )
        self.assertTrue((path / "marker").exists())

    def test_validation(self):
        for value in ("", ".git", "test/A", "Upper", "x" * 65, [], "x\0y", "\ud800"):
            self.error(self.post(self.owner, "/api/v1/repos", name=value), 400, "invalid_input")
        self.error(
            self.owner.post(
                "/api/v1/repos", b"a" * (JSON_LIMIT + 1), content_type="application/json"
            ),
            413,
            "limit_exceeded",
        )
        self.error(
            self.owner.post("/api/v1/repos", "{", content_type="application/json"),
            400,
            "invalid_input",
        )
        self.error(
            self.post(self.owner, "/api/v1/repos", name="valid", owner="alex"), 400, "invalid_input"
        )
        with self.assertRaises(CommandError):
            call_command("create_user", "Wrong", "--password-stdin")

    def test_grants_and_token_revocation(self):
        self.error(self.member.get(self.url + "/tree"), 404, "repository_not_found")
        self.assertEqual(self.member.get("/api/v1/repos").json(), {"items": []})
        with self.assertRaises(CommandError):
            call_command("grant", "lab/relay", "lab", "reader")
        call_command("grant", "lab/relay", "alex", "reader")
        self.assertEqual(self.member.get(self.url).json()["role"], "reader")
        self.error(self.post(self.member, self.url + "/pulls"), 403, "forbidden")
        call_command("grant", "lab/relay", "alex", "writer")
        self.assertEqual(self.member.get(self.url).json()["role"], "writer")
        another = client_for("alex")
        token = issue("alex")
        self.assertRegex(token, r"^[A-Za-z0-9_-]{43}$")
        self.assertFalse(Token.objects.filter(digest=token).exists())
        call_command("revoke_token", "alex")
        for client in (self.member, another):
            self.error(client.get(self.url), 401, "invalid_credentials")
        self.assertEqual(self.owner.get(self.url).json(), self.repo)

    def test_git_methods_and_access(self):
        root = "/git/lab/relay.git/"
        read = root + "info/refs?service=git-upload-pack"
        challenge = self.client.get(read)
        self.error(challenge, 401, "auth_required")
        self.assertIn("Basic", challenge["WWW-Authenticate"])
        token = issue("alex")

        def basic(user):
            return "Basic " + base64.b64encode(f"{user}:{token}".encode()).decode()

        self.error(
            self.client.get(read, HTTP_AUTHORIZATION=basic("lab")), 401, "invalid_credentials"
        )
        git_client = Client(HTTP_AUTHORIZATION=basic("alex"))
        self.error(git_client.get(read), 404, "repository_not_found")
        call_command("grant", "lab/relay", "alex", "reader")
        self.assertEqual(git_client.get(read).status_code, 200)
        self.error(git_client.get(root + "info/refs?service=git-receive-pack"), 403, "forbidden")
        self.error(
            git_client.post(
                root + "git-receive-pack",
                b"x",
                content_type="application/x-git-receive-pack-request",
            ),
            403,
            "forbidden",
        )
        for path in (
            "info/refs",
            "info/refs?service=git-upload-pack&service=git-receive-pack",
            "git-upload-pack",
            "git-receive-pack",
            "HEAD",
        ):
            self.error(git_client.get(root + path), 404, "not_found")
        call_command("revoke", "lab/relay", "alex")
        self.error(
            git_client.post(
                root + "git-upload-pack", b"x", content_type="application/x-git-upload-pack-request"
            ),
            404,
            "repository_not_found",
        )
        call_command("revoke_token", "alex")
        self.error(git_client.get(read), 401, "invalid_credentials")

    def test_missing_git_storage_does_not_look_empty(self):
        self.assertEqual(self.owner.get(self.url + "/branches").json(), {"items": []})
        self.bare.rename(self.root / "unavailable")
        self.error(self.owner.get(self.url + "/branches"), 503, "service_unavailable")

    def test_git_rejects_encoded_routes(self):
        token = issue("lab")
        basic = "Basic " + base64.b64encode(f"lab:{token}".encode()).decode()
        url = "/git/lab/relay.git/info/refs?service=git-upload-pack"
        self.error(
            self.client.get(url, HTTP_AUTHORIZATION=basic, REQUEST_URI=url.replace("lab", "%6cab")),
            404,
            "not_found",
        )

    def test_git_deadline_and_output_limit(self):
        with self.assertRaises(Limit):
            server_git("version", limit=1)
        with self.assertRaises(Unavailable):
            server_git("version", timeout=0)
        self.assertTrue(server_git("version").startswith(b"git version "))
