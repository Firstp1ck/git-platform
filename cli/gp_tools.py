"""Repository shortcuts bound to the selected host and repository ID."""

import json
import os
import sys
import tempfile
from argparse import Namespace
from urllib.parse import urlencode

import gp_git
from gp_http import Failure, invalid, remaining
from gp_response import branch_name, relative_path, repo_line, safe, sha1, validate
from gp_transfer import UsageError


def notice(args, text):
    print(json.dumps(dict(warning=text)) if args.json else safe(text), file=sys.stderr, flush=True)


def lookup(client, action, path, **values):
    data = client.api(path, action=action)
    args = Namespace(action=action, anonymous=client.token is None, **values)
    if not validate(args, data, client.origin):
        raise invalid()
    return data


def repository(client, target):
    if isinstance(target, int):
        repo = lookup(client, "repo_show", f"/repos/{target}", id=target)
    else:
        repo = lookup(client, "resolve", f"/resolve/{target}", slug=target)
    name = repo["owner"] + "/" + repo["name"]
    if gp_git.remote_name(client.origin, repo["clone_url"]) != name:
        raise invalid("Clone URL does not match the canonical repository.")
    return repo


def resolve(args, client):
    if client.token:
        client.verify()
    repo = repository(client, args.repo)
    name = repo["owner"] + "/" + repo["name"]
    if isinstance(args.repo, str) and args.repo != name:
        notice(args, f"{args.repo} now resolves to {name}.")
    return repo


def tip(client, repo, branch):
    data = client.api(f"/repos/{repo['id']}/branch?" + urlencode(dict(name=branch)))
    if data.keys() != {"name", "oid"} or data["name"] != branch or not sha1(data["oid"]):
        raise invalid("Cannot verify the exact remote branch.")
    return data["oid"]


def pull(client, repo, number):
    return lookup(
        client,
        "detail",
        f"/repos/{repo['id']}/pulls/{number}",
        number=number,
        id=repo["id"],
        identity=client.identity,
    )


def browse(args, client):
    if (
        args.pr
        and args.ref
        or (args.tab or args.thread)
        and not args.pr
        or args.thread
        and args.tab not in (None, "discussion")
        or args.line
        and not args.path
        or args.path is not None
        and (not args.ref or not relative_path(args.path) or len(args.path.encode()) > 16384)
    ):
        raise UsageError(
            "Use --pr with a tab or discussion thread, or --ref with a file and optional line."
        )
    repo = resolve(args, client)
    path = f"/repos/{repo['id']}"
    params = {}
    if args.pr:
        pull(client, repo, args.pr)
        path += f"/pulls/{args.pr}"
        if args.thread:
            threads = lookup(client, "threads", path + "/threads")
            if not any(row["id"] == args.thread for row in threads["items"]):
                raise UsageError("Thread does not belong to this pull request.")
            params.update(tab="discussion", thread=args.thread)
        elif args.tab:
            params["tab"] = args.tab
    elif args.ref:
        params["ref"] = args.ref
        if args.path:
            params["path"] = args.path
            blob = lookup(client, "blob", path + "/blob?" + urlencode(params))
            if not sha1(blob["oid"]):
                raise invalid()
            params.update(view="blob", oid=blob["oid"])
            if args.line:
                text = blob["text"]
                if text is None or args.line > text.count("\n") + int(
                    bool(text) and not text.endswith("\n")
                ):
                    raise UsageError("Select an existing line in a text preview.")
                params["line"] = args.line
        else:
            tip(client, repo, args.ref)
    return dict(url=client.origin + path + ("?" + urlencode(params) if params else ""))


def doctor(args, client, git):
    try:
        status = client.status()
    except Failure as error:
        error.detail += " Check the selected token and gp account list."
        raise
    result = dict(status=status, git=git.version(), repo=None, alias=None, upload_pack=None)
    if args.repo is not None:
        try:
            repo = resolve(args, client)
        except Failure as error:
            error.detail = "Repository lookup failed. Check its name and current access."
            raise
        alias = isinstance(args.repo, str) and args.repo != repo["owner"] + "/" + repo["name"]
        result.update(repo=repo, alias=alias, upload_pack=gp_git.discover(client, repo))
    return result


