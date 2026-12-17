#!/usr/bin/env python3
"""Git platform client for loopback HTTP or a trusted HTTPS origin."""

import argparse
import importlib
import json
import os
import re
import signal
import sys
from urllib.parse import urlencode

import gp_accounts
from gp_accounts import configured_origin as configured_origin
from gp_accounts import dispatch_credential, package_credential
from gp_http import Failure, api_error, exchange, strict_json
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
    human,
    is_oid,
    package_part,
    relative_path,
    safe,
    sha1,
    shell_argument,
    slug,
    validate,
)
from gp_response import command as followup_command
from gp_transfer import (
    UsageError,
    checked_bytes,
    destination,
    prepare_upload,
    publish_file,
    read_upload,
)

_CLI_DIR = os.path.dirname(os.path.abspath(__file__))


class _Lazy:
    __slots__ = ("_name", "_module")

    def __init__(self, name):
        self._name = name
        self._module = None

    def __getattr__(self, attr):
        module = self._module
        if module is None:
            added = _CLI_DIR not in sys.path
            if added:
                sys.path.insert(0, _CLI_DIR)
            try:
                module = importlib.import_module(self._name)
            finally:
                if added and _CLI_DIR in sys.path:
                    sys.path.remove(_CLI_DIR)
            self._module = module
        return getattr(module, attr)


gp_actions = _Lazy("gp_actions")
gp_advice = _Lazy("gp_advice")
gp_api = _Lazy("gp_api")
gp_community = _Lazy("gp_community")
gp_integrations = _Lazy("gp_integrations")
gp_mirrors = _Lazy("gp_mirrors")
gp_personal = _Lazy("gp_personal")
gp_runs = _Lazy("gp_runs")
gp_spaces = _Lazy("gp_spaces")
gp_space_git = _Lazy("gp_space_git")
gp_tools = _Lazy("gp_tools")
http_client = _Lazy("http.client")
shlex = _Lazy("shlex")
uuid = _Lazy("uuid")

PERSONAL_ACTIONS = {
    "library",
    "recent",
    "feed",
    "profile_pins",
    "pins_show",
    "pins_set",
    "overview",
}


def is_community(action):
    return action.startswith(("community_", "discussion_", "fork_"))


def is_integration(action):
    return action.startswith(("hook_", "contribution_"))


def is_automation(action):
    return action.startswith(("workflow_", "run_")) or action in (
        "runner_checks",
        "pr_run",
        "dispatch_tokens",
    )


def is_actions(action):
    return action.startswith("actions_")


PACKAGE_READS = {"packages", "package", "package_resolve", "package_download"}

