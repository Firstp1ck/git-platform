"""Cross-client checks for discussion files and Git-linked publications."""

import argparse
import base64
import hashlib
import json
import os
import secrets
import shutil
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from pathlib import Path
from threading import Barrier
from uuid import uuid4

from acceptance import BACKEND, MANAGE, PYTHON, ROOT, git_askpass, run, server
from identity import Session


def create_sources(folder, remote, env):
    work = folder / "source"
    run("git", "init", "-b", "main", work, env=env)

    def local(*args):
        return run("git", *args, env=env, cwd=work)

    local("config", "user.name", "Alice")
    local("config", "user.email", "alice@example.invalid")
    local("remote", "add", "origin", remote)
    note = work / "notes.txt"
    note.write_text("published\n")
    local("add", "notes.txt")
    local("commit", "-m", "Published source")
    original = local("rev-parse", "HEAD")
    local("tag", "lightweight")
    local("tag", "file", "HEAD:notes.txt")
    local("tag", "directory", "HEAD^{tree}")
    local("tag", "-a", "inner", "-m", "Annotated")
    local(
        "-c",
        "advice.nestedTag=false",
        "tag",
        "-a",
        "build/v1",
        "-m",
        "Nested",
        "refs/tags/inner",
    )
    raw = local("rev-parse", "refs/tags/build/v1")
    assert raw != original == local("rev-parse", raw + "^{}")
    local("switch", "-c", "build/v1")
    note.write_text("not the published file\n")
    local("commit", "-am", "Move only the branch")
    newer = local("rev-parse", "HEAD")
    local("push", "origin", "refs/heads/main", "refs/heads/build/v1", "--tags")
    refs = dict(
        reversed(row.split("\t")) for row in local("ls-remote", "origin").splitlines()
    )
    assert refs["refs/tags/build/v1"] == raw
    assert refs["refs/tags/build/v1^{}"] == original
    assert refs["refs/heads/build/v1"] == newer != original
    return original, raw, newer


def chunked_upload(url, path, token, body, fields, status, code=None):
    metadata = {
        "filename": "sample.bin",
        "request_id": str(uuid4()),
        "size": str(len(body)),
        "sha256": hashlib.sha256(body).hexdigest(),
        **fields,
    }
    header = base64.urlsafe_b64encode(json.dumps(metadata).encode()).rstrip(b"=")
    connection = HTTPConnection(url.removeprefix("http://"), timeout=60)
    try:
        chunks = (body[start : start + 65536] for start in range(0, len(body), 65536))
        connection.request(
            "POST",
            "/api/v1" + path,
            body=chunks,
            headers={
                "Content-Type": "application/octet-stream",
                "Authorization": "Bearer " + token,
                "X-Upload-Metadata": header.decode("ascii"),
            },
            encode_chunked=True,
        )
        with connection.getresponse() as response:
            result = json.load(response)
            assert response.status == status, (
                path,
                response.status,
                status,
                result.get("code"),
            )
            if code:
                assert result["code"] == code, (path, result["code"], code)
            return result
    finally:
        connection.close()


def transfer_limits(url, rid, release, token, tip):
    root = "/repos/" + rid
    paths = {
        "/issues/1/attachments": {"target": "issue", "target_id": "1"},
        "/pulls/1/attachments": {"target": "pull", "target_id": "1"},
        f"/releases/{release}/assets": {"visibility": "private"},
        "/packages": {
            "visibility": "private",
            "name": "large",
            "version": "1",
            "kind": "branch",
            "ref": "main",
            "oid": tip,
        },
    }
    body = os.urandom(16 * 1024**2)
    for suffix, fields in paths.items():
        started = time.monotonic()
        path = root + suffix
        chunked_upload(url, path, token, b"", fields, 400, "invalid_input")
        chunked_upload(url, path, token, body + b"x", fields, 413, "limit_exceeded")
        accepted = chunked_upload(url, path, token, body, fields, 200)
        assert accepted["id"] > 0
        print(f"{suffix} boundary checks took {time.monotonic() - started:.3f}s.")
    chunked_upload(
        url, root + "/releases", token, body[: 1024**2 + 1], {}, 413, "limit_exceeded"
    )
    print(
        "All four file endpoints accepted 16 MiB, refused one extra byte and preserved the ordinary API limit."
    )


