#!/usr/bin/env python3
"""Git platform client for loopback HTTP or a trusted HTTPS origin."""

import argparse
import http.client
import json
import os
import re
import shlex
import signal
import ssl
import sys
import uuid
from urllib.parse import urlencode

import gp_advice
import gp_integrations
import gp_runs
from gp_response import (
    COLUMNS,
    DOWNLOADS,
    LANDING_WRITES,
    PUBLICATIONS,
    TARGETS,
    UPLOADS,
    branch_name,
    check_name,
    display_hits,
    dns_host,
    human,
    is_oid,
    package_part,
    relative_path,
    safe,
    sha1,
    slug,
    unique_fields,
    validate,
)
from gp_transfer import (
    UsageError,
    checked_bytes,
    destination,
    prepare_upload,
    publish_file,
    read_upload,
    verified_content,
)

PACKAGE_READS = {"packages", "package", "package_resolve", "package_download"}

PUBLIC_READS = {
    *PACKAGE_READS,
    "contribution_attribution",
    "tags",
    "tag",
    "tag_tree",
    "tag_blob",
    "releases",
    "release",
    "assets",
    "release_download",
    "explore",
    "repo_show",
    "resolve",
    "social",
    "profile",
    "profile_repos",
    "profile_activity",
    "projects",
    "project_show",
    "code_search",
    "branches",
    "tree",
    "blob",
    "search",
    "issues",
    "issue_detail",
    "pulls",
    "detail",
    "files",
    "patch",
    "pull_issues",
    "threads",
    "review",
    "reviews",
    "checks",
    "merges",
    "attempt",
}


