"""Exercise contribution commands against the shared contract via loopback HTTP."""

import json
import shlex
import tempfile
from uuid import UUID

from test_gp import BASE, EXAMPLE, FIXTURES, HEAD, PR, LoopbackCase
from test_tooling import IDENTITY, OTHER, SCHEMA, WORK

ROWS = json.loads((FIXTURES / "community.json").read_bytes())
REPO = "/api/v1/repos/7"
TOPICS = REPO + "/discussions"
DETAIL = TOPICS + "/3"
TOPIC = ROWS["topic"]
SUMMARY = ROWS["topics"]["items"][0]
PULL = ROWS["pull"]
FORK = PULL["fork"]
SHOW = ["community", "show", "7"]
SET = ["community", "set", "7", "--outside", "true", "--version", "0"]
INBOX = ["community", "inbox"]
LIST = ["discussion", "list", "7"]
TOPIC_SHOW = ["discussion", "show", "7", "3"]
CREATE = [
    "discussion",
    "create",
    "7",
    "--category",
    "qna",
    "--title",
    TOPIC["title"],
    "--body",
    TOPIC["body"],
    "--visibility-version",
    "1",
]
REPLY = [
    "discussion",
    "reply",
    "7",
    "3",
    "--body",
    ROWS["reply"]["body"],
    "--visibility-version",
    "1",
]
SOURCES = ["pr", "sources", "7"]
PR_SHOW = ["pr", "show", "7", "42"]
BRANCHES = ["--source", "12", "--base", "main", "--head", "main"]
PREVIEW = ["pr", "preview-fork", "7", *BRANCHES]
FLAGS = [
    *BRANCHES,
    "--base-oid",
    BASE,
    "--visibility-version",
    "1",
    "--upstream-name",
    "relay",
    "--source-visibility-version",
    "0",
    "--confirm-publish-history",
]
OPEN = [
    "pr",
    "create-fork",
    "7",
    "--title",
    PULL["title"],
    "--body",
    PULL["body"],
    "--head-oid",
    HEAD,
    *FLAGS,
]
UPDATE = [
    "pr",
    "update-fork",
    "7",
    "42",
    "--generation",
    "2",
    "--head-oid",
    ROWS["updated"]["head_oid"],
    *FLAGS,
]
UPDATED = dict(
    PULL,
    fork=dict(
        FORK,
        generation=3,
        head_oid=ROWS["updated"]["head_oid"],
        ref="refs/git-platform/proposals/42/3",
    ),
)
MISSING = {"code": "not_found", "detail": "Not found."}