def publish_release(cli, rid, original, raw):
    tags = cli("tag", "list", rid, actor="bob")["items"]
    assert [t["name"] for t in tags] == [
        "build/v1",
        "directory",
        "file",
        "inner",
        "lightweight",
    ]
    tag = cli("tag", "show", rid, "build/v1")
    assert tag == tags[0] and tag["oid"] == raw and tag["commit"] == original
    assert tag["release_id"] is None and tag["kind"] == "tag"
    assert tags[4]["kind"] == "commit"
    for item, kind in zip(tags[1:3], ("tree", "blob"), strict=True):
        assert item["commit"] is None and item["target_kind"] == kind
        cli(
            "tag",
            "tree",
            rid,
            item["name"],
            "--oid",
            item["oid"],
            error="source_unavailable",
        )
    args = (rid, "build/v1", "--oid", raw)
    assert cli("tag", "tree", *args)["oid"] == original
    file = cli("tag", "blob", *args, "--path", "notes.txt")
    assert file == {"oid": original, "kind": "text", "text": "published\n"}
    cli("tag", "tree", rid, "build/v1", "--oid", original, error="revision_changed")
    publish = (
        "release",
        "publish",
        *args,
        "--title",
        "First build",
        "--notes",
        "Check provenance.",
        "--visibility",
    )
    cli(*publish, "public", error="visibility_changed")
    cli(*publish, "private", actor="bob", error="forbidden")
    create = (*publish, "private", "--request-id", str(uuid4()))
    receipt = cli(*create)
    assert cli(*create) == receipt
    cli(*publish, "private", error="publication_exists")
    assert cli("tag", "show", rid, "build/v1")["release_id"] == receipt["id"]
    detail = cli("release", "show", rid, str(receipt["id"]))
    assert detail["source_state"] == "current" and detail["source"] == {
        "kind": "tag",
        "name": "build/v1",
        "oid": raw,
        "commit": original,
    }
    print(
        "Tags resolve the exact source, including a nested annotation. One release survived replay."
    )
    return str(receipt["id"]), create


def package_credentials(url, user, password, rid, scope):
    browser = Session(url)
    browser.login(user, password)
    fields = {
        "repo_id": rid,
        "scope": scope,
        "password": password,
        "issuance_id": str(uuid4()),
    }
    created = browser.api("/account/package-tokens", fields)
    assert created["token"].startswith("pkg_") and len(created["token"]) == 47
    browser.api(
        "/account/tokens",
        dict(fields, scope="read"),
        expected=409,
        error="request_id_conflict",
    )
    return browser, created


def publish_package(folder, cli, rid, tip, credentials):
    body = folder / "release.bin"
    data = os.urandom(1024**2 + 1)
    body.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    publisher, reader = credentials
    publish = (
        "package",
        "publish",
        rid,
        "relay",
        "1.0",
        str(body),
        "--visibility",
        "private",
        "--kind",
        "branch",
        "--ref",
        "main",
        "--oid",
        tip,
        "--request-id",
        str(uuid4()),
        "--sha256",
        digest,
    )
    cli(*publish, credential=reader, error="forbidden")
    body.write_bytes(data + b"x")
    cli(*publish, credential=publisher, error="usage")
    assert cli("package", "list", rid, credential=publisher)["items"] == []
    body.write_bytes(data)
    receipt = cli(*publish, credential=publisher)
    assert cli(*publish, credential=publisher) == receipt
    package = cli("package", "resolve", rid, "relay", "1.0", credential=reader)
    assert package["id"] == receipt["id"] and package["source"]["commit"] == tip
    assert package["file"]["sha256"] == digest
    assert package["file"]["removed_at"] is None
    target = folder / "downloaded.bin"
    fetch = ("package", "download", rid, str(receipt["id"]), "--output")
    assert cli(*fetch, str(target), credential=reader) == package["file"]
    assert target.read_bytes() == data
    assert all("token" not in row for row in cli("auth", "package-tokens")["items"])
    cli("package", "list", rid, actor="mallory", error="repository_not_found")
    cli("package", "list", rid, "--before", "0", credential=reader, error="usage")
    print(
        "Package-only access, exact retry, local digest refusal and downloaded metadata passed."
    )
    return package, fetch, data


