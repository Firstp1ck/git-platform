"""Exercise mirror receipts and owner review against the shared loopback API."""

import json
import subprocess
import sys
import tempfile
import uuid

from test_gp import CLI, FIXTURES, TOKEN, LoopbackCase

DATA = json.loads((FIXTURES / "mirrors.json").read_bytes())
USER = dict(user="alice", scope="account", repo_id=None)
LIST = DATA["list"]
ROW = LIST["items"][0]
REMOTE = LIST["remotes"][0]
ROOT = "/api/v1/repos/1/mirrors"
IDENTITY = "/api/v1/account/identity"
BINDING = [
    "--repository",
    "alice/relay",
    "--mode",
    "private",
    "--mode-version",
    "1",
    "--visibility-version",
    "0",
]
OPERATOR = ["--url", REMOTE["url"], "--remote", "archive", "--revision", "a" * 64]
ADD = [
    "add",
    "1",
    "push",
    *BINDING,
    *OPERATOR,
    "--branches",
    "main,release",
    "--interval",
    "3600",
    "--on-push",
    "--exact",
    "--new-destination",
    "--confirm-preview",
]
CUSTOM = [
    "add",
    "1",
    "pull",
    *BINDING,
    "--url",
    DATA["custom"]["url"],
    "--all-branches",
    "--tags",
    "--confirm-preview",
]
RECONNECT = ["reconnect", "1", "7", "--version", "6", "--url", REMOTE["url"], "--confirm-preview"]
APPROVE = ["approve", "1", "7", "--version", "3", "--digest", "b" * 64, "--confirm-exact"]
AUTH = ["--username", "a+b@example.org", "--token-stdin"]
SECRET = "synthetic_remote_secret"


def replace(args, option, value):
    changed = args.copy()
    changed[args.index(option) + 1] = value
    return changed


