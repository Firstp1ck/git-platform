import json
import uuid

from test_gp import (
    BASE,
    COLLAB,
    CREATE,
    CREATE_ISSUE,
    EXAMPLE,
    FIXTURES,
    HEAD,
    REPOS,
    TIPS,
    TOKEN,
    LoopbackCase,
)

EXAMPLES = json.loads((FIXTURES / "integrations.json").read_text())
REPO = REPOS + "/7"
ROOT = REPO + "/integrations"
HOOKS = ROOT + "/hooks"
DELIVERIES = ROOT + "/deliveries"
POLICY = ROOT + "/contribution-policy"
CONTRIBUTIONS = ROOT + "/contributions"

HOOK_LIST = ["hook", "list", "7"]
AUDIENCE = ["--visibility", "private", "--visibility-version", "2"]
SUBSCRIBE = [
    "hook",
    "subscribe",
    "7",
    "builds",
    "--origin",
    "https://builds.example.org",
    "--generation",
    "2",
    "--revision",
    "a" * 64,
    "--events",
    "issue.opened,pull.merged",
    *AUDIENCE,
]
REMOVE = ["hook", "remove", "7", "3"]
HISTORY = ["hook", "deliveries", "7"]
DELIVERY = ["hook", "show", "7", "26"]
RETRY = ["hook", "retry", "7", "26", "--attempt", "1", "--confirm-duplicate"]
GET_POLICY = ["contribution", "policy", "7"]
SET_POLICY = ["contribution", "set-policy", "7", "allow", "--version", "0"]
LIST = ["contribution", "list", "7"]
SHOW = ["contribution", "show", "7", "27"]
SUBMIT = ["contribution", "submit", "7"]
DETAILS = ["--tool", "formatter", *AUDIENCE, "--version", "0"]
ISSUE = [*SUBMIT, "issue", *DETAILS, "--title", "Add formatting checks"]
PULL = [
    *SUBMIT,
    "pull",
    *DETAILS,
    "--title",
    "Format the parser",
    "--base",
    "main",
    "--head",
    "format",
    *TIPS,
]
DECIDE = ["contribution", "decide", "7", "27", "accept"]
ATTRIBUTION = ["contribution", "attribution", "7", "pull", "43"]


def replace(args, option, value):
    changed = args.copy()
    changed[args.index(option) + 1] = value
    return changed


