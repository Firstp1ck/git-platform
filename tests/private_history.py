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
    existing = root / "existing"
    git(root, "clone", "--no-local", public, existing)
    assert objects(existing) == initial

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
    # These test hooks model one branch and a single pre-approved regular
    # file. They have no account model, transfer limits or crash recovery.
    hook = gateway / "hooks/pre-receive"
    hook.write_text("""#!/bin/sh
set -eu
read -r old new ref
test "$ref" = refs/heads/candidate
test -f enabled
if test "$old" != 0000000000000000000000000000000000000000; then
    git merge-base --is-ancestor "$old" "$new"
fi
test "$(git ls-tree "$new" -- guide | cut -d' ' -f1)" = 100644
git cat-file -e "$new^{commit}"
if read -r extra; then exit 1; fi
""")
    hook.chmod(0o700)
    publish = gateway / "hooks/post-receive"
    publish.write_text("""#!/bin/sh
set -eu
read -r old new ref
test "$ref" = refs/heads/candidate
git cat-file blob "$new:guide" > approved-content
unset $(git rev-parse --local-env-vars)
export GIT_INDEX_FILE="$PWD/export-index"
public_git() { git -C ../public "$@"; }
dest=refs/heads/public-review
previous=$(public_git rev-parse -q --verify "$dest" || :)
parent=${previous:-refs/heads/main}
public_git read-tree "$parent"
blob=$(public_git hash-object -w --stdin < approved-content)
public_git update-index --add --cacheinfo "100644,$blob,guide"
tree=$(public_git write-tree)
if test "$tree" != "$(public_git rev-parse "$parent^{tree}")"; then
    commit=$(public_git commit-tree "$tree" -p "$parent" -m "Public guide")
    public_git update-ref "$dest" "$commit" "$previous"
fi
""")
    publish.chmod(0o700)
    try:
        git(private, "push", "origin", "candidate")
    except subprocess.CalledProcessError as error:
        assert b"pre-receive hook declined" in error.stderr
    else:
        raise AssertionError("An unapproved revision was accepted")
    assert objects(gateway) == initial
    assert git(gateway, "for-each-ref", "refs/heads/candidate") == ""
    (gateway / "enabled").touch()
    git(private, "push", "origin", "candidate")
    assert git(gateway, "rev-parse", "refs/heads/candidate") == tip
    assert objects(gateway) == objects(private)
    assert not (gateway / "objects/info/alternates").exists()
    git(gateway, "fsck", "--strict")
    ref = "refs/heads/public-review"
    first = git(public, "rev-parse", ref)
    assert git(public, "rev-list", "--parents", "-1", ref) == f"{first} {base}"
    published = initial | {first, selected, git(public, "rev-parse", ref + "^{tree}")}
    assert objects(public) == published
    print(
        "Git discarded a refused push and projected one file on the first accepted push."
    )

    for change in ("private-only", "mixed"):
        (private / "other").write_text(change + " internal edit")
        if change == "mixed":
            (private / "guide").write_text("Updated guide\n")
        git(private, "commit", "-am", "Private " + change)
        git(private, "push", "origin", "candidate")
        assert git(gateway, "rev-parse", "candidate") == git(
            private, "rev-parse", "HEAD"
        )
        assert objects(gateway) == objects(private)
        if change == "private-only":
            assert git(public, "rev-parse", ref) == first
            assert objects(public) == published

    commit = git(public, "rev-parse", ref)
    selected_again = git(private, "rev-parse", "HEAD:guide")
    published.update(
        {commit, selected_again, git(public, "rev-parse", ref + "^{tree}")}
    )
    excluded.update(objects(private) - initial - {selected, selected_again})
    git(existing, "fetch", "--all", "--tags")
    assert git(existing, "rev-parse", "origin/public-review") == commit
    for wanted in ("refs/heads/candidate", tip, git(private, "rev-parse", "HEAD")):
        try:
            git(existing, "fetch", "origin", wanted)
        except subprocess.CalledProcessError as error:
            assert (
                b"couldn't find remote ref" in error.stderr
                or b"not our ref" in error.stderr
            )
        else:
            raise AssertionError("The public remote supplied private history")
    print("The original clone fetched public updates and could not fetch private tips.")
    git(root, "clone", "--no-local", public, reader)
    assert git(reader, "show", "origin/public-review:guide") == "Updated guide"
    assert git(reader, "show", "origin/public-review~1:guide") == "Reviewed"
    assert git(reader, "rev-list", "--parents", "-1", "origin/public-review") == (
        f"{commit} {first}"
    )
    assert git(reader, "rev-parse", "origin/main") == base
    git(gateway, "fsck", "--strict")
    for repo in (private, public, reader, existing):
        assert not (repo / ".git/objects/info/alternates").exists()
        git(repo, "fsck", "--strict")
    for repo in (public, reader, existing):
        actual = objects(repo)
        assert actual.isdisjoint(excluded)
        assert actual == published
    print(
        "Two mixed pushes published only guide edits. A private-only push added nothing."
    )


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        exercise(Path(folder))
