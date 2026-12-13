"""Personal discovery through the CLI and a local HTTP stand-in."""

import json
import shlex
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

from test_gp import FIXTURES, LoopbackCase
from test_tooling import IDENTITY, OTHER, SCHEMA, WORK

EXAMPLES = json.loads((FIXTURES / "personal-discovery.json").read_bytes())
LIBRARY = EXAMPLES["library"]
OWNED, PRIVATE = LIBRARY["items"]
STAR = EXAMPLES["stars"]["items"][0]
FEED = EXAMPLES["feed"]
SUGGESTION = FEED["items"][0]
OVERVIEW = EXAMPLES["overview"]
SAVE = EXAMPLES["save_pins"]
REPOS = ["library", "repos"]
STARS = ["library", "stars"]
PINS = ["pins", "show"]
SET = ["pins", "set", "--version", "0", "--ids", "8,10", "--confirm-public"]
PUBLIC = ["--anonymous", "profile", "pins", "lab"]
ROOT = ["--anonymous", "overview", "10", "--ref", "main"]
MISSING = dict(code="not_found", detail="Not found.")
PAGING = dict(cursor="page", order="ascending", max=25, opt_in=False)


def numbered(row, rid):
    repo = row["repo"]
    name = f"{repo['name']}-{rid}"
    url = f"http://127.0.0.1:8000/git/{repo['owner']}/{name}.git"
    return dict(row, repo=dict(repo, id=rid, name=name, clone_url=url))


def schema(path, **changes):
    descriptor = dict(
        SCHEMA["operations"][1],
        path=path,
        response="object",
        fields=[],
        paging=PAGING,
        query=[
            "days",
            "kind",
            "language",
            "min_stars",
            "owner",
            "ownership",
            "page",
            "q",
            "role",
            "sort",
            "visibility",
        ],
    )
    return dict(SCHEMA, operations=[dict(descriptor, **changes)])


