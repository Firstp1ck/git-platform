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

from gp_response import human, is_oid, safe, validate


class UsageError(Exception):
    pass


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise UsageError(f"{self.prog} {message}. See {self.prog} --help.")


def positive(value):
    if not re.fullmatch(r"[1-9][0-9]*", value):
        raise argparse.ArgumentTypeError("expected a positive integer")
    return int(value)


def oid(value):
    if not is_oid(value):
        raise argparse.ArgumentTypeError("expected a full 40 or 64 digit hex commit ID")
    return value.lower()


def arguments(argv):
    root = Parser(prog="gp", description=__doc__, allow_abbrev=False)
    root.add_argument("--json", action="store_true", help="write API JSON to stdout")
    commands = root.add_subparsers(required=True)
    repos = commands.add_parser("repo").add_subparsers(required=True)
    repos.add_parser("list").set_defaults(action="repos")
    create = repos.add_parser("create")
    create.set_defaults(action="repo")
    create.add_argument("name", metavar="NAME")

    def command(group, name, action, *, numbered=False):
        parser = group.add_parser(name, allow_abbrev=False)
        parser.set_defaults(action=action)
        parser.add_argument("id", metavar="ID", type=positive, help="repository ID")
        if numbered:
            parser.add_argument("number", metavar="NUMBER", type=positive)
        return parser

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

    pulls = commands.add_parser("pr").add_subparsers(required=True)
    command(pulls, "list", "pulls")
    command(pulls, "show", "detail", numbered=True)
    command(pulls, "files", "files", numbered=True)
    patch = command(pulls, "patch", "patch", numbered=True)
    patch.add_argument("--path", required=True)
    comment = command(pulls, "comment", "comment", numbered=True)
    comment.add_argument("--body", required=True)
    for parser in (patch, comment):
        for tip in ("base", "head"):
            parser.add_argument(
                f"--{tip}-oid", type=oid, required=True, help=f"{tip}_oid from pr files"
            )
    pull = command(pulls, "create", "pull")
    pull.add_argument("--base", required=True)
    pull.add_argument("--head", required=True)
    pull.add_argument("--title", required=True)
    pull.add_argument("--body", default="")
    for parser in (pull, comment):
        parser.add_argument(
            "--request-id",
            type=uuid.UUID,
            help="retry an identical submission with its original UUID",
        )
    return root.parse_args(argv)


def configuration():
    origin = os.environ.get("GIT_PLATFORM_URL", "http://127.0.0.1:8000")
    match = re.fullmatch(r"http://127\.0\.0\.1:([0-9]{1,5})/?", origin)
    if not match or not 1 <= int(match[1]) <= 65535:
        raise UsageError("GIT_PLATFORM_URL must be http://127.0.0.1:PORT (1-65535).")
    token = os.environ.get("GIT_PLATFORM_TOKEN", "")
    if not re.fullmatch(r"[!-~]+", token):
        raise UsageError("Set GIT_PLATFORM_TOKEN to an operator-issued token.")
    return int(match[1]), token


def endpoint(args, request_id):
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
    pulls = repo + "/pulls"
    if args.action == "pulls":
        return pulls, None
    if args.action == "pull":
        return pulls, dict(
            base=args.base, head=args.head, title=args.title, body=args.body, request_id=request_id
        )
    pull = f"{pulls}/{args.number}"
    if args.action == "detail":
        return pull, None
    if args.action == "files":
        return pull + "/files", None
    tips = dict(base_oid=args.base_oid, head_oid=args.head_oid)
    if args.action == "patch":
        return pull + "/patch?" + urlencode({"path": args.path, **tips}), None
    return pull + "/comments", dict(body=args.body, request_id=request_id, **tips)


def deadline_expired(signum, frame):
    raise TimeoutError("HTTP deadline exceeded")


def reject_number(value):
    raise ValueError("Expected an integer")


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
            data.decode("utf-8"), parse_float=reject_number, parse_constant=reject_number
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
        request_id = None
        if args.action in ("pull", "comment"):
            request_id = str(args.request_id or uuid.uuid4())
        path, payload = endpoint(args, request_id)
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
    if args.json:
        print(json.dumps(data))
    else:
        output = human(args.action, data)
        print(output, end="" if output.endswith("\n") else "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
