"""Exercise the Git guarantees used by the mirror design, without a platform."""

import os
import subprocess
import tempfile
from pathlib import Path


def exercise(folder):
    env = {
        "HOME": str(folder),
        "PATH": os.defpath,
        "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_NAME": "Mirror test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "Mirror test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
    }

    def git(repo, *args, reject=False):
        result = subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", *args],
            cwd=repo,
            check=False,
            env=env,
            text=True,
            capture_output=True,
            timeout=10,
        )
        assert (result.returncode != 0) == reject, result.stderr
        return result.stdout.strip()

    source = folder / "source"
    dest = folder / "destination.git"
    git(folder, "init", "-b", "main", source)
    git(folder, "init", "-b", "main", "--bare", dest)

    def commit(text):
        (source / "guide").write_text(text)
        git(source, "add", "guide")
        git(source, "commit", "-m", text)
        return git(source, "rev-parse", "HEAD")

    def branches():
        return dict(
            line.split()
            for line in git(
                dest, "for-each-ref", "--format=%(refname:short) %(objectname)"
            ).splitlines()
        )

    first = commit("original")
    git(source, "branch", "release")
    git(source, "push", dest, "main", "release")
    git(dest, "branch", "notes", first)
    git(source, "switch", "-c", "unselected")
    hidden = commit("excluded")
    git(source, "update-ref", "refs/git-platform/proposals/1/1", hidden)
    git(source, "switch", "main")
    next_tip = commit("advance")
    git(source, "tag", "-a", "v1", "-m", "annotated")
    tag = git(source, "rev-parse", "refs/tags/v1")

    # The receiver independently moves release after our preview.
    git(source, "switch", "release")
    independent = commit("server edit")
    git(source, "push", dest, "release")
    batch = [
        "push",
        "--atomic",
        f"--force-with-lease=refs/heads/release:{first}",
        f"--force-with-lease=refs/heads/main:{first}",
        "--force-with-lease=refs/tags/v1:",
        dest,
        f"{next_tip}:refs/heads/main",
        ":refs/heads/release",
        f"{tag}:refs/tags/v1",
    ]
    git(source, *batch, reject=True)
    assert branches() == {"main": first, "release": independent, "notes": first}

    # Recreate the original preview situation in the disposable receiver.
    git(dest, "update-ref", "refs/heads/release", first, independent)
    git(source, *batch)
    assert branches() == {"main": next_tip, "notes": first, "v1": tag}
    git(dest, "cat-file", "-e", hidden, reject=True)
    git(
        dest, "cat-file", "-e", git(source, "rev-parse", hidden + ":guide"), reject=True
    )
    assert git(dest, "cat-file", "-t", tag) == "tag"
    print(
        "Stale batch refused. Approved batch preserved notes and omitted unrelated objects."
    )


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="gp-mirror-") as root:
        exercise(Path(root))