class Once(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(self, "seen", False):
            raise UsageError(f"Specify {option_string} only once.")
        self.seen = True
        setattr(namespace, self.dest, True if self.nargs == 0 else values)


class Parser(argparse.ArgumentParser):
    def option(self, flag, **kwargs):
        self.add_argument(flag, action=Once, **kwargs)

    def error(self, message):
        raise UsageError(f"{self.prog} {message}. See {self.prog} --help.")


def positive(value):
    if not re.fullmatch(r"[1-9][0-9]{0,17}", value):
        raise argparse.ArgumentTypeError("expected 1–18 digits without a leading zero")
    return int(value)


def identifier(value):
    if not slug(value):
        raise argparse.ArgumentTypeError("expected a lowercase slug of up to 64 characters")
    return value


def confirmation(value):
    parts = value.split("/")
    if len(parts) != 2 or not all(map(slug, parts)):
        raise argparse.ArgumentTypeError("expected the exact owner/name")
    return value


def oid(value):
    if not is_oid(value):
        raise argparse.ArgumentTypeError("expected a full 40 or 64 digit hex commit ID")
    return value.lower()


def pinned_oid(value):
    if not sha1(value):
        raise argparse.ArgumentTypeError("expected a full lowercase SHA-1 object ID")
    return value


def context(value):
    if not check_name(value):
        raise argparse.ArgumentTypeError("expected a check name matching [a-z0-9][a-z0-9_-]{0,31}")
    return value


def check_list(value):
    if value:
        names = value.split(",")
        if len(names) > 16 or len(names) != len(set(names)):
            raise argparse.ArgumentTypeError("expected at most 16 unique check names")
        for entry in names:
            context(entry)
    return value


def version(value):
    if value != "0":
        positive(value)
    return value


def branch(value):
    if not branch_name(value):
        raise argparse.ArgumentTypeError("expected a branch name of at most 255 UTF-8 bytes")
    return value


def short_text(value):
    if not value.strip() or len(value) > 200:
        raise argparse.ArgumentTypeError("expected nonblank text up to 200 characters")
    return value


def query_text(value):
    if "\r" in value or "\n" in value:
        raise argparse.ArgumentTypeError("search for a single line")
    return short_text(value)


def explore_query(value):
    if not re.fullmatch(r"[ -~]{1,129}", value) or not value.strip():
        raise argparse.ArgumentTypeError("expected 1–129 nonblank printable ASCII characters")
    return value


def project_name(value):
    if not value.strip() or len(value) > 80:
        raise argparse.ArgumentTypeError("expected a nonblank project name up to 80 characters")
    return value


def biography(value):
    if len(value) > 500:
        raise argparse.ArgumentTypeError("expected a public bio up to 500 characters")
    return value


def description(value):
    if len(value) > 4000:
        raise argparse.ArgumentTypeError("expected at most 4,000 characters")
    return value


def message(value):
    if not value.strip():
        raise argparse.ArgumentTypeError("expected a nonblank message")
    return description(value)


def canonical_uuid(value):
    if str(uuid.UUID(value)) != value:
        raise argparse.ArgumentTypeError("expected a canonical lowercase UUID")
    return value


def retryable(parser, *, canonical=False):
    parser.option(
        "--request-id",
        type=canonical_uuid if canonical else uuid.UUID,
        help="retry an identical submission with its original UUID",
    )


def command(group, name, action, *, numbered=False):
    parser = group.add_parser(name, allow_abbrev=False)
    parser.set_defaults(action=action)
    parser.add_argument("id", metavar="ID", type=positive, help="repository ID")
    if numbered:
        parser.add_argument("number", metavar="NUMBER", type=positive)
    return parser


def issue_commands(commands):
    issues = commands.add_parser("issue").add_subparsers(required=True)
    listing = command(issues, "list", "issues")
    listing.option("--state", choices=("open", "closed", "all"), default="all")
    listing.add_argument("--top-level", action="store_true", help="only issues without a parent")
    create = command(issues, "create", "issue")
    create.option("--title", required=True, type=short_text)
    create.option("--body", default="", type=description)
    retryable(create)
    command(issues, "show", "issue_detail", numbered=True)
    comment = command(issues, "comment", "issue_comment", numbered=True)
    comment.option("--body", required=True, type=message)
    retryable(comment)
    for name, state in (("close", "closed"), ("reopen", "open")):
        change = command(issues, name, "issue_state", numbered=True)
        change.set_defaults(state=state)
        retryable(change)
    for name, operation in (("link", "add"), ("unlink", "remove")):
        link = command(issues, name, "issue_link", numbered=True)
        link.set_defaults(operation=operation)
        link.add_argument("kind", choices=("parent", "blocks", "pull"))
        link.add_argument("target", type=positive, metavar="TARGET")
        retryable(link)


def paged(parser):
    parser.option("--before", type=positive, help="exclusive ID from the previous page")


def source_name(value):
    if not branch_name(value, 1024):
        raise argparse.ArgumentTypeError("expected a Git ref name of at most 1,024 UTF-8 bytes")
    return value


def package_identifier(value):
    if not package_part(value):
        raise argparse.ArgumentTypeError(
            "expected a lowercase package name or version up to 64 characters"
        )
    return value


def distribution_commands(commands):
    attachments = commands.add_parser("attachment").add_subparsers(required=True)
    listing = command(attachments, "list", "attachments")
    paged(listing)
    add = command(attachments, "add", "attachment_add")
    download = command(attachments, "download", "attachment_download")
    for parser in (listing, add, download):
        parser.add_argument("kind", choices=tuple(TARGETS))
        parser.add_argument("number", type=positive, metavar="NUMBER")
    add.option("--target", choices=(*TARGETS["issue"], *TARGETS["pull"]))
    add.option("--target-id", type=positive)
    download.add_argument("file_id", type=positive, metavar="ID")

    tags = commands.add_parser("tag").add_subparsers(required=True)
    command(tags, "list", "tags")
    command(tags, "show", "tag").add_argument("name", type=source_name, metavar="NAME")
    for name in ("tree", "blob"):
        browse = command(tags, name, "tag_" + name)
        browse.add_argument("name", type=source_name, metavar="NAME")
        browse.option("--oid", type=pinned_oid, required=True, help="raw tag OID from tag show")
        browse.option("--path", required=name == "blob", default="")

    releases = commands.add_parser("release").add_subparsers(required=True)
    paged(command(releases, "list", "releases"))
    release = command(releases, "publish", "release_publish")
    release.add_argument("tag", type=source_name, metavar="TAG")
    release.option("--title", required=True, type=short_text)
    release.option("--notes", default="")
    assets = command(releases, "assets", "assets")
    paged(assets)
    upload = command(releases, "upload", "release_upload")
    asset = command(releases, "download", "release_download")
    for parser in (command(releases, "show", "release"), assets, upload, asset):
        parser.add_argument("release", type=positive, metavar="RELEASE")
    asset.add_argument("file_id", type=positive, metavar="ASSET")

    packages = commands.add_parser("package").add_subparsers(required=True)
    paged(command(packages, "list", "packages"))
    package = command(packages, "download", "package_download")
    for parser in (command(packages, "show", "package"), package):
        parser.add_argument("package", type=positive, metavar="ID")
    publish = command(packages, "publish", "package_publish")
    for parser in (command(packages, "resolve", "package_resolve"), publish):
        parser.add_argument("name", type=package_identifier, metavar="NAME")
        parser.add_argument("version", type=package_identifier, metavar="VERSION")
    publish.option("--kind", choices=("branch", "tag"), required=True)
    publish.option("--ref", type=source_name, required=True)

    for parser in (download, asset, package):
        parser.option("--output", required=True, metavar="PATH", help="new local file")
    for parser in (add, upload, publish):
        parser.add_argument("file", metavar="FILE")
        parser.option("--filename", help="upload name, defaults to the local basename")
        parser.option("--sha256", metavar="HEX", help="required with --request-id")
    for parser in (release, publish):
        parser.option("--oid", required=True, type=pinned_oid, help="raw source OID")
    for parser in (release, upload, publish):
        parser.option(
            "--visibility",
            required=True,
            choices=("private", "public"),
            help="confirm the audience, including anyone for public repositories",
        )
    for parser in (add, release, upload, publish):
        retryable(parser)


def notification_commands(commands):
    notices = commands.add_parser("notifications").add_subparsers(required=True)
    listing = notices.add_parser("list", allow_abbrev=False)
    listing.set_defaults(action="notifications")
    listing.option("--state", choices=("inbox", "done"), default="inbox")
    paged(listing)
    for name, state in (("done", "done"), ("restore", "inbox")):
        change = notices.add_parser(name, allow_abbrev=False)
        change.set_defaults(action="notification_state", state=state)
        change.add_argument("notice", metavar="ID", type=positive)
        retryable(change)


def repository_commands(commands):
    explore = commands.add_parser("explore", allow_abbrev=False)
    explore.set_defaults(action="explore")
    explore.option("--query", type=explore_query, help="literal part of owner/name")
    explore.option("--kind", choices=("all", "original", "fork"))
    paged(explore)
    repos = commands.add_parser("repo").add_subparsers(required=True)
    repos.add_parser("list").set_defaults(action="repos")
    create = repos.add_parser("create")
    create.set_defaults(action="repo")
    create.add_argument("name", metavar="NAME")
    command(repos, "show", "repo_show")
    resolve = repos.add_parser("resolve")
    resolve.set_defaults(action="resolve")
    resolve.add_argument("slug", type=confirmation, metavar="OWNER/NAME")
    command(repos, "social", "social")
    paged(command(repos, "stargazers", "stargazers"))
    for action in ("star", "unstar"):
        retryable(command(repos, action, action))
    for action in ("rename", "fork"):
        change = command(repos, action, action)
        change.add_argument("name", type=identifier, metavar="NAME")
        retryable(change)
    pending = repos.add_parser("pending-forks", allow_abbrev=False)
    pending.set_defaults(action="pending_forks")
    paged(pending)
    cancel = repos.add_parser("cancel-fork", allow_abbrev=False)
    cancel.set_defaults(action="cancel_fork")
    cancel.add_argument("target", type=positive, metavar="ID", help="pending target ID")
    cancel.option("--confirm", required=True, type=identifier, metavar="NAME")
    retryable(cancel)
    visibility = command(repos, "visibility", "visibility")
    visibility.add_argument("visibility", choices=("private", "public"))
    visibility.option("--confirm", required=True, type=confirmation, metavar="OWNER/NAME")
    retryable(visibility)

    roles = ("reader", "writer", "none")
    access = commands.add_parser("access").add_subparsers(required=True)
    listing = command(access, "list", "access")
    listing.option("--after", type=identifier, metavar="USER", help="exclusive direct grant cursor")
    paged(command(access, "audit", "audit"))
    grant = command(access, "set", "grant")
    grant.add_argument("user", type=identifier)
    grant.add_argument("role", choices=roles)
    retryable(grant)
    retryable(command(access, "request", "request_access"))
    decide = command(access, "decide", "decision")
    decide.add_argument("user", type=identifier)
    decide.add_argument("decision", choices=("approve", "deny"))
    retryable(decide)

    teams = commands.add_parser("team").add_subparsers(required=True)
    team = command(teams, "set", "team")
    team.add_argument("name", type=identifier)
    team.add_argument("role", choices=roles)
    retryable(team)
    member = command(teams, "member", "member")
    member.add_argument("name", type=identifier)
    member.add_argument("user", type=identifier)
    member.add_argument("operation", choices=("add", "remove"))
    retryable(member)


def discovery_commands(commands):
    for action in ("starred", "activity"):
        listing = commands.add_parser(action, allow_abbrev=False)
        listing.set_defaults(action=action)
        paged(listing)
    profiles = commands.add_parser("profile").add_subparsers(required=True)
    for name, action in (
        ("show", "profile"),
        ("repos", "profile_repos"),
        ("activity", "profile_activity"),
    ):
        listing = profiles.add_parser(name, allow_abbrev=False)
        listing.set_defaults(action=action)
        listing.add_argument("user", type=identifier, metavar="USER")
        if name != "show":
            paged(listing)
    edit = profiles.add_parser("edit", allow_abbrev=False)
    edit.set_defaults(action="profile_edit")
    edit.option("--bio", required=True, type=biography, help="public biography, empty to clear")
    retryable(edit)

    projects = commands.add_parser("project").add_subparsers(required=True)
    command(projects, "list", "projects")
    create = command(projects, "create", "project_create")
    create.option("--name", required=True, type=project_name)
    retryable(create)
    show = command(projects, "show", "project_show")
    show.set_defaults(legacy_board=False)
    move = command(projects, "move", "project_move")
    for parser in (show, move):
        parser.add_argument("project", type=positive, metavar="PROJECT")
    move.add_argument("kind", choices=("issue", "pull"))
    move.add_argument("number", type=positive, metavar="NUMBER")
    move.add_argument("column", choices=(*COLUMNS, "none"))
    retryable(move)

    search = commands.add_parser("code-search", allow_abbrev=False)
    search.set_defaults(action="code_search")
    search.option("--query", required=True, type=query_text)
    search.option("--mode", required=True, choices=("literal", "regex", "symbol"))
    search.option(
        "--definitions", nargs=0, default=False, help="show only likely symbol definitions"
    )
    search.option("--repo", type=positive, metavar="ID")
    search.option("--ref", help="branch name within --repo")
    paged(search)


def run_ref(value):
    if not branch_name(value, 4096):
        raise argparse.ArgumentTypeError("expected a source branch of at most 4,096 UTF-8 bytes")
    return value


def automation_commands(commands):
    workflows = commands.add_parser("workflow").add_subparsers(required=True)
    command(workflows, "list", "workflow_list")
    for name in ("show", "history", "disable", "dispatch"):
        parser = command(workflows, name, "workflow_" + name)
        parser.add_argument("workflow", type=positive, metavar="WORKFLOW")
        if name == "history":
            paged(parser)
        if name == "dispatch":
            parser.option("--oid", required=True, type=pinned_oid)
        if name in ("disable", "dispatch"):
            retryable(parser, canonical=True)
    for name in ("validate", "publish"):
        parser = command(workflows, name, "workflow_" + name)
        parser.add_argument("name", type=context)
        parser.option("--version", type=version, required=True)
        parser.option("--file", required=True, help="UTF-8 definition up to 16 KiB")
        if name == "publish":
            parser.option("--sha256", help="original definition digest, required on retry")
            retryable(parser, canonical=True)
    requirements = command(workflows, "requirements", "workflow_requirements")
    require = command(workflows, "require", "workflow_require")
    for parser in (requirements, require):
        parser.option("--branch", type=branch, required=True)
    require.option("--version", type=version, required=True)
    require.option("--workflows", type=check_list, required=True, help="CSV or empty to clear")
    retryable(require, canonical=True)

    runs = commands.add_parser("run").add_subparsers(required=True)
    listing = command(runs, "list", "run_list")
    paged(listing)
    listing.option("--name", type=context)
    listing.option("--trigger", choices=gp_runs.TRIGGERS)
    listing.option("--status", choices=gp_runs.STATUSES)
    listing.option("--ref", type=run_ref)
    for name in ("show", "logs", "rerun", "cancel"):
        parser = command(runs, name, "run_" + name)
        parser.add_argument("run", type=positive, metavar="RUN")
        if name in ("rerun", "cancel"):
            retryable(parser, canonical=True)
        if name == "logs":
            parser.option("--step", type=context)
            parser.option("--find", help="literal, case-sensitive text, 1–200 characters")
            parser.option("--context", choices=tuple(map(str, range(11))), help="default 2")


def integration_commands(commands):
    hooks = commands.add_parser("hook", help="Manage repository event delivery").add_subparsers(
        required=True
    )
    command(hooks, "list", "hook_list")
    subscribe = command(hooks, "subscribe", "hook_subscribe")
    subscribe.add_argument("name", type=context)
    subscribe.option("--generation", type=positive, required=True, help="generation from hook list")
    subscribe.option(
        "--origin", required=True, help="confirm the exact https://hostname from hook list"
    )
    subscribe.option(
        "--revision", required=True, help="copy the full destination revision from hook list"
    )
    subscribe.option(
        "--events",
        required=True,
        help="confirm a comma-separated selection of " + ", ".join(gp_integrations.EVENTS),
    )
    retryable(subscribe, canonical=True)
    remove = command(hooks, "remove", "hook_remove")
    remove.add_argument("hook", type=positive, help="confirm removal of this subscription ID")
    retryable(remove, canonical=True)
    deliveries = command(hooks, "deliveries", "hook_deliveries")
    paged(deliveries)
    deliveries.option("--hook", type=positive)
    deliveries.option("--status", choices=gp_integrations.STATUSES)
    show = command(hooks, "show", "hook_show")
    retry = command(hooks, "retry", "hook_retry")
    for parser in (show, retry):
        parser.add_argument("delivery", type=positive, help="integer delivery record ID")
    retry.option(
        "--attempt", required=True, choices=("1", "2", "3"), help="last failed attempt number"
    )
    retry.option(
        "--confirm-duplicate",
        required=True,
        nargs=0,
        help="the receiver may process this event twice",
    )
    retryable(retry, canonical=True)

    contributions = commands.add_parser(
        "contribution", help="Declare and moderate automated work"
    ).add_subparsers(required=True)
    command(contributions, "policy", "contribution_policy")
    policy = command(contributions, "set-policy", "contribution_set_policy")
    policy.add_argument("mode", choices=gp_integrations.MODES)
    policy.option("--version", type=version, required=True)
    retryable(policy, canonical=True)
    listing = command(contributions, "list", "contribution_list")
    paged(listing)
    listing.option("--state", choices=gp_integrations.STATES)
    show = command(contributions, "show", "contribution_show")
    decide = command(contributions, "decide", "contribution_decide")
    for parser in (show, decide):
        parser.add_argument("contribution", type=positive)
    decide.add_argument(
        "decision", choices=("accept", "reject"), help="confirm publication or rejection"
    )
    retryable(decide, canonical=True)
    submit = command(contributions, "submit", "contribution_submit")
    submit.add_argument("kind", choices=("issue", "pull"))
    submit.option("--tool", type=context, required=True, help="tool name shown on publication")
    submit.option("--title", type=short_text, required=True)
    submit.option("--body", default="", help="literal text, empty if omitted")
    submit.option("--version", type=version, required=True, help="version from contribution policy")
    for tip in ("base", "head"):
        submit.option(f"--{tip}", type=run_ref, help="branch name, required for pulls only")
        submit.option(f"--{tip}-oid", type=pinned_oid, help="branch tip, required for pulls only")
    retryable(submit, canonical=True)
    for parser in (subscribe, submit):
        parser.option(
            "--visibility",
            required=True,
            choices=gp_integrations.VISIBILITY,
            help="confirm the current repository audience",
        )
        parser.option(
            "--visibility-version",
            required=True,
            type=version,
            help="confirm the matching audience version",
        )
    attribution = command(contributions, "attribution", "contribution_attribution")
    attribution.add_argument("kind", choices=("issue", "pull"))
    attribution.add_argument("number", type=positive)


def advice_commands(commands):
    group = commands.add_parser(
        "advice", help="Preview a review, request it locally or share reviewed text"
    ).add_subparsers(required=True)
    command(group, "policy", "advice_policy")
    policy = command(group, "set-policy", "advice_set_policy")
    policy.option("--version", required=True, type=version)
    policy.option("--routes", required=True, help="comma-separated routes or '' to disable all")
    retryable(policy, canonical=True)
    paged(command(group, "list", "advice_list", numbered=True))
    preview = command(group, "preview", "advice_preview", numbered=True)
    run = command(group, "run", "advice_run", numbered=True)
    share = command(group, "share", "advice_share", numbered=True)
    for parser in (preview, run, share):
        parser.option("--route", required=True, choices=gp_advice.ROUTES)
        parser.option("--model", required=True)
        parser.option("--version", required=True, type=version)
        parser.option("--generation", required=True, type=positive)
        parser.option("--base-oid", required=True, type=pinned_oid)
        parser.option("--head-oid", required=True, type=pinned_oid)
    run.option("--confirm", required=True, help="SHA-256 from advice preview")
    run.option("--handoff", nargs=0, default=False, help="export a prompt for a signed-in tool")
    run.option("--output", help="reserve a new private file before making one paid API request")
    share.option("--origin", required=True, help="exact host origin from advice preview")
    share.option("--actor", required=True, type=identifier)
    share.option("--visibility-version", required=True, type=version)
    share.option("--body-file", required=True, help="reviewed UTF-8 file or - for piped stdin")
    share.option("--sha256", help="digest of reviewed bytes, required with --request-id")
    retryable(share, canonical=True)


def arguments(argv):
    for arg in argv:
        arg.encode("utf-8")
    root = Parser(prog="gp", description=__doc__, allow_abbrev=False)
    root.add_argument("--json", action="store_true", help="write API JSON to stdout")
    root.option("--anonymous", nargs=0, default=False, help="omit credentials for public reads")
    commands = root.add_subparsers(required=True)
    repository_commands(commands)
    discovery_commands(commands)
    distribution_commands(commands)
    automation_commands(commands)
    integration_commands(commands)
    advice_commands(commands)
    auth = commands.add_parser("auth").add_subparsers(required=True)
    for name in ("tokens", "package-tokens", "dispatch-tokens"):
        tokens = auth.add_parser(name, allow_abbrev=False)
        tokens.set_defaults(action=name.replace("-", "_"))
        paged(tokens)

    command(commands, "branches", "branches")
    for name in ("tree", "blob"):
        browse = command(commands, name, name)
        browse.add_argument("--ref", required=True, help="branch name")
        browse.add_argument(
            "--path",
            required=name == "blob",
            default="",
            help="repository-relative path (tree defaults to root)",
        )

    search = command(commands, "search", "search")
    search.option("--ref", required=True, help="branch name")
    search.option("--query", required=True, type=query_text, help="case-sensitive literal")
    issue_commands(commands)
    notification_commands(commands)
    pull_commands(commands)
    merge_commands(commands)
    args = root.parse_args(argv)
    if args.anonymous and args.action not in PUBLIC_READS:
        raise UsageError("--anonymous is only available for public reads.")
    if args.action == "run_logs":
        if args.json and any(v is not None for v in (args.step, args.find, args.context)):
            raise UsageError("--json returns the entire log. Remove --step, --find and --context.")
        if args.find is not None and not 1 <= len(args.find) <= 200:
            raise UsageError("--find must contain 1–200 characters.")
        args.context = int(args.context or "2")
    return args


def pull_commands(commands):
    pulls = commands.add_parser("pr").add_subparsers(required=True)
    command(pulls, "list", "pulls")
    command(pulls, "show", "detail", numbered=True)
    command(pulls, "files", "files", numbered=True)
    patch = command(pulls, "patch", "patch", numbered=True)
    patch.add_argument("--path", required=True)
    comment = command(pulls, "comment", "comment", numbered=True)
    comment.add_argument("--body", required=True)
    command(pulls, "issues", "pull_issues", numbered=True)
    command(pulls, "threads", "threads", numbered=True)
    thread = command(pulls, "thread", "thread", numbered=True)
    thread.option("--path", required=True)
    thread.option("--side", required=True, choices=("old", "new"))
    thread.option("--line", required=True, type=positive)
    thread.option("--body", required=True, type=message)
    reply = command(pulls, "reply", "reply", numbered=True)
    reply.option("--body", required=True, type=message)
    reply.add_argument("thread", metavar="THREAD", type=positive)
    for name, state in (("resolve", "resolved"), ("reopen-thread", "open")):
        change = command(pulls, name, "thread_state", numbered=True)
        change.add_argument("thread", metavar="THREAD", type=positive)
        change.set_defaults(state=state)
        retryable(change)
    for parser in (patch, comment, thread):
        for tip in ("base", "head"):
            parser.option(f"--{tip}-oid", type=oid, required=True, help=f"{tip}_oid from pr files")
    pull = command(pulls, "create", "pull")
    pull.add_argument("--base", required=True)
    pull.add_argument("--head", required=True)
    pull.add_argument("--title", required=True)
    pull.add_argument("--body", default="")
    for parser in (pull, comment, thread, reply):
        retryable(parser)

    command(pulls, "review", "review", numbered=True)
    command(pulls, "runner-checks", "runner_checks", numbered=True)
    run = command(pulls, "run", "pr_run", numbered=True)
    run.add_argument("workflow", type=positive, metavar="WORKFLOW")
    for name in ("reviews", "checks"):
        paged(command(pulls, name, name, numbered=True))
    decide = command(pulls, "decide", "decide", numbered=True)
    decide.add_argument("decision", choices=("approve", "request_changes", "withdraw"))
    decide.option("--body", type=description, default="")
    check = command(pulls, "check", "check", numbered=True)
    check.add_argument("name", type=context)
    check.add_argument("status", choices=("pending", "success", "failure", "cancelled"))
    merge = command(pulls, "merge", "merge", numbered=True)
    merge.option("--method", choices=("merge", "squash"), required=True)
    merge.option("--queue", nargs=0, default=False, help="wait for operator dispatch")
    for parser in (decide, check, merge, run):
        parser.option(
            "--generation", type=positive, required=True, help="generation from pr review"
        )
        for tip in ("base", "head"):
            parser.option(
                f"--{tip}-oid", type=pinned_oid, required=True, help=f"{tip}_oid from pr review"
            )
        retryable(parser, canonical=parser is run)
    for name, state in (("close", "closed"), ("reopen", "open")):
        change = command(pulls, name, "pull_state", numbered=True)
        change.set_defaults(state=state)
        change.option("--generation", type=positive, required=True)
        retryable(change)


def merge_commands(commands):
    merges = commands.add_parser("merge").add_subparsers(required=True)
    paged(command(merges, "list", "merges"))
    for name, action in (("show", "attempt"), ("cancel", "cancel_merge")):
        parser = command(merges, name, action)
        parser.add_argument("attempt", type=positive, metavar="ATTEMPT")
        if name == "cancel":
            retryable(parser)

    policies = commands.add_parser("policy").add_subparsers(required=True)
    command(policies, "list", "policies")
    show = command(policies, "show", "policy")
    enable = command(policies, "set", "policy_set")
    remove = command(policies, "remove", "policy_remove")
    for parser in (show, enable, remove):
        parser.option("--branch", type=branch, required=True)
    for parser in (enable, remove):
        parser.option("--version", type=version, required=True)
        retryable(parser)
    enable.option("--approvals", choices=tuple(map(str, range(11))), required=True)
    enable.option("--checks", type=check_list, default="", help="comma-separated manual checks")
    enable.option("--queue-only", nargs=0, default=False)


def configured_origin():
    if "GIT_PLATFORM_HTTPS_ORIGIN" in os.environ:
        if "GIT_PLATFORM_URL" in os.environ:
            raise UsageError("Set only one of GIT_PLATFORM_URL and GIT_PLATFORM_HTTPS_ORIGIN.")
        match = re.fullmatch(
            r"https://([A-Za-z0-9.-]{1,253})(?::([1-9][0-9]{0,4}))?",
            os.environ["GIT_PLATFORM_HTTPS_ORIGIN"],
        )
        if not match or not dns_host(match[1]) or int(match[2] or 443) > 65535:
            raise UsageError(
                "GIT_PLATFORM_HTTPS_ORIGIN must be https://HOST[:PORT] with a DNS name."
            )
        port = f":{match[2]}" if match[2] not in (None, "443") else ""
        return f"https://{match[1].lower()}{port}"
    origin = os.environ.get("GIT_PLATFORM_URL", "http://127.0.0.1:8000")
    match = re.fullmatch(r"http://127\.0\.0\.1:([0-9]{1,5})/?", origin)
    if not match or not 1 <= int(match[1]) <= 65535:
        raise UsageError("GIT_PLATFORM_URL must be http://127.0.0.1:PORT (1-65535).")
    return f"http://127.0.0.1:{int(match[1])}"


def page(path, before, **params):
    if before is not None:
        params["before"] = before
    return (path + "?" + urlencode(params) if params else path), None


def code_search_endpoint(args):
    if args.definitions and args.mode != "symbol":
        raise UsageError("--definitions requires --mode symbol.")
    if args.mode == "symbol" and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,199}", args.query):
        raise UsageError("Expected an ASCII symbol name.")
    params = dict(q=args.query, mode=args.mode)
    if args.repo is not None:
        if args.before is not None:
            raise UsageError("--before cannot be combined with --repo.")
        params["repo"] = args.repo
    if args.ref is not None:
        if not args.repo or not args.ref.strip():
            raise UsageError("--ref requires --repo and a branch name.")
        params["ref"] = args.ref
    return page("/api/v1/search/code", args.before, **params)


