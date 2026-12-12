"""Exercise migration of an installation containing the original review schema."""

import json
import os
import secrets
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4

from acceptance import BACKEND, MANAGE, run, server


def upgrade(root):
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(root),
        "GIT_PLATFORM_DATA": str(root / "data"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }

    def manage(*args, stdin=None):
        return run(*MANAGE, *args, cwd=BACKEND, env=env, stdin=stdin)

    manage("migrate", "auth", "--noinput")
    manage("migrate", "hosting", "0001", "--noinput")
    for user in ("alice", "bob"):
        manage(
            "create_user",
            user,
            "--password-stdin",
            stdin=secrets.token_urlsafe() + "\n",
        )
    token = manage("issue_token", "bob")
    owner_token = manage("issue_token", "alice")
    data = root / "data"
    bare = data / "repos/1.git"
    work = root / "work"

    def git(*args):
        return run(
            "git",
            "-c",
            "user.name=Alice",
            "-c",
            "user.email=alice@example.invalid",
            *args,
            cwd=root,
            env=env,
        )

    git("init", "--bare", "--initial-branch=main", bare)
    git("init", "--initial-branch=main", work)
    for branch in ("main", "topic"):
        if branch == "topic":
            git("-C", work, "switch", "-c", branch)
        (work / "notes").write_text(branch + "\n")
        git("-C", work, "add", "notes")
        git("-C", work, "commit", "-m", branch)
        git("-C", work, "push", bare, branch)
    base, head = (git("-C", bare, "rev-parse", branch) for branch in ("main", "topic"))
    key = uuid4()
    # Insert through the original column set so new model defaults cannot
    # mask a migration that loses a relationship or changes an existing ID.
    with closing(sqlite3.connect(data / "platform.sqlite3")) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute(
            "INSERT INTO hosting_repository(id,owner_id,name,ready) VALUES(1,1,'relay',1)"
        )
        db.execute(
            "INSERT INTO hosting_grant(repo_id,user_id,role) VALUES(1,2,'reader')"
        )
        db.execute(
            """INSERT INTO hosting_pull
            (id,repo_id,number,title,author_id,body,base,head,created_at,request_id)
            VALUES (1,1,1,'Old pull',1,'','main','topic',CURRENT_TIMESTAMP,?)""",
            (uuid4().hex,),
        )
        db.execute(
            """INSERT INTO hosting_comment
            (id,pull_id,author_id,body,base_oid,head_oid,created_at,request_id)
            VALUES (1,1,2,'Original review',?,?,CURRENT_TIMESTAMP,?)""",
            (base, head, key.hex),
        )
    manage("migrate", "--noinput")
    http = build_opener(ProxyHandler({}))
    with server(env) as url:

        def api(path, payload=None, *, credential=token):
            req = Request(
                url
                + "/api/v1"
                + ("" if path.startswith("/notifications") else "/repos/1")
                + path,
                headers={
                    "Authorization": "Bearer " + credential,
                    "Content-Type": "application/json",
                },
                data=json.dumps(payload).encode() if payload else None,
            )
            with http.open(req, timeout=8) as response:
                return json.load(response)

        assert api("")["role"] == "reader"
        detail = api("/pulls/1")
        assert detail["title"] == "Old pull" and len(detail["comments"]) == 1
        saved = detail["comments"][0]
        assert saved["body"] == "Original review" and saved["author"] == "bob"
        assert saved["base_oid"] == base and saved["head_oid"] == head
        assert api("/pulls/1/files")["files"] == ["notes"]
        assert (
            api(
                "/pulls/1/comments",
                {
                    "body": saved["body"],
                    "base_oid": base,
                    "head_oid": head,
                    "request_id": str(key),
                },
            )
            == saved
        )
        assert api("/pulls/1")["comments"] == [saved]
        inbox = "/notifications?state=inbox"
        assert api(inbox, credential=owner_token) == {"items": [], "next": None}
        issue = api(
            "/issues", {"title": "Upgrade", "body": "", "request_id": str(uuid4())}
        )
        assert api("/issues")["items"] == [issue]
        thread = api(
            "/pulls/1/threads",
            {
                "path": "notes",
                "side": "new",
                "line": "1",
                "base_oid": base,
                "head_oid": head,
                "body": "Verify the change",
                "request_id": str(uuid4()),
            },
        )
        assert thread["excerpt"] == "topic"
        assert api("/pulls/1/threads")["items"] == [thread]
        notices = api(inbox, credential=owner_token)["items"]
        assert [item["kind"] for item in notices] == ["thread", "issue"]
    print(
        "Upgrade retained repository, role, token, Git refs, review and retry identity."
    )


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="gp-upgrade-") as temp:
        upgrade(Path(temp))
