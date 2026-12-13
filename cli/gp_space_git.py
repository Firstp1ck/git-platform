"""Operate on a single private Git remote with the selected account's username."""

import json
import os
import tempfile
from pathlib import Path

import gp_git
import gp_spaces
from gp_accounts import space_credential
from gp_http import Client, Failure, remaining
from gp_response import safe, sha1
from gp_tools import notice
from gp_transfer import UsageError


def git_account(args, client):
    token = os.environ.get("GIT_PLATFORM_SPACE_TOKEN")
    if not space_credential(token):
        raise UsageError(
            "Set GIT_PLATFORM_SPACE_TOKEN to a dedicated Git token issued in the browser at "
            f"{client.origin}/repos/{args.id}/spaces/{args.space}"
        )
    return Client(client.origin, token, identity=client.identity, end=client.end)


def clone(args, client, git, space):
    account = git_account(args, client)
    try:
        with gp_git.destination(args.directory) as (parent, name):
            with gp_git.stage(parent) as (fd, cwd):
                oid = gp_git.fetch(git, account, space, cwd)
                git.run("config", "--local", "credential.useHttpPath", "true", cwd=cwd)
                remaining(client.end)
                gp_git.publish(fd, parent, name, args.directory)
    except (NotADirectoryError, FileNotFoundError) as error:
        raise UsageError("Use an existing parent directory without symlinks.") from error
    if oid is None:
        notice(
            args,
            "No main branch. Use git branch -r and git switch BRANCH to select a remote branch.",
        )
    return dict(
        id=args.id,
        space=args.space,
        directory=os.path.abspath(args.directory),
        branch="main",
        oid=oid,
    )


def source(git, branch, url):
    if gp_git.local_url(git) != url or any(
        git.run("remote", "get-url", *flags, "--all", "origin", check=False)
        != (0, url.encode() + b"\n")
        for flags in ((), ("--push",))
    ):
        raise UsageError(
            "Origin must match the exact private space URL. Use a separate space clone."
        )
    oid = git.run("rev-parse", "--verify", "HEAD").decode().strip()
    if not sha1(oid):
        raise UsageError("Check the committed branch tip.")
    objects = gp_git.source(git, branch, oid)
    common = Path(objects).parent
    if common != Path(gp_git.worktree()) / ".git" or os.path.lexists(
        Path(objects) / "info" / "alternates"
    ):
        raise UsageError("Use an independent private checkout without shared Git objects.")
    if git.run("cat-file", "-t", oid, cwd=git.home, objects=objects) != b"commit\n":
        raise UsageError("The local tip is not a commit.")
    return oid, objects


def remote_tip(args, client, path):
    branches = gp_spaces.lookup(args, client, "space_branches", path + "/branches")
    return next((row["oid"] for row in branches["items"] if row["name"] == args.branch), None)


def changes(git, objects, previous, oid, rule, conflicts):
    def local(*args, **kwargs):
        return git.run(*args, cwd=git.home, objects=objects, **kwargs)

    if previous:
        if local("merge-base", "--is-ancestor", previous, oid, check=False)[0]:
            raise UsageError(
                "Fetch the current private branch and check that HEAD is a fast-forward."
            )
        if rule and local("rev-list", "--merges", "--max-count=1", f"{previous}..{oid}"):
            conflicts.add("A merge may hold publication.")
    else:
        if rule:
            raise Failure("revision_changed", "The active source branch is missing.")
        previous = local("hash-object", "-t", "tree", "-w", "--stdin").decode().strip()
    diff = local(
        "diff-tree",
        "--no-commit-id",
        "--no-renames",
        "-r",
        "--raw",
        "--no-abbrev",
        "-z",
        previous,
        oid,
        "--",
    )
    fields = diff.removesuffix(b"\0").split(b"\0") if diff else []
    rows = []
    total = 0
    for metadata, name in zip(fields[::2], fields[1::2], strict=True):
        try:
            path = name.decode()
        except UnicodeError as error:
            raise UsageError("Preview requires UTF-8 paths.") from error
        before, after, old, new, kind = metadata[1:].decode().split()
        selected = bool(rule) and any(
            path.startswith(key) if key.endswith("/") else path == key for key in rule["paths"]
        )
        row = dict(path=path, change=kind, selected=selected)
        rows.append(row)
        if not selected:
            continue
        row.update(old_mode=before, mode=after, old_oid=old, oid=new, text=None)
        if kind == "D":
            if not rule["deletions"]:
                conflicts.add("Selected deletions are disabled.")
            continue
        if kind == "A" and not rule["additions"]:
            conflicts.add("Selected additions are disabled.")
        if after not in ("100644", "100755") or (kind != "A" and before != after):
            conflicts.add("Only regular text with unchanged modes is eligible.")
        if after == "160000":
            continue
        raw = local("cat-file", "blob", new)
        total += len(raw)
        if total > gp_git.LIMIT:
            raise Failure("git_limit", "Selected content exceeds the 1 MiB local preview limit.")
        if b"\0" in raw:
            raise UsageError("Cannot preview selected binary content. Check the publication rule.")
        try:
            row["text"] = raw.decode()
        except UnicodeError as error:
            raise UsageError("Selected files must contain UTF-8 text.") from error
    for side in (True, False):
        if any(r["selected"] == side and r["change"] == "D" for r in rows) and any(
            r["selected"] != side and r["change"] != "D" for r in rows
        ):
            conflicts.add("Removal and edit across the selection may hold publication.")
    return rows