def endpoint(args):
    if args.action == "explore":
        filters = dict(q=args.query, kind=args.kind)
        return page(
            "/api/v1/explore", args.before, **{k: v for k, v in filters.items() if v is not None}
        )
    if args.action == "code_search":
        return code_search_endpoint(args)
    if args.action == "resolve":
        return f"/api/v1/resolve/{args.slug}", None
    if args.action in ("starred", "activity"):
        return page(f"/api/v1/{args.action}", args.before)
    if args.action == "profile_edit":
        return "/api/v1/account/profile", {"bio": args.bio}
    if args.action == "profile":
        return f"/api/v1/people/{args.user}", None
    if args.action in ("profile_activity", "profile_repos"):
        listing = args.action.removeprefix("profile_")
        return page(f"/api/v1/people/{args.user}/{listing}", args.before)
    if args.action == "pending_forks":
        return page("/api/v1/account/forks", args.before)
    if args.action == "cancel_fork":
        return f"/api/v1/account/forks/{args.target}/cancel", {"name": args.confirm}
    if args.action in ("tokens", "package_tokens", "dispatch_tokens"):
        return page("/api/v1/account/" + args.action.replace("_", "-"), args.before)
    notices = "/api/v1/notifications"
    if args.action == "notifications":
        return page(notices, args.before, state=args.state)
    if args.action == "notification_state":
        return f"{notices}/{args.notice}/state", {"state": args.state}
    repos = "/api/v1/repos"
    if args.action == "repos":
        return repos, None
    if args.action == "repo":
        return repos, {"name": args.name}
    repo = f"{repos}/{args.id}"
    if args.action.startswith("advice_"):
        policy = repo + "/advice-policy"
        if args.action == "advice_policy":
            return policy, None
        if args.action == "advice_set_policy":
            return policy, gp_advice.policy_fields(args)
        advice = f"{repo}/pulls/{args.number}/advice"
        if args.action == "advice_list":
            return page(advice, args.before)
        fields = gp_advice.fields(args)
        if args.action == "advice_share":
            return advice, fields
        return page(advice + "-preview", None, **fields)
    if gp_integrations.handles(args.action):
        return integration_endpoint(repo, args)
    if args.action.startswith(("workflow_", "run_")):
        return automation_endpoint(repo + "/automation", args)
    if (
        args.action.startswith(("attachment", "tag", "release", "package"))
        or args.action == "assets"
    ):
        return distribution_endpoint(repo, args)
    if args.action == "repo_show":
        return repo, None
    if args.action == "social":
        return repo + "/social", None
    if args.action == "stargazers":
        return page(repo + "/stargazers", args.before)
    if args.action in ("star", "unstar"):
        return repo + "/star", {"state": "starred" if args.action == "star" else "unstarred"}
    if args.action == "rename":
        return repo + "/rename", {"name": args.name}
    if args.action == "fork":
        return repo + "/forks", {"name": args.name}
    if args.action == "projects":
        return repo + "/projects", None
    if args.action == "project_create":
        return repo + "/projects", {"name": args.name}
    if args.action == "project_show":
        return f"{repo}/projects/{args.project}?lifecycle=1", None
    if args.action == "project_move":
        return f"{repo}/projects/{args.project}/items", dict(
            kind=args.kind, number=str(args.number), column=args.column
        )
    if args.action == "visibility":
        return repo + "/visibility", dict(visibility=args.visibility, confirm=args.confirm)
    if args.action == "access":
        return repo + "/access" + (f"?after={args.after}" if args.after else ""), None
    if args.action == "audit":
        return page(repo + "/audit", args.before)
    if args.action == "grant":
        return repo + "/access", dict(user=args.user, role=args.role)
    if args.action == "request_access":
        return repo + "/requests", {}
    if args.action == "decision":
        return repo + "/requests/decision", dict(user=args.user, decision=args.decision)
    if args.action == "team":
        return repo + "/teams", dict(name=args.name, role=args.role)
    if args.action == "member":
        return repo + "/teams/members", dict(name=args.name, user=args.user, action=args.operation)
    if args.action == "branches":
        return repo + "/branches", None
    if args.action in ("tree", "blob"):
        query = urlencode({"ref": args.ref, "path": args.path})
        return f"{repo}/{args.action}?{query}", None
    if args.action == "search":
        if not args.ref.strip():
            raise UsageError("Expected a branch name.")
        return repo + "/search?" + urlencode({"ref": args.ref, "q": args.query}), None
    if args.action.startswith("issue"):
        return issue_endpoint(repo + "/issues", args)
    if args.action == "merges":
        return page(repo + "/merges", args.before)
    if args.action == "attempt":
        return f"{repo}/merges/{args.attempt}", None
    if args.action == "cancel_merge":
        return f"{repo}/merges/{args.attempt}/cancel", {}
    if args.action == "policies":
        return repo + "/merge-policy", None
    if args.action == "policy":
        return repo + "/merge-policy?" + urlencode({"branch": args.branch}), None
    if args.action in ("policy_set", "policy_remove"):
        enable = args.action == "policy_set"
        return repo + "/merge-policy", dict(
            branch=args.branch,
            version=args.version,
            protected="true" if enable else "false",
            approvals=args.approvals if enable else "0",
            checks=args.checks if enable else "",
            queue_only="true" if enable and args.queue_only else "false",
        )
    return pull_endpoint(repo + "/pulls", args)


