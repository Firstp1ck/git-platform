"""Disposable staged-receive experiment. No production route or configuration switch."""

import base64
import os
import runpy
import secrets
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

from acceptance import BACKEND, MANAGE, git_askpass, run, server
from identity import Session

BRANCH = "refs/heads/candidate"
DEST = "refs/heads/review"


def observe():
    sys.path.insert(0, str(BACKEND))
    os.environ["DJANGO_SETTINGS_MODULE"] = "hosting.settings"
    import django

    django.setup()
    from hosting import transport
    from hosting.errors import invalid
    from hosting.git import git, oid

    data = Path(os.environ["GIT_PLATFORM_DATA"])
    public = data / "repos/1.git"
    private = data / "repos/2.git"

    def project(directory, *args, body=b""):
        return git(*args, env={"GIT_DIR": str(directory)}, body=body)

    def tip(directory, name):
        return oid(project(directory, "rev-parse", "--verify", name))

    def install(pack, directory, ref, new, old):
        project(directory, "index-pack", "--strict", "--stdin", body=pack)
        actual = tip(directory, ref)
        if actual == old:
            project(directory, "update-ref", "--no-deref", ref, new, old)
        assert tip(directory, ref) == new

    def closure(directory, new, old):
        return project(
            directory,
            "pack-objects",
            "--stdout",
            "--revs",
            body=f"{new}\n^{old}\n".encode(),
        )

    def staged(*args, **options):
        env = options["env"]
        if env["PATH_INFO"] == "/1.git/git-upload-pack":
            (data / "reader").write_text(env.get("REMOTE_USER", "guest"))
        if env["PATH_INFO"] != "/2.git/git-receive-pack":
            return git(*args, **options)
        # Use a real authenticated, writer-locked receive. For this experiment
        # the private repository has one branch and the public tree one file.
        with tempfile.TemporaryDirectory(dir=data) as stage:
            scratch = Path(stage) / "2.git"
            old = tip(private, BRANCH)
            git("clone", "--mirror", "--no-local", str(private), str(scratch))
            reply = git(*args, **dict(options, env=dict(env, GIT_PROJECT_ROOT=stage)))
            refs = project(scratch, "for-each-ref", "--format=%(refname)").splitlines()
            if refs != [BRANCH.encode()] or (data / "deny").exists():
                raise invalid("The test declined this staged update.")
            new = tip(scratch, BRANCH)
            if new == old:
                return reply
            project(scratch, "merge-base", "--is-ancestor", old, new)
            # An unrelated object present in staging must not follow a repack.
            extra = oid(
                project(scratch, "hash-object", "-w", "--stdin", body=b"unused")
            )
            pack = closure(scratch, new, old)
            install(pack, private, BRANCH, new, old)
            assert extra.encode() not in project(
                private,
                "cat-file",
                "--batch-all-objects",
                "--batch-check=%(objectname)",
            )
            parent = tip(public, DEST)
            if tip(private, old + ":guide") != tip(public, parent + ":guide"):
                raise invalid("The approved baseline differs.")
            blob = tip(private, new + ":guide")
            if blob == tip(public, parent + ":guide"):
                return reply
            export = Path(stage) / "export.git"
            git("clone", "--bare", "--no-local", str(public), str(export))
            content = project(private, "cat-file", "blob", blob)
            assert (
                oid(project(export, "hash-object", "-w", "--stdin", body=content))
                == blob
            )
            tree = oid(
                project(export, "mktree", body=f"100644 blob {blob}\tguide\n".encode())
            )
            commit = oid(
                project(
                    export,
                    "-c",
                    "user.name=Publisher",
                    "-c",
                    "user.email=publish@example.invalid",
                    "commit-tree",
                    tree,
                    "-p",
                    parent,
                    "-m",
                    "Update guide",
                )
            )
            approved = closure(export, commit, parent)
            # Simulate reapplying an identical approved public result.
            for _ in range(2):
                install(approved, public, DEST, commit, parent)
            return reply

    transport.git = staged
    sys.argv[0] = str(BACKEND / "manage.py")
    runpy.run_path(sys.argv[0], run_name="__main__")