def public_downloads(
    folder, url, cli, rid, release, create, raw, newer, author, package, data, visit
):
    source = folder / "source"

    def git(*args):
        run("git", *args, env=author, cwd=source)

    note = folder / "release.txt"
    note.write_bytes(b"release asset\n")
    upload = ("release", "upload", rid, release, str(note), "--visibility", "private")
    asset = cli(*upload)
    issue = ("attachment", "add", rid, "issue", "1", str(note))
    attached = cli(*issue, actor="bob")
    member_output = folder / "member.txt"
    cli(
        "attachment",
        "download",
        rid,
        "issue",
        "1",
        str(attached["id"]),
        "--output",
        str(member_output),
    )
    assert member_output.read_bytes() == note.read_bytes()
    cli("--anonymous", "release", "list", rid, error="auth_required")

    def visibility(value):
        cli("repo", "visibility", rid, value, "--confirm", "alice/relay")

    visibility("public")
    assert cli(*create) == {"id": int(release)}
    cli(*upload, error="visibility_changed")
    cli("attachment", "list", rid, "issue", "1", actor="mallory", error="forbidden")
    guest = Session(url)
    for suffix in ("", f"/{attached['id']}/content"):
        guest.api(
            f"/repos/{rid}/issues/1/attachments" + suffix,
            expected=401,
            error="auth_required",
        )
    target = folder / "guest.bin"
    downloaded = cli(
        "--anonymous",
        "package",
        "download",
        rid,
        str(package["id"]),
        "--output",
        str(target),
    )
    assert downloaded == package["file"] and target.read_bytes() == data
    git("push", "origin", ":refs/tags/build/v1")
    assert (
        cli("--anonymous", "release", "show", rid, release)["source_state"] == "missing"
    )
    git("push", "origin", newer + ":refs/tags/build/v1")
    assert (
        cli("--anonymous", "release", "show", rid, release)["source_state"] == "moved"
    )
    assert cli("--anonymous", "tag", "show", rid, "build/v1")["release_id"] is None
    cli(
        "--anonymous",
        "tag",
        "tree",
        rid,
        "build/v1",
        "--oid",
        raw,
        error="revision_changed",
    )
    asset_target = folder / "asset.txt"
    fetch = ("release", "download", rid, release, str(asset["id"]), "--output")
    cli("--anonymous", *fetch, str(asset_target))
    assert asset_target.read_bytes() == note.read_bytes()
    visit(None)
    visibility("private")
    unavailable = folder / "unavailable"
    cli("--anonymous", *fetch, str(unavailable), error="auth_required")
    assert not unavailable.exists() and asset_target.read_bytes() == note.read_bytes()
    assert cli(*create) == {"id": int(release)}
    print(
        "Public downloads respected visibility changes. Discussion files stayed private and release metadata survived a moved tag."
    )


def concurrent_uploads(url, rid, token, cli):
    path = f"/repos/{rid}/issues/1/attachments"
    barrier = Barrier(5, timeout=10)
    body = os.urandom(16 * 1024**2)

    def transfer(i):
        fields = {"target": "issue", "target_id": "1", "filename": f"run-{i}.bin"}
        barrier.wait()
        return chunked_upload(url, path, token, body, fields, 200)["id"]

    with ThreadPoolExecutor(max_workers=4) as pool:
        writers = [pool.submit(transfer, i) for i in range(4)]
        barrier.wait()
        start = time.monotonic()
        cli("issue", "comment", rid, "1", "--body", "Concurrent write", actor="bob")
        posted = time.monotonic()
        ids = {w.result(timeout=65) for w in writers}
        elapsed = time.monotonic() - start
    assert len(ids) == 4
    files = cli("attachment", "list", rid, "issue", "1")["items"]
    digest = hashlib.sha256(body).hexdigest()
    assert ids <= {f["id"] for f in files if f["sha256"] == digest}
    assert cli("issue", "show", rid, "1")["comments"][-1]["body"] == "Concurrent write"
    print(
        f"Four 16 MiB uploads and comment finished in {elapsed:.3f}s. CLI comment took {posted - start:.3f}s."
    )


