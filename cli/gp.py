#!/usr/bin/env python3
"""Loopback client for the Git platform API."""

import argparse
import http.client
import json
import os
import re
import signal
import sys
import uuid
from urllib.parse import urlencode

from gp_response import anchor_path, human, is_oid, safe, validate


class UsageError(Exception):
    pass


class Once(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(self, "seen", False):
            raise UsageError(f"Specify {option_string} only once.")
        self.seen = True
        setattr(namespace, self.dest, values)


class Parser(argparse.ArgumentParser):
    def option(self, flag, **kwargs):
        self.add_argument(flag, action=Once, **kwargs)

    def error(self, message):
        raise UsageError(f"{self.prog} {message}. See {self.prog} --help.")


def positive(value):
    if not re.fullmatch(r"[1-9][0-9]{0,17}", value):
        raise argparse.ArgumentTypeError("expected 1–18 digits without a leading zero")
    return int(value)


def oid(value):
    if not is_oid(value):
        raise argparse.ArgumentTypeError("expected a full 40 or 64 digit hex commit ID")
    return value.lower()


def short_text(value):
    if not value.strip() or len(value) > 200:
        raise argparse.ArgumentTypeError("expected nonblank text up to 200 characters")
    return value


def query_text(value):
    if "\r" in value or "\n" in value:
        raise argparse.ArgumentTypeError("search for a single line")
    return short_text(value)


def description(value):
    if len(value) > 4000:
        raise argparse.ArgumentTypeError("expected at most 4,000 characters")
    return value


def message(value):
    if not value.strip():
        raise argparse.ArgumentTypeError("expected a nonblank message")
    return description(value)


def retryable(parser):
    parser.option(
        "--request-id",
        type=uuid.UUID,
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


def notification_commands(commands):
    notices = commands.add_parser("notifications").add_subparsers(required=True)
    listing = notices.add_parser("list", allow_abbrev=False)
    listing.set_defaults(action="notifications")
    listing.option("--state", choices=("inbox", "done"), default="inbox")
    listing.option("--before", type=positive, help="exclusive ID from the previous page")
    for name, state in (("done", "done"), ("restore", "inbox")):
        change = notices.add_parser(name, allow_abbrev=False)
        change.set_defaults(action="notification_state", state=state)
        change.add_argument("notice", metavar="ID", type=positive)
        retryable(change)


def arguments(argv):
    for arg in argv:
        arg.encode("utf-8")
    root = Parser(prog="gp", description=__doc__, allow_abbrev=False)
    root.add_argument("--json", action="store_true", help="write API JSON to stdout")
    commands = root.add_subparsers(required=True)
    repos = commands.add_parser("repo").add_subparsers(required=True)
    repos.add_parser("list").set_defaults(action="repos")
    create = repos.add_parser("create")
    create.set_defaults(action="repo")
    create.add_argument("name", metavar="NAME")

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
    return root.parse_args(argv)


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


def configuration():
    origin = os.environ.get("GIT_PLATFORM_URL", "http://127.0.0.1:8000")
    match = re.fullmatch(r"http://127\.0\.0\.1:([0-9]{1,5})/?", origin)
    if not match or not 1 <= int(match[1]) <= 65535:
        raise UsageError("GIT_PLATFORM_URL must be http://127.0.0.1:PORT (1-65535).")
    token = os.environ.get("GIT_PLATFORM_TOKEN", "")
    if not re.fullmatch(r"[!-~]+", token):
        raise UsageError("Set GIT_PLATFORM_TOKEN to an operator-issued token.")
    return int(match[1]), token


def endpoint(args):
    notices = "/api/v1/notifications"
    if args.action == "notifications":
        params = {"state": args.state}
        if args.before is not None:
            params["before"] = args.before
        return notices + "?" + urlencode(params), None
    if args.action == "notification_state":
        return f"{notices}/{args.notice}/state", {"state": args.state}
    repos = "/api/v1/repos"
    if args.action == "repos":
        return repos, None
    if args.action == "repo":
        return repos, {"name": args.name}
    repo = f"{repos}/{args.id}"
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
    return pull_endpoint(repo + "/pulls", args)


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
    if args.action == "patch":
        return pull + "/patch?" + urlencode({"path": args.path, **tips}), None
    if args.action == "thread":
        if not anchor_path(args.path):
            raise UsageError("Expected a repository-relative path up to 1,024 UTF-8 bytes.")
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


def unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate JSON field")
    return fields


def exchange(port, token, path, body, action):
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    # Connect directly. No proxy discovery, URL resolution or redirect handling.
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    # A socket timeout alone allows a peer to keep the CLI waiting byte by byte.
    signal.signal(signal.SIGALRM, deadline_expired)
    signal.alarm(30)
    try:
        connection.request("GET" if body is None else "POST", path, body, headers)
        with connection.getresponse() as response:
            status = response.status
            if 300 <= status < 400:
                return status, None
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
        result = json.loads(
            data.decode("utf-8"),
            parse_float=reject_number,
            parse_constant=reject_number,
            object_pairs_hook=unique_fields,
        )
    except (ValueError, RecursionError):
        return status, None
    return status, result


def report(as_json, code, detail, *, status=None, request_id=None, uncertain=False):
    token = os.environ.get("GIT_PLATFORM_TOKEN")
    if token:
        detail = detail.replace(token, "[redacted]")
    if uncertain and request_id:
        detail += f" Outcome unknown. Retry the identical command with --request-id {request_id}."
    elif uncertain:
        detail += " Outcome unknown. Check repo list before retrying the same name."
    error = dict(code=code, detail=detail)
    if status:
        error["status"] = status
    if request_id:
        error["request_id"] = request_id
    prefix = f"HTTP {status} " if status else ""
    print(
        json.dumps(error) if as_json else f"{prefix}{safe(code)}: {safe(detail)}", file=sys.stderr
    )


def main(argv):
    try:
        args = arguments(argv)
        port, token = configuration()
        path, payload = endpoint(args)
        request_id = None
        if hasattr(args, "request_id"):
            request_id = str(args.request_id or uuid.uuid4())
            payload["request_id"] = request_id
        body = json.dumps(payload).encode() if payload is not None else None
        if body and len(body) > 1024 * 1024:
            raise UsageError("JSON request exceeds 1 MiB.")
    except (UsageError, UnicodeError) as error:
        report("--json" in argv, "usage", str(error))
        return 2

    if request_id:
        notice = (
            json.dumps({"request_id": request_id}) if args.json else f"Request ID: {request_id}"
        )
        print(notice, file=sys.stderr, flush=True)

    write = body is not None
    try:
        status, data = exchange(port, token, path, body, args.action)
    except (OSError, http.client.HTTPException, KeyboardInterrupt) as error:
        report(
            args.json,
            "transport_error",
            f"Request to 127.0.0.1:{port} failed ({type(error).__name__}).",
            request_id=request_id,
            uncertain=write,
        )
        return 130 if isinstance(error, KeyboardInterrupt) else 3

    if not 200 <= status < 300:
        if 300 <= status < 400:
            code, detail = "redirect", "Refused HTTP redirect."
        elif (
            isinstance(data, dict)
            and isinstance(data.get("code"), str)
            and isinstance(data.get("detail"), str)
            and token not in data["code"]
        ):
            code, detail = data["code"], data["detail"]
        else:
            code, detail = "http_error", "Server returned no valid API error."
        if args.action == "search" and status == 413:
            detail += " Narrow the query and search again."
        report(
            args.json,
            code,
            detail,
            status=status,
            request_id=request_id,
            uncertain=write and (status >= 500 or status < 400 or status == 408),
        )
        return 1

    if not (status == 200 or (write and status == 201)) or not validate(args, data):
        report(
            args.json,
            "invalid_response",
            "Invalid or incomplete API response.",
            status=status,
            request_id=request_id,
            uncertain=write,
        )
        return 3
    if args.action == "issues":
        data["items"] = [
            row
            for row in data["items"]
            if (args.state == "all" or row["state"] == args.state)
            and (not args.top_level or row["parent"] is None)
        ]
    if args.json:
        print(json.dumps(data))
    else:
        output = human(args.action, data)
        print(output, end="" if output.endswith("\n") else "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