class CommunityTests(LoopbackCase):
    def test_reads_audience_links_and_tombstones(self):
        for args, path, key, phrase in (
            (SHOW, REPO + "/community", "community", "can_propose yes"),
            (["--anonymous", *SHOW], REPO + "/community", "guest", "can_post no"),
            (INBOX, "/api/v1/community-inbox", "inbox", "/repos/7/pulls/42"),
            (["--anonymous", *LIST], TOPICS, "topics", "Accepted answer"),
            (TOPIC_SHOW, DETAIL, "topic", "/repos/7/discussions/3#reply-9"),
            (TOPIC_SHOW, DETAIL, "moderated", "[hidden reply]"),
            (TOPIC_SHOW, DETAIL, "hidden", "discussion restore 7 3 --version 4"),
            (SOURCES, REPO + "/fork-sources", "sources", "private-copy"),
            (PR_SHOW, PR, "pull", "pr preview-fork 7 --number 42"),
        ):
            with self.subTest(args=args, key=key):
                raw = self.invoke(args, ROWS[key], machine=True)
                self.assertEqual(json.loads(raw.stdout), ROWS[key])
                method, url, params, headers, body = self.server.calls[0]
                self.assertEqual((method, url, params, body), ("GET", path, {}, None))
                self.assertEqual("Authorization" in headers, "--anonymous" not in args)
                result = self.invoke(args, ROWS[key])
                self.assertIn(phrase, result.stdout)
        public = dict(TOPIC, can_reply=False, can_answer=False)
        result = self.invoke(["--anonymous", *TOPIC_SHOW], public)
        self.assertEqual(result.stdout.count(self.origin + "/repos/7/discussions/3#reply-9"), 2)
        self.assertIn("Run scripts/check.sh.", result.stdout)
        for args in (LIST, INBOX, SOURCES):
            page = dict(items=[]) if args == SOURCES else dict(items=[], next=None)
            self.assertIn("No ", self.invoke(args, page).stdout)

    def test_controls_post_exact_strings_and_replay(self):
        change = ["--version", "2"]
        cases = [
            (SET, REPO + "/community", "settings", "ok"),
            (CREATE, TOPICS, "create", "created"),
            (REPLY, DETAIL + "/replies", "reply", "replied"),
            (
                ["discussion", "answer", "7", "3", "9", "--version", "1"],
                DETAIL + "/answer",
                "answer",
                "ok",
            ),
            (
                ["discussion", "hide", "7", "3", "--reply", "9", *change],
                DETAIL + "/moderate",
                "moderate",
                "ok",
            ),
        ]
        for args, path, key, result in cases:
            fields = ROWS[key]
            for machine in (False, True):
                output = self.invoke(
                    [*args, "--request-id", fields["request_id"]], ROWS[result], machine=machine
                )
                method, target, query, _, body = self.server.calls[0]
                self.assertEqual((method, target, query, body), ("POST", path, {}, fields))
                self.assertIn(fields["request_id"], output.stderr)
                if machine:
                    self.assertEqual(json.loads(output.stdout), ROWS[result])
                else:
                    self.assertTrue(output.stdout.strip())
        for args, path, expected in (
            (["unanswer", "7", "3"], "answer", dict(reply_id="")),
            (["close", "7", "3"], "state", dict(state="closed")),
            (["reopen", "7", "3"], "state", dict(state="open")),
            (["restore", "7", "3", "--reply", "9"], "moderate", dict(reply_id="9", hidden="false")),
            (["restore", "7", "3"], "moderate", dict(reply_id="", hidden="false")),
            (["hide", "7", "3"], "moderate", dict(reply_id="", hidden="true")),
        ):
            result = self.invoke(["discussion", *args, *change], ROWS["ok"], machine=True)
            key = json.loads(result.stderr)["request_id"]
            self.assertEqual(str(UUID(key)), key)
            self.assertEqual(self.server.calls[0][1], DETAIL + "/" + path)
            self.assertEqual(self.server.calls[0][4], dict(expected, version="2", request_id=key))

    def test_paging_filters_and_terminal_escaping(self):
        rows = [dict(SUMMARY, number=n) for n in range(27, 2, -1)]
        args = [
            "--anonymous",
            *LIST,
            "--category",
            "qna",
            "--state",
            "open",
            "--q",
            "  TESTS? ",
            "--before",
            "28",
        ]
        result = self.invoke(args, dict(items=rows, next=3))
        self.assertEqual(
            self.server.calls[0][2],
            dict(category=["qna"], state=["open"], q=["TESTS?"], before=["28"]),
        )
        self.assertIn("--anonymous discussion list 7", result.stdout)
        self.assertIn("--q='TESTS?' --before 3", result.stdout)
        events = [dict(ROWS["inbox"]["items"][0], id=n) for n in range(26, 1, -1)]
        result = self.invoke([*INBOX, "--before", "27"], dict(items=events, next=2))
        self.assertIn("community inbox --before 2", result.stdout)
        unsafe = "\x1b[31m\r\u202e"
        row = dict(
            TOPIC,
            body="text\n" + unsafe,
            title=unsafe,
            messages=[dict(TOPIC["messages"][0], body=unsafe)],
        )
        result = self.invoke(TOPIC_SHOW, row)
        self.assertIn("text\n", result.stdout)
        self.assertIn("\\x1b", result.stdout)
        self.assertNotIn("\x1b", result.stdout)
        self.assertNotIn("\u202e", result.stdout)
        self.assertEqual(json.loads(self.invoke(TOPIC_SHOW, row, machine=True).stdout), row)

    def test_reject_malformed_topics_counts_flags_pages_and_receipts(self):
        msg = TOPIC["messages"][0]
        event = ROWS["inbox"]["items"][0]
        bad = [
            (SHOW, dict(ROWS["community"], outside=False)),
            (SHOW, dict(ROWS["community"], visibility="private")),
            (SHOW, dict(ROWS["community"], version=False)),
            (["--anonymous", *SHOW], ROWS["community"]),
            (LIST, dict(items=[SUMMARY], next=3)),
            (LIST, dict(items=[SUMMARY, SUMMARY], next=None)),
            ([*LIST, "--before", "3"], ROWS["topics"]),
            ([*LIST, "--q", "."], ROWS["topics"]),
            ([*LIST, "--state", "closed"], ROWS["topics"]),
            ([*LIST, "--category", "ideas"], ROWS["topics"]),
            (INBOX, dict(items=[dict(event, title="leak")], next=None)),
            (INBOX, dict(items=[dict(event, kind="reply")], next=None)),
            (INBOX, dict(items=[event], next=7)),
            (SET, dict(ok=1)),
            (CREATE, dict(number=True)),
            (REPLY, dict(id=0)),
            (["--anonymous", *TOPIC_SHOW], TOPIC),
            (TOPIC_SHOW, dict(ROWS["moderated"], answer_id=9)),
            (TOPIC_SHOW, dict(ROWS["hidden"], messages=[msg])),
            (TOPIC_SHOW, dict(ROWS["hidden"], title="leak")),
            (TOPIC_SHOW, dict(ROWS["hidden"], can_reply=True)),
            (TOPIC_SHOW, dict(ROWS["moderated"], messages=[dict(msg, hidden=True)])),
        ]
        for changes in (
            dict(answer_id=80),
            dict(number=2),
            dict(replies=101),
            dict(category="ideas"),
            dict(state="closed"),
            dict(version=0),
            dict(body="a" * 4001),
            dict(body=" "),
            dict(messages=[]),
            dict(messages=[dict(msg, id=True)]),
            dict(replies=2, messages=[msg, dict(msg, id=8)]),
            dict(created_at="bad"),
        ):
            bad.append((TOPIC_SHOW, dict(TOPIC, **changes)))
        for args, row in bad:
            with self.subTest(args=args, row=row):
                result = self.invoke(args, row, machine=True, exit_code=3)
                self.assertEqual(
                    json.loads(result.stderr.splitlines()[-1])["code"], "invalid_response"
                )

    def test_arguments_credentials_and_older_host(self):
        for args in (SET, INBOX, CREATE, REPLY, SOURCES, PREVIEW, OPEN, UPDATE):
            self.invoke(["--anonymous", *args], exit_code=2)
            self.invoke(args, GIT_PLATFORM_TOKEN=None, exit_code=2)
        for args in (
            [*LIST, "--q", " "],
            [*LIST, "--q", "x" * 101],
            [*LIST, "--before", "01"],
            [*SET, "--outside", "true"],
            [*CREATE, "--request-id", "BAD"],
            [*REPLY[:-1], "01"],
            ["discussion", "hide", "7", "3", "--reply", "0", "--version", "2"],
            [*OPEN[:-1]],
            [*OPEN, "--confirm-publish-history"],
            [*PREVIEW[:-1], "bad:main"],
            [*UPDATE[:5], "0", *UPDATE[6:]],
            [*OPEN[:8], HEAD.upper().replace("7", "A"), *OPEN[9:]],
            [*OPEN[:6], "x" * 16001, *OPEN[7:]],
        ):
            with self.subTest(args=args[:5]):
                self.invoke(args, exit_code=2)
        for token in ("pkg_" + "a" * 43, "run_" + "a" * 43):
            self.invoke(CREATE, GIT_PLATFORM_TOKEN=token, exit_code=2)
        for args in (SHOW, LIST, INBOX, SOURCES):
            message = self.invoke(args, MISSING, status=404, exit_code=1)
            self.assertIn("may not support", message.stderr)
            raw = self.invoke(args, MISSING, status=404, machine=True, exit_code=1)
            self.assertEqual(json.loads(raw.stderr), dict(MISSING, status=404))
        self.invoke(PR_SHOW, EXAMPLE["detail"])
        self.assertEqual(self.server.calls[0][1], PR)

    def test_conflicts_and_lost_acknowledgments(self):
        for args, code, retry in (
            (SET, "community_changed", "community show 7"),
            (REPLY, "visibility_changed", "community show 7"),
            (
                ["discussion", "answer", "7", "3", "9", "--version", "1"],
                "discussion_changed",
                "discussion show 7 3",
            ),
            (OPEN, "revision_changed", "pr preview-fork 7"),
            (UPDATE, "visibility_changed", "--number 42"),
            (UPDATE, "proposal_unavailable", "pr show 7 42"),
            (OPEN, "community_closed", "community show 7"),
            (OPEN, "request_id_conflict", "original submission"),
        ):
            out = self.invoke(args, dict(code=code, detail="Conflict."), status=409, exit_code=1)
            self.assertIn(retry, out.stderr)
            self.assertNotIn("Outcome unknown", out.stderr)
        for args in (CREATE, OPEN, UPDATE):
            for status, body, code in (
                (None, None, 3),
                (503, dict(code="service_unavailable", detail="Busy."), 1),
                (400, b"garbled", 1),
                (201, ROWS["opened"], 3),
            ):
                out = self.invoke(args, body, status=status, machine=True, exit_code=code)
                notice, error = map(json.loads, out.stderr.splitlines())
                key = notice["request_id"]
                self.assertEqual(key, self.server.calls[0][4]["request_id"])
                self.assertEqual(error["request_id"], key)
                self.assertIn("--request-id " + key, error["detail"])
                self.assertIn("identical", error["detail"])

    def test_participant_catalog_and_community_pages(self):
        operation = dict(
            SCHEMA["operations"][1],
            path="/community-inbox",
            access="participant",
            fields=[],
            response="items",
            query=["before"],
            paging=dict(cursor="before", order="descending", max=25, opt_in=False),
        )
        catalog = dict(SCHEMA, operations=[operation])
        args = ["api", "/community-inbox", "--paginate"]
        self.invoke(["--anonymous", *args], catalog, calls=1, exit_code=2)
        result = self.invoke(args, catalog, calls=2, followups=[(200, ROWS["inbox"])])
        self.assertEqual(json.loads(result.stdout), ROWS["inbox"])
        self.invoke(
            args, catalog, calls=2, followups=[(200, dict(ROWS["inbox"], next=4))], exit_code=3
        )
        with tempfile.TemporaryDirectory() as home:
            env = dict(HOME=home, TMPDIR=home, GIT_PLATFORM_TOKEN_WORK=OTHER)
            scoped = dict(IDENTITY, scope="read", repo_id=8)
            self.invoke(
                ["account", "add", "WORK", "--user", scoped["user"], "--origin", self.origin],
                scoped,
                **env,
            )
            for command, replies in ((INBOX, []), (args, [(200, catalog)])):
                self.invoke(
                    [*WORK, *command],
                    scoped,
                    calls=2 + len(replies),
                    followups=[*replies, (200, ROWS["inbox"])],
                    exit_code=3,
                    **env,
                )
        pull = dict(
            operation,
            path="/repos/{id}/pulls/{number}",
            access="read",
            query=[],
            paging=None,
            response="object",
        )
        for fork, code in ((ROWS["guest_fork"], 0), (FORK, 3)):
            self.invoke(
                ["--anonymous", "api", "/repos/7/pulls/42"],
                dict(SCHEMA, operations=[pull]),
                calls=2,
                followups=[(200, dict(PULL, fork=fork))],
                exit_code=code,
            )
        for route, access, result, query in (
            ("community", "read", "guest", {}),
            ("discussions", "read", "topics", {"q": "TESTS?"}),
            ("discussions/{number}", "read", "hidden", {}),
            ("fork-sources", "account", "sources", {}),
            ("fork-preview", "account", "preview", dict(base="main", head="main", source_id="12")),
        ):
            row = dict(
                operation,
                path="/repos/{id}/" + route,
                access=access,
                query=sorted(query),
                paging=None,
                response="object",
            )
            path = row["path"].format(id=7, number=3)
            args = ["--anonymous"] if result in ("guest", "topics") else []
            args.extend(["api", path])
            for key, value in query.items():
                args.extend(["--query", f"{key}={value}"])
            out = self.invoke(
                args, dict(SCHEMA, operations=[row]), calls=2, followups=[(200, ROWS[result])]
            )
            self.assertEqual(json.loads(out.stdout), ROWS[result])
        for path in (
            "/repos/7/community",
            "/repos/7/discussions",
            "/repos/7/fork-pulls",
            "/repos/7/pulls/42/fork-revisions",
        ):
            self.invoke(
                [
                    "api",
                    path,
                    "--method",
                    "POST",
                    "--input",
                    "-",
                    "--request-id",
                    ROWS["reply"]["request_id"],
                ],
                exit_code=2,
            )

    def test_named_account_and_lazy_groups(self):
        with tempfile.TemporaryDirectory() as home:
            env = dict(HOME=home, TMPDIR=home, GIT_PLATFORM_TOKEN_WORK=OTHER)
            identity = dict(IDENTITY, user="bob")
            self.invoke(
                ["account", "add", "WORK", "--user", "bob", "--origin", self.origin],
                identity,
                **env,
            )
            for args, row in (
                (SHOW, ROWS["community"]),
                (TOPIC_SHOW, TOPIC),
                (PREVIEW, ROWS["preview"]),
            ):
                result = self.invoke(
                    [*WORK, *args], identity, calls=2, followups=[(200, row)], machine=True, **env
                )
                self.assertEqual(json.loads(result.stdout), row)
                self.assertTrue(
                    all(c[3]["Authorization"] == "Bearer " + OTHER for c in self.server.calls)
                )
            result = self.invoke(
                ["--account=WORK", *PREVIEW],
                identity,
                calls=2,
                followups=[(200, ROWS["preview"])],
                **env,
            )
            self.assertIn("gp --account WORK pr create-fork", result.stdout)
            self.invoke([*WORK, "--anonymous", *SHOW], ROWS["guest"], **env)
            self.assertNotIn("Authorization", self.server.calls[0][3])
            self.invoke([*WORK, *OPEN], IDENTITY, exit_code=2, calls=1, **env)
            self.assertEqual(self.server.calls[0][1], "/api/v1/account/identity")
            for args, row in ((SHOW, ROWS["community"]), (TOPIC_SHOW, TOPIC), (PR_SHOW, PULL)):
                self.invoke(
                    [*WORK, *args],
                    dict(identity, scope="read", repo_id=7),
                    exit_code=3,
                    calls=2,
                    followups=[(200, row)],
                    **env,
                )


