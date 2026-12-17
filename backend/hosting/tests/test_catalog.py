"""Check the public catalog against the host's independent route declarations."""

import json
import re
from itertools import combinations
from pathlib import Path

from django.test import SimpleTestCase
from django.urls import resolve

from hosting import accounts, urls
from hosting.access import SLUG
from hosting.actions.environments import ROUTE_NAME as ENVIRONMENT_NAME
from hosting.actions.variables import ROUTE_NAME
from hosting.collaboration import ID

GROUP = re.compile(r"(?P<slash>\(\?:/)?\(\?P<(\w+)>([^()]+)\)\)?(\?)?")
PLACEHOLDER = re.compile(r"\{(\w+)\}")


def expand(pattern):
    """Expand the named alternatives and optional suffixes used in hosting.urls."""
    match = GROUP.search(pattern)
    if not match:
        yield pattern.replace("<str:token_id>", "{token_id}").replace("<str:claim_id>", "{claim_id}")
        return
    slash, key, choices, optional = match.groups()
    if choices in (ID, SLUG, ROUTE_NAME, ENVIRONMENT_NAME):
        variants = ["{id}" if key == "pk" else "{" + key + "}"]
    else:
        variants = [("/" if slash else "") + choice for choice in choices.split("|")]
    if optional:
        variants.append("")
    for variant in variants:
        yield from expand(pattern[: match.start()] + variant + pattern[match.end() :])


def segment(value):
    match = PLACEHOLDER.fullmatch(value)
    if not match:
        return re.escape(value)
    name = match[1]
    if name in ("user", "owner", "name", "variable", "secret"):
        return SLUG
    if name in ("id", "number") or name.endswith("_id"):
        return ID
    raise AssertionError(value)


def overlap(first, second):
    left, right = first.split("/"), second.split("/")
    if len(left) != len(right):
        return False
    # Both kinds of variable can match 1. With a literal, that literal must match both.
    for a, b in zip(left, right, strict=True):
        witness = a if "{" not in a else b if "{" not in b else "1"
        if not (re.fullmatch(segment(a), witness) and re.fullmatch(segment(b), witness)):
            return False
    return True


def handler(view):
    return view.__module__.removeprefix("hosting.") + "." + view.__name__


def expected_access(view, method, params):
    if (
        view == "community.inbox"
        or method == "POST"
        and view in ("community.discussions", "community.answer", "community.replies")
    ):
        return "participant"
    if view == "spaces.views.issue":
        return "session"
    if view.startswith("spaces.") and view != "spaces.views.mode":
        return "account"
    if view.startswith("proposals."):
        return "account"
    if view == "accounts.session":
        return "recovery" if params["action"] == "login" else "session"
    if method == "GET":
        if view == "distribution.file_detail" and "root" in params:
            return "member"
        groups = {
            "public": {
                "actions.views.capabilities",
                "appearance.themes",
                "catalog.schema",
                "discovery.explore",
                "discovery.person",
                "discovery.resolve",
                "code_search.search",
            },
            "account": {
                "library.feed",
                "appearance.preferences",
                "discovery.pins",
                "artifacts.space_listing",
                "artifacts.space_detail",
                "accounts.tokens",
                "automation.tokens",
                "forks.pending",
            },
            "bearer": {"accounts.identity"},
            "member": {
                "actions.views.collection",
                "actions.views.detail",
                "actions.views.repo_events",
                "actions.views.caches",
                "actions.views.cache_usage",
                "actions.views.variables_list",
                "actions.views.variable",
                "actions.views.environments_list",
                "actions.views.environment",
                "actions.views.environment_variables",
                "actions.views.environment_variable",
                "actions.views.secrets_list",
                "actions.views.environment_secrets",
                "actions.views.pending_deployments",
                "actions.views.runs",
                "actions.views.run_detail",
                "actions.views.run_dependencies",
                "actions.views.run_logs",
                "actions.views.run_artifacts",
                "actions.views.run_artifact_content",
                "actions.views.deployments_list",
                "actions.views.deployment_detail",
                "actions.views.pull_required_jobs",
                "actions.views.pull_fork_approvals",
                "api.repos",
                "advice.policy",
                "advice.entries",
                "artifacts.listing",
                "artifacts.detail",
                "automation.definitions",
                "automation.definition",
                "automation.runs",
                "automation.run",
                "automation.checks",
                "collaboration.notifications",
                "contributions.policy",
                "contributions.submissions",
                "library.library",
                "library.recent",
                "discovery.activity",
                "discovery.starred",
                "discovery.stargazers",
                "distribution.attachments",
            },
            "collaborate": {"advice.preview", "contributions.detail"},
            "push": {"projects.picker"},
            "owner": {
                "actions.views.sources",
                "actions.views.required_jobs",
                "automation.requirements",
                "mirrors.views.collection",
                "integrations.extensions",
                "integrations.hooks",
                "integrations.deliveries",
                "landing.policy",
                "membership.access",
                "membership.audit",
            },
        }
        default = "read"
    else:
        groups = {
            "recovery": {"accounts.recover"},
            "session": {
                "accounts.tokens",
                "accounts.revoke",
                "accounts.recovery",
                "automation.tokens",
                "automation.revoke",
            },
            "account": {
                "api.repos",
                "discovery.profile",
                "appearance.preferences",
                "discovery.pins",
                "discovery.star",
                "forks.create",
                "forks.cancel",
                "membership.requests",
            },
            "bearer": {
                "actions.views.supervisor_poll",
                "actions.views.supervisor_permit",
                "actions.views.supervisor_heartbeat",
                "actions.views.supervisor_observe",
            },
            "push": {
                "actions.views.dispatch",
                "actions.views.repo_dispatch",
                "actions.views.run_cancel",
                "actions.views.run_rerun",
                "actions.views.run_artifact_promote",
                "actions.views.pull_fork_approvals",
                "community.control",
                "api.pulls",
                "artifacts.promote",
                "automation.dispatch",
                "automation.pull_run",
                "automation.rerun",
                "automation.cancel",
                "distribution.releases",
                "distribution.assets",
                "distribution.packages",
                "issues.state",
                "issues.links",
                "landing.command",
                "projects.projects",
                "projects.change",
            },
            "owner": {
                "actions.views.validate",
                "actions.views.approve",
                "actions.views.disable",
                "actions.views.source_accept",
                "actions.views.source_revoke",
                "actions.views.variable",
                "actions.views.cache_delete",
                "actions.views.variable_delete",
                "actions.views.environment",
                "actions.views.environment_delete",
                "actions.views.environment_variable",
                "actions.views.environment_variable_delete",
                "actions.views.secret",
                "actions.views.secret_delete",
                "actions.views.environment_secret",
                "actions.views.environment_secret_delete",
                "actions.views.deployment_resolve",
                "actions.views.sources",
                "actions.views.required_jobs",
                "community.settings",
                "advice.policy",
                "automation.definitions",
                "automation.validate",
                "automation.disable",
                "automation.requirements",
                "contributions.policy",
                "discovery.rename",
                "mirrors.views.collection",
                "integrations.hooks",
                "mirrors.views.actions",
                "integrations.remove",
                "integrations.retry",
                "landing.policy",
                "landing.checks",
                "membership.access",
                "membership.visibility",
                "membership.teams",
                "membership.members",
                "membership.decision",
            },
        }
        default = "collaborate"
    return next((access for access, views in groups.items() if view in views), default)


