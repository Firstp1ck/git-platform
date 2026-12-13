"""Git-only experiment for the private space design, independent of the web host."""

import os
import subprocess
import tempfile
from pathlib import Path


def exercise(root):
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(root),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_NAME": "Publisher",
        "GIT_AUTHOR_EMAIL": "publisher@example.invalid",
        "GIT_COMMITTER_NAME": "Publisher",
        "GIT_COMMITTER_EMAIL": "publisher@example.invalid",
    }

    def git(repo, *args):
        return subprocess.run(
            ["git", "-C", repo, *args],
            cwd=root,
            env=env,
            timeout=15,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    def objects(repo):
        return set(
            git(
                repo, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)"
            ).splitlines()
        )

    public = root / "public"
    private = root / "private"
    reader = root / "reader"
    git(root, "init", "-b", "main", public)
    (public / "guide").write_text("Start\n")
    git(public, "add", "guide")
    git(public, "commit", "-m", "Base")
    base = git(public, "rev-parse", "HEAD")
    initial = objects(public)

    git(root, "clone", "--no-local", public, private)
    git(private, "remote", "remove", "origin")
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
    assert git(private, "rev-parse", "HEAD") in excluded
    assert objects(public) == initial

    # The public side receives only the bytes a reviewer chose to disclose.
    (public / "guide").write_bytes((private / "guide").read_bytes())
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