class ProposalTests(LoopbackCase):
    def test_preview_disclosure_and_copyable_commands(self):
        for number in (None, 42):
            args = [*PREVIEW] + (["--number", "42"] if number else [])
            data = dict(ROWS["preview"], generation=2 if number else 0)
            result = self.invoke(args, data)
            params = dict(base=["main"], head=["main"], source_id=["12"])
            if number:
                params.update(number=["42"])
            self.assertEqual(self.server.calls[0][:3], ("GET", REPO + "/fork-preview", params))
            for phrase in (
                "all reachable history",
                "merged ancestors",
                "deleted files",
                "commit metadata",
                "squash",
                "closure",
                "private fork pushes",
                "README.md",
                BASE,
                HEAD,
            ):
                self.assertIn(phrase, result.stdout)
            cmd = shlex.split(result.stdout.splitlines()[-1])
            self.assertEqual(cmd[:4], ["gp", "pr", "update-fork" if number else "create-fork", "7"])
            self.assertIn("--confirm-publish-history", cmd)
            receipt = dict(ROWS["opened"], generation=3 if number else 1)
            current = dict(
                PULL,
                fork=dict(
                    FORK,
                    generation=receipt["generation"],
                    ref=f"refs/git-platform/proposals/42/{receipt['generation']}",
                ),
            )
            self.invoke(cmd[1:], receipt, calls=2, followups=[(200, current)])
            self.assertEqual(self.server.calls[0][4]["generation"], str(data["generation"]))
            self.assertEqual(json.loads(self.invoke(args, data, machine=True).stdout), data)
        branch = "topic/$x;'foo"
        result = self.invoke(
            [*PREVIEW[:-1], branch], dict(ROWS["preview"], head=branch, files=["z\x1b[31m"])
        )
        self.assertIn("--head=" + branch, shlex.split(result.stdout.splitlines()[-1]))
        self.assertNotIn("\x1b", result.stdout)

    def test_publication_body_refresh_receipts_and_replay(self):
        for args, path, payload, receipt, detail in (
            (OPEN, REPO + "/fork-pulls", "publish", "opened", PULL),
            (UPDATE, PR + "/fork-revisions", "update", "updated", UPDATED),
        ):
            key = ROWS[payload]["request_id"]
            for machine in (True, False):
                result = self.invoke(
                    [*args, "--request-id", key],
                    ROWS[receipt],
                    followups=[(200, detail)],
                    calls=2,
                    machine=machine,
                )
                write, refresh = self.server.calls
                self.assertEqual(write[:3], ("POST", path, {}))
                self.assertEqual(write[4], ROWS[payload])
                self.assertEqual(refresh[:3], ("GET", PR, {}))
                for phrase in (
                    BASE,
                    ROWS[receipt]["head_oid"],
                    "Upstream 7",
                    "main",
                    key,
                    "all reachable history",
                    "merged ancestors",
                    "deleted files",
                    "commit metadata",
                ):
                    self.assertIn(phrase, result.stderr)
                if machine:
                    self.assertEqual(json.loads(result.stdout), ROWS[receipt])
                    self.assertEqual(json.loads(result.stderr)["request_id"], key)
                else:
                    self.assertIn("pr show 7 42", result.stdout)
        result = self.invoke(
            [*OPEN[:6], "", *OPEN[7:]], ROWS["opened"], calls=2, followups=[(200, PULL)]
        )
        self.assertEqual(self.server.calls[0][4]["body"], "")
        self.assertIn("acknowledged", result.stdout)

    def test_refresh_failures_and_later_revision_preserve_receipt(self):
        pending = dict(PULL, fork=ROWS["pending_author_fork"])
        for status, row, phrase in (
            (200, pending, "pending"),
            (200, UPDATED, "differs"),
            (200, EXAMPLE["detail"], "Could not verify"),
            (404, MISSING, "Could not verify"),
        ):
            result = self.invoke(
                OPEN, ROWS["opened"], machine=True, calls=2, followups=[(status, row)]
            )
            self.assertEqual(json.loads(result.stdout), ROWS["opened"])
            warning = json.loads(result.stderr.splitlines()[-1])["warning"]
            self.assertIn(phrase, warning)
            self.assertIn("pr show 7 42", warning)
            self.assertIn("Do not submit again", warning)
        result = self.invoke(PR_SHOW, pending)
        self.assertIn("pending", result.stdout)
        self.assertNotIn("checkout", result.stdout)
        self.assertNotIn("preview-fork", result.stdout)
        result = self.invoke(["--anonymous", *PR_SHOW], dict(PULL, fork=ROWS["reopened_fork"]))
        self.assertIn("gp --anonymous pr checkout 7 42", result.stdout)
        self.assertIn("Workflows cannot run", result.stdout)
        self.assertNotIn("preview-fork", result.stdout)

    def test_strict_sources_preview_and_receipt_pins(self):
        source = ROWS["sources"]["items"][0]
        for rows in (
            [source, source],
            [source, dict(source, id=1)],
            [dict(source, id=7)],
            [dict(source, url="file:///")],
            [dict(source, name="bad/name")],
        ):
            self.invoke(SOURCES, dict(items=rows), exit_code=3)
        for changes in (
            dict(files=[]),
            dict(files=["a", "a"]),
            dict(files=["../a"]),
            dict(files=["z", "a"]),
            dict(files=["a"] * 501),
            dict(head_oid="A" * 40),
            dict(merge_base_oid=HEAD),
            dict(source_id=7),
            dict(source_id=12.0),
            dict(generation=1),
            dict(generation=False),
            dict(source_visibility_version=-1),
            dict(base="other"),
            dict(head="other"),
            dict(private_name="leak"),
        ):
            with self.subTest(changes=changes):
                self.invoke(PREVIEW, dict(ROWS["preview"], **changes), exit_code=3)
        self.invoke([*PREVIEW, "--number", "42"], ROWS["preview"], exit_code=3)
        for args, receipt in (
            (UPDATE, dict(ROWS["updated"], number=43)),
            (UPDATE, ROWS["opened"]),
            (OPEN, dict(ROWS["opened"], generation=True)),
            (OPEN, dict(ROWS["opened"], head_oid=BASE)),
            (OPEN, dict(ROWS["opened"], source_id=12)),
        ):
            result = self.invoke(args, receipt, exit_code=3)
            self.assertIn("Outcome unknown", result.stderr)
            self.assertIn(self.server.calls[0][4]["request_id"], result.stderr)

    def test_validate_ref_flags_identity_and_visibility(self):
        for ref in (
            "refs/heads/main",
            "refs/git-platform/merges/42/1",
            "refs/git-platform/proposals/41/1",
            *(
                "refs/git-platform/proposals/42/" + suffix
                for suffix in ("0", "01", "-1", "1\n", "1.0", "2", "١", "1/2", "1" * 19)
            ),
        ):
            self.invoke(PR_SHOW, dict(PULL, fork=dict(FORK, ref=ref)), exit_code=3)
        for changes in (
            dict(generation=True),
            dict(source_id=None),
            dict(source_id=7),
            dict(ready=False),
            dict(can_comment=False),
            dict(can_update=False),
            dict(branch="other"),
            dict(url="file:///"),
            dict(head_oid="A" * 40),
            dict(head_oid="0" * 40),
        ):
            self.invoke(PR_SHOW, dict(PULL, fork=dict(FORK, **changes)), exit_code=3)
        self.invoke(PR_SHOW, dict(PULL, author="alice"), exit_code=3)
        self.invoke(PR_SHOW, dict(PULL, state="closed"), exit_code=3)
        self.invoke(["--anonymous", *PR_SHOW], PULL, exit_code=3)
        self.invoke(PR_SHOW, {k: v for k, v in PULL.items() if k != "fork"}, exit_code=3)
        self.invoke(["pr", "list", "7"], dict(items=[PULL]), exit_code=3)
        self.invoke(
            ["pr", "list", "7"],
            dict(items=[{k: v for k, v in PULL.items() if k not in ("fork", "comments")}]),
        )
        result = self.invoke(
            ["repo", "visibility", "7", "public", "--confirm", "lab/relay"],
            ROWS["ok"],
            preview=EXAMPLE["repo"],
            calls=2,
            machine=True,
        )
        self.assertIn("discussions", result.stderr)
        self.assertIn("proposal history", result.stderr)