def integration_endpoint(repo, args):
    root = repo + "/integrations"
    hooks = root + "/hooks"
    deliveries = root + "/deliveries"
    policy = root + "/contribution-policy"
    contributions = root + "/contributions"
    match args.action:
        case "hook_list":
            return hooks, None
        case "hook_subscribe":
            return hooks, gp_integrations.subscription_fields(args)
        case "hook_remove":
            return f"{hooks}/{args.hook}/remove", {}
        case "hook_deliveries":
            return page(deliveries, args.before, **gp_integrations.filters(args))
        case "hook_show":
            return f"{deliveries}/{args.delivery}", None
        case "hook_retry":
            return f"{deliveries}/{args.delivery}/retry", dict(attempt=args.attempt)
        case "contribution_policy":
            return policy, None
        case "contribution_set_policy":
            return policy, dict(mode=args.mode, version=args.version)
        case "contribution_list":
            return page(contributions, args.before, **gp_integrations.filters(args))
        case "contribution_show":
            return f"{contributions}/{args.contribution}", None
        case "contribution_submit":
            return contributions, gp_integrations.submission_fields(args)
        case "contribution_decide":
            return f"{contributions}/{args.contribution}/decide", dict(decision=args.decision)
        case "contribution_attribution":
            return f"{repo}/{args.kind}s/{args.number}/automation", None
    raise UsageError("Unknown integration command.")