def exercise(folder):
    data = folder / "data"
    env = {
        "PATH": os.defpath,
        "LC_ALL": "C",
        "HOME": str(folder),
        "GIT_PLATFORM_DATA": str(data),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }
    password = secrets.token_urlsafe()
    run(*MANAGE, "migrate", "--noinput", cwd=BACKEND, env=env)
    run(
        *MANAGE,
        "create_user",
        "alice",
        "--password-stdin",
        stdin=password + "\n",
        cwd=BACKEND,
        env=env,
    )
    account = dict(
        env,
        TEST_ACTOR="alice",
        GIT_ASKPASS=git_askpass(folder),
        GIT_PLATFORM_TOKEN=run(*MANAGE, "issue_token", "alice", cwd=BACKEND, env=env),
    )

    def git(repo, *args, guest=False, denied=False):
        return run(
            "git",
            "-c",
            "user.name=Alice",
            "-c",
            "user.email=alice@example.invalid",
            "-C",
            repo,
            *args,
            env=env if guest else account,
            cwd=folder,
            denied=denied,
        )

    def objects(repo):
        return set(
            git(
                repo, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)"
            ).splitlines()
        )

    with server(env, launcher=Path(__file__).resolve()) as url:
        session = Session(url)
        session.login("alice", password)
        public = session.api("/repos", {"name": "garden"})["clone_url"]
        session.api(
            "/repos/1/visibility",
            {
                "visibility": "public",
                "confirm": "alice/garden",
                "request_id": str(uuid4()),
            },
        )
        author, original = folder / "author", folder / "original"
        git(folder, "init", "-b", "main", author)
        (author / "guide").write_text("Baseline\n")
        git(author, "add", "guide")
        git(author, "commit", "-m", "Start")
        git(author, "push", public, "main")
        git(folder, "clone", public, original, guest=True)
        baseline = objects(original)
        private = session.api("/repos", {"name": "workspace"})["clone_url"]
        upstream, space = data / "repos/1.git", data / "repos/2.git"
        git(upstream, "update-ref", DEST, "main")
        git(space, "fetch", str(upstream), "refs/heads/main:" + BRANCH)
        git(author, "switch", "-c", "candidate")
        git(author, "remote", "add", "origin", private)
        git(author, "fetch", "origin")
        git(author, "branch", "--set-upstream-to=origin/candidate")
        git(folder, "ls-remote", private, guest=True, denied=True)
        (author / "draft").write_text("Withdrawn draft")
        git(author, "add", "draft")
        git(author, "commit", "-m", "Unreleased")
        draft = git(author, "rev-parse", "HEAD:draft")
        git(author, "rm", "draft")
        (author / "guide").write_text("Public revision\n")
        (author / "budget").write_text("Internal only")
        git(author, "add", "guide", "budget")
        git(author, "commit", "-m", "Private message")
        head = git(author, "rev-parse", "HEAD")
        (data / "deny").touch()
        git(author, "push", denied=True)
        assert objects(space) == objects(upstream) == baseline
        (data / "deny").unlink()
        git(author, "push")
        assert git(space, "rev-parse", BRANCH) == head
        public_tip = git(upstream, "rev-parse", DEST)
        assert git(upstream, "rev-list", "--count", "main..review") == "1"
        (author / "budget").write_text("Private revision")
        git(author, "commit", "-am", "Unshared")
        git(author, "push")
        assert git(upstream, "rev-parse", DEST) == public_tip
        assert git(space, "rev-parse", BRANCH) == git(author, "rev-parse", "HEAD")
        # Public discovery does not challenge Git. Supply the disposable
        # owner's identity proactively and scope it to this loopback URL.
        auth = base64.b64encode(("alice:" + account["GIT_PLATFORM_TOKEN"]).encode())
        account.update(
            GIT_CONFIG_COUNT="1",
            GIT_CONFIG_KEY_0=f"http.{public}.extraHeader",
            GIT_CONFIG_VALUE_0="Authorization: Basic " + auth.decode(),
        )
        for guest in (True, False):
            (data / "reader").unlink(missing_ok=True)
            git(original, "fetch", "--all", "--tags", guest=guest)
            assert git(original, "show", "origin/review:guide") == "Public revision"
            for wanted in (
                BRANCH,
                head,
                draft,
                git(author, "rev-parse", "HEAD:budget"),
            ):
                git(original, "fetch", "origin", wanted, guest=guest, denied=True)
            assert (data / "reader").read_text() == ("guest" if guest else "alice")
        allowed = baseline | {
            public_tip,
            git(upstream, "rev-parse", "review^{tree}"),
            git(author, "rev-parse", "HEAD:guide"),
        }
        assert objects(upstream) == objects(original) == allowed
        for store in (upstream, space, original):
            git(store, "fsck", "--strict")
        print(
            "Smart HTTP staged refusal, ordinary push, public projection, replay and clone isolation passed."
        )


if __name__ == "__main__":
    if sys.argv[1:2] == ["serve"]:
        observe()
    else:
        with tempfile.TemporaryDirectory() as temporary:
            exercise(Path(temporary))