class IntegrationTests(LoopbackCase):
    def test_discover_extensions_and_reject_untrusted_metadata(self):
        args = ["hook", "extensions", "7"]
        service = json.loads((FIXTURES / "extensions.json").read_text())
        target = {"name": "builds", "revision": "a" * 64, "manifest": service}
        catalog = {
            "configuration": "ready",
            "destinations": [target, dict(target, name="plain", manifest=None)],
            "subscriptions": [{"name": "builds", "revision": "b" * 64, "id": 2}],
        }
        output = self.invoke(args, catalog).stdout
        self.assertEqual(self.server.calls[0][:2], ("GET", ROOT + "/extensions"))
        for part in (
            "Release notifier",
            "1.0",
            service["description"],
            "release.published",
            "Plain",
        ):
            self.assertIn(part, output)
        self.assertEqual(json.loads(self.invoke(args, catalog, machine=True).stdout), catalog)
        self.invoke(["--anonymous", *args], exit_code=2)
        for bad in (
            dict(target, key=TOKEN),
            dict(target, manifest=dict(service, allowedEvents=[])),
            dict(target, manifest=dict(service, version="\n")),
            dict(target, manifest=dict(service, helpPath="//other")),
            dict(target, manifest=dict(service, manifestVersion=True)),
        ):
            result = self.invoke(args, dict(catalog, destinations=[bad]), exit_code=3)
            self.assertFalse(result.stdout)
            self.assertNotIn(TOKEN, result.stderr)

    def test_reads_match_shared_responses(self):
        for args, path, key, label in (
            (HOOK_LIST, HOOKS, "hooks", "a" * 64),
            (HOOK_LIST, HOOKS, "absent", "inactive"),
            (HOOK_LIST, HOOKS, "invalid", "operator"),
            (HOOK_LIST, HOOKS, "overflow", "reconcile"),
            (HISTORY, DELIVERIES, "deliveries", "uncertain"),
            (DELIVERY, DELIVERIES + "/26", "delivery", "de552f54-441a-46ca-a07d-44913ba6d9f7"),
            (DELIVERY, DELIVERIES + "/26", "initial", "attempts 0"),
            (DELIVERY, DELIVERIES + "/26", "sending", "sending"),
            (DELIVERY, DELIVERIES + "/26", "retryable", "HTTP 429"),
            (DELIVERY, DELIVERIES + "/26", "delivered", "HTTP 204"),
            (DELIVERY, DELIVERIES + "/26", "stopped", "interrupted"),
            (DELIVERY, DELIVERIES + "/26", "expired", "failed"),
            (GET_POLICY, POLICY, "policy", "visibility version 2"),
            (LIST, CONTRIBUTIONS, "contributions", "river"),
            (SHOW, CONTRIBUTIONS + "/27", "pending", HEAD),
            (SHOW, CONTRIBUTIONS + "/27", "accepted", "gp pr show 7 43"),
            (SHOW, CONTRIBUTIONS + "/27", "rejected", "rejected"),
            ([*SHOW[:-1], "28"], CONTRIBUTIONS + "/28", "issue", "Check new source files."),
            (ATTRIBUTION, REPO + "/pulls/43/automation", "attribution", "formatter"),
            (
                [*ATTRIBUTION[:-2], "issue", "4"],
                REPO + "/issues/4/automation",
                "ordinary",
                "No automation declared",
            ),
        ):
            with self.subTest(key=key):
                reply = EXAMPLES[key]
                result = self.invoke(args, reply)
                self.assertIn(label, result.stdout)
                self.assertEqual(result.stderr, "")
                method, url, params, headers, body = self.server.calls[0]
                self.assertEqual((method, url, params, body), ("GET", path, {}, None))
                self.assertEqual(headers["Authorization"], "Bearer " + TOKEN)
                self.assertEqual(json.loads(self.invoke(args, reply, machine=True).stdout), reply)

    def test_every_write_can_replay_the_exact_payload_after_a_lost_response(self):
        for args, path, key, response, refresh in (
            (SUBSCRIBE, HOOKS, "subscribe", "subscribed", "hook list 7"),
            (REMOVE, HOOKS + "/3/remove", "remove", "ack", "hook list 7"),
            (RETRY, DELIVERIES + "/26/retry", "retry", "ack", "hook show 7 26"),
            (SET_POLICY, POLICY, "set_policy", "ack", "contribution policy 7"),
            (
                [*PULL, "--body", "Apply the agreed formatting."],
                CONTRIBUTIONS,
                "submit",
                "submitted",
                "contribution show 7 27",
            ),
            (
                [*ISSUE, "--body", "Check new source files."],
                CONTRIBUTIONS,
                "issue_submit",
                "submitted",
                "contribution show 7 27",
            ),
            (DECIDE, CONTRIBUTIONS + "/27/decide", "decision", "ack", "contribution show 7 27"),
        ):
            with self.subTest(key=key):
                reply, fields = EXAMPLES[response], EXAMPLES[key]
                lost = self.invoke(args, status=None, machine=True, exit_code=3)
                notice, error = map(json.loads, lost.stderr.splitlines())
                request_id = notice["request_id"]
                self.assertEqual(uuid.UUID(request_id).version, 4)
                self.assertIn("--request-id " + request_id, error["detail"])
                original = self.server.calls[0][-1]
                self.assertEqual(original, dict(fields, request_id=request_id))
                result = self.invoke([*args, "--request-id", request_id], reply)
                self.assertIn(request_id, result.stderr)
                self.assertIn("gp " + refresh, result.stdout)
                self.assertEqual(self.server.calls[0][-1], original)
                machine = self.invoke(
                    [*args, "--request-id", fields["request_id"]], reply, machine=True
                )
                self.assertEqual(json.loads(machine.stdout), reply)
                self.assertEqual(json.loads(machine.stderr)["request_id"], fields["request_id"])
                method, url, params, headers, body = self.server.calls[0]
                self.assertEqual((method, url, params, body), ("POST", path, {}, fields))
                self.assertEqual(headers["Content-Type"], "application/json")
                self.assertEqual(headers["Authorization"], "Bearer " + TOKEN)

    def test_confirmation_and_body_never_come_from_stdin(self):
        self.invoke(RETRY[:-1], stdin="yes\n", exit_code=2)
        result = self.invoke(RETRY, EXAMPLES["ack"], stdin="")
        self.assertIn("twice", result.stderr)
        for args in (ISSUE, PULL):
            result = self.invoke(args, EXAMPLES["submitted"], stdin="secret stdin\n")
            self.assertEqual(self.server.calls[0][-1]["body"], "")
            self.assertNotIn("secret stdin", result.stderr + result.stdout)
            for part in ("private", "formatter", "Logout", "token", "password", "reject"):
                self.assertIn(part, result.stderr)
        reject = self.invoke([*DECIDE[:-1], "reject"], EXAMPLES["ack"])
        self.assertIn("Reject", reject.stderr)
        self.assertEqual(self.server.calls[0][-1]["decision"], "reject")
        subscribed = self.invoke(SUBSCRIBE, EXAMPLES["subscribed"], machine=True)
        warning = json.loads(subscribed.stderr)["warning"]
        for part in (
            "builds.example.org",
            "generation 2",
            "private",
            "issue.opened,pull.merged",
            "subject ID",
            "files",
        ):
            self.assertIn(part, warning)
        help_text = self.invoke(["hook", "subscribe", "--help"], calls=0).stdout
        for part in (
            "--origin",
            "https://hostname",
            "--events",
            "run.completed",
            "--visibility",
            "audience",
        ):
            self.assertIn(part, help_text)

    def test_public_attribution_only_and_credential_isolation(self):
        for args in (
            HOOK_LIST,
            SUBSCRIBE,
            REMOVE,
            HISTORY,
            DELIVERY,
            RETRY,
            GET_POLICY,
            SET_POLICY,
            LIST,
            SHOW,
            ISSUE,
            PULL,
            DECIDE,
        ):
            with self.subTest(args=args):
                self.invoke(["--anonymous", *args], exit_code=2)
        for prefix in ("pkg_", "run_"):
            env = dict(GIT_PLATFORM_TOKEN=prefix + "x" * 43)
            for args in (SUBSCRIBE, ISSUE, ATTRIBUTION):
                self.invoke(args, exit_code=2, **env)
            self.invoke(["--anonymous", *ATTRIBUTION], EXAMPLES["attribution"], **env)
            self.assertNotIn("Authorization", self.server.calls[0][3])
        self.invoke(GET_POLICY, GIT_PLATFORM_TOKEN=None, exit_code=2)
        empty = dict(items=[], next=None)
        self.assertEqual(json.loads(self.invoke(LIST, empty, machine=True).stdout), empty)

    def test_filtered_pages_bind_the_cursor_and_preserve_the_query(self):
        for args, key, flags, query, hint, cursor in (
            (
                HISTORY,
                "deliveries",
                ["--hook", "3", "--status", "waiting"],
                {"hook": ["3"], "status": ["waiting"]},
                "--hook=3 --status=waiting",
                26,
            ),
            (
                LIST,
                "contributions",
                ["--state", "pending"],
                {"state": ["pending"]},
                "--state=pending",
                27,
            ),
        ):
            with self.subTest(args=args):
                reply = dict(EXAMPLES[key], next=cursor)
                out = self.invoke([*args, *flags, "--before", "30"], reply).stdout
                self.assertIn(f"{hint} --before {cursor}", out)
                self.assertEqual(self.server.calls[0][2], dict(query, before=["30"]))
                self.invoke([*args, "--before", str(cursor)], reply, exit_code=3)
                self.invoke(args, dict(reply, next=cursor + 1), exit_code=3)
                self.invoke(args, dict(reply, items=reply["items"] * 2), exit_code=3)
        for flags in (["--hook", "4"], ["--status", "failed"]):
            self.invoke([*HISTORY, *flags], EXAMPLES["deliveries"], exit_code=3)
        self.invoke([*LIST, "--state", "accepted"], EXAMPLES["contributions"], exit_code=3)

    def test_unsafe_text_is_escaped_only_for_display(self):
        ref = "topic/\u202ehidden"
        title = "note\n\x1b[2J"
        body = "line 1\nline 2\r\x9b"
        reply = dict(EXAMPLES["pending"], title=title, body=body, head=ref)
        result = self.invoke(SHOW, reply)
        self.assertIn(r"note\n\x1b[2J", result.stdout)
        self.assertIn("line 1\n  line 2\\r\\x9b", result.stdout)
        self.assertIn(r"topic/\u202ehidden", result.stdout)
        self.assertEqual(json.loads(self.invoke(SHOW, reply, machine=True).stdout), reply)
        args = replace(replace(PULL, "--head", ref), "--title", title)
        result = self.invoke([*args, "--body", body], EXAMPLES["submitted"])
        self.assertNotIn("\u202e", result.stderr)
        self.assertNotIn("\x1b", result.stderr)
        self.assertIn(HEAD, result.stderr)
        for key in ("head", "title", "body"):
            self.assertEqual(self.server.calls[0][-1][key], reply[key])
        error = self.invoke(
            ISSUE, dict(code="forbidden", detail=title + TOKEN), status=403, exit_code=1
        )
        self.assertIn(r"\x1b[2J[redacted]", error.stderr)

    def test_bad_arguments_stop_before_announcement_or_network(self):
        invalid = [
            ["hook", "list", "0"],
            ["hook", "remove", "7", "03"],
            [*HISTORY, "--before", "1" * 19],
            [*HISTORY, "--status", "pending"],
            [*LIST, "--state", "waiting"],
            [*RETRY, "--confirm-duplicate"],
            RETRY[:-1] + ["--confirm-dup"],
            [*SUBSCRIBE, "--origin", "https://other.example.org"],
            SUBSCRIBE[:-2],
            ISSUE[:-2],
            [*PULL, "--request-id", EXAMPLES["submit"]["request_id"].upper()],
            [*ISSUE, "--head", "main"],
            [*ISSUE, "--base-oid", BASE],
            [*ISSUE, "--body", "a" * 4001],
            [*PULL, "--body", "a" * 16001],
            [*ISSUE, "--body", "a", "--body", "b"],
            PULL[:-2],
            replace(ISSUE, "--title", " "),
            replace(PULL, "--title", "x" * 201),
            replace(ISSUE, "--tool", "tool/exe"),
            replace(PULL, "--head", "main"),
            replace(PULL, "--base", "topic/../old"),
            replace(PULL, "--base", "é" * 2049),
            replace(PULL, "--head-oid", "f" * 39),
            replace(PULL, "--head-oid", "A" * 40),
            replace(SUBSCRIBE, "--generation", "2147483648"),
            replace(SUBSCRIBE, "--generation", "0"),
            replace(SUBSCRIBE, "--revision", "F" * 64),
            replace(SUBSCRIBE, "--revision", "1" * 63),
            replace(SET_POLICY, "--version", "00"),
            replace(RETRY, "--attempt", "0"),
            replace(RETRY, "--attempt", "4"),
        ]
        for value in (
            "",
            "issue.opened,",
            "unknown",
            "pull.opened,pull.opened",
            "issue.opened, run.completed",
        ):
            invalid.append(replace(SUBSCRIBE, "--events", value))
        for host in (
            "http://a.org",
            "https://a.org/",
            "https://a.org:443",
            "https://a@b",
            "https://B.org",
            "https://127.1",
            "https://0x7f.1",
            "https://a..b",
            "https://a.com\n",
        ):
            invalid.append(replace(SUBSCRIBE, "--origin", host))
        for value in ("00", "-1", "1" * 19, "+2", "２"):
            invalid.append(replace(ISSUE, "--visibility-version", value))
        for args in invalid:
            with self.subTest(args=args[:4]):
                error = self.invoke(args, machine=True, exit_code=2)
                self.assertEqual(json.loads(error.stderr)["code"], "usage")

    def test_boundaries_preserve_confirmed_values(self):
        for args, limit in ((ISSUE, 4000), (PULL, 16000)):
            body = "é" * limit
            args = replace(args, "--visibility-version", "0")
            self.invoke([*args, "--body", body], EXAMPLES["submitted"])
            fields = self.server.calls[0][-1]
            self.assertEqual(fields["body"], body)
            self.assertEqual(fields["visibility_version"], "0")
        args = replace(SUBSCRIBE, "--generation", "2147483647")
        args = replace(args, "--visibility-version", "9" * 18)
        events = "run.completed,release.published,pull.opened,pull.merged,issue.opened"
        self.invoke(replace(args, "--events", events), EXAMPLES["subscribed"])
        fields = self.server.calls[0][-1]
        self.assertEqual(fields["events"], events)
        self.assertEqual(fields["generation"], "2147483647")
        self.assertEqual(fields["visibility_version"], "9" * 18)

    def test_response_validation_keeps_private_and_malformed_data_off_stdout(self):
        hooks = EXAMPLES["hooks"]
        destination = hooks["destinations"][0]
        hook = hooks["items"][0]
        policy = EXAMPLES["policy"]
        pending = EXAMPLES["pending"]
        listing = EXAMPLES["contributions"]["items"][0]
        for args, reply in (
            (HOOK_LIST, dict(hooks, visibility_version=True)),
            (HOOK_LIST, dict(hooks, destinations=[dict(destination, key=TOKEN)])),
            (HOOK_LIST, dict(hooks, destinations=[dict(destination, origin="https://localhost/")])),
            (HOOK_LIST, dict(hooks, destinations=[dict(destination, generation=3)])),
            (HOOK_LIST, dict(hooks, items=[dict(hook, missed=1)])),
            (HOOK_LIST, dict(hooks, items=[dict(hook, events=["issue.opened"] * 2)])),
            (HOOK_LIST, dict(hooks, items=[hook, dict(hook, id=2, name="old", active=False)])),
            (GET_POLICY, dict(policy, version=True)),
            (GET_POLICY, dict(policy, visibility_version=10**18)),
            (GET_POLICY, dict(policy, mode="accept")),
            (LIST, dict(items=[dict(listing, body=TOKEN)], next=None)),
            (SHOW, dict(pending, id=28)),
            (SHOW, dict(pending, state="accepted")),
            (SHOW, dict(pending, number=1)),
            (SHOW, dict(pending, head_oid=None)),
            (SHOW, dict(pending, head="main")),
            (SHOW, dict(pending, sponsor="fake\n")),
            (SHOW, dict(pending, body="\udfff")),
            (SHOW, dict(pending, body="b" * 16001)),
            ([*SHOW[:-1], "28"], dict(EXAMPLES["issue"], base="main")),
            (ATTRIBUTION, dict(tool="x", sponsor="river")),
            (ATTRIBUTION, dict(tool="")),
            (ATTRIBUTION, b'{"tool":null,"tool":"x"}'),
        ):
            with self.subTest(command=args, keys=list(reply)[:3]):
                error = self.invoke(args, reply, machine=True, exit_code=3)
                self.assertEqual(json.loads(error.stderr)["code"], "invalid_response")

    def test_delivery_attempt_consistency(self):
        row = EXAMPLES["delivery"]
        last = row["last"]
        variants = [
            dict(row, id=3),
            dict(row, delivery="not-a-uuid"),
            dict(row, occurred_at="not UTC"),
            dict(row, last=None),
            dict(row, attempt_count=True),
            dict(row, attempts=[]),
            dict(row, attempts=[dict(last, uncertain=1)]),
            dict(row, oid=BASE),
            dict(row, event="release.published"),
            dict(row, status="delivered", next_at=None),
            dict(row, next_at=None),
            dict(row, attempts=[dict(last, outcome="transport")]),
            dict(EXAMPLES["delivered"], attempts=EXAMPLES["delivered"]["attempts"][::-1]),
        ]
        for changes in (
            dict(uncertain=False),
            dict(number=True),
            dict(number=2),
            dict(http_status=500),
            dict(finished_at=None),
            dict(outcome="sending"),
            dict(outcome="accepted", http_status=500, uncertain=False),
            dict(outcome="rejected", http_status=400, uncertain=False),
        ):
            attempt = dict(last, **changes)
            variants.append(dict(row, last=attempt, attempts=[attempt]))
        for reply in variants:
            with self.subTest(reply=reply):
                self.invoke(DELIVERY, reply, exit_code=3)
        for event in ("pull.merged", "release.published", "run.completed"):
            self.assertIn(BASE, self.invoke(DELIVERY, dict(row, event=event, oid=BASE)).stdout)

    def test_old_host_and_access_failures_keep_their_meaning(self):
        for args in (HOOK_LIST, HISTORY, LIST, GET_POLICY, ATTRIBUTION):
            missing = EXAMPLES["not_found"]
            result = self.invoke(args, missing, status=404, exit_code=1)
            self.assertIn("may not support", result.stderr)
            if args == ATTRIBUTION:
                self.assertIn("Attribution unknown", result.stderr)
            machine = self.invoke(args, missing, status=404, machine=True, exit_code=1)
            self.assertEqual(json.loads(machine.stderr), dict(missing, status=404))
        for args, status, code in (
            (SHOW, 404, "not_found"),
            (DELIVERY, 404, "not_found"),
            (GET_POLICY, 404, "repository_not_found"),
            (HOOK_LIST, 401, "auth_required"),
            (ISSUE, 403, "forbidden"),
        ):
            error = self.invoke(args, dict(code=code, detail="Denied."), status=status, exit_code=1)
            self.assertIn(code, error.stderr)
            self.assertNotIn("may not support", error.stderr)
        self.invoke(CREATE_ISSUE, COLLAB["created_issue"])
        self.invoke(CREATE, EXAMPLE["pull"], status=201)

    def test_rejections_use_codes_and_never_resubmit(self):
        for args, status, code, hint in (
            (RETRY, 409, "delivery_unavailable", "hook show 7 26"),
            (SUBSCRIBE, 409, "destination_changed", "hook list 7"),
            (SUBSCRIBE, 409, "subscription_exists", "hook list 7"),
            (ISSUE, 409, "visibility_changed", "new request ID"),
            (SET_POLICY, 409, "policy_changed", "contribution policy 7"),
            (ISSUE, 403, "automation_declined", "contribution policy 7"),
            (DECIDE, 409, "contribution_stale", "still reject"),
            (DECIDE, 409, "contribution_decided", "contribution show 7 27"),
            (PULL, 409, "revision_changed", "branches 7"),
            (PULL, 404, "ref_not_found", "branches 7"),
            (ISSUE, 409, "request_id_conflict", "request_id_conflict"),
            (ISSUE, 413, "limit_exceeded", "limit_exceeded"),
        ):
            with self.subTest(code=code):
                reply = dict(EXAMPLES[code], detail="Host-specific message.")
                error = self.invoke(args, reply, status=status, exit_code=1)
                self.assertIn(hint, error.stderr)
                self.assertNotIn("Outcome unknown", error.stderr)
                if code == "automation_declined":
                    self.assertNotIn("gp repo show", error.stderr)

    def test_structured_recovery_refusal_does_not_suggest_replaying(self):
        refusal = json.loads((FIXTURES / "landing.json").read_text())["recovery_required"]
        error = self.invoke(PULL, refusal, status=503, exit_code=1)
        self.assertIn("operator for repository 7", error.stderr)
        self.assertNotIn("Outcome unknown", error.stderr)
        error = self.invoke(PULL, dict(refusal, detail=None), status=503, exit_code=1)
        self.assertIn("Outcome unknown", error.stderr)

    def test_malformed_write_responses_are_uncertain(self):
        for args, status, reply, exit_code in (
            (SUBSCRIBE, 201, {"id": 3}, 3),
            (ISSUE, 200, {"id": True}, 3),
            (RETRY, 200, {"ok": 1}, 3),
            (DECIDE, 200, dict(ok=True, state="accepted"), 3),
            (REMOVE, 307, None, 1),
            (PULL, 403, {"detail": TOKEN}, 1),
            (SET_POLICY, 503, dict(code="service_unavailable", detail="Unavailable."), 1),
        ):
            with self.subTest(command=args[:2], status=status):
                result = self.invoke(args, reply, status=status, exit_code=exit_code, machine=True)
                notice, error = map(json.loads, result.stderr.splitlines())
                self.assertEqual(error["request_id"], notice["request_id"])
                self.assertIn("Outcome unknown", error["detail"])
                self.assertIn("--request-id " + notice["request_id"], error["detail"])
