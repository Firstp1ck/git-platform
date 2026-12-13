"""Exercise Git's receive boundary and a separate public commit, without the web host."""

import os
import subprocess
import tempfile
from pathlib import Path


def exercise(root):
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(root),
        "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_NAME": "Publisher",
        "GIT_AUTHOR_EMAIL": "publisher@example.invalid",
        "GIT_COMMITTER_NAME": "Publisher",
        "GIT_COMMITTER_EMAIL": "publisher@example.invalid",
    }

    def git_bytes(repo, *args):
        return subprocess.run(
            ["git", "-C", repo, *args],
            cwd=root,
            env=env,
            timeout=15,
            capture_output=True,
            check=True,
        ).stdout

    def git(repo, *args):
        return git_bytes(repo, *args).decode().strip()

    def objects(repo):
        return set(
            git(
                repo, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)"
            ).splitlines()
        )

    public = root / "public"
    private = root / "private"
    gateway = root / "gateway.git"
    reader = root / "reader"
    git(root, "init", "-b", "main", public)
    (public / "guide").write_text("Start\n")
    git(public, "add", "guide")
    git(public, "commit", "-m", "Base")
    base = git(public, "rev-parse", "HEAD")
    initial = objects(public)

    git(root, "clone", "--bare", "--no-local", public, gateway)
    git(root, "clone", "--no-local", gateway, private)
    git(private, "switch", "-c", "candidate")
    (private / "notes").write_text("Unreleased draft\n")
    git(private, "add", "notes")
    git(private, "commit", "-m", "Private draft")
    draft = git(private, "rev-parse", "HEAD:notes")
    git(private, "rm", "notes")
    (private / "guide").write_text("Reviewed\n")
    (private / "other").write_text("Internal attachment\n")
    git(private, "add", "guide", "other")
    git(private, "commit", "-m", "Private notes removed")
    selected = git(private, "rev-parse", "HEAD:guide")
    excluded = objects(private) - initial - {selected}
    assert draft in excluded
    assert git(private, "rev-parse", "HEAD:other") in excluded
    tip = git(private, "rev-parse", "HEAD")
    assert tip in excluded
    # This test-only allowlist stands in for an exact server-side admission.
    # The production design also needs identity, grants and durable recovery.
    hook = gateway / "hooks/pre-receive"
    hook.write_text("""#!/bin/sh
set -eu
read -r old new ref
test "$ref" = refs/heads/candidate
test "$old" = 0000000000000000000000000000000000000000
test "$new" = "$(cat approved-tip)"
git cat-file -e "$new^{commit}"
if read -r extra; then exit 1; fi
""")
    hook.chmod(0o700)
    admission = gateway / "approved-tip"
    admission.write_text(base)
    try:
        git(private, "push", "origin", "candidate")
    except subprocess.CalledProcessError as error:
        assert b"pre-receive hook declined" in error.stderr
    else:
        raise AssertionError("An unapproved revision was accepted")
    assert objects(gateway) == initial
    assert git(gateway, "for-each-ref", "refs/heads/candidate") == ""
    admission.write_text(tip)
    git(private, "push", "origin", "candidate")
    assert git(gateway, "rev-parse", "refs/heads/candidate") == tip
    assert objects(gateway) == objects(private)
    assert not (gateway / "objects/info/alternates").exists()
    git(gateway, "fsck", "--strict")
    assert objects(public) == initial
    print("Git discarded a refused push and accepted the exact approved tip privately.")

    # The public side receives only the bytes a reviewer chose to disclose.
    (public / "guide").write_bytes(git_bytes(gateway, "show", tip + ":guide"))
    git(public, "add", "guide")
    tree = git(public, "write-tree")
    commit = git(public, "commit-tree", tree, "-p", base, "-m", "Reviewed guide")
    git(public, "update-ref", "refs/heads/public-review", commit, "")
    git(root, "clone", "--no-local", public, reader)
    assert git(reader, "show", "origin/public-review:guide") == "Reviewed"
    assert (
        git(reader, "rev-list", "--parents", "-1", "origin/public-review")
        == f"{commit} {base}"
    )
    for repo in (private, public, reader):
        assert not (repo / ".git/objects/info/alternates").exists()
        git(repo, "fsck", "--strict")
    for repo in (public, reader):
        actual = objects(repo)
        assert actual.isdisjoint(excluded)
        assert actual == initial | {commit, tree, selected}
    print("Only the reviewed blob, public tree and single-parent commit were added.")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        exercise(Path(folder))