def preview(args, client, git, space, path, oid, objects):
    rule = next((r for r in space["rules"] if r["active"] and r["branch"] == args.branch), None)
    previous = remote_tip(args, client, path)
    conflicts = set()
    if space["role"] not in ("owner", "manager", "contributor"):
        conflicts.add("This role cannot push.")
    if rule and args.identity["user"] not in rule["pushers"]:
        conflicts.add("This account cannot push to the active source branch.")
    rows = changes(git, objects, previous, oid, rule, conflicts)
    return dict(
        advisory=True,
        actor=args.identity["user"],
        id=args.id,
        space=args.space,
        destination=space["clone_url"],
        branch=args.branch,
        oid=oid,
        remote_oid=previous,
        version=space["version"],
        members=space["members"],
        rule=rule,
        changes=rows,
        conflicts=sorted(conflicts),
    )


def push(args, client, git, space, path, oid, objects):
    if space["role"] not in ("owner", "manager", "contributor") or any(
        r["active"] and r["branch"] == args.branch and args.identity["user"] not in r["pushers"]
        for r in space["rules"]
    ):
        raise Failure("forbidden", "Check your role and the active rule's pushers.", 1)
    account = git_account(args, client)
    if source(git, args.branch, space["clone_url"]) != (oid, objects):
        raise UsageError("Source changed. Recheck the private checkout.")
    notice(
        args,
        f"Pushing as {args.identity['user']} to private project {args.id}, space {args.space}, "
        f"version {space['version']}. Active rules can publish whole files automatically.",
    )
    acknowledged = False
    try:
        gp_git.transmit(git, account, space, args.branch, oid, objects)
        acknowledged = True
        if remote_tip(args, client, path) != oid:
            raise Failure("revision_changed", "Branch changed.")
    except (Failure, KeyboardInterrupt) as error:
        if isinstance(error, Failure) and error.code == "push_rejected":
            error.detail += " Check your space access and Git token consent."
            raise
        message = (
            "Git acknowledged the push but verification failed."
            if acknowledged
            else "Private push outcome unknown."
        )
        raise Failure(
            "push_unverified",
            message + " Check gp space branches and gp space status "
            "against local HEAD before retrying. Check Git token consent.",
            130 if isinstance(error, KeyboardInterrupt) else 3,
        ) from error
    return dict(id=args.id, space=args.space, branch=args.branch, oid=oid)


def run(args, client):
    path = f"/repos/{args.id}/spaces/{args.space}"
    space = gp_spaces.lookup(args, client, "space_show", path)
    with tempfile.TemporaryDirectory(prefix="gp-") as home:
        git = gp_git.Git(home, client.end)
        if args.action == "space_clone":
            return clone(args, client, git, space)
        git.run("init", "--bare", "--template=", ".", cwd=home)
        oid, objects = source(git, args.branch, space["clone_url"])
        if args.action == "space_preview":
            data = preview(args, client, git, space, path, oid, objects)
            if gp_spaces.contains_credential(args, data):
                raise Failure("private_content", "A credential may be present. Preview withheld.")
            return data
        return push(args, client, git, space, path, oid, objects)


def human(args, data):
    if args.action == "space_clone":
        return f"Private checkout {safe(data['directory'])}  main  {data['oid'] or 'unborn'}"
    if args.action == "space_push":
        return (
            f"Verified private {safe(data['branch'])} at {data['oid']}. "
            "Check gp space status for publication."
        )
    lines = [
        f"Advisory only. Committed files as {data['actor']} to {data['destination']}",
        f"{safe(data['branch'])}  {data['remote_oid'] or 'new'} -> {data['oid']}  version {data['version']}",
        "Readers  " + ", ".join(m["user"] + " (" + m["role"] + ")" for m in data["members"]),
    ]
    rule = data["rule"]
    if rule:
        lines.extend(
            [
                f"Automatic publication to public {safe(rule['base'])} by {rule['publisher']}. "
                "Entire selected files can become public without another prompt.",
                f"Paths {json.dumps(rule['paths'])}  pushers {', '.join(rule['pushers'])}  "
                f"additions {rule['additions']}  deletions {rule['deletions']}",
            ]
        )
    else:
        lines.append("No active publication rule on this branch.")
    lines.extend(data["conflicts"])
    for row in data["changes"]:
        scope = "Selected" if row["selected"] else "Private"
        lines.append(f"{scope}  {row['change']}  {json.dumps(row['path'])}")
        if row.get("text") is not None:
            lines.append(
                f"  {row['mode']}  {row['oid']}  full contents {json.dumps(row['text'], ensure_ascii=False)}"
            )
    return safe("\n".join(lines), multiline=True)