def automation_endpoint(root, args):
    workflows = root + "/workflows"
    runs = root + "/runs"
    match args.action:
        case "workflow_list":
            return workflows, None
        case "workflow_show":
            return f"{workflows}/{args.workflow}", None
        case "workflow_history":
            return page(f"{workflows}/{args.workflow}/history", args.before)
        case "workflow_validate" | "workflow_publish":
            if args.action == "workflow_publish":
                raw = checked_bytes(args, gp_runs.DEFINITION_LIMIT)
            else:
                workflows += "/validate"
                raw = read_upload(args.file, gp_runs.DEFINITION_LIMIT)
            try:
                definition = raw.decode("utf-8")
                args.definition = strict_json(definition)
                if not gp_runs.definition(args.definition):
                    raise ValueError
            except (ValueError, RecursionError) as error:
                raise UsageError(
                    "Invalid UTF-8 workflow definition. Check the JSON and step limits."
                ) from error
            return workflows, dict(name=args.name, version=args.version, definition=definition)
        case "workflow_disable":
            return f"{workflows}/{args.workflow}/disable", {}
        case "workflow_dispatch":
            return f"{workflows}/{args.workflow}/dispatch", dict(oid=args.oid)
        case "workflow_requirements":
            return page(root + "/requirements", None, branch=args.branch)
        case "workflow_require":
            return root + "/requirements", dict(
                branch=args.branch, version=args.version, workflows=args.workflows
            )
        case "run_list":
            return page(runs, args.before, **gp_runs.filters(args))
        case "run_show":
            return f"{runs}/{args.run}", None
        case "run_logs":
            return f"{runs}/{args.run}/log", None
        case "run_rerun" | "run_cancel":
            return f"{runs}/{args.run}/{args.action.removeprefix('run_')}", {}
    raise UsageError("Unknown automation command.")