class PersonalTests(LoopbackCase):
    def test_shared_examples_and_credentials(self):
        for args, path, key in (
            (REPOS, "/library", "library"),
            (STARS, "/library/stars", "stars"),
            (["recent"], "/recent", "recent"),
            (["feed"], "/feed", "feed"),
            (PINS, "/account/pins", "editor"),
            (PUBLIC, "/people/lab/pins", "guest_pins"),
            (ROOT, "/repos/10/overview", "overview"),
        ):
            with self.subTest(args=args):
                reply = EXAMPLES[key]
                result = self.invoke(args, reply, machine=True)
                self.assertEqual(json.loads(result.stdout), reply)
                method, target, params, headers, body = self.server.calls[0]
                self.assertEqual((method, target, body), ("GET", "/api/v1" + path, None))
                self.assertEqual(params, {"ref": ["main"]} if args == ROOT else {})
                self.assertEqual("Authorization" in headers, "--anonymous" not in args)
                if "--anonymous" not in args:
                    self.invoke(["--anonymous", *args], exit_code=2)
                    self.invoke(args, GIT_PLATFORM_TOKEN=None, exit_code=2)

    def test_api_checks_object_pages(self):
        page = dict(EXAMPLES["stars"], page=2, total=26)
        args = ["api", "/library/stars", "--query", "page=2"]
        catalog = schema("/library/stars")
        result = self.invoke(args, catalog, followups=[(200, page)], calls=2)
        self.assertEqual(json.loads(result.stdout), page)
        self.assertEqual(self.server.calls[-1][2], {"page": ["2"]})
        self.invoke([*args, "--paginate"], catalog, calls=1, exit_code=2)
        for bad in (dict(page, page=True), dict(page, total=27), dict(page, next=3)):
            failed = self.invoke(args, catalog, calls=2, followups=[(200, bad)], exit_code=3)
            self.assertEqual(json.loads(failed.stderr)["code"], "invalid_response")
        first = dict(page, items=[numbered(STAR, i) for i in range(11, 36)], page=1, next=2)
        for bad in (
            dict(first, next=None),
            dict(first, next=True),
            dict(first, next=2.0),
            dict(first, next=3),
            dict(first, total=25),
            dict(first, items=first["items"] + [STAR]),
        ):
            self.invoke(args[:2], catalog, calls=2, followups=[(200, bad)], exit_code=3)
        self.invoke(args[:2], catalog, calls=2, followups=[(200, first)])
        self.invoke(
            [*args[:2], "--query", "page=3"],
            catalog,
            calls=2,
            followups=[(200, dict(page, page=3, items=[]))],
        )

    def test_all_filters_and_repeatable_next_page(self):
        params = dict(
            q="ALEX/EX",
            owner="alex",
            ownership="others",
            role="visitor",
            visibility="public",
            kind="fork",
            language="rust",
            min_stars="1",
            days="90",
            sort="changed",
            page="2",
        )
        flags = [f"--{key.replace('_', '-')}={value}" for key, value in params.items()]
        rows = [numbered(STAR, i) for i in range(11, 36)]
        page = dict(items=rows, page=2, next=3, total=51, unknown=60)
        output = self.invoke([*STARS, *flags], page).stdout
        self.assertEqual(self.server.calls[0][2], {k: [v] for k, v in params.items()})
        for expected in (
            "Page: 2",
            "Matches: 51",
            "Unknown language estimates: 60",
            "Release published at 2026-12-12T18:09:00Z",
            "rust (9)",
        ):
            self.assertIn(expected, output)
        retry = shlex.split(output.split("Next page: ")[1])
        self.assertEqual(retry[:3], ["gp", *STARS])
        self.invoke(retry[1:], dict(page, page=3, items=[STAR], next=None))
        params["page"] = "3"
        self.assertEqual(self.server.calls[0][2], {k: [v] for k, v in params.items()})
        self.invoke([*REPOS, "--language", "python"], EXAMPLES["python"])
        self.invoke([*REPOS, "--page", "999999999"], dict(LIBRARY, items=[], page=999999999))
        self.invoke([*STARS, "--q=-'&%+"], dict(EXAMPLES["stars"], total=0, items=[]))
        self.assertEqual(self.server.calls[0][2], {"q": ["-'&%+"]})

    def test_query_and_pin_usage_errors_before_network(self):
        for args in (
            [*REPOS, "--sort", "starred"],
            [*STARS, "--min-stars", "01"],
            [*REPOS, "--min-stars", "1" * 19],
            [*REPOS, "--owner", "Alex"],
            [*STARS, "--days", "10"],
            [*REPOS, "--language", "py"],
            [*REPOS, "--q", "a", "--q", "b"],
            ["recent", "--q", " "],
            ["recent", "--q", "a" * 130],
            ["feed", "--page", "1"],
            [*PUBLIC, "--before", "1"],
            [*ROOT[:-1], "../main"],
            ["pins", "set", "--ids", "8"],
            SET[:4],
            [*SET, "--clear"],
            [*SET[:4], "--clear", "--confirm-public"],
            [*SET, "--ids", "10"],
            [*SET, "--request-id", "invalid"],
            [*SET[:3], "01", "--clear"],
            ["--anonymous", *SET],
            [
                "api",
                "/account/pins",
                "--method",
                "POST",
                "--input",
                "-",
                "--request-id",
                SAVE["request_id"],
            ],
        ):
            with self.subTest(args=args):
                self.invoke(args, exit_code=2)
        for ids in (
            "",
            "0",
            "1,",
            "8, 10",
            "1,1",
            "01",
            "1" * 19,
            ",".join(map(str, range(1, 14))),
        ):
            self.invoke([*SET[:5], ids], exit_code=2)
        for page in ("0", "01", "١", "1" * 10):
            self.invoke([*REPOS, "--page", page], exit_code=2)
            self.invoke(
                ["api", "/library", "--query", "page=" + page],
                schema("/library"),
                calls=1,
                exit_code=2,
            )

    def test_catalog_descriptor_is_specific_to_library(self):
        for catalog in (
            schema("/library", paging=None),
            schema("/library", response="items"),
            schema("/library", paging=dict(PAGING, order="descending")),
            schema("/library", paging=dict(PAGING, opt_in=True)),
            schema("/library", paging=dict(PAGING, max=50)),
            schema("/other"),
        ):
            self.invoke(["api", catalog["operations"][0]["path"]], catalog, calls=1, exit_code=2)

    def test_malformed_envelopes_never_print_partial_results(self):
        for bad in (
            dict(LIBRARY, other=0),
            dict(LIBRARY, page=True),
            dict(LIBRARY, page=2),
            dict(LIBRARY, next=False),
            dict(LIBRARY, next=2),
            dict(LIBRARY, total=-1),
            dict(LIBRARY, total=True),
            dict(LIBRARY, total=1),
            dict(LIBRARY, total=26),
            dict(LIBRARY, unknown=False),
            dict(LIBRARY, unknown=-1),
            dict(LIBRARY, items={}),
            dict(LIBRARY, items=[{}, None]),
            {k: v for k, v in LIBRARY.items() if k != "next"},
        ):
            with self.subTest(keys=bad.keys()):
                self.invoke(REPOS, bad, exit_code=3)
                result = self.invoke(
                    ["api", "/library"],
                    schema("/library"),
                    followups=[(200, bad)],
                    calls=2,
                    exit_code=3,
                )
                self.assertEqual(json.loads(result.stderr)["code"], "invalid_response")

    def test_order_coverage_and_row_integrity(self):
        star2 = dict(OWNED, starred=True)
        stars = dict(LIBRARY, items=[STAR, star2], unknown=0)
        # Star IDs are opaque. An ascending repository ID pair is valid here.
        self.invoke(STARS, stars)
        self.invoke([*STARS, "--sort", "stars"], stars, exit_code=3)
        self.invoke([*STARS, "--sort", "name"], dict(stars, items=[star2, STAR]), exit_code=3)
        newer = dict(star2, change=dict(kind="push", at="2026-12-12T18:09:00.100Z"))
        self.invoke([*STARS, "--sort", "changed"], dict(stars, items=[STAR, newer]), exit_code=3)
        self.invoke([*STARS, "--sort", "changed"], dict(stars, items=[newer, STAR]))
        self.invoke([*REPOS, "--language", "rust"], EXAMPLES["python"], exit_code=3)
        self.invoke([*REPOS, "--days", "7"], LIBRARY, exit_code=3)
        for bad in (
            dict(LIBRARY, items=[PRIVATE, OWNED]),
            dict(LIBRARY, unknown=0),
            dict(LIBRARY, unknown=2),
            dict(LIBRARY, items=[PRIVATE, PRIVATE], unknown=2),
            EXAMPLES["stars"],
        ):
            self.invoke(REPOS, bad, exit_code=3)
        for changes in (
            dict(stars=False),
            dict(starred=1),
            dict(fork=0),
            dict(change={"kind": "push"}),
            dict(change=dict(kind="push", at="2026-02-29T18:09:00Z")),
            dict(change=dict(OWNED["change"], kind="unexpected")),
            dict(languages=[dict(language="python", files=True)]),
            dict(languages=[dict(language="java", files=50_001)]),
            dict(languages=OWNED["languages"][::-1]),
            dict(languages=OWNED["languages"] * 2),
            dict(repo=dict(OWNED["repo"], id=True)),
            dict(repo=dict(OWNED["repo"], clone_url="x")),
        ):
            with self.subTest(changes=changes):
                self.invoke(
                    REPOS, dict(LIBRARY, items=[dict(OWNED, **changes), PRIVATE]), exit_code=3
                )

    def test_named_account_and_scoped_owner(self):
        home = Path(self.enterContext(TemporaryDirectory()))
        env = dict(HOME=str(home), GIT_PLATFORM_TOKEN_WORK=OTHER)
        self.invoke(
            ["account", "add", "WORK", "--user", "lab", "--origin", self.origin], IDENTITY, **env
        )
        identity = dict(IDENTITY, scope="read", repo_id=10)
        owner = dict(
            OWNED["repo"],
            role="reader",
            can_collaborate=False,
            can_push=False,
            can_administer=False,
        )
        page = dict(EXAMPLES["python"], items=[dict(OWNED, repo=owner)], unknown=0)
        result = self.invoke(
            [*WORK, *REPOS, "--ownership", "mine", "--role", "reader"],
            identity,
            followups=[(200, page)],
            calls=2,
            **env,
        )
        self.assertIn("reader (read-only)", result.stdout)
        self.assertTrue(
            all(call[3]["Authorization"] == "Bearer " + OTHER for call in self.server.calls)
        )
        self.invoke(
            [*WORK, *REPOS], identity, followups=[(200, LIBRARY)], calls=2, exit_code=3, **env
        )
        self.invoke(
            [*WORK, *SET],
            IDENTITY,
            followups=[(200, EXAMPLES["saved"]), (200, EXAMPLES["editor"])],
            calls=3,
            **env,
        )
        self.assertEqual([c[0] for c in self.server.calls], ["GET", "POST", "GET"])
        self.assertTrue(
            all(call[3]["Authorization"] == "Bearer " + OTHER for call in self.server.calls)
        )
        self.invoke([*WORK, *SET], dict(IDENTITY, user="alex"), calls=1, exit_code=2, **env)
        self.assertEqual(self.server.calls[0][1], "/api/v1/account/identity")
        self.invoke([*WORK, *PUBLIC], EXAMPLES["guest_pins"], **env)
        self.assertNotIn("Authorization", self.server.calls[0][3])
        denied = dict(code="forbidden", detail="Forbidden.")
        error = self.invoke(
            [*WORK, "feed"], identity, followups=[(403, denied)], calls=2, exit_code=1, **env
        )
        self.assertIn("unrestricted", error.stderr)

    def test_recent_and_feed(self):
        output = self.invoke(["recent"], EXAMPLES["recent"]).stdout
        self.assertIn("Last change unknown", output)
        self.assertIn("Branch or tag pushed at 2026-12-12T18:07:00.123Z", output)
        self.invoke(["recent", "--q", "GUIDE"], dict(items=[OWNED], more=False))
        self.assertEqual(self.server.calls[0][2], {"q": ["GUIDE"]})
        rows = [numbered(PRIVATE, i) for i in range(15, 0, -1)]
        self.assertIn("gp recent --q", self.invoke(["recent"], dict(items=rows, more=True)).stdout)
        for bad in (
            dict(items=rows[::-1], more=True),
            dict(items=[*rows, OWNED], more=True),
            dict(items=[], more=True),
            dict(items=[], more=1),
            dict(items=[STAR, STAR], more=False),
        ):
            self.invoke(["recent"], bad, exit_code=3)
        self.assertIn(
            "python, typescript", self.invoke(["feed"], FEED).stdout.split("Shared with")[1]
        )
        empty = dict(FEED, items=[], signals=[], unknown_sources=3, unknown_candidates=5)
        output = self.invoke(["feed"], empty).stdout
        self.assertIn("3 sources, 5 candidates", output)
        self.assertIn("gp explore", output)
        second = dict(
            SUGGESTION,
            repo=STAR["repo"],
            languages=OWNED["languages"][:1],
            overlap=["python"],
            change=STAR["change"],
        )
        self.invoke(["feed"], dict(FEED, items=[SUGGESTION, second]))
        full = [numbered(SUGGESTION, i) for i in range(1, 27)]
        self.invoke(["feed"], dict(FEED, items=full[:25]))
        for bad in (
            dict(FEED, items=full),
            dict(FEED, items=[second, SUGGESTION]),
            dict(FEED, signals=FEED["signals"][::-1]),
            dict(FEED, unknown_candidates=True),
            dict(FEED, unknown_sources=-1),
            dict(FEED, items=[dict(SUGGESTION, starred=True)]),
            dict(FEED, items=[dict(SUGGESTION, overlap=["python"])]),
            dict(FEED, items=[dict(SUGGESTION, languages=None)]),
            dict(FEED, items=[dict(SUGGESTION, repo=PRIVATE["repo"])]),
        ):
            self.invoke(["feed"], bad, exit_code=3)

    def test_pin_receipts_consent_and_exact_retry(self):
        lost = self.invoke(SET, status=None, exit_code=3, machine=True)
        notice, error = map(json.loads, lost.stderr.splitlines())
        key = notice["request_id"]
        self.assertEqual(UUID(key).version, 4)
        self.assertEqual(error["request_id"], key)
        self.assertIn("--request-id " + key, error["detail"])
        for word in ("profile", "public", "current and future biography", "anyone"):
            self.assertIn(word, notice["warning"].lower())
        body = self.server.calls[0][-1]
        self.assertEqual(body, dict(SAVE, request_id=key))
        retry = [*SET, "--request-id", key]
        result = self.invoke(retry, EXAMPLES["saved"], machine=True)
        self.assertEqual(json.loads(result.stdout), {"ok": True})
        self.assertEqual(self.server.calls[0][-1], body)
        self.assertEqual(json.loads(result.stderr), notice)
        for response, status, exit_code in (
            ({"ok": 1}, 200, 3),
            ({"code": "service_unavailable", "detail": "Try later."}, 503, 1),
        ):
            result = self.invoke(retry, response, status=status, exit_code=exit_code)
            self.assertIn("Outcome unknown", result.stderr)
            self.assertIn(key, result.stderr)
        for selection, ids in ((["--clear"], ""), (["--ids", "10,8"], "10,8")):
            result = self.invoke(
                ["pins", "set", "--version", "1", *selection, "--request-id", SAVE["request_id"]],
                EXAMPLES["saved"],
                machine=True,
            )
            self.assertEqual(self.server.calls[0][-1], dict(SAVE, ids=ids, version="1", confirm=""))
            self.assertEqual(json.loads(result.stderr), {"request_id": SAVE["request_id"]})

    def test_saved_order_refresh_and_conflicts(self):
        result = self.invoke(SET, EXAMPLES["saved"], calls=2, followups=[(200, EXAMPLES["editor"])])
        self.assertIn("biography", result.stderr)
        self.assertEqual(
            [call[:2] for call in self.server.calls],
            [("POST", "/api/v1/account/pins"), ("GET", "/api/v1/account/pins")],
        )
        self.assertIn("Version: 1", result.stdout)
        self.assertLess(result.stdout.index("alex/example"), result.stdout.index("lab/guide"))
        result = self.invoke(SET, EXAMPLES["saved"], calls=2, followups=[(404, MISSING)])
        self.assertIn("Pins saved", result.stdout)
        self.assertIn("Refresh failed", result.stderr)
        self.assertIn("gp pins show", result.stderr)
        for code in ("pins_changed", "pin_unavailable"):
            result = self.invoke(SET[:-1], EXAMPLES[code], status=409, exit_code=1)
            self.assertIn("gp pins show", result.stderr)
            self.assertNotIn("--confirm-public", result.stderr)
        public = EXAMPLES["guest_pins"]
        for bad in (
            dict(public, version=1),
            dict(items=public["items"] * 2),
            dict(items=[PRIVATE["repo"]]),
            EXAMPLES["editor"],
        ):
            self.invoke(PUBLIC, bad, exit_code=3)
        self.invoke(PINS, dict(EXAMPLES["editor"], version=True), exit_code=3)
        pins = [numbered(OWNED, i)["repo"] for i in range(1, 14)]
        self.invoke(PINS, dict(version=1, items=pins[:12]))
        self.invoke(PINS, dict(version=1, items=pins), exit_code=3)
        self.assertIn("No public pins", self.invoke(PINS, dict(version=0, items=[])).stdout)

    def test_overview_preview_and_tree_are_one_verified_result(self):
        entry = dict(name="file\x1b[31m\n", kind="blob")
        readme = dict(OVERVIEW["readme"], text="# Hi\n\x1b[2J\u202etest\n")
        data = dict(OVERVIEW, items=[*OVERVIEW["items"], entry], readme=readme)
        out = self.invoke(ROOT, data).stdout
        self.assertLess(out.index("# Hi"), out.index("blob  README"))
        self.assertNotIn("\x1b", out)
        self.assertNotIn("\u202e", out)
        self.assertIn(r"file\x1b[31m\n", out)
        self.assertIn("unsupported", self.invoke(ROOT, EXAMPLES["skipped"]).stdout)
        self.assertIn("No README", self.invoke(ROOT, dict(OVERVIEW, readme=None, items=[])).stdout)
        for kind in ("binary", "too_large", "unavailable"):
            page = dict(OVERVIEW, readme=dict(readme, text=None, kind=kind))
            self.assertIn(kind, self.invoke(ROOT, page).stdout)
        for bad in (
            dict(OVERVIEW, oid="x"),
            dict(OVERVIEW, readme=None),
            dict(OVERVIEW, readme=dict(readme, name="README")),
            dict(OVERVIEW, readme=dict(readme, kind="binary")),
            dict(OVERVIEW, readme=dict(readme, text="é" * 262145)),
            dict(OVERVIEW, items=[dict(entry, name="../file")], readme=None),
            dict(EXAMPLES["skipped"], readme=readme),
        ):
            self.invoke(ROOT, bad, exit_code=3)

    def test_older_hosts_and_missing_people_do_not_trigger_unfiltered_reads(self):
        for args, hint in (
            ([*REPOS, "--sort", "stars"], "gp repo list"),
            ([*STARS, "--page", "2"], "gp starred"),
            (ROOT, "gp --anonymous tree 10"),
            (["feed"], "gp explore"),
            (PINS, "upgrade"),
            (PUBLIC, "gp --anonymous profile show lab"),
        ):
            result = self.invoke(args, MISSING, status=404, exit_code=1)
            self.assertIn(hint, result.stderr)
            if args == PUBLIC:
                self.assertIn("missing or hidden", result.stderr)
                self.assertIn("host", result.stderr)
            result = self.invoke(args, MISSING, status=404, exit_code=1, machine=True)
            self.assertEqual(json.loads(result.stderr), dict(MISSING, status=404))
        result = self.invoke(ROOT, dict(MISSING, code="ref_not_found"), status=404, exit_code=1)
        self.assertNotIn("upgrade", result.stderr)
        self.assertNotIn("tree", result.stderr)