SHORTCUTS = {"doctor", "browse", "clone", "checkout", "push", "status"}
PUBLIC_READS = {
    "actions_manifest",
    "space_mode",
    "community_show",
    "discussion_list",
    "discussion_show",
    "schema",
    "api",
    "browse",
    "clone",
    "checkout",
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
    "profile_pins",
    "projects",
    "project_show",
    "code_search",
    "branches",
    "tree",
    "overview",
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


def _parse_uuid(value):
    return uuid.UUID(value)


def retryable(parser, *, canonical=False):
    parser.option(
        "--request-id",
        type=canonical_uuid if canonical else _parse_uuid,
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


def discussion_query(value):
    value = value.strip()
    if not 1 <= len(value) <= 100:
        raise argparse.ArgumentTypeError("expected 1–100 characters after trimming")
    return value


def community_commands(commands):
    group = commands.add_parser("community").add_subparsers(required=True)
    command(group, "show", "community_show")
    settings = command(group, "set", "community_set")
    settings.option(
        "--outside",
        required=True,
        choices=("true", "false"),
        help="allow signed-in visitors to post and propose fixes on a public project",
    )
    settings.option("--version", required=True, type=version, help="version from community show")
    retryable(settings, canonical=True)
    inbox = group.add_parser("inbox", allow_abbrev=False)
    inbox.set_defaults(action="community_inbox")
    paged(inbox)


def discussion_commands(commands):
    group = commands.add_parser("discussion").add_subparsers(required=True)
    listing = command(group, "list", "discussion_list")
    listing.option("--category", choices=gp_community.CATEGORIES)
    listing.option("--state", choices=("open", "closed"))
    listing.option("--q", type=discussion_query, help="literal title substring")
    paged(listing)
    command(group, "show", "discussion_show", numbered=True)
    create = command(group, "create", "discussion_create")
    create.option("--category", required=True, choices=gp_community.CATEGORIES)
    create.option("--title", required=True, type=short_text)
    reply = command(group, "reply", "discussion_reply", numbered=True)
    for parser in (create, reply):
        parser.option("--body", required=True, type=message)
        parser.option(
            "--visibility-version",
            required=True,
            type=version,
            help="visibility_version after checking the audience with community show",
        )
        retryable(parser, canonical=True)
    for name in ("answer", "unanswer", "close", "reopen", "hide", "restore"):
        parser = command(group, name, "discussion_" + name, numbered=True)
        if name == "answer":
            parser.add_argument("reply", type=positive, metavar="REPLY")
        elif name in ("hide", "restore"):
            parser.option("--reply", type=positive, help="omit to moderate the entire topic")
        parser.option("--version", required=True, type=version, help="version from discussion show")
        retryable(parser, canonical=True)


def proposal_commands(pulls):
    sources = command(pulls, "sources", "fork_sources")
    sources.description = "List your direct forks of this public upstream."
    preview = command(pulls, "preview-fork", "fork_preview")
    preview.description = "Review the upstream and fork commits before publishing history."
    preview.option("--number", type=positive, help="preview an update to this pull request")
    create = command(pulls, "create-fork", "fork_create")
    create.option("--title", required=True, type=short_text)
    create.option("--body", required=True, help="up to 16,000 characters, may be empty")
    create.set_defaults(generation=0)
    update = command(pulls, "update-fork", "fork_update", numbered=True)
    update.option("--generation", required=True, type=positive, help="current preview generation")
    for parser in (preview, create, update):
        parser.option(
            "--source", required=True, type=positive, help="direct fork ID from pr sources"
        )
        parser.option("--base", required=True, type=git_branch, help="upstream branch")
        parser.option("--head", required=True, type=git_branch, help="fork branch")
    for parser in (create, update):
        parser.description = (
            "Use the exact pins from one pr preview-fork result. "
            "Publishing exposes reachable history, including deleted files and merged ancestors."
        )
        for side in ("base", "head"):
            parser.option(f"--{side}-oid", required=True, type=pinned_oid)
        parser.option("--visibility-version", required=True, type=version)
        parser.option("--upstream-name", required=True, type=identifier)
        parser.option("--source-visibility-version", required=True, type=version)
        parser.option(
            "--confirm-publish-history",
            nargs=0,
            required=True,
            help="publish the full commit and all reachable history permanently",
        )
        retryable(parser, canonical=True)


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
    clone = repos.add_parser("clone", allow_abbrev=False)
    clone.set_defaults(action="clone")
    clone.add_argument("repo", type=target)
    clone.add_argument("directory")
    push = repos.add_parser("push", allow_abbrev=False)
    push.set_defaults(action="push")
    push.add_argument("repo", type=target)
    push.option("--branch", required=True, type=git_branch)
    push.option("--oid", required=True, type=pinned_oid)
    repos.add_parser("list").set_defaults(action="repos")
    create = repos.add_parser("create", allow_abbrev=False)
    create.set_defaults(action="repo")
    create.add_argument("name", metavar="NAME")
    create.option("--mode", choices=("private", "hybrid", "public"))
    retryable(create, canonical=True)
    command(repos, "mode", "space_mode")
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


def opaque(value):
    if not gp_spaces.wire.opaque(value):
        raise argparse.ArgumentTypeError("expected a 32-digit lowercase hex ID")
    return value


def space_commands(commands):
    group = commands.add_parser("space", help="Manage private work in a Hybrid project")
    spaces = group.add_subparsers(required=True)

    def sub(group, name, action=None):
        parser = command(group, name, "space_" + (action or name))
        parser.add_argument("space", metavar="SPACE", type=opaque)
        return parser

    def confirm(parser, kind=None):
        parser.set_defaults(kind=kind)
        parser.option("--plan", required=True, type=opaque)
        parser.option("--sha256", required=True)
        retryable(parser, canonical=True)

    def versioned(parser):
        parser.option("--version", required=True, type=positive, help="version from space show")
        retryable(parser, canonical=True)

    command(spaces, "list", "space_list")
    for name in ("show", "access", "branches", "files", "audit"):
        sub(spaces, name)
    plan = command(spaces, "plan", "space_plan")
    plan.add_argument(
        "kind", metavar="ACTION", choices=gp_spaces.ACTIONS, help=", ".join(gp_spaces.ACTIONS)
    )
    plan.option("--space", type=opaque)
    plan.option("--input", required=True, help="JSON object file or - for stdin")
    confirm(command(spaces, "confirm", "space_confirm"))
    create = command(spaces, "create", "space_create")
    create.option("--name", required=True)
    create.option("--base", type=branch)
    invite = spaces.add_parser("invite").add_subparsers(required=True)
    preview = sub(invite, "preview", "invite")
    preview.option("--team", type=identifier)
    preview.option("--user", type=identifier)
    preview.option("--role", required=True, choices=gp_spaces.ROLES[1:])
    confirm(sub(invite, "confirm", "confirm"), "invite")
    rule = spaces.add_parser("rule").add_subparsers(required=True)
    preview = sub(rule, "preview", "rule")
    for flag in ("--branch", "--base"):
        preview.option(flag, required=True, type=branch)
    preview.add_argument("--path", required=True, action="append")
    preview.add_argument("--pusher", required=True, action="append", type=identifier)
    for flag in ("--additions", "--deletions"):
        preview.option(flag, nargs=0, default=False)
    confirm(sub(rule, "confirm", "confirm"), "rule")
    sub(rule, "pause", "pause").add_argument("rule_id", type=positive)
    sub(spaces, "consent").option("--token-id", required=True, type=positive)
    revoke = sub(spaces, "revoke")
    revoke.add_argument("token_id", type=positive)
    versioned(revoke)
    sub(spaces, "clone").add_argument("directory")
    for name in ("preview", "push", "status"):
        sub(spaces, name).option("--branch", type=branch, required=name != "status")
    for name in ("tree", "blob"):
        parser = sub(spaces, name)
        parser.option("--ref", required=True, type=branch)
        parser.option("--path", required=name == "blob", default="")
    upload = sub(spaces, "upload")
    upload.set_defaults(filename=None)
    upload.add_argument("file")
    upload.option("--sha256")
    versioned(upload)
    download = sub(spaces, "download")
    download.add_argument("file_id", type=positive)
    download.option("--output", required=True)
    withdraw = sub(spaces, "withdraw")
    withdraw.add_argument("file_id", type=positive)
    versioned(withdraw)
    pulls = spaces.add_parser("pr").add_subparsers(required=True)
    sub(pulls, "list", "pulls")
    sub(pulls, "show", "pull").add_argument("number", type=positive)
    for name in ("create", "comment", "approve", "request-changes", "close", "reopen", "merge"):
        parser = sub(pulls, name, "pr_create" if name == "create" else "pr_action")
        if name == "create":
            parser.option("--base", required=True, type=branch)
            parser.option("--head", required=True, type=branch)
            parser.option("--title", required=True, type=short_text)
        else:
            parser.set_defaults(decision=name.replace("-", "_"))
            parser.add_argument("number", type=positive)
            parser.option("--generation", type=positive, required=True)
        parser.option("--base-oid", required=True, type=pinned_oid)
        parser.option("--head-oid", required=True, type=pinned_oid)
        parser.option("--body", default="")
        versioned(parser)


def library_page(value):
    if not gp_personal.PAGE.fullmatch(value):
        raise argparse.ArgumentTypeError("expected a positive page number of up to nine digits")
    return value


def pin_ids(value):
    ids = value.split(",")
    if len(ids) > 12 or len(ids) != len(set(ids)):
        raise argparse.ArgumentTypeError("expected up to 12 distinct repository IDs")
    for repo_id in ids:
        positive(repo_id)
    return value


def personal_commands(commands):
    library = commands.add_parser("library").add_subparsers(required=True)
    for collection in ("repos", "stars"):
        listing = library.add_parser(collection, allow_abbrev=False)
        listing.set_defaults(action="library", collection=collection)
        listing.option("--q", type=explore_query, help="literal part of owner/name")
        listing.option("--owner", type=identifier)
        listing.option("--ownership", choices=("all", "mine", "others"))
        listing.option("--role", choices=("all", "owner", "writer", "reader", "visitor"))
        listing.option("--visibility", choices=("all", "private", "public"))
        listing.option("--kind", choices=("all", "original", "fork"))
        listing.option("--language", choices=gp_personal.LANGUAGES)
        listing.option("--min-stars", type=version)
        listing.option("--days", choices=("7", "30", "90"))
        sorts = ["changed", "name", "stars"]
        if collection == "stars":
            sorts.append("starred")
        listing.option("--sort", choices=sorts)
        listing.option("--page", type=library_page)
    recent = commands.add_parser("recent", allow_abbrev=False)
    recent.set_defaults(action="recent")
    recent.option("--q", type=explore_query, help="search all memberships and stars")
    commands.add_parser("feed", allow_abbrev=False).set_defaults(action="feed")
    overview = command(commands, "overview", "overview")
    overview.option("--ref", required=True, type=git_branch, help="branch name")

    pins = commands.add_parser("pins").add_subparsers(required=True)
    pins.add_parser("show", allow_abbrev=False).set_defaults(action="pins_show")
    save = pins.add_parser("set", allow_abbrev=False)
    save.set_defaults(action="pins_set")
    save.option("--version", required=True, type=version)
    selection = save.add_mutually_exclusive_group(required=True)
    selection.add_argument("--ids", type=pin_ids, action=Once, help="ordered, comma-separated IDs")
    selection.add_argument("--clear", action=Once, nargs=0, default=False)
    save.option("--confirm-public", nargs=0, default=False, help=gp_personal.WARNING)
    retryable(save, canonical=True)


def discovery_commands(commands):
    personal_commands(commands)
    for action in ("starred", "activity"):
        listing = commands.add_parser(action, allow_abbrev=False)
        listing.set_defaults(action=action)
        paged(listing)
    profiles = commands.add_parser("profile").add_subparsers(required=True)
    for name, action in (
        ("show", "profile"),
        ("repos", "profile_repos"),
        ("activity", "profile_activity"),
        ("pins", "profile_pins"),
    ):
        listing = profiles.add_parser(name, allow_abbrev=False)
        listing.set_defaults(action=action)
        listing.add_argument("user", type=identifier, metavar="USER")
        if name in ("repos", "activity"):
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
    for name in ("show", "logs", "artifacts", "download", "rerun", "cancel"):
        parser = command(runs, name, "run_" + name)
        parser.add_argument("run", type=positive, metavar="RUN")
        if name in ("rerun", "cancel"):
            retryable(parser, canonical=True)
        if name == "download":
            parser.add_argument("file_id", type=positive, metavar="ID")
            parser.option("--output", required=True)
        if name == "logs":
            parser.option("--step", type=context)
            parser.option("--find", help="literal, case-sensitive text, 1–200 characters")
            parser.option("--context", choices=tuple(map(str, range(11))), help="default 2")


def actions_commands(commands):
    actions = commands.add_parser("actions").add_subparsers(required=True)
    actions.add_parser("manifest", allow_abbrev=False).set_defaults(action="actions_manifest")
    workflows = actions.add_parser("workflow").add_subparsers(required=True)
    command(workflows, "list", "actions_list")
    for name in ("show", "history"):
        parser = command(workflows, name, "actions_" + name)
        parser.add_argument("policy", type=positive, metavar="POLICY", help="policy version ID")
        if name == "history":
            paged(parser)
    requirements = command(workflows, "requirements", "actions_requirements")
    requirements.option("--branch", type=branch, required=True)
    for name in ("validate", "approve"):
        parser = command(workflows, name, "actions_" + name)
        parser.add_argument(
            "path", type=actions_path, metavar="PATH", help=".github/workflows/NAME.yml"
        )
        if name == "validate":
            parser.option(
                "--ref", type=actions_ref, required=True, help="branch, full ref or commit"
            )
        else:
            parser.option("--oid", type=pinned_oid, required=True, help="commit from validate")
            parser.option("--version", type=version, required=True, help="current version or 0")
            retryable(parser, canonical=True)
    require = command(workflows, "require", "actions_require")
    require.option("--branch", type=branch, required=True)
    require.option("--version", type=version, required=True, help="rule version from requirements")
    require.add_argument(
        "--job",
        dest="jobs",
        action="append",
        metavar="PATH:JOB",
        help="repeat once per job; the list replaces every required job",
    )
    require.option("--queue", choices=("true", "false"), help="required with --job")
    require.option(
        "--clear", nargs=0, default=False, help="remove every required job and queue check"
    )
    retryable(require, canonical=True)
    disable = command(workflows, "disable", "actions_disable")
    disable.add_argument("policy", type=positive, metavar="POLICY", help="current policy ID")
    retryable(disable, canonical=True)
    dispatch = command(workflows, "dispatch", "actions_dispatch")
    dispatch.add_argument("policy", type=positive, metavar="POLICY", help="current policy ID")
    dispatch.option("--oid", type=pinned_oid, required=True, help="full commit to run")
    dispatch.option(
        "--inputs-file",
        dest="file",
        metavar="FILE",
        help="JSON object of typed inputs, up to 1 MiB; no secrets",
    )
    dispatch.option(
        "--sha256", metavar="HEX", help="original inputs file digest, required on retry"
    )
    retryable(dispatch, canonical=True)
    deployments = actions.add_parser("deployment").add_subparsers(required=True)
    listing = command(deployments, "list", "actions_deployment_list")
    listing.option("--environment", metavar="NAME", help="filter by environment name")
    paged(listing)
    show = command(deployments, "show", "actions_deployment_show")
    show.add_argument("deployment", type=positive, metavar="DEPLOYMENT", help="deployment ID")
    for verb in ("pending", "approve", "reject"):
        parser = command(deployments, verb, "actions_review_" + verb)
        parser.add_argument("run", type=positive, metavar="RUN", help="Actions run ID")
        if verb == "pending":
            parser.description = "List the latest attempt's pending gates and review eligibility."
            continue
        parser.add_argument(
            "--environment",
            action="append",
            required=True,
            metavar="NAME",
            help="repeat for each environment to review",
        )
        parser.add_argument(
            "--gate",
            action="append",
            required=True,
            metavar="GATE",
            help="repeat for every gate listed by pending in the selected environments",
        )
        parser.option("--comment", default="", help="review comment of up to 1000 characters")
        parser.option("--confirm", nargs=0, required=True, help=f"{verb} the selected gates")
        retryable(parser, canonical=True)
    environments = actions.add_parser("environment").add_subparsers(required=True)
    for verb in ("list", "show", "set", "delete"):
        parser = command(environments, verb, "actions_environment_" + verb)
        if verb != "list":
            parser.add_argument("name", metavar="NAME")
        if verb in ("set", "delete"):
            version_help = "current version" + (" (0 to create)" if verb == "set" else "")
            parser.option("--version", required=True, metavar="V", help=version_help)
            effect = (
                "replace all rules"
                if verb == "set"
                else "delete the environment, variables and secrets"
            )
            parser.option(
                "--confirm",
                nargs=0,
                required=True,
                help=f"{effect} and invalidate jobs waiting for approval",
            )
            retryable(parser, canonical=True)
        if verb == "set":
            parser.option("--wait-timer", required=True, metavar="MINUTES", help="0 to 43200")
            parser.option(
                "--branch-policy", required=True, choices=("all", "protected", "selected")
            )
            parser.add_argument(
                "--pattern",
                action="append",
                default=[],
                metavar="branch:GLOB|tag:GLOB",
                help="repeat for each selected rule (up to 50)",
            )
            reviewers = parser.add_mutually_exclusive_group(required=True)
            reviewers.add_argument(
                "--reviewer",
                action="append",
                type=identifier,
                metavar="USER",
                help="repeat for up to six reviewers",
            )
            reviewers.add_argument("--no-reviewers", action=Once, nargs=0)
            receiver = parser.add_mutually_exclusive_group()
            receiver.add_argument(
                "--receiver",
                action=Once,
                metavar="NAME",
                help="bind the current destination revision (omit to keep the saved revision)",
            )
            receiver.add_argument(
                "--clear-receiver", action=Once, nargs=0, help="remove the receiver"
            )
    variables = actions.add_parser("variable").add_subparsers(required=True)
    for verb in ("list", "show", "set", "delete"):
        parser = command(variables, verb, "actions_variable_" + verb)
        parser.option("--environment", metavar="ENV", help="use this environment's variables")
        if verb != "list":
            parser.add_argument("name", metavar="NAME")
        if verb in ("set", "delete"):
            parser.option(
                "--version",
                required=True,
                metavar="V",
                help="current variable or environment version (0 only to create a repository variable)",
            )
            retryable(parser, canonical=True)
        if verb == "set":
            parser.option(
                "--file",
                required=True,
                metavar="PATH",
                help="1 to 49152 bytes of UTF-8 configuration visible to members. Never use secrets.",
            )
            parser.option("--sha256", metavar="HEX", help="original file digest, required on retry")
        if verb == "delete":
            parser.option("--confirm", nargs=0, required=True, help="confirm variable deletion")
    secrets = actions.add_parser("secret").add_subparsers(required=True)
    for verb in ("list", "set", "delete"):
        parser = command(secrets, verb, "actions_secret_" + verb)
        parser.option("--environment", metavar="ENV", help="use this environment's secrets")
        if verb == "list":
            continue
        parser.add_argument("name", metavar="NAME")
        parser.option(
            "--version",
            required=True,
            metavar="V",
            help="current secret or environment version (0 only to create a repository secret)",
        )
        parser.option(
            "--confirm-account",
            type=identifier,
            required=True,
            metavar="USER",
            help="exact username of the administrator making this change",
        )
        retryable(parser, canonical=True)
        if verb == "set":
            parser.option(
                "--value-stdin",
                nargs=0,
                required=True,
                help="pipe 1 to 49152 UTF-8 bytes without NUL. Line endings are preserved.",
            )
        else:
            parser.option("--confirm", nargs=0, required=True, help="confirm secret deletion")
    caches = actions.add_parser("cache").add_subparsers(required=True)
    paged(command(caches, "list", "actions_cache_list"))
    command(caches, "usage", "actions_cache_usage")
    delete = command(caches, "delete", "actions_cache_delete")
    delete.add_argument("cache", type=positive, metavar="CACHE", help="cache entry ID")
    delete.option("--confirm", nargs=0, required=True, help="deletion can slow future jobs")
    retryable(delete, canonical=True)
    artifacts = actions.add_parser("artifact").add_subparsers(required=True)
    for name in ("list", "download", "promote"):
        parser = command(artifacts, name, "actions_artifact_" + name)
        parser.add_argument("run", type=positive, metavar="RUN", help="run ID, not the #N number")
        if name in ("download", "promote"):
            parser.add_argument("file_id", type=positive, metavar="ARTIFACT")
        if name == "download":
            parser.option("--output", required=True, metavar="PATH")
        if name == "promote":
            parser.option(
                "--release", type=positive, required=True, help="release ID at the tested commit"
            )
            parser.option("--filename", required=True, metavar="NAME", help="exact artifact name")
            parser.option(
                "--sha256", required=True, metavar="HEX", help="reviewed lowercase digest"
            )
            parser.option("--visibility", required=True, choices=("private", "public"))
            retryable(parser, canonical=True)
    runs = actions.add_parser("run").add_subparsers(required=True)
    listing = command(runs, "list", "actions_run_list")
    paged(listing)
    for name in ("show", "jobs", "logs"):
        parser = command(runs, name, "actions_run_" + name)
        parser.add_argument("run", type=positive, metavar="RUN", help="run ID, not the #N number")
        if name == "logs":
            parser.option("--job", type=positive, metavar="JOB", help="job row ID from run jobs")
            parser.option("--find", help="literal, case-sensitive text, 1–200 characters")
            parser.option(
                "--context", choices=tuple(map(str, range(11))), help="default 2; needs --find"
            )
    for name in ("cancel", "rerun"):
        parser = command(runs, name, "actions_run_" + name)
        parser.add_argument("run", type=positive, metavar="RUN", help="run ID, not the #N number")
        if name == "rerun":
            parser.option(
                "--failed",
                nargs=0,
                default=False,
                help="failed and cancelled jobs and their dependents",
            )
            parser.add_argument(
                "--job",
                dest="jobs",
                action="append",
                metavar="KEY",
                help="workflow job or call key from run jobs, not a row ID; repeat per job",
            )
        retryable(parser, canonical=True)


def actions_path(value):
    if not gp_actions.workflow_path(value) or len(value.encode()) > 255:
        raise argparse.ArgumentTypeError("expected .github/workflows/NAME.yml or .yaml")
    return value


def actions_ref(value):
    if not gp_actions.validation_ref(value):
        raise argparse.ArgumentTypeError(
            "expected a branch, a full refs/ name or a full lowercase SHA-1 commit"
        )
    return value


def mirror_commands(commands):
    mirrors = commands.add_parser(
        "mirror", help="Preview and manage repository mirrors as owner"
    ).add_subparsers(required=True)
    command(mirrors, "list", "mirror_list")
    add = command(mirrors, "add", "mirror_add")
    retryable(add, canonical=True)
    add.add_argument("direction", choices=("pull", "push"))
    add.option("--repository", type=confirmation, required=True, metavar="OWNER/NAME")
    add.option("--mode", choices=gp_mirrors.MODES, required=True)
    add.option("--mode-version", type=positive, required=True)
    add.option("--visibility-version", type=version, required=True)
    add.option("--remote", type=context, help="operator name from mirror list")
    selection = add.add_mutually_exclusive_group(required=True)
    selection.add_argument("--all-branches", action=Once, nargs=0)
    selection.add_argument("--branches", action=Once, help="up to 32 exact names, comma-separated")
    add.option("--tags", nargs=0, help="include all tags and their reachable history")
    add.option("--interval", choices=tuple(map(str, gp_mirrors.INTERVALS)), default="0")
    add.option("--on-push", nargs=0, help="sync outgoing changes on the next worker scan")
    add.option("--exact", nargs=0, help="allow later rewrites and deletions after approval")
    add.option("--new-destination", nargs=0, help="attest to a new, empty dedicated destination")

    controls = {}
    for name in ("reconnect", "approve", "preview", "sync", "pause", "remove"):
        parser = command(mirrors, name, "mirror_" + name)
        parser.add_argument("link", type=positive, metavar="LINK")
        parser.option("--version", type=positive, required=True, help="version from mirror list")
        retryable(parser, canonical=True)
        controls[name] = parser
    for parser in (add, controls["reconnect"]):
        parser.option("--url", required=True, help="exact HTTPS repository URL, no credentials")
        parser.option("--revision", help="full operator revision from mirror list")
        parser.option("--username", help="dedicated remote username for an owner connection")
        parser.option("--token-stdin", nargs=0, help="pipe the remote token with --username")
        parser.option(
            "--confirm-preview",
            nargs=0,
            required=True,
            help="allow a read-only connection that may send the remote credential",
        )
    approve = controls["approve"]
    approve.option("--digest", required=True, help="full digest of the reviewed changes")
    consent = approve.add_mutually_exclusive_group(required=True)
    consent.add_argument("--confirm-sync", action=Once, nargs=0, help="approve Preserve updates")
    consent.add_argument(
        "--confirm-exact",
        action=Once,
        nargs=0,
        help="approve rewrites and deletions. Confirm complete source visibility for pull "
        "or remote default branch protection for push",
    )


def integration_commands(commands):
    hooks = commands.add_parser("hook", help="Manage repository event delivery").add_subparsers(
        required=True
    )
    command(hooks, "list", "hook_list")
    command(hooks, "extensions", "hook_extensions")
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


def target(value):
    return confirmation(value) if "/" in value else positive(value)


def git_branch(value):
    if not branch_name(value, limit=4096):
        raise argparse.ArgumentTypeError("expected an exact Git branch name")
    return value


def tooling_commands(commands):
    account = commands.add_parser("account").add_subparsers(required=True)
    for edit in ("list", "add", "remove", "bind", "unbind"):
        parser = account.add_parser(edit, allow_abbrev=False)
        parser.set_defaults(action="account", edit=edit)
        if edit not in ("list", "unbind"):
            parser.add_argument("name", type=gp_accounts.selector)
        if edit == "add":
            parser.option("--user", required=True, type=identifier)
            parser.option("--origin", required=True)
        elif edit == "bind":
            parser.option("--replace", nargs=0, default=False)
        elif edit == "unbind":
            parser.option("--path", metavar="ABSOLUTE_ROOT")
    doctor = commands.add_parser("doctor", allow_abbrev=False)
    doctor.set_defaults(action="doctor")
    doctor.add_argument("repo", nargs="?", type=target)
    browse = commands.add_parser("browse", allow_abbrev=False)
    browse.set_defaults(action="browse")
    browse.add_argument("repo", type=target)
    browse.option("--pr", type=positive)
    browse.option("--tab", choices=("files", "discussion", "merge"))
    browse.option("--thread", type=positive)
    browse.option("--ref", type=git_branch)
    browse.option("--path")
    browse.option("--line", type=positive)
    commands.add_parser("schema").set_defaults(action="schema")
    api = commands.add_parser("api", allow_abbrev=False)
    api.set_defaults(action="api")
    api.add_argument("path")
    api.option("--method", choices=("GET", "POST"), default="GET")
    api.add_argument("--query", action="append", default=[], metavar="KEY=VALUE")
    api.option("--fields")
    api.option("--paginate", nargs=0, default=False)
    api.option("--input")
    retryable(api, canonical=True)


TOP_LEVEL_COMMANDS = (
    ("account", "account", None),
    ("doctor", "doctor", None),
    ("browse", "browse", None),
    ("schema", "schema", None),
    ("api", "api", None),
    ("explore", "explore", None),
    ("repo", "repo", None),
    ("access", "access", None),
    ("team", "team", None),
    ("library", "library", None),
    ("recent", "recent", None),
    ("feed", "feed", None),
    ("overview", "overview", None),
    ("pins", "pins", None),
    ("starred", "starred", None),
    ("activity", "activity", None),
    ("profile", "profile", None),
    ("project", "project", None),
    ("code-search", "code-search", None),
    ("attachment", "distribution", None),
    ("tag", "distribution", None),
    ("release", "distribution", None),
    ("package", "distribution", None),
    (
        "actions",
        "actions",
        "Validate, approve, disable, dispatch and read YAML Actions workflow policies and runs",
    ),
    ("workflow", "automation", None),
    ("run", "automation", None),
    ("mirror", "mirror", "Preview and manage repository mirrors as owner"),
    ("hook", "integration", "Manage repository event delivery"),
    ("contribution", "integration", "Declare and moderate automated work"),
    ("advice", "advice", "Preview a review, request it locally or share reviewed text"),
    ("auth", "auth", None),
    ("branches", "branches", None),
    ("tree", "tree", None),
    ("blob", "blob", None),
    ("search", "search", None),
    ("issue", "issue", None),
    ("community", "community", "Manage outside participation and read your timeline"),
    ("space", "space", "Manage private work in a Hybrid project"),
    ("discussion", "discussion", "Ask questions, reply and moderate repository discussions"),
    ("notifications", "notifications", None),
    ("pr", "pr", None),
    ("merge", "merge", None),
    ("policy", "policy", None),
)
TOP_LEVEL_GROUPS = {name: group for name, group, _ in TOP_LEVEL_COMMANDS}


def _selected_command(argv):
    i = 0
    while i < len(argv):
        token = argv[i]
        if token == "--":
            command = argv[i + 1] if i + 1 < len(argv) else None
            return command if command in TOP_LEVEL_GROUPS else None
        if token in ("-h", "--help", "--version"):
            return None
        if token in ("--json", "--anonymous"):
            i += 1
        elif token == "--account":
            i += 2
        elif token.startswith("--account="):
            i += 1
        elif token.startswith("-"):
            return None
        else:
            return token if token in TOP_LEVEL_GROUPS else None
    return None


def _build_command(commands, selected):
    group = TOP_LEVEL_GROUPS[selected]
    if group in ("account", "doctor", "browse", "schema", "api"):
        if selected == "schema":
            commands.add_parser("schema").set_defaults(action="schema")
        elif selected == "api":
            api = commands.add_parser("api", allow_abbrev=False)
            api.set_defaults(action="api")
            api.add_argument("path")
            api.option("--method", choices=("GET", "POST"), default="GET")
            api.add_argument("--query", action="append", default=[], metavar="KEY=VALUE")
            api.option("--fields")
            api.option("--paginate", nargs=0, default=False)
            api.option("--input")
            retryable(api, canonical=True)
        else:
            tooling_commands(commands)
    elif group == "explore":
        explore = commands.add_parser("explore", allow_abbrev=False)
        explore.set_defaults(action="explore")
        explore.option("--query", type=explore_query, help="literal part of owner/name")
        explore.option("--kind", choices=("all", "original", "fork"))
        paged(explore)
    elif group in ("repo", "access", "team"):
        repository_commands(commands)
    elif group == "space":
        space_commands(commands)
    elif group == "library":
        library = commands.add_parser("library").add_subparsers(required=True)
        for collection in ("repos", "stars"):
            listing = library.add_parser(collection, allow_abbrev=False)
            listing.set_defaults(action="library", collection=collection)
            listing.option("--q", type=explore_query, help="literal part of owner/name")
            listing.option("--owner", type=identifier)
            listing.option("--ownership", choices=("all", "mine", "others"))
            listing.option("--role", choices=("all", "owner", "writer", "reader", "visitor"))
            listing.option("--visibility", choices=("all", "private", "public"))
            listing.option("--kind", choices=("all", "original", "fork"))
            listing.option("--language", choices=gp_personal.LANGUAGES)
            listing.option("--min-stars", type=version)
            listing.option("--days", choices=("7", "30", "90"))
            sorts = ["changed", "name", "stars"]
            if collection == "stars":
                sorts.append("starred")
            listing.option("--sort", choices=sorts)
            listing.option("--page", type=library_page)
    elif group == "recent":
        recent = commands.add_parser("recent", allow_abbrev=False)
        recent.set_defaults(action="recent")
        recent.option("--q", type=explore_query, help="search all memberships and stars")
    elif group == "feed":
        commands.add_parser("feed", allow_abbrev=False).set_defaults(action="feed")
    elif group == "overview":
        overview = command(commands, "overview", "overview")
        overview.option("--ref", required=True, type=git_branch, help="branch name")
    elif group == "pins":
        pins = commands.add_parser("pins").add_subparsers(required=True)
        pins.add_parser("show", allow_abbrev=False).set_defaults(action="pins_show")
        save = pins.add_parser("set", allow_abbrev=False)
        save.set_defaults(action="pins_set")
        save.option("--version", required=True, type=version)
        selection = save.add_mutually_exclusive_group(required=True)
        selection.add_argument(
            "--ids", type=pin_ids, action=Once, help="ordered, comma-separated IDs"
        )
        selection.add_argument("--clear", action=Once, nargs=0, default=False)
        save.option("--confirm-public", nargs=0, default=False, help=gp_personal.WARNING)
        retryable(save, canonical=True)
    elif group in ("starred", "activity"):
        listing = commands.add_parser(selected, allow_abbrev=False)
        listing.set_defaults(action=selected)
        paged(listing)
    elif group == "code-search":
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
    elif group in ("profile", "project"):
        discovery_commands(commands)
    elif group == "distribution":
        distribution_commands(commands)
    elif group == "automation":
        automation_commands(commands)
    elif group == "actions":
        actions_commands(commands)
    elif group == "integration":
        integration_commands(commands)
    elif group == "mirror":
        mirror_commands(commands)
    elif group == "advice":
        advice_commands(commands)
    elif group == "auth":
        auth = commands.add_parser("auth").add_subparsers(required=True)
        auth.add_parser("status").set_defaults(action="status")
        for name in ("tokens", "package-tokens", "dispatch-tokens"):
            tokens = auth.add_parser(name, allow_abbrev=False)
            tokens.set_defaults(action=name.replace("-", "_"))
            paged(tokens)
    elif group == "branches":
        command(commands, "branches", "branches")
    elif group in ("tree", "blob"):
        browse = command(commands, selected, selected)
        browse.add_argument("--ref", required=True, help="branch name")
        browse.add_argument(
            "--path",
            required=selected == "blob",
            default="",
            help="repository-relative path (tree defaults to root)",
        )
    elif group == "search":
        search = command(commands, "search", "search")
        search.option("--ref", required=True, help="branch name")
        search.option("--query", required=True, type=query_text, help="case-sensitive literal")
    elif group == "issue":
        issue_commands(commands)
    elif group == "community":
        community_commands(commands)
    elif group == "discussion":
        discussion_commands(commands)
    elif group == "notifications":
        notification_commands(commands)
    elif group == "pr":
        pull_commands(commands)
    elif group in ("merge", "policy"):
        merge_commands(commands)


def arguments(argv):
    for arg in argv:
        arg.encode("utf-8")
    root = Parser(prog="gp", description=__doc__, allow_abbrev=False)
    root.add_argument("--version", action="version", version="gp 0.1.0")
    root.option("--account", type=gp_accounts.selector, metavar="NAME")
    root.add_argument("--json", action="store_true", help="write API JSON to stdout")
    root.option("--anonymous", nargs=0, default=False, help="omit credentials for public reads")
    commands = root.add_subparsers(required=True)
    selected = _selected_command(argv)
    if selected in ("space", "mirror") and any(
        gp_accounts.SPACE_TOKEN.search(value) for value in argv
    ):
        raise UsageError("Keep space Git credentials out of command arguments.")
    if selected is not None:
        _build_command(commands, selected)
    else:
        for name, _, help_text in TOP_LEVEL_COMMANDS:
            if help_text is not None:
                commands.add_parser(name, help=help_text)
            else:
                commands.add_parser(name)
    try:
        args = root.parse_args(argv)
    except UsageError:
        if (
            "actions" in argv
            and "deployment" in argv
            and any(value.partition("=")[0] == "--comment" for value in argv)
        ):
            # A malformed global option can prevent command selection before argparse echoes the comment.
            raise UsageError(
                "Use --comment once with approve or reject. Include ID RUN,"
                " --environment NAME, --gate GATE and --confirm."
            ) from None
        if selected == "actions" and any(
            tuple(argv[i : i + 2]) == ("actions", "secret") for i in range(len(argv))
        ):
            raise UsageError(
                "Invalid secret arguments. Use --value-stdin for set and --confirm for delete."
                " See gp actions secret --help."
            ) from None
        if selected == "actions" and any(
            tuple(argv[i : i + 2]) == ("actions", "variable") for i in range(len(argv))
        ):
            # argparse can quote a value supplied by mistake.
            raise UsageError(
                "Invalid variable arguments. Use --file for set and --confirm for delete. See gp actions variable --help."
            ) from None
        if selected == "mirror":
            raise UsageError("Invalid mirror arguments. See gp mirror --help.") from None
        if selected == "space":
            raise UsageError("Invalid private command or arguments. See gp space --help.") from None
        raise
    if args.action == "repo":
        if args.mode:
            args.action = "space_repository"
        elif args.request_id:
            raise UsageError("Repository creation with --request-id requires --mode.")
        else:
            del args.request_id
    if args.anonymous and args.action not in PUBLIC_READS:
        raise UsageError("--anonymous is only available for public reads.")
    if args.action == "pins_set" and args.clear and args.confirm_public:
        raise UsageError("--clear cannot be combined with --confirm-public.")
    if args.action == "run_logs":
        if args.json and any(v is not None for v in (args.step, args.find, args.context)):
            raise UsageError("--json returns the entire log. Remove --step, --find and --context.")
        if args.find is not None and not 1 <= len(args.find) <= 200:
            raise UsageError("--find must contain 1–200 characters.")
        args.context = int(args.context or "2")
    if args.action == "actions_run_logs":
        if args.json and (args.find is not None or args.context is not None):
            raise UsageError(
                "--json returns the complete log of the job. Remove --find and --context."
            )
        if args.context is not None and args.find is None:
            raise UsageError("--context needs --find.")
        if args.find is not None and not 1 <= len(args.find) <= 200:
            raise UsageError("--find must contain 1–200 characters.")
        args.context = int(args.context or "2")
    return args


def pull_commands(commands):
    pulls = commands.add_parser("pr").add_subparsers(required=True)
    proposal_commands(pulls)
    checkout = pulls.add_parser("checkout", allow_abbrev=False)
    checkout.set_defaults(action="checkout")
    checkout.add_argument("repo", type=target)
    checkout.add_argument("number", type=positive)
    checkout.add_argument("directory")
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
    if is_actions(args.action):
        return gp_actions.endpoint(args)
    if args.action.startswith("mirror_"):
        return gp_mirrors.endpoint(args)
    if args.action.startswith("space_"):
        return gp_spaces.endpoint(args)
    if is_community(args.action):
        return gp_community.endpoint(args)
    if args.action == "library":
        path = "/library/stars" if args.collection == "stars" else "/library"
        return page("/api/v1" + path, None, **gp_personal.filters(args))
    if args.action == "recent":
        return page("/api/v1/recent", None, **({"q": args.q} if args.q else {}))
    if args.action == "feed":
        return "/api/v1/feed", None
    if args.action == "overview":
        return page(f"/api/v1/repos/{args.id}/overview", None, ref=args.ref)
    if args.action == "profile_pins":
        return f"/api/v1/people/{args.user}/pins", None
    if args.action == "pins_show":
        return "/api/v1/account/pins", None
    if args.action == "pins_set":
        return "/api/v1/account/pins", dict(
            version=args.version,
            ids=args.ids or "",
            confirm="public" if args.confirm_public else "",
        )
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
    if is_integration(args.action):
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
        case "hook_extensions":
            return root + "/extensions", None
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
        case "run_artifacts":
            return f"{runs}/{args.run}/artifacts", None
        case "run_download":
            return f"{runs}/{args.run}/artifacts/{args.file_id}", None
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


CONTROL_RETRY = (
    " Keep the same server, account and run, and for a rerun the same --failed or --job options"
    " in the same order. Check gp actions run show before starting a new request; a new request"
    " ID can start another attempt."
)
DISPATCH_RETRY = (
    " Use the same server, account, policy and commit. A new request ID can start a second run."
)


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
    account=None,
    retry_after=None,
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
        elif action == "actions_artifact_promote":
            detail += (
                " Keep the same server, account, credentials, repository, run, artifact,"
                " release, filename and visibility. Reuse this request ID even after expiry."
            )
        elif action == "workflow_publish":
            detail += " Keep the original definition bytes, name and version."
        elif action == "space_upload":
            detail += " Keep the original bytes, filename, space and version."
        elif action == "actions_variable_set":
            detail += " Keep the original file bytes."
        elif action == "actions_dispatch":
            detail += " Keep the original inputs file bytes." + DISPATCH_RETRY
        else:
            detail += " Keep the original bytes, filename, target, visibility and source."
    elif uncertain and request_id:
        detail += f" Outcome unknown. Retry the identical command with --request-id {request_id}."
        if action in ("mirror_add", "mirror_reconnect"):
            detail += (
                " Inspect gp mirror list first. Keep the original account, URL and credentials."
            )
        if action == "workflow_dispatch":
            detail += " Use the original credential. A different token may create a separate run."
        if action in ("actions_approve", "actions_disable"):
            detail += (
                " Do not start a new request until gp actions workflow history shows the result."
            )
        if action == "actions_require":
            detail += (
                " Keep the same branch, version, jobs and queue choice. Once the change applies,"
                " a new request with this version is refused as stale."
            )
        if action == "actions_dispatch":
            detail += DISPATCH_RETRY
        if action in ("actions_run_cancel", "actions_run_rerun"):
            detail += CONTROL_RETRY
        if action == "actions_cache_delete":
            detail += (
                " Keep the same server, account, credentials, repository and cache ID."
                " A new entry with the same key has a different ID."
            )
    elif uncertain:
        detail += " Outcome unknown. Check repo list before retrying the same name."
    if uncertain and action in ("actions_review_approve", "actions_review_reject"):
        detail += gp_actions.reviews.RETRY
    if uncertain and action in ("actions_environment_set", "actions_environment_delete"):
        detail += gp_actions.environments.RETRY
    if uncertain and action in ("actions_variable_set", "actions_variable_delete"):
        detail += gp_actions.variables.RETRY
    if uncertain and action in ("actions_secret_set", "actions_secret_delete"):
        detail += gp_actions.secrets.RETRY
        if action == "actions_secret_set":
            detail += " Pipe the original bytes again."
    if action in ("fork", "cancel_fork") and (uncertain or status in (403, 404, 413)):
        detail += " Check Account or gp repo pending-forks with an account token."
        if action == "fork" and status == 413:
            detail += " Use gp repo cancel-fork ID --confirm NAME to release the reservation."
        elif action == "fork":
            detail += " Check gp repo list for a completed copy."
    if account and (uncertain or request_id or code == "actor_changed"):
        detail += f" Keep --account {account} and GIT_PLATFORM_TOKEN_{account}."
    error = dict(code=code, detail=detail)
    if retry_after is not None:
        error["retry_after"] = retry_after
    if status:
        error["status"] = status
    if request_id:
        error["request_id"] = request_id
    prefix = f"HTTP {status} " if status else ""
    print(
        json.dumps(error) if as_json else f"{prefix}{safe(code)}: {safe(detail)}", file=sys.stderr
    )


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
            detail += f" Check gp workflow requirements {args.id} --branch={shell_argument(args.branch)} before clearing runner requirements."
        elif code == "policy_changed" and hasattr(args, "branch"):
            detail += f" Refresh with gp policy show {args.id} --branch={shlex.quote(args.branch)}."
        elif args.action == "cancel_merge":
            detail += f" Check gp merge show {args.id} {args.attempt}."
        elif hasattr(args, "number"):
            detail += f" Review again with gp pr review {args.id} {args.number}."
    return detail, False


def request(
    args,
    origin,
    token,
    path,
    body=None,
    request_id=None,
    *,
    upload=None,
    expected=None,
    client=None,
):
    space = args.action.startswith("space_")
    mirror = args.action.startswith("mirror_")
    write = body is not None and args.action not in (
        "workflow_validate",
        "space_plan",
        "actions_validate",
    )
    automation = is_automation(args.action)
    community = is_community(args.action)
    integration = is_integration(args.action)
    advice = args.action.startswith("advice_")
    digest = None if args.action == "space_confirm" else getattr(args, "sha256", None)
    try:
        status, data = exchange(
            origin,
            token,
            path,
            body,
            args.action,
            upload=upload,
            expected=expected,
            client=client,
        )
        if (
            args.action == "project_show"
            and not write
            and status == 400
            and api_error(data, token)
            and data["code"] == "invalid_input"
        ):
            args.legacy_board = True
            status, data = exchange(
                origin, token, path.split("?")[0], None, args.action, client=client
            )
    except (OSError, http_client.HTTPException, KeyboardInterrupt) as error:
        report(
            args.json,
            "transport_error",
            f"Request to {origin} failed ({type(error).__name__}).",
            token=token,
            request_id=request_id,
            uncertain=write,
            digest=digest,
            account=getattr(args, "account", None),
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
        if args.action.startswith("actions_review_"):
            code, detail = gp_actions.reviews.problem(status, code)
            structured = structured and code != "http_error"
        if args.action.startswith("actions_environment_"):
            code, detail = gp_actions.environments.problem(status, code)
            structured = structured and code != "http_error"
        if args.action.startswith("actions_variable_"):
            code, detail = gp_actions.variables.problem(status, code)
            structured = structured and code != "http_error"
        if args.action.startswith("actions_secret_"):
            code, detail = gp_actions.secrets.problem(code)
            structured = structured and code != "http_error"
        if space:
            code, detail = gp_spaces.problem(status, code)
        if mirror:
            code, detail = gp_mirrors.problem(status, code)
            structured = structured and code != "http_error"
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
            detail += f" Refresh with gp workflow requirements {args.id} --branch={shell_argument(args.branch)}."
        if is_actions(args.action) and not args.json:
            detail += gp_actions.problem_hint(args, status, code)
        if advice:
            detail += gp_advice.hint(args, status, code)
        if integration and not args.json:
            detail += gp_integrations.advice(args, status, code)
        if args.action in PERSONAL_ACTIONS and not args.json:
            detail += gp_personal.hint(args, status, code)
        if community and not args.json and structured:
            detail += gp_community.hint(args, status, code)
        if args.action == "pr_run" and code == "run_unavailable" and not args.json:
            detail += (
                f" Check gp pr show {args.id} {args.number} and the pull trigger"
                f" in gp workflow show {args.id} {args.workflow}."
            )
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
            and (
                automation
                or space
                or mirror
                or community
                or integration
                or advice
                or args.action in PUBLICATIONS
                or upload
                or args.action == "pins_set"
                or is_actions(args.action)
            )
            and not structured
        ):
            uncertain = True
        if (
            write
            and args.action.startswith(("actions_secret_", "actions_environment_", "actions_review_"))
            and (args.request_id or code == "request_id_conflict")
        ):
            # Refusal of a retry cannot settle the original submission.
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
            account=getattr(args, "account", None),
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
    if mirror:
        valid = status == 200 and gp_mirrors.validate(args, data, token)
    elif space:
        valid = status == 200 and gp_spaces.validate(args, data, origin)
    elif community:
        valid = status == 200 and gp_community.validate(args, data)
    elif args.action in PERSONAL_ACTIONS:
        valid = status == 200 and gp_personal.validate(args, data, origin)
    elif advice:
        valid = status == 200 and gp_advice.validate(args, data)
    elif integration:
        valid = status == 200 and gp_integrations.validate(args, data)
    elif automation:
        valid = status == 200 and gp_runs.validate(args, data)
    elif is_actions(args.action):
        valid = status == 200 and gp_actions.validate(args, data)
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
            "Invalid or incomplete API response."
            + (gp_actions.invalid_hint(args) if is_actions(args.action) else ""),
            status=status,
            request_id=request_id,
            uncertain=write,
            digest=digest,
            account=getattr(args, "account", None),
            share=args if args.action == "advice_share" else None,
            action=args.action,
        )
        return 3, None
    return 0, data


def withdrawn_detail(file):
    return f" File {file['id']} (SHA-256 {file['sha256']}). Metadata and previous downloads remain."


def download(args, client, path):
    origin, token = client.origin, client.token
    with destination(args.output) as (directory, name):
        if client.name and token:
            client.verify()
        result, metadata = request(args, origin, token, path)
        if result:
            return result, None
        if args.action == "actions_artifact_download":
            file = next((row for row in metadata["items"] if row["id"] == args.file_id), None)
            if file is None:
                report(args.json, "not_found", f"Run {args.run} has no artifact {args.file_id}.")
                return 1, None
            path += f"/{args.file_id}"
            removed = file["expired"]
        else:
            file = metadata["file"] if args.action == "package_download" else metadata
            removed = file["removed_at"]
        if removed:
            if args.action in ("run_download", "actions_artifact_download"):
                report(args.json, "artifact_expired", "This workflow artifact has expired.")
                return 1, None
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
        "Existing discussions and published fork proposal history become public. "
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
    if args.action.startswith("mirror_"):
        warning = gp_mirrors.warning(args)
    elif args.action.startswith("space_"):
        warning = gp_spaces.warning(args)
    elif is_community(args.action):
        warning = gp_community.warning(args)
    elif args.action == "advice_share":
        warning = f"Share reviewed text with repository members as {args.actor} on {args.origin}."
    elif is_integration(args.action):
        warning = gp_integrations.warning(args)
    elif args.action == "workflow_dispatch":
        warning = (
            f"Dispatch workflow {args.workflow} at {args.oid}. Retry with the original credential."
        )
    elif is_actions(args.action):
        warning = gp_actions.warning(args)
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
        warning = (
            "Your biography is public wherever your profile is visible. " + gp_personal.WARNING
        )
    elif args.action == "pins_set" and args.confirm_public:
        warning = gp_personal.WARNING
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
    elif args.action in ("workflow_publish", "advice_share", "space_upload") or (
        args.action in ("actions_dispatch", "actions_variable_set") and args.sha256
    ):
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
        elif args.action in ("workflow_publish", "advice_share", "space_upload") or (
            args.action in ("actions_dispatch", "actions_variable_set") and args.sha256
        ):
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
    lookup = argparse.Namespace(anonymous=False, json=False, account=args.account)
    if args.action == "pins_set":
        lookup.action = "pins_show"
        lookup.identity = args.identity
        retry = followup_command(args, "pins show")
    elif args.action == "merge":
        lookup.id = args.id
        lookup.action = "attempt"
        lookup.attempt = data["id"]
        retry = f"gp merge show {args.id} {lookup.attempt}"
    else:
        lookup.id = args.id
        lookup.action = "policy"
        lookup.branch = args.branch
        retry = f"gp policy show {args.id} --branch={shlex.quote(args.branch)}"
    path, _ = endpoint(lookup)
    result, current = request(lookup, origin, token, path)
    if result:
        print(f"Request acknowledged. Refresh failed. Run {safe(retry)}", file=sys.stderr)
    elif args.action == "pins_set":
        print(gp_personal.human(lookup, current))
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
    token = None
    client = None
    pending_retry = {}
    machine = "--json" in argv
    try:
        args = arguments(argv)
        machine = args.json or args.action in ("api", "schema")
        # Failure before a retry reaches the server cannot settle the original write.
        if getattr(args, "request_id", None) and args.action.startswith(
            ("actions_secret_", "actions_environment_", "actions_review_")
        ):
            pending_retry = dict(
                request_id=args.request_id, uncertain=True, action=args.action, account=args.account
            )
        if args.action == "account":
            data = gp_accounts.administer(args)
            print(json.dumps(data) if args.json else gp_tools.human(args, data))
            return 0
        client = gp_accounts.select(args)
        origin, token = client.origin, client.token
        if dispatch_credential(token) and args.action != "workflow_dispatch":
            raise UsageError("A dispatch token can only be used with workflow dispatch.")
        if (
            package_credential(token)
            and args.action not in PACKAGE_READS
            and args.action != "package_publish"
        ):
            raise UsageError("A dedicated package token can only be used with package commands.")
        if args.action in ("schema", "api"):
            result = gp_api.run(args, client)
            try:
                print(json.dumps(result), flush=True)
            except (KeyboardInterrupt, OSError) as error:
                detail = "Output interrupted." + gp_api.restart_hint(args)
                if isinstance(error, KeyboardInterrupt):
                    raise Failure("interrupted", detail, 130) from None
                if isinstance(error, BrokenPipeError):
                    # Avoid a second buffered flush changing the exit code at shutdown.
                    with open(os.devnull, "w") as sink:
                        os.dup2(sink.fileno(), sys.stdout.fileno())
                raise Failure("io_error", detail) from None
            return 0
        if args.action in SHORTCUTS:
            data = gp_tools.run(args, client)
            print(json.dumps(data) if args.json else gp_tools.human(args, data))
            return 0
        if args.action in ("space_clone", "space_preview", "space_push"):
            gp_spaces.authorize(args, client)
            data = gp_space_git.run(args, client)
            print(json.dumps(data) if args.json else gp_space_git.human(args, data))
            return 0
        if args.action == "advice_share" and args.origin != origin:
            raise gp_advice.Changed("Restore the exact configured origin from advice preview.")
        path, payload = endpoint(args)
        request_id = None
        if hasattr(args, "request_id"):
            request_id = str(args.request_id or uuid.uuid4())
            payload["request_id"] = request_id
        if args.action.startswith("mirror_"):
            gp_mirrors.authorize(args, client, payload)
        if args.action.startswith("actions_secret_"):
            gp_actions.secrets.authorize(args, client, payload)
        upload = None
        if args.action in UPLOADS or args.action == "space_upload":
            body, upload = prepare_upload(args, payload)
        else:
            body = json.dumps(payload).encode() if payload is not None else None
            if body and len(body) > 1024 * 1024:
                raise UsageError("JSON request exceeds 1 MiB.")
        if args.action.startswith("space_"):
            gp_spaces.authorize(args, client)
        elif args.account and token and args.action not in DOWNLOADS and client.identity is None:
            client.verify()
        if args.action in (
            "actions_cache_list",
            "actions_cache_usage",
            "actions_secret_list",
            "actions_deployment_list",
            "actions_deployment_show",
            "actions_review_pending",
            "actions_environment_list",
            "actions_environment_show",
            "actions_variable_list",
            "actions_variable_show",
        ):
            # A disconnected GET on the identity socket would be retried automatically.
            client.close()
        if (
            args.action in PERSONAL_ACTIONS
            or is_community(args.action)
            or args.action in ("detail", "actions_dispatch", "actions_run_rerun")
        ):
            args.identity = client.identity
        if args.action == "visibility":
            result = preview_visibility(args, origin, token)
            if result:
                return result
        if args.action in DOWNLOADS or args.action == "space_download":
            result, data = download(args, client, path)
        else:
            if request_id:
                announce_write(args, request_id)
            result, data = request(
                args, origin, token, path, body, request_id, upload=upload, client=client
            )
        if not result and args.action.startswith("advice_"):
            return gp_advice.finish(args, origin, data)
        if not result and args.action in ("fork_create", "fork_update"):
            gp_community.refresh(args, data, client)
    except Failure as error:
        report(
            machine,
            error.code,
            error.detail,
            token=token,
            status=error.status,
            retry_after=error.retry_after,
            **(pending_retry or dict(request_id=error.request_id, account=args.account)),
        )
        return error.exit_code
    except KeyboardInterrupt:
        report(machine, "interrupted", "Interrupted.", **pending_retry)
        return 130
    except OSError:
        report(
            machine,
            "io_error",
            "Local I/O failed or timed out. Check files and permissions.",
            **pending_retry,
        )
        return 3
    except (UsageError, UnicodeError) as error:
        report(
            machine,
            "usage",
            str(error),
            token=token or os.environ.get("GIT_PLATFORM_TOKEN"),
            **pending_retry,
        )
        return 2
    except Exception as error:
        advice_mod = sys.modules.get("gp_advice")
        if advice_mod is not None and isinstance(error, advice_mod.AdviceError):
            report(args.json, error.code, str(error), token=token)
            return error.exit_code
        raise
    finally:
        if client is not None:
            client.close()

    if result:
        return result
    if args.action == "mirror_list":
        warning = gp_mirrors.review_warning(data)
        if warning:
            print(json.dumps({"warning": warning}) if args.json else warning, file=sys.stderr)
    if args.action == "space_status" and args.branch:
        data["items"] = [row for row in data["items"] if row["branch"] == args.branch]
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
        if args.action.startswith("mirror_"):
            output = gp_mirrors.human(args, data)
        elif args.action.startswith("space_"):
            output = gp_spaces.human(args, data, origin)
        elif is_community(args.action):
            output = gp_community.human(args, data, origin)
        elif args.action in PERSONAL_ACTIONS:
            output = gp_personal.human(args, data)
        elif is_integration(args.action):
            output = gp_integrations.human(args, data)
        elif is_automation(args.action):
            output = gp_runs.human(args, data, origin)
        elif is_actions(args.action):
            output = gp_actions.human(args, data)
        else:
            output = human(args, data)
        print(output, end="" if output.endswith("\n") else "\n")
        if args.action == "fork":
            fork_commands(data["id"], args.id, origin, token)
        elif args.action in ("merge", "policy_set", "policy_remove", "pins_set"):
            sys.stdout.flush()
            refresh_receipt(args, data, origin, token)
    return 0


def interrupt(signum, frame):
    raise KeyboardInterrupt


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, interrupt)
    signal.signal(signal.SIGHUP, interrupt)
    sys.exit(main(sys.argv[1:]))