def distribution_endpoint(repo, args):
    match args.action:
        case "tags":
            return repo + "/tags", None
        case "tag":
            return repo + "/tag?" + urlencode(dict(name=args.name)), None
        case "tag_tree" | "tag_blob":
            if (args.path or args.action == "tag_blob") and not relative_path(args.path):
                raise UsageError("Expected a repository-relative path.")
            query = urlencode(dict(name=args.name, oid=args.oid, path=args.path))
            return repo + "/" + args.action.replace("_", "/") + "?" + query, None
        case "attachments" | "attachment_add" | "attachment_download":
            path = f"{repo}/{args.kind}s/{args.number}/attachments"
            if args.action == "attachments":
                return page(path, args.before)
            if args.action == "attachment_download":
                return f"{path}/{args.file_id}", None
            if (args.target is None) != (args.target_id is None):
                raise UsageError("Specify --target and --target-id together.")
            target, number = args.target or args.kind, args.target_id or args.number
            if target not in TARGETS[args.kind] or (target == args.kind and number != args.number):
                raise UsageError("Choose a target in the selected discussion.")
            return path, dict(target=target, target_id=str(number))
        case "releases" | "packages":
            return page(repo + "/" + args.action, args.before)
        case "release_publish":
            if len(args.notes) > 16_000:
                raise UsageError("Expected at most 16,000 characters in --notes.")
            return repo + "/releases", dict(
                tag=args.tag,
                oid=args.oid,
                title=args.title,
                notes=args.notes,
                visibility=args.visibility,
            )
        case "release":
            return f"{repo}/releases/{args.release}", None
        case "assets" | "release_upload" | "release_download":
            path = f"{repo}/releases/{args.release}/assets"
            if args.action == "assets":
                return page(path, args.before)
            if args.action == "release_download":
                return f"{path}/{args.file_id}", None
            return path, dict(visibility=args.visibility)
        case "package" | "package_download":
            return f"{repo}/packages/{args.package}", None
        case "package_resolve":
            return repo + "/package?" + urlencode(dict(name=args.name, version=args.version)), None
        case "package_publish":
            return repo + "/packages", dict(
                name=args.name,
                version=args.version,
                kind=args.kind,
                ref=args.ref,
                oid=args.oid,
                visibility=args.visibility,
            )
    raise UsageError("Unknown distribution command.")


def issue_endpoint(issues, args):
    if args.action == "issues":
        return issues, None
    if args.action == "issue":
        return issues, dict(title=args.title, body=args.body)
    issue = f"{issues}/{args.number}"
    if args.action == "issue_detail":
        return issue, None
    if args.action == "issue_comment":
        return issue + "/comments", {"body": args.body}
    if args.action == "issue_state":
        return issue + "/state", {"state": args.state}
    if args.action == "issue_link":
        return issue + "/links", dict(
            kind=args.kind, target=str(args.target), action=args.operation
        )
    raise UsageError("Unknown issue command.")


def pull_endpoint(pulls, args):
    if args.action == "pulls":
        return pulls, None
    if args.action == "pull":
        return pulls, dict(base=args.base, head=args.head, title=args.title, body=args.body)
    pull = f"{pulls}/{args.number}"
    if args.action == "detail":
        return pull, None
    if args.action == "review":
        return pull + "/review", None
    if args.action == "runner_checks":
        return pull + "/runner-checks", None
    if args.action in ("reviews", "checks"):
        return page(f"{pull}/{args.action}", args.before)
    if args.action == "pull_state":
        return pull + "/state", dict(generation=str(args.generation), state=args.state)
    if args.action == "files":
        return pull + "/files", None
    if args.action == "pull_issues":
        return pull + "/issues", None
    if args.action == "threads":
        return pull + "/threads", None
    if args.action == "reply":
        return f"{pull}/threads/{args.thread}/replies", {"body": args.body}
    if args.action == "thread_state":
        return f"{pull}/threads/{args.thread}/state", {"state": args.state}
    tips = dict(base_oid=args.base_oid, head_oid=args.head_oid)
    if args.action in ("decide", "check", "merge", "pr_run"):
        pins = dict(generation=str(args.generation), **tips)
        if args.action == "pr_run":
            return pull + "/runs", dict(workflow_id=str(args.workflow), **pins)
        if args.action == "decide":
            if args.decision == "request_changes" and not args.body.strip():
                raise UsageError("request_changes requires a nonblank --body.")
            return pull + "/decisions", dict(**pins, decision=args.decision, body=args.body)
        if args.action == "check":
            return pull + "/checks", dict(**pins, name=args.name, status=args.status)
        return pull + ("/queue" if args.queue else "/merge"), dict(**pins, method=args.method)
    if args.action == "patch":
        return pull + "/patch?" + urlencode({"path": args.path, **tips}), None
    if args.action == "thread":
        if not relative_path(args.path):
            raise UsageError("Expected a repository-relative path.")
        return pull + "/threads", dict(
            path=args.path, side=args.side, line=str(args.line), body=args.body, **tips
        )
    if args.action == "comment":
        return pull + "/comments", dict(body=args.body, **tips)
    raise UsageError("Unknown pull request command.")


def deadline_expired(signum, frame):
    raise TimeoutError("HTTP deadline exceeded")


def reject_number(value):
    raise ValueError("Expected an integer")


def strict_json(value):
    return json.loads(
        value,
        parse_float=reject_number,
        parse_constant=reject_number,
        object_pairs_hook=unique_fields,
    )


def exchange(origin, token, path, body, action, *, upload=None, expected=None):
    transfer = upload is not None or expected is not None
    headers = {
        "Accept": "application/octet-stream, application/json" if expected else "application/json"
    }
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if upload is not None:
        headers["Content-Type"] = "application/octet-stream"
        headers["X-Upload-Metadata"] = upload
    elif body is not None:
        headers["Content-Type"] = "application/json"
    # Connect directly. No proxy discovery, URL resolution or redirect handling.
    scheme, host = origin.split("://")
    timeout = 60 if transfer else 15
    if scheme == "https":
        connection = http.client.HTTPSConnection(
            host, timeout=timeout, context=ssl.create_default_context()
        )
    else:
        connection = http.client.HTTPConnection(host, timeout=timeout)
    # A socket timeout alone allows a peer to keep the CLI waiting byte by byte.
    signal.signal(signal.SIGALRM, deadline_expired)
    signal.alarm(60 if transfer else 30)
    try:
        connection.request("GET" if body is None else "POST", path, body, headers)
        with connection.getresponse() as response:
            status = response.status
            if 300 <= status < 400:
                return status, None
            if expected is not None and status == 200:
                return status, verified_content(response, expected)
            # A discussion can include 1,000 comments of 16k escaped code points.
            limit = (224 if action in ("detail", "pulls") else 8) * 1024 * 1024
            if status >= 400:
                limit = 64 * 1024
            if response.length is not None and response.length > limit:
                return status, None
            data = response.read(limit + 1)
            if len(data) > limit or response.length:
                return status, None
    finally:
        signal.alarm(0)
        connection.close()
    try:
        result = strict_json(data.decode("utf-8"))
    except (ValueError, RecursionError):
        return status, None
    return status, result


def report(
    as_json,
    code,
    detail,
    *,
    token=None,
    status=None,
    request_id=None,
    uncertain=False,
    action=None,
    digest=None,
    share=None,
):
    if token:
        detail = detail.replace(token, "[redacted]")
    if uncertain and digest:
        detail += (
            f" Outcome unknown. Retry the identical command with --request-id {request_id} "
            f"--sha256 {digest}."
        )
        if share:
            detail += (
                f" Keep --origin {share.origin} --actor {share.actor} and the same reviewed bytes."
            )
        elif action == "workflow_publish":
            detail += " Keep the original definition bytes, name and version."
        else:
            detail += " Keep the original bytes, filename, target, visibility and source."
    elif uncertain and request_id:
        detail += f" Outcome unknown. Retry the identical command with --request-id {request_id}."
        if action == "workflow_dispatch":
            detail += " Use the original credential. A different token may create a separate run."
    elif uncertain:
        detail += " Outcome unknown. Check repo list before retrying the same name."
    if action in ("fork", "cancel_fork") and (uncertain or status in (403, 404, 413)):
        detail += " Check Account or gp repo pending-forks with an account token."
        if action == "fork" and status == 413:
            detail += " Use gp repo cancel-fork ID --confirm NAME to release the reservation."
        elif action == "fork":
            detail += " Check gp repo list for a completed copy."
    error = dict(code=code, detail=detail)
    if status:
        error["status"] = status
    if request_id:
        error["request_id"] = request_id
    prefix = f"HTTP {status} " if status else ""
    print(
        json.dumps(error) if as_json else f"{prefix}{safe(code)}: {safe(detail)}", file=sys.stderr
    )


def api_error(data, token):
    return (
        isinstance(data, dict)
        and data.keys() == {"code", "detail"}
        and isinstance(data["code"], str)
        and re.fullmatch(r"[a-z][a-z0-9_]*", data["code"])
        and isinstance(data["detail"], str)
        and bool(data["detail"].strip())
        and not re.search(r"[\x00\ud800-\udfff]", data["detail"])
        and (token is None or token not in data["code"])
    )