class MirrorTests(LoopbackCase):
    def mirror(self, args, reply=None, **kwargs):
        result = self.invoke(["mirror", *args], reply, preview=USER, calls=2, **kwargs)
        self.assertEqual(self.server.calls[0][:3], ("GET", IDENTITY, {}))
        for _, _, _, headers, _ in self.server.calls:
            self.assertEqual(headers["Authorization"], "Bearer " + TOKEN)
        self.assertNotIn(SECRET, result.stdout + result.stderr)
        return result

    def test_owner_review_includes_reusable_flags_scope_warnings_and_change_ids(self):
        result = self.mirror(["list", "1"], LIST)
        method, path, query, _, body = self.server.calls[-1]
        self.assertEqual((method, path, query, body), ("GET", ROOT, {}, None))
        for label in (
            " ".join(BINDING),
            "--remote archive",
            "--url " + ROW["url"],
            "--revision " + "a" * 64,
            "7 --version 3",
            "--digest " + "b" * 64,
            "--confirm-exact",
            "refs/heads/release",
            "2" * 40,
            "2 of 2",
            "main,release",
            "3600",
            "on push",
            "tags none",
            "push",
            "exact",
            "review",
            ROW["checked_at"],
        ):
            self.assertIn(label, result.stdout)
        result = self.mirror(["list", "1"], LIST, machine=True)
        self.assertEqual(json.loads(result.stdout), LIST)
        warning = json.loads(result.stderr)["warning"]
        for label in (
            "history",
            "automatic",
            "delete",
            "rewrite",
            "default branch",
            "every branch",
        ):
            self.assertIn(label, warning)
        empty = dict(LIST, items=[], remotes=[], configuration="absent")
        self.assertIn("No mirrors", self.mirror(["list", "1"], empty).stdout)
        for names, flag in ((["all"], "--branches=all"), ([], "--all-branches")):
            row = dict(ROW, remote="", branches=names, total=0, changes=[])
            result = self.mirror(["list", "1"], dict(empty, items=[row]))
            self.assertIn(flag, result.stdout)
            self.assertIn("--url " + ROW["url"], result.stdout)

    def test_all_commands_replay_original_review_after_lost_acknowledgment(self):
        for args, suffix, key, receipt in (
            (ADD, "", "create", "created"),
            (CUSTOM, "", "custom", "created"),
            (APPROVE, "/7/approve", "approve", "ok"),
            ([*RECONNECT, "--revision", "c" * 64], "/7/reconnect", "reconnect", "ok"),
            *[
                ([name, "1", "7", "--version", "4"], "/7/" + name, "control", "ok")
                for name in ("preview", "sync", "pause", "remove")
            ],
        ):
            with self.subTest(args=args):
                lost = self.mirror(args, status=None, machine=True, exit_code=3)
                notice, error = map(json.loads, lost.stderr.splitlines())
                original = notice["request_id"]
                self.assertEqual(uuid.UUID(original).version, 4)
                self.assertIn("--request-id " + original, error["detail"])
                self.assertTrue(notice["warning"])
                if key in ("create", "custom", "reconnect") or args[0] == "preview":
                    self.assertIn("credential", notice["warning"])
                fields = self.server.calls[-1][-1]
                self.assertEqual(fields, dict(DATA[key], request_id=original))
                result = self.mirror([*args, "--request-id", original], DATA[receipt])
                self.assertIn("gp mirror list 1", result.stdout)
                self.assertEqual(self.server.calls[-1][-1], fields)
                machine = self.mirror(
                    [*args, "--request-id", DATA[key]["request_id"]], DATA[receipt], machine=True
                )
                self.assertEqual(json.loads(machine.stdout), DATA[receipt])
                method, path, query, headers, body = self.server.calls[-1]
                self.assertEqual(
                    (method, path, query, body), ("POST", ROOT + suffix, {}, DATA[key])
                )
                self.assertEqual(headers["Content-Type"], "application/json")

    def test_both_policies_and_connections_in_either_direction(self):
        push = replace(CUSTOM[:-2], "--mode", "hybrid")
        push[2] = "push"
        result = self.mirror([*push, "--confirm-preview"], DATA["created"])
        self.assertIn("published review branches", result.stderr)
        self.assertEqual(self.server.calls[-1][-1]["tags"], "no")
        pull = ADD.copy()
        pull[2] = "pull"
        pull.remove("--on-push")
        result = self.mirror(pull, DATA["created"])
        self.assertIn("new, empty dedicated", result.stderr)
        self.assertEqual(self.server.calls[-1][-1]["confirm"], "new")
        result = self.mirror([*APPROVE[:-1], "--confirm-sync"], DATA["ok"])
        self.assertIn("Preserve", result.stderr)
        self.assertEqual(self.server.calls[-1][-1]["confirm"], "sync")
        for args, receipt in ((CUSTOM, "created"), (RECONNECT, "ok")):
            for token in (SECRET, "x" * 4096):
                request = [*args, *AUTH, "--request-id", DATA["custom"]["request_id"]]
                result = self.mirror(request, DATA[receipt], stdin=token + "\r\n", machine=True)
                self.assertNotIn(token, result.stdout + result.stderr)
                fields = self.server.calls[-1][-1]
                self.assertEqual(fields["token"], token)
                self.assertEqual(fields["username"], AUTH[1])
                self.assertEqual(fields["revision"], "")
                self.assertEqual(fields["confirm"], "preview")
                self.mirror(request, DATA[receipt], stdin=token)
                self.assertEqual(self.server.calls[-1][-1], fields)

    def test_invalid_arguments_fail_locally_without_echoing_input(self):
        for args in (
            ADD[:-1],
            ADD[:-2] + ["--confirm-preview"],
            [*CUSTOM, "--new-destination"],
            [*CUSTOM, "--exact"],
            [*CUSTOM, "--on-push"],
            replace(CUSTOM, "--mode", "hybrid"),
            [*CUSTOM, "--branches", "main"],
            replace(ADD, "--branches", "*"),
            replace(ADD, "--branches", "main,main"),
            replace(ADD, "--branches", "a,"),
            replace(ADD, "--branches", "a,ref name"),
            replace(ADD, "--branches", "a,ref..name"),
            replace(ADD, "--branches", "é" * 128),
            replace(ADD, "--branches", ",".join(str(i) for i in range(33))),
            replace(ADD, "--mode-version", "0"),
            replace(ADD, "--visibility-version", "01"),
            replace(ADD, "--revision", "A" * 64),
            replace(ADD, "--interval", "60"),
            [*CUSTOM, "--remote", "archive"],
            [*CUSTOM, "--revision", "a" * 64],
            [*CUSTOM, "--token-stdin"],
            [*CUSTOM, "--username", "a"],
            [*ADD, *AUTH],
            [*RECONNECT, "--revision", "c" * 64, *AUTH],
            [*RECONNECT, "--revision", ""],
            [*RECONNECT, "--username", "bad:name", "--token-stdin"],
            [*CUSTOM, "--token", SECRET],
            [*CUSTOM, "--token-stdin=" + SECRET],
            [*ADD, "--url", "https://example.org/b"],
            APPROVE[:-1],
            [*APPROVE, "--confirm-sync"],
            replace(APPROVE, "--digest", "b" * 63),
            replace(APPROVE, "--version", "04"),
            ["pause", "1", "7"],
            ["sync", "1", "7", "--version", "0"],
            ["list", str(2**53)],
            [*ADD, "--request-id", DATA["create"]["request_id"].upper()],
        ):
            with self.subTest(args=args):
                result = self.invoke(["mirror", *args], stdin=SECRET, exit_code=2)
                self.assertNotIn(SECRET, result.stderr)

    def test_reserved_urls_are_refused_before_reading_stdin_or_contacting_host(self):
        urls = [
            "https://other.example.org" + prefix + "/git/spaces/17/" + "a" * 32 + extension
            for prefix in ("", "/prefix")
            for extension in (".git", "")
        ]
        for url in urls:
            for args in (CUSTOM, [*CUSTOM[:2], "push", *CUSTOM[3:]], RECONNECT):
                with self.subTest(url=url, command=args[:3]), tempfile.TemporaryFile() as source:
                    source.write(SECRET.encode())
                    source.seek(0)
                    self.server.calls = []
                    result = subprocess.run(
                        [sys.executable, "-B", CLI, "mirror", *replace(args, "--url", url), *AUTH],
                        env={**self.environment, "GIT_PLATFORM_TOKEN": TOKEN},
                        stdin=source,
                        capture_output=True,
                        timeout=6,
                    )
                    self.assertEqual(result.returncode, 2)
                    self.assertIn(b"Private space", result.stderr)
                    self.assertEqual(source.tell(), 0)
                    self.assertEqual(self.server.calls, [])
            self.invoke(["mirror", *replace(ADD, "--url", url)], exit_code=2)
        for url in (
            "http://example.org/repo",
            "https://127.0.0.1/repo",
            "https://localhost/r",
            "https://ex.org:443/r",
            "https://EX.org/r",
            "https://ex.org/r/",
            "https://ex.org//r",
            "https://ex.org/a/../r",
            "https://ex.org/r?token=" + SECRET,
            f"https://name:{SECRET}@ex.org/r",
            "https://ex.org/%2Frepo",
        ):
            result = self.invoke(["mirror", *replace(CUSTOM, "--url", url), *AUTH], exit_code=2)
            self.assertNotIn(SECRET, result.stderr)

    def test_reject_invalid_stdin_and_wrong_identity_before_post(self):
        for value in ("", "\n", SECRET + "\n\n", "a b", "é", "x" * 4097, TOKEN, "spc_" + "x" * 43):
            result = self.invoke(
                ["mirror", *CUSTOM, *AUTH], USER, stdin=value, exit_code=2, calls=1
            )
            self.assertNotIn(SECRET, result.stderr)
            self.assertEqual(self.server.calls[0][1], IDENTITY)
        for identity in (dict(USER, scope="write", repo_id=1), dict(USER, user="bob")):
            result = self.invoke(
                ["mirror", *CUSTOM, *AUTH], identity, stdin=SECRET, exit_code=2, calls=1
            )
            self.assertIn("account", result.stderr)
        self.invoke(["--anonymous", "mirror", "list", "1"], exit_code=2)
        self.invoke(["mirror", "list", "1"], GIT_PLATFORM_TOKEN=None, exit_code=2)
        for prefix in ("pkg_", "run_", "spc_"):
            self.invoke(["mirror", "list", "1"], GIT_PLATFORM_TOKEN=prefix + "x" * 43, exit_code=2)

    def test_named_account_is_rechecked_and_kept_in_retry_instructions(self):
        with tempfile.TemporaryDirectory() as home:
            env = dict(HOME=home, GIT_PLATFORM_TOKEN_WORK="synthetic-work")
            self.invoke(
                ["account", "add", "WORK", "--user", "alice", "--origin", self.origin],
                USER,
                **env,
            )
            args = ["--account", "WORK", "mirror", *CUSTOM, *AUTH]
            self.invoke(args, dict(USER, user="bob"), calls=1, exit_code=2, stdin=SECRET, **env)
            lost = self.invoke(
                args, preview=USER, status=None, calls=2, exit_code=3, stdin=SECRET, **env
            )
            self.assertIn("--account WORK", lost.stderr)
            self.assertNotIn(SECRET, lost.stderr)
            for _, _, _, headers, _ in self.server.calls:
                self.assertEqual(headers["Authorization"], "Bearer synthetic-work")
            self.assertIn(
                "gp --account WORK mirror list 1",
                self.invoke(
                    args, DATA["created"], preview=USER, calls=2, stdin=SECRET, **env
                ).stdout,
            )

    def test_stale_review_busy_worker_and_older_host_use_static_errors(self):
        for status, code, expected, hint in (
            (404, "not_found", "not_found", "Older"),
            (404, "repository_not_found", "repository_not_found", "access"),
            (409, "mirror_changed", "mirror_changed", "list"),
            (409, "mirror_busy", "mirror_busy", "recovery"),
            (409, "destination_changed", "destination_changed", "connection"),
            (409, "request_id_conflict", "request_id_conflict", "receipt"),
            (400, SECRET, "http_error", "Outcome unknown"),
            (503, "service_unavailable", "service_unavailable", "Outcome unknown"),
            (307, SECRET, "redirect", "Outcome unknown"),
        ):
            with self.subTest(code=code):
                reply = dict(code=code, detail=SECRET)
                result = self.mirror(
                    [*RECONNECT, *AUTH],
                    reply,
                    stdin=SECRET,
                    status=status,
                    exit_code=1,
                    machine=True,
                )
                notice, error = map(json.loads, result.stderr.splitlines())
                self.assertEqual(error["request_id"], notice["request_id"])
                self.assertEqual(error["code"], expected)
                self.assertIn(hint, error["detail"])
        old = self.mirror(
            ["list", "1"], dict(code="not_found", detail=SECRET), status=404, exit_code=1
        )
        self.assertIn("Older hosts", old.stderr)
        self.assertNotIn(
            SECRET,
            self.invoke(
                ["mirror", "list", "1"], dict(code=SECRET, detail=SECRET), status=401, exit_code=1
            ).stderr,
        )

    def test_reject_unverified_receipts_and_preserve_the_replay_id(self):
        for args, reply, status in (
            (CUSTOM, {"id": True}, 200),
            (CUSTOM, {"id": 2**53}, 200),
            (CUSTOM, DATA["created"], 201),
            (RECONNECT, {"ok": 1}, 200),
            (RECONNECT, dict(ok=True, token=SECRET), 200),
            (RECONNECT, b'{"ok":true,"ok":true}', 200),
            (RECONNECT, SECRET.encode(), 200),
        ):
            result = self.mirror(
                [*args, *AUTH], reply, status=status, stdin=SECRET, exit_code=3, machine=True
            )
            notice, error = map(json.loads, result.stderr.splitlines())
            self.assertEqual(error["code"], "invalid_response")
            self.assertIn("--request-id " + notice["request_id"], error["detail"])

    def test_strict_list_validation_before_human_or_json_output(self):
        first, second = ROW["changes"]
        for reply in (
            dict(LIST, extra=SECRET),
            dict(LIST, mode_version=0),
            dict(LIST, visibility_version=True),
            dict(LIST, repository="bob/relay"),
            dict(LIST, configuration="invalid"),
            dict(LIST, remotes=[REMOTE, REMOTE]),
            dict(LIST, remotes=[dict(REMOTE, revision="A" * 64)]),
            dict(LIST, remotes=[dict(REMOTE, url="https://example.org/git/spaces/1/" + "0" * 32)]),
            dict(LIST, remotes=[dict(REMOTE, direction="pull")], mode="hybrid", items=[]),
            dict(LIST, items=[ROW, ROW]),
            dict(LIST, items=[ROW, dict(ROW, id=8, url=ROW["url"][:-4], remote="")]),
            *(
                dict(LIST, items=[dict(ROW, **bad)])
                for bad in (
                    dict(available=1),
                    dict(version=1.0),
                    dict(id=True),
                    dict(id=2**53),
                    dict(interval=30),
                    dict(direction="pull"),
                    dict(digest=None),
                    dict(state="active"),
                    dict(total=1),
                    dict(total=3),
                    dict(result=SECRET),
                    dict(tags=0),
                    dict(url=f"https://{SECRET}@example.org/project"),
                    dict(checked_at="2026-02-30T00:00:00Z"),
                    dict(checked_at="2026-12-13T10:00:00+00:00"),
                    dict(branches=["main", "main"]),
                    dict(branches=["release", "main"]),
                    dict(changes=[second, first]),
                    dict(changes=[first, first]),
                    dict(changes=[dict(first, action="update"), second]),
                    dict(changes=[dict(first, ref="refs/private/main"), second]),
                    dict(changes=[dict(first, ref="refs/heads/main\x1b"), second]),
                    dict(changes=[dict(first, after="a" * 39), second]),
                    dict(changes=[dict(first, before=first["after"]), second]),
                    dict(changes=[dict(first, after=None), second]),
                    dict(branches=[], changes=[dict(first, ref="refs/heads/" + TOKEN), second]),
                )
            ),
        ):
            with self.subTest(reply=reply):
                result = self.mirror(["list", "1"], reply, machine=True, exit_code=3)
                self.assertEqual(json.loads(result.stderr)["code"], "invalid_response")

    def test_unavailable_connections_and_bounded_history_remain_inspectable(self):
        changes = [dict(ROW["changes"][0], ref=f"refs/tags/v{i:02}") for i in range(25)]
        paused = dict(
            ROW,
            state="paused",
            result="uncertain",
            available=False,
            digest=None,
            checked_at="2026-12-13T10:00:00.123Z",
            tags=True,
            changes=changes,
            total=30,
        )
        reply = dict(LIST, configuration="invalid", remotes=[], items=[paused])
        result = self.mirror(["list", "1"], reply)
        for label in ("unavailable", "25 of 30", "refs/tags/v24", "Inspect both copies"):
            self.assertIn(label, result.stdout)
        changed = dict(
            paused, remote="", branches=[], policy="preserve", direction="pull", on_push=False
        )
        custom = dict(reply, items=[changed])
        self.assertEqual(
            json.loads(self.mirror(["list", "1"], custom, machine=True).stdout), custom
        )