def expected_replay(view, method):
    if method == "GET" or view in {
        "spaces.plans.preview",
        "accounts.session",
        "accounts.revoke",
        "automation.revoke",
        "accounts.recover",
        "accounts.recovery",
        "api.repos",
        "actions.views.validate",
        "actions.views.supervisor_poll",
        "actions.views.supervisor_permit",
        "actions.views.supervisor_heartbeat",
        "actions.views.supervisor_observe",
        "automation.validate",
    }:
        return "none"
    if view in ("accounts.tokens", "automation.tokens", "spaces.views.issue"):
        return "issuance"
    return {"api.pulls": "pull", "api.comments": "comment"}.get(view, "receipt")


class CatalogTests(SimpleTestCase):
    def setUp(self):
        self.rows = self.client.get("/api/v1/schema").json()["operations"]

    def test_routes_methods_and_authority(self):
        expected = []
        for pattern in urls.urlpatterns:
            route = str(pattern.pattern).removeprefix("^").removesuffix(r"\Z")
            if not route.startswith("api/v1/"):
                continue
            for path in expand(route.removeprefix("api/v1")):
                concrete = PLACEHOLDER.sub("1", path)
                match = resolve("/api/v1" + concrete)
                self.assertIs(match.func, pattern.callback, path)
                methods = match.func.methods
                if match.func is accounts.session:
                    methods = ("GET",) if match.kwargs["action"] == "session" else ("POST",)
                expected.extend((path, method) for method in methods)
        keys = [(row["path"], row["method"]) for row in self.rows]
        self.assertEqual(keys, sorted(expected))
        self.assertEqual(len(keys), len(set(keys)))
        for row in self.rows:
            path, method = row["path"], row["method"]
            match = resolve("/api/v1" + PLACEHOLDER.sub("1", path))
            view = handler(match.func)
            self.assertEqual(row["access"], expected_access(view, method, match.kwargs), row)
            self.assertEqual(row["replay"], expected_replay(view, method), row)
        for (a, method), (b, other) in combinations(keys, 2):
            if method == other:
                self.assertFalse(overlap(a, b), (method, a, b))

    def test_actions_cache_management(self):
        path = "/repos/{id}/actions/caches"
        rows = {row["path"]: row for row in self.rows if row["path"].startswith(path)}
        listing = rows[path]
        usage = rows[path + "/usage"]
        delete = rows[path + "/{cache_id}/delete"]
        self.assertEqual((listing["query"], listing["response"]), (["before"], "items"))
        self.assertEqual((usage["query"], usage["response"]), ([], "object"))
        self.assertEqual(delete["body"], ["request_id"])
        self.assertTrue(listing["client"] and usage["client"])
        self.assertFalse(delete["client"])

    def test_actions_artifact_download(self):
        path = "/repos/{id}/actions/runs/{run_id}/artifacts/{artifact_id}/content"
        (row,) = [row for row in self.rows if row["path"] == path]
        self.assertEqual((row["method"], row["access"], row["response"]), ("GET", "member", "bytes"))
        self.assertEqual(row["query"], [])
        self.assertFalse(row["client"])

    def test_session_methods(self):
        for action, statuses in (
            ("session", (200, 404)),
            ("login", (404, 400)),
            ("logout", (404, 401)),
        ):
            path = "/api/v1/" + action
            self.assertEqual(
                (self.client.get(path).status_code, self.client.post(path).status_code), statuses
            )

    def test_write_fields_against_workflow_examples(self):
        fixtures = Path(__file__).resolve().parents[3] / "wiki/fixtures"
        bodies = {row["path"]: row["body"] for row in self.rows if row["method"] == "POST"}
        for contract, cases in (
            (
                "mirrors",
                {
                    "mirrors": "create",
                    "mirrors/{mirror_id}/approve": "approve",
                    "mirrors/{mirror_id}/reconnect": "reconnect",
                    **{
                        "mirrors/{mirror_id}/" + action: "control"
                        for action in ("preview", "sync", "pause", "remove")
                    },
                },
            ),
            (
                "community",
                {
                    "community": "settings",
                    "discussions": "create",
                    "discussions/{number}/replies": "reply",
                    "discussions/{number}/answer": "answer",
                    "discussions/{number}/moderate": "moderate",
                    "fork-pulls": "publish",
                    "pulls/{number}/fork-revisions": "update",
                },
            ),
            (
                "advice",
                {
                    "advice-policy": "set",
                    "pulls/{number}/advice": "share",
                },
            ),
            (
                "runs",
                {
                    "automation/workflows": "publish",
                    "automation/workflows/{workflow_id}/dispatch": "dispatch",
                    "pulls/{number}/runs": "pull_dispatch",
                },
            ),
            (
                "integrations",
                {
                    "integrations/hooks": "subscribe",
                    "integrations/hooks/{hook_id}/remove": "remove",
                    "integrations/contribution-policy": "set_policy",
                    "integrations/contributions": "submit",
                    "integrations/contributions/{contribution_id}/decide": "decision",
                    "integrations/deliveries/{delivery_id}/retry": "retry",
                },
            ),
        ):
            examples = json.loads((fixtures / (contract + ".json")).read_bytes())
            for route, example in cases.items():
                self.assertEqual(bodies["/repos/{id}/" + route], sorted(examples[example]), route)

    def test_descriptors(self):
        for row in self.rows:
            path = row["path"]
            for key in ("query", "body", "fields"):
                self.assertEqual(row[key], sorted(set(row[key])))
            self.assertEqual(bool(row["fields"]), "fields" in row["query"])
            if row["method"] == "GET":
                self.assertEqual(row["body"], [])
                self.assertEqual(row["response"] == "bytes", path.endswith("/content"))
            else:
                self.assertFalse(row["query"])
                self.assertEqual(row["response"], "object")
                if path.endswith(("/attachments", "/assets", "/packages", "/files")):
                    self.assertEqual(row["body"], ["$bytes"])
                elif row["replay"] == "issuance":
                    self.assertIn("issuance_id", row["body"])
                else:
                    self.assertEqual("request_id" in row["body"], row["replay"] != "none")
            if path in ("/library", "/library/stars"):
                self.assertEqual(
                    row["paging"],
                    {"cursor": "page", "order": "ascending", "max": 25, "opt_in": False},
                )
                self.assertEqual(row["response"], "object")
                self.assertEqual(
                    row["query"],
                    sorted(
                        "q owner ownership role visibility kind language min_stars days sort page".split()
                    ),
                )
            elif "after" in row["query"]:
                self.assertEqual(
                    row["paging"],
                    {"cursor": "after", "order": "ascending", "max": 1000, "opt_in": False},
                )
                self.assertEqual(row["response"], "object")
            elif "before" in row["query"]:
                ranked = path == "/search/code"
                size = (
                    5
                    if ranked
                    else 25
                    if row["fields"]
                    or path.endswith(("/advice", "/community-inbox", "/discussions"))
                    else 50
                )
                self.assertEqual(
                    row["paging"],
                    {
                        "cursor": "before",
                        "order": "ranked" if ranked else "descending",
                        "max": size,
                        "opt_in": bool(row["fields"]),
                    },
                )
                self.assertEqual(row["response"], "items")
            else:
                self.assertIsNone(row["paging"])