def package_credential(token):
    # An older 43-character account token can also start with pkg_.
    return token is not None and re.fullmatch(r"pkg_[A-Za-z0-9_-]{43}", token) is not None


def dispatch_credential(token):
    return token is not None and re.fullmatch(r"run_[A-Za-z0-9_-]{43}", token) is not None


def landing_error(args, status, code, detail, uncertain):
    if status == 503 and code == "recovery_required":
        detail += f" Submission refused. Contact the operator for repository {args.id}."
        if args.action == "cancel_merge":
            detail += f" Check attempt {args.attempt} with gp merge show {args.id} {args.attempt}."
        return detail, False
    if uncertain or code in ("recovery_required", "service_unavailable"):
        return detail, True
    if status == 409 and not args.json:
        if code == "requirements_present" and args.action == "policy_remove":
            detail += f" Check gp workflow requirements {args.id} --branch={gp_runs.shell_argument(args.branch)} before clearing runner requirements."
        elif code == "policy_changed" and hasattr(args, "branch"):
            detail += f" Refresh with gp policy show {args.id} --branch={shlex.quote(args.branch)}."
        elif args.action == "cancel_merge":
            detail += f" Check gp merge show {args.id} {args.attempt}."
        elif hasattr(args, "number"):
            detail += f" Review again with gp pr review {args.id} {args.number}."
    return detail, False


def request(args, origin, token, path, body=None, request_id=None, *, upload=None, expected=None):
    write = body is not None and args.action != "workflow_validate"
    automation = gp_runs.handles(args.action)
    integration = gp_integrations.handles(args.action)
    advice = args.action.startswith("advice_")
    digest = getattr(args, "sha256", None)
    try:
        status, data = exchange(
            origin, token, path, body, args.action, upload=upload, expected=expected
        )
        if (
            args.action == "project_show"
            and not write
            and status == 400
            and api_error(data, token)
            and data["code"] == "invalid_input"
        ):
            args.legacy_board = True
            status, data = exchange(origin, token, path.split("?")[0], None, args.action)
    except (OSError, http.client.HTTPException, KeyboardInterrupt) as error:
        report(
            args.json,
            "transport_error",
            f"Request to {origin} failed ({type(error).__name__}).",
            token=token,
            request_id=request_id,
            uncertain=write,
            digest=digest,
            share=args if args.action == "advice_share" else None,
            action=args.action,
        )
        return (130 if isinstance(error, KeyboardInterrupt) else 3), None

    if not 200 <= status < 300:
        structured = api_error(data, token)
        if 300 <= status < 400:
            code, detail = "redirect", "Refused HTTP redirect."
        elif structured:
            code, detail = data["code"], data["detail"]
        else:
            code, detail = "http_error", "Server returned no valid API error."
        if args.action in ("search", "code_search") and status == 413:
            detail += " Narrow the query and search again."
        if dispatch_credential(token):
            if status in (401, 403, 404):
                detail = "Check the dispatch token, issuing owner's access and exact repository and workflow IDs."
            elif status == 409 and code in (
                "workflow_changed",
                "workflow_disabled",
                "revision_changed",
                "run_unavailable",
            ):
                detail = "Ask the issuer to verify the workflow revision, external trigger and selected commit before a new submission."
        elif package_credential(token) and status in (401, 403, 404):
            detail += " Check the package token scope and current repository membership."
        elif args.action == "dispatch_tokens" and status in (401, 403):
            detail = "Use an unrestricted account token to list dispatch credentials."
        elif not args.json and code == "forbidden" and hasattr(args, "id"):
            detail += f" Check your current access with gp repo show {args.id}."
        if (
            not args.json
            and status == 404
            and code == "not_found"
            and args.action
            in (
                "workflow_list",
                "run_list",
                "workflow_requirements",
                "runner_checks",
                "dispatch_tokens",
            )
        ):
            detail += " This server may not support automation."
        if not args.json and code == "policy_changed" and args.action == "workflow_require":
            detail += f" Refresh with gp workflow requirements {args.id} --branch={gp_runs.shell_argument(args.branch)}."
        if advice:
            detail += gp_advice.hint(args, status, code)
        if integration and not args.json:
            detail += gp_integrations.advice(args, status, code)
        if args.action == "tags" and status == 413:
            detail += f" Look up an exact name with gp {'--anonymous ' if args.anonymous else ''}tag show {args.id} NAME."
        if args.action in PUBLICATIONS:
            if code == "visibility_changed":
                detail += (
                    " Review the current audience and confirm --visibility with a new request ID."
                )
            elif code == "publication_exists":
                detail += " Published names stay reserved even after file withdrawal. Choose a new name or version."
        if code == "file_removed" and expected:
            detail += withdrawn_detail(expected)
        uncertain = write and (status >= 500 or status < 400 or status == 408)
        if (
            request_id
            and (automation or integration or advice or args.action in PUBLICATIONS or upload)
            and not structured
        ):
            uncertain = True
        if args.action in LANDING_WRITES or (
            (automation or integration or advice) and write and code == "recovery_required"
        ):
            detail, uncertain = landing_error(
                args, status, code, detail, uncertain or not structured
            )
        report(
            args.json,
            code,
            detail,
            token=token,
            status=status,
            request_id=request_id,
            uncertain=uncertain,
            digest=digest,
            share=args if args.action == "advice_share" else None,
            action=args.action,
        )
        return 1, None

    if expected is not None:
        if status == 200 and data is not None:
            return 0, data
        report(
            args.json,
            "invalid_response",
            "Download failed length, type or SHA-256 verification.",
            status=status,
        )
        return 3, None
    if advice:
        valid = status == 200 and gp_advice.validate(args, data)
    elif integration:
        valid = status == 200 and gp_integrations.validate(args, data)
    elif automation:
        valid = status == 200 and gp_runs.validate(args, data)
    else:
        created = (
            write
            and status == 201
            and args.action not in LANDING_WRITES
            and args.action not in PUBLICATIONS
            and not upload
        )
        valid = (status == 200 or created) and validate(args, data, origin)
    if not valid:
        report(
            args.json,
            "invalid_response",
            "Invalid or incomplete API response.",
            status=status,
            request_id=request_id,
            uncertain=write,
            digest=digest,
            share=args if args.action == "advice_share" else None,
            action=args.action,
        )
        return 3, None
    return 0, data


def withdrawn_detail(file):
    return f" File {file['id']} (SHA-256 {file['sha256']}). Metadata and previous downloads remain."


def download(args, origin, token, path):
    with destination(args.output) as (directory, name):
        result, metadata = request(args, origin, token, path)
        if result:
            return result, None
        file = metadata["file"] if args.action == "package_download" else metadata
        if file["removed_at"]:
            report(
                args.json,
                "file_removed",
                "An operator withdrew this file." + withdrawn_detail(file),
            )
            return 1, None
        result, data = request(args, origin, token, path + "/content", expected=file)
        if result:
            return result, None
        try:
            publish_file(directory, name, data)
        except (OSError, KeyboardInterrupt) as error:
            detail = (
                "Destination already exists. Choose a new --output path."
                if isinstance(error, FileExistsError)
                else f"Cannot save verified download ({type(error).__name__}). Check --output."
            )
            report(args.json, "file_error", detail)
            return (130 if isinstance(error, KeyboardInterrupt) else 3), None
        return 0, file


def preview_visibility(args, origin, token):
    lookup = argparse.Namespace(action="repo_show", id=args.id, anonymous=False, json=args.json)
    path, _ = endpoint(lookup)
    result, repo = request(lookup, origin, token, path)
    if result:
        return result
    target = f"{repo['owner']}/{repo['name']}"
    if args.confirm != target:
        raise UsageError(f"Confirmation does not match repository {args.id} ({target}).")
    warning = (
        "Anyone can clone all reachable branches and history and read issues and reviews. "
        "Tags, releases, assets and packages become public. Discussion files remain member-only. "
        "Downloaded copies cannot be recalled. "
        "Independent forks survive unpublishing."
        if args.visibility == "public"
        else "Existing clones and downloaded copies of releases, assets and packages cannot be recalled. Independent forks remain available."
    )
    current = repo["visibility"]
    if args.json:
        notice = json.dumps(
            dict(repository=target, current=current, intended=args.visibility, warning=warning)
        )
    else:
        notice = f"{target}  {current} -> {args.visibility}. {warning}"
    print(notice, file=sys.stderr, flush=True)
    return 0