def checkout(args, client, git):
    try:
        with gp_git.destination(args.directory) as (parent, name):
            repo = resolve(args, client)
            branch = fork = None
            if args.action == "checkout":
                detail = pull(client, repo, args.number)
                fork = detail.get("fork")
                if fork:
                    if not fork["ready"]:
                        raise Failure(
                            "service_unavailable", "Import pending. Check pr show before checkout."
                        )
                else:
                    branch = detail["head"]
                    if not branch_name(branch, limit=4096):
                        raise invalid("Invalid pull head branch.")
                    expected = tip(client, repo, branch)
            with gp_git.stage(parent) as (fd, cwd):
                oid = gp_git.fetch(git, client, repo, cwd, branch, fork=fork)
                if fork:
                    current = pull(client, repo, args.number).get("fork")
                    if not current or any(
                        current[k] != fork[k]
                        for k in ("ready", "ref", "generation", "head_oid", "branch")
                    ):
                        raise Failure(
                            "revision_changed",
                            "The fork revision changed. Check pr show before checkout.",
                        )
                elif branch and (oid != expected or tip(client, repo, branch) != expected):
                    raise Failure(
                        "revision_changed", "Pull head moved. Review it before checking out."
                    )
                if (
                    args.action == "checkout"
                    and repository(client, repo["id"])["clone_url"] != repo["clone_url"]
                ):
                    raise Failure(
                        "revision_changed",
                        "Pull head or repository moved. Review it before checking out.",
                    )
                remaining(client.end)
                gp_git.publish(fd, parent, name, args.directory)
    except (NotADirectoryError, FileNotFoundError) as error:
        raise UsageError("Use an existing parent directory without symlinks.") from error
    if not oid:
        notice(
            args,
            "No main branch. Run git branch -r and git switch BRANCH to select another branch.",
        )
    return dict(
        id=repo["id"],
        directory=os.path.abspath(args.directory),
        branch=None if args.action == "checkout" else "main",
        oid=oid,
    )


def push(args, client, git):
    branch, oid = args.branch, args.oid
    objects = gp_git.source(git, branch, oid)
    local = gp_git.local_origin(git, client.origin)
    git.run("init", "--bare", "--template=", ".", cwd=git.home)
    if git.run("cat-file", "-t", oid, cwd=git.home, objects=objects, check=False) != (
        0,
        b"commit\n",
    ):
        raise UsageError("Confirmed commit is unavailable. Check the local object database.")
    repo = resolve(args, client)
    if not repo["can_push"]:
        raise Failure("forbidden", "Check push permission and token scope.", 1, status=403)
    if repository(client, local)["id"] != repo["id"]:
        raise UsageError("Local origin resolves to a different repository.")
    name = repo["owner"] + "/" + repo["name"]
    if local != name:
        notice(args, f"Local origin {local} resolves to {name}. The saved URL will stay unchanged.")
    if (
        gp_git.source(git, branch, oid) != objects
        or gp_git.local_origin(git, client.origin) != local
    ):
        raise UsageError("Local source changed. Recheck the checkout and origin.")
    actor = client.identity["user"]
    notice(args, f"Pushing as {actor} to {repo['clone_url']} refs/heads/{branch} at {oid}.")
    acknowledged = False
    try:
        gp_git.transmit(git, client, repo, branch, oid, objects)
        acknowledged = True
        if tip(client, repo, branch) != oid:
            raise invalid()
    except (Failure, KeyboardInterrupt) as error:
        if isinstance(error, Failure) and error.code == "push_rejected":
            error.detail += f" Check {branch} and {oid} before another push."
            raise
        detail = (
            "Git acknowledged the push but verification failed."
            if acknowledged
            else "Push outcome unknown. Git did not confirm the update."
        )
        raise Failure(
            "push_unverified",
            f"{detail} Check remote {branch} at {oid} before another push.",
            130 if isinstance(error, KeyboardInterrupt) else 3,
        ) from error
    link = None
    if branch != "main":
        try:
            tip(client, repo, "main")
            link = f"{client.origin}/repos/{repo['id']}/pulls/new?" + urlencode(dict(ref=branch))
        except Failure as error:
            if error.code != "ref_not_found":
                notice(args, "Push verified. Could not check main for a new pull request.")
    return dict(id=repo["id"], branch=branch, oid=oid, new_pull=link)


def run(args, client):
    if args.action == "status":
        return client.status()
    if args.action == "browse":
        return browse(args, client)
    with tempfile.TemporaryDirectory(prefix="gp-") as home:
        git = gp_git.Git(home, client.end)
        if args.action == "doctor":
            return doctor(args, client, git)
        if args.action == "push":
            return push(args, client, git)
        return checkout(args, client, git)


def human(args, data):
    if args.action == "account":
        if args.edit == "list":
            return (
                "\n".join(
                    f"{row['name']}  {row['user']}  {row['origin']}"
                    + "".join(f"\n  {safe(path)}" for path in row["bindings"])
                    for row in data["items"]
                )
                or "No saved accounts."
            )
        return "OK"
    if args.action == "browse":
        return data["url"]
    if args.action == "push":
        return f"Verified {safe(data['branch'])} at {data['oid']}" + (
            "\n" + data["new_pull"] if data["new_pull"] else ""
        )
    if args.action in ("clone", "checkout"):
        return (
            f"{safe(data['directory'])}  {data['branch'] or 'detached'}  {data['oid'] or 'unborn'}"
        )
    status = data if args.action == "status" else data["status"]
    identity = status["identity"]
    scope = identity["scope"]
    if identity["repo_id"]:
        scope += f" for repository {identity['repo_id']}"
    lines = [
        f"{status['name'] or 'GIT_PLATFORM_TOKEN'} ({status['source']})  {status['origin']}  {identity['user']} ({scope})"
    ]
    if args.action == "doctor":
        lines.append(data["git"])
        if data["repo"]:
            lines.extend(
                [
                    repo_line(data["repo"]),
                    "gp authenticated upload-pack discovery succeeded. Git helpers may use another account.",
                ]
            )
    return "\n".join(lines)