def exercise(folder, load, browser, screenshots):
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(folder),
        "GIT_PLATFORM_DATA": str(folder / "data"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }

    def manage(*args, stdin=None):
        return run(*MANAGE, *args, cwd=BACKEND, env=env, stdin=stdin)

    manage("migrate", "--noinput")
    passwords = {name: secrets.token_urlsafe() for name in ("alice", "bob", "mallory")}
    tokens = {}
    for name, password in passwords.items():
        manage("create_user", name, "--password-stdin", stdin=password + "\n")
        tokens[name] = manage("issue_token", name)
    with server(env) as url:

        def cli(*args, actor="alice", credential=None, error=None):
            out = run(
                PYTHON,
                ROOT / "cli/gp.py",
                "--json",
                *args,
                timeout=75,
                env=dict(
                    env,
                    GIT_PLATFORM_URL=url,
                    GIT_PLATFORM_TOKEN=credential or tokens[actor],
                ),
                denied=error is not None,
            )
            if error:
                code = json.loads(out.splitlines()[-1])["code"]
                assert code == error, (args[:2], code, error)
                return
            return json.loads(out)

        repo = cli("repo", "create", "relay")
        rid = str(repo["id"])
        manage("grant", "alice/relay", "bob", "reader")
        author = dict(
            env,
            GIT_ASKPASS=git_askpass(folder),
            TEST_ACTOR="alice",
            GIT_PLATFORM_TOKEN=tokens["alice"],
        )
        original, raw, newer = create_sources(folder, repo["clone_url"], author)
        bare = folder / "data" / "repos" / f"{rid}.git"
        run("git", "pack-refs", "--all", cwd=bare, env=env)
        assert run("git", "rev-parse", "refs/tags/build/v1", cwd=bare, env=env) == raw
        assert cli("branches", rid, actor="bob")["items"] == [
            {"name": "build/v1", "oid": newer},
            {"name": "main", "oid": original},
        ]
        cli("issue", "create", rid, "--title", "Check the recording")
        cli(
            "pr",
            "create",
            rid,
            "--title",
            "Update notes",
            "--head",
            "build/v1",
            "--base",
            "main",
        )
        release, create = publish_release(cli, rid, original, raw)

        def visit(password):
            if browser:
                run(
                    "node",
                    ROOT / "tests/browser_distribution.mjs",
                    env=os.environ,
                    stdin=json.dumps(
                        {
                            "url": url,
                            "rid": rid,
                            "password": password,
                            "screenshots": str(screenshots) if screenshots else None,
                        }
                    ),
                    timeout=75,
                )

        visit(passwords["alice"])
        if browser:
            releases = cli("release", "list", rid, actor="bob")["items"]
            assert any(row["title"] == "Browser build" for row in releases)
            files = cli("attachment", "list", rid, "issue", "1", actor="bob")["items"]
            assert [f["filename"] for f in files] == ["capture.png"]
            print(
                "Browser release and verified PNG survived a lost attachment response."
            )
        _, publisher = package_credentials(
            url, "alice", passwords["alice"], rid, "publish"
        )
        _, reader = package_credentials(url, "bob", passwords["bob"], rid, "download")
        package, fetch, data = publish_package(
            folder, cli, rid, original, (publisher["token"], reader["token"])
        )

        public_downloads(
            folder,
            url,
            cli,
            rid,
            release,
            create,
            raw,
            newer,
            author,
            package,
            data,
            visit,
        )
    failed = folder / "denied.bin"
    snapshot = shutil.copytree(folder / "data", folder / "backup")
    file = package["file"]
    withdraw = ("remove_file", rid, str(file["id"]), "--sha256", file["sha256"])
    manage(*withdraw)
    manage(*withdraw)
    with server(env) as url:
        detail = cli("package", "show", rid, str(package["id"]))
        assert detail["file"]["removed_at"]
        cli(*fetch, str(failed), error="file_removed")
        assert not failed.exists()
        withdrawals = [
            row
            for row in cli("access", "audit", rid)["items"]
            if row["action"] == "Withdraw file"
        ]
        assert len(withdrawals) == 1 and withdrawals[0]["subject"] == str(file["id"])
    restored = snapshot.rename(folder / "restored")
    offline = dict(env, GIT_PLATFORM_DATA=str(restored))
    with server(offline) as url:
        restored_file = folder / "restored.bin"
        assert cli(*fetch, str(restored_file)) == file
        assert restored_file.read_bytes() == data
    run(*MANAGE, *withdraw, cwd=BACKEND, env=offline)
    with server(offline) as url:
        cli(*fetch, str(failed), error="file_removed")
        assert not failed.exists()
    print(
        "Withdrawal was idempotent. An offline backup restored the original bytes and accepted withdrawal again."
    )

    # Keep the bulk uploads out of the offline backup and restore.
    with server(env, measure_memory=load) as url:
        bob = Session(url)
        bob.login("bob", passwords["bob"])
        transfer_limits(url, rid, release, tokens["alice"], original)
        if load:
            concurrent_uploads(url, rid, tokens["alice"], cli)
        manage("revoke", "alice/relay", "bob")
        cli(
            *fetch,
            str(failed),
            credential=reader["token"],
            error="repository_not_found",
        )
        assert not failed.exists()
        bob.api(
            f"/account/package-tokens/{reader['id']}/revoke",
            {"password": passwords["bob"]},
        )
        cli(
            "package",
            "list",
            rid,
            credential=reader["token"],
            error="invalid_credentials",
        )
        print(
            "Loss of membership blocked download and still allowed credential revocation."
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--load",
        action="store_true",
        help="also time four simultaneous 16 MiB uploads alongside a comment",
    )
    parser.add_argument("--browser", action="store_true")
    parser.add_argument("--screenshots", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="gp-distribution-") as temp:
        exercise(Path(temp), args.load, args.browser, args.screenshots)