def announce_write(args, request_id):
    warning = None
    if args.action == "advice_share":
        warning = f"Share reviewed text with repository members as {args.actor} on {args.origin}."
    elif gp_integrations.handles(args.action):
        warning = gp_integrations.warning(args)
    elif args.action == "workflow_dispatch":
        warning = (
            f"Dispatch workflow {args.workflow} at {args.oid}. Retry with the original credential."
        )
    elif args.action == "pr_run":
        warning = f"Run workflow {args.workflow} on PR #{args.number} generation {args.generation} at {args.head_oid} against {args.base_oid}."
    elif args.action in ("run_rerun", "run_cancel"):
        warning = f"{'Rerun' if args.action == 'run_rerun' else 'Cancel'} run {args.run}."
    elif args.action == "attachment_add":
        warning = "Only repository members can read this file. The surrounding discussion may become public."
    elif args.action in PUBLICATIONS:
        audience = (
            "Anyone can read this publication."
            if args.visibility == "public"
            else "Publishing the repository later exposes this publication."
        )
        warning = (
            f"Confirmed audience: {args.visibility}. {audience} "
            "Releases, assets and packages are immutable. Downloaded copies cannot be recalled."
        )
    elif args.action == "star":
        warning = "Repository members can see your username while you star this repository."
    elif args.action == "profile_edit":
        warning = "Your biography is public wherever your profile is visible."
    elif args.action == "rename":
        warning = (
            f"Rename repository {args.id} to {args.name}. The old name stays reserved "
            "permanently and cannot be used to rename back."
        )
    elif args.action == "fork":
        warning = f"Create private fork {args.name} in your account from repository {args.id}."
    notice = {"request_id": request_id}
    if args.action in UPLOADS:
        notice.update(filename=args.filename, sha256=args.sha256)
    elif args.action in ("workflow_publish", "advice_share"):
        notice["sha256"] = args.sha256
    if warning:
        notice["warning"] = warning
    if args.json:
        print(json.dumps(notice), file=sys.stderr, flush=True)
    else:
        if warning:
            print(warning, file=sys.stderr)
        if args.action in UPLOADS:
            print(f"Filename: {args.filename}  SHA-256: {args.sha256}", file=sys.stderr)
        elif args.action in ("workflow_publish", "advice_share"):
            print(f"SHA-256: {args.sha256}", file=sys.stderr)
        print(f"Request ID: {request_id}", file=sys.stderr, flush=True)


def fork_commands(repo_id, source_id, origin, token):
    clone_url = None
    for action in ("repo_show", "branches", "social"):
        lookup = argparse.Namespace(action=action, id=repo_id, anonymous=False, json=False)
        path, _ = endpoint(lookup)
        result, data = request(lookup, origin, token, path)
        if result and action != "branches":
            print(
                f"Fork acknowledged. Refresh with gp repo show {repo_id}, gp branches {repo_id} and gp repo social {repo_id}.",
                file=sys.stderr,
            )
            return
        if action == "repo_show":
            clone_url = data["clone_url"]
        elif action == "branches":
            names = [] if result else [item["name"] for item in data["items"]]
            command = ["git", "clone"]
            if result or (names and "main" not in names and not names[0].isprintable()):
                print(
                    "Could not select a branch. If the checkout is empty, run git branch -r "
                    "inside the clone and choose a branch with git switch.",
                    file=sys.stderr,
                )
            elif names and "main" not in names:
                command.extend(["--branch", names[0]])
            print(shlex.join([*command, clone_url]))
        elif data["source"]:
            if data["source"]["id"] != source_id:
                print(
                    "Unexpected fork source. Check the upstream before adding it.", file=sys.stderr
                )
                return
            print(f"git remote add upstream {data['source']['clone_url']}")


def refresh_receipt(args, data, origin, token):
    lookup = argparse.Namespace(id=args.id, anonymous=False, json=False)
    if args.action == "merge":
        lookup.action = "attempt"
        lookup.attempt = data["id"]
        retry = f"gp merge show {args.id} {lookup.attempt}"
    else:
        lookup.action = "policy"
        lookup.branch = args.branch
        retry = f"gp policy show {args.id} --branch={shlex.quote(args.branch)}"
    path, _ = endpoint(lookup)
    result, current = request(lookup, origin, token, path)
    if result:
        print(f"Request acknowledged. Refresh failed. Run {safe(retry)}", file=sys.stderr)
    elif args.action == "merge" and (
        current["queued"] != args.queue
        or any(
            current[field] != getattr(args, field)
            for field in ("number", "generation", "base_oid", "head_oid", "method")
        )
    ):
        print(
            f"Attempt does not match the submission. Check {retry} before proceeding.",
            file=sys.stderr,
        )
    else:
        print(human(lookup, current))


def main(argv):
    try:
        args = arguments(argv)
        origin = configured_origin()
        token = None
        if not args.anonymous:
            token = os.environ.get("GIT_PLATFORM_TOKEN", "")
            if not re.fullmatch(r"[!-~]+", token):
                raise UsageError("Set GIT_PLATFORM_TOKEN to an account or repository token.")
            if dispatch_credential(token) and args.action != "workflow_dispatch":
                raise UsageError("A dispatch token can only be used with workflow dispatch.")
            if (
                package_credential(token)
                and args.action not in PACKAGE_READS
                and args.action != "package_publish"
            ):
                raise UsageError(
                    "A dedicated package token can only be used with package commands."
                )
        if args.action == "advice_share" and args.origin != origin:
            raise gp_advice.Changed("Restore the exact configured origin from advice preview.")
        path, payload = endpoint(args)
        request_id = None
        if hasattr(args, "request_id"):
            request_id = str(args.request_id or uuid.uuid4())
            payload["request_id"] = request_id
        upload = None
        if args.action in UPLOADS:
            body, upload = prepare_upload(args, payload)
        else:
            body = json.dumps(payload).encode() if payload is not None else None
            if body and len(body) > 1024 * 1024:
                raise UsageError("JSON request exceeds 1 MiB.")
        if args.action == "visibility":
            result = preview_visibility(args, origin, token)
            if result:
                return result
        if args.action in DOWNLOADS:
            result, data = download(args, origin, token, path)
        else:
            if request_id:
                announce_write(args, request_id)
            result, data = request(args, origin, token, path, body, request_id, upload=upload)
        if not result and args.action.startswith("advice_"):
            return gp_advice.finish(args, origin, data)
    except gp_advice.AdviceError as error:
        report(args.json, error.code, str(error), token=token)
        return error.exit_code
    except (UsageError, UnicodeError) as error:
        report("--json" in argv, "usage", str(error), token=os.environ.get("GIT_PLATFORM_TOKEN"))
        return 2

    if result:
        return result
    if args.action == "issues":
        data["items"] = [
            row
            for row in data["items"]
            if (args.state == "all" or row["state"] == args.state)
            and (not args.top_level or row["parent"] is None)
        ]
    if args.json and args.action == "code_search" and args.definitions:
        for row in data["items"]:
            row["items"] = display_hits(row, args.definitions)
    if args.json:
        print(json.dumps(data))
    else:
        if gp_integrations.handles(args.action):
            output = gp_integrations.human(args, data)
        elif gp_runs.handles(args.action):
            output = gp_runs.human(args, data, origin)
        else:
            output = human(args, data)
        print(output, end="" if output.endswith("\n") else "\n")
        if args.action == "fork":
            fork_commands(data["id"], args.id, origin, token)
        elif args.action in ("merge", "policy_set", "policy_remove"):
            sys.stdout.flush()
            refresh_receipt(args, data, origin, token)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
