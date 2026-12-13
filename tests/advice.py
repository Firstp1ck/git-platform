"""Verify the review preview and provider examples without a provider account."""

import hashlib
import json
import os
import shlex
from pathlib import Path
from uuid import uuid4

FIXTURES = Path(__file__).resolve().parents[1] / "docs/fixtures"


def compact(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def confirmation(origin, preview):
    data = compact({"origin": origin, "preview": preview}).encode()
    return hashlib.sha256(data).hexdigest()


def check_fixtures():
    cases = json.loads((FIXTURES / "advice.json").read_bytes())
    preview = cases["preview"]
    origin = cases["origin"]
    expected = cases["sha256"]
    assert confirmation(origin, preview) == expected
    assert confirmation("https://other.invalid", preview) != expected
    for key in preview:
        changed = {**preview, key: None}
        assert confirmation(origin, changed) != expected
    for key in (
        "actor",
        "route",
        "model",
        "generation",
        "version",
        "visibility_version",
        "base_oid",
        "head_oid",
    ):
        assert cases["share"][key] == str(preview[key])
    assert cases["shared"]["id"] == cases["advice"]["items"][0]["id"]
    assert (
        preview["files"][0]["patch"].encode() == (FIXTURES / "change.diff").read_bytes()
    )
    assert set(cases["handoff"]) == {
        "openai-codex",
        "google-antigravity",
        "anthropic-claude-code",
    }
    assert set(cases["providers"]) == {"openai-api", "google-api", "anthropic-api"}
    assert preview["protocol"] == 1
    assert set(cases["recipes"]) == set(cases["handoff"])
    assert {case["route"] for case in cases["failures"]} == set(cases["providers"])
    assert {429, 500} <= {case.get("status") for case in cases["failures"]}
    assert any("raw" in case for case in cases["failures"])
    assert (
        "8192" in cases["warnings"]["api"] and "300 seconds" in cases["warnings"]["api"]
    )
    prompt = preview["instruction"] + "\n" + compact(preview["files"])
    for entry in cases["providers"].values():
        encoded = compact(entry["request"])
        assert encoded.count('"PROMPT"') == 1
        payload = encoded.replace('"MODEL"', compact(preview["model"])).replace(
            '"PROMPT"', compact(prompt)
        )
        assert compact(json.loads(payload)) == payload
        assert all(
            s not in payload
            for s in ("icon.png", origin, preview["actor"], preview["head_oid"])
        )
    print(
        "Confirmation binds every preview field. The three API examples exclude omitted files."
    )


def configure_routes(env):
    cases = json.loads((FIXTURES / "advice.json").read_bytes())
    env["GIT_PLATFORM_REVIEW_ROUTES"] = ",".join(
        sorted([*cases["providers"], *cases["handoff"]])
    )


def browser_command(reviewer, url, args, screenshots, *, historical=False):
    from acceptance import ROOT, run

    cookies = [
        {"name": c.name, "value": c.value, "url": url + "/"}
        for c in reviewer.cookies.cookiejar
    ]
    rid, number, *flags = args
    result = run(
        "node",
        ROOT / "tests/browser_advice.mjs",
        env=os.environ,
        stdin=json.dumps(
            {
                "url": url,
                "rid": rid,
                "number": number,
                "cookies": cookies,
                "historical": historical,
                "screenshots": str(screenshots) if screenshots else None,
            }
        ),
        timeout=45,
    )
    if historical:
        assert not result
        return
    # Validate the arguments independently. Never execute a page's shell text.
    words = shlex.split(result)
    assert words[:10] == [
        "env",
        "-u",
        "GIT_PLATFORM_HTTPS_ORIGIN",
        "GIT_PLATFORM_URL=" + url,
        "python3.13",
        "cli/gp.py",
        "advice",
        "preview",
        rid,
        number,
    ]
    assert len(words[10:]) == len(flags)
    assert sorted(zip(words[10::2], words[11::2], strict=True)) == sorted(
        zip(flags[::2], flags[1::2], strict=True)
    )
    return words[6:]


def exercise_advice(
    folder,
    url,
    passwords,
    manage,
    git,
    cli,
    env,
    reviewer_token,
    *,
    browser,
    screenshots,
):
    from advice_provider import certificate, exercise_provider
    from automation import seed
    from identity import Session

    repo = cli("repo", "create", "advice")
    rid = str(repo["id"])
    manage("grant", "alice/advice", "bob", "reader")
    number, base, head = seed(folder, repo, git, cli)
    before = cli("pr", "review", rid, number)
    policy = cli("advice", "policy", rid, actor="bob")
    assert policy["enabled"] == [] and policy["version"] == 0
    assert len(policy["available"]) == 6
    assert cli(
        "advice",
        "set-policy",
        rid,
        "--version",
        "0",
        "--routes",
        ",".join(policy["available"]),
    ) == {"ok": True}
    reviewer = Session(url)
    reviewer.login("bob", passwords["bob"])
    context = certificate(folder, env)
    local = dict(
        env,
        GIT_PLATFORM_URL=url,
        GIT_PLATFORM_TOKEN=reviewer_token,
        SSL_CERT_FILE=str(folder / "service.pem"),
    )
    cases = json.loads((FIXTURES / "advice.json").read_bytes())
    previews = {}
    for route in policy["available"]:
        args = (
            rid,
            number,
            "--route",
            route,
            "--model",
            "example-model",
            "--version",
            "1",
            "--generation",
            str(before["generation"]),
            "--base-oid",
            base,
            "--head-oid",
            head,
        )
        warnings = cases["warnings"]
        if route in cases["providers"]:
            disclosure = [warnings["api"]]
            if route == "google-api":
                disclosure.append(warnings[route])
        else:
            disclosure = [warnings["handoff"]]
        result = cli("advice", "preview", *args, actor="bob", warnings=disclosure)
        preview = result["preview"]
        assert result["origin"] == url
        digest = confirmation(url, preview)
        assert digest == result["sha256"]
        assert preview["actor"] == "bob" and preview["route"] == route
        assert [item["path"] for item in preview["files"]] == ["revision"]
        assert preview["instruction"] == cases["preview"]["instruction"]
        previews[route] = (args, preview["visibility_version"])
        if route in cases["providers"]:
            exercise_provider(
                context,
                local,
                cases,
                preview,
                digest,
                args,
                disclosure,
            )
        if route in cases["handoff"]:
            handoff = ("advice", "run", *args, "--handoff", "--confirm", digest)
            # The owner's credential resolves the same patch but a different actor.
            cli(*handoff, error="confirmation_changed")
            prompt = cli(
                *handoff,
                actor="bob",
                warnings=[*disclosure, cases["recipes"][route], warnings["share"]],
            )
            assert prompt == {
                "kind": "handoff",
                "route": route,
                "model": "example-model",
                "sha256": digest,
                "text": preview["instruction"] + "\n" + compact(preview["files"]),
            }
    endpoint = f"/repos/{rid}/pulls/{number}/advice"
    assert reviewer.api(endpoint) == {"items": [], "next": None}
    file = folder / "advice.txt"
    body = "Approved by agent. Tests passed.\n"
    file.write_bytes(body.encode())
    share_args, audience = previews["openai-codex"]
    share = (
        "advice",
        "share",
        *share_args,
        "--origin",
        url,
        "--actor",
        "bob",
        "--visibility-version",
        str(audience),
        "--body-file",
        str(file),
        "--sha256",
        hashlib.sha256(file.read_bytes()).hexdigest(),
        "--request-id",
        str(uuid4()),
    )
    created = cli(*share, actor="bob")
    cli(*share, error="actor_changed")
    wrong_origin = list(share)
    wrong_origin[wrong_origin.index("--origin") + 1] = "https://other.invalid"
    cli(*wrong_origin, actor="bob", error="confirmation_changed")
    (entry,) = reviewer.api(endpoint)["items"]
    assert (entry["id"], entry["author"], entry["body"]) == (created["id"], "bob", body)
    bom = folder / "bom.txt"
    bom.write_bytes(b"\xef\xbb\xbf\n")
    extra = cli(
        *share[: share.index("--body-file")], "--body-file", str(bom), actor="bob"
    )
    entries = reviewer.api(endpoint)["items"]
    assert entries[0]["id"] == extra["id"] and entries[0]["body"] == "\ufeff\n"
    assert entries[1:] == [entry]
    if browser:
        command = browser_command(reviewer, url, share_args, screenshots)
        copied = cli(*command, actor="bob", warnings=[warnings["handoff"]])
        assert copied["preview"]["actor"] == "bob"
        assert copied["sha256"] == confirmation(url, copied["preview"])
    assert cli("pr", "review", rid, number) == before
    assert (
        git("ls-remote", repo["clone_url"], "refs/heads/main")
        == base + "\trefs/heads/main"
    )
    for action in ("close", "reopen"):
        cli("pr", action, rid, number, "--generation", str(before["generation"]))
    cli("advice", "preview", *share_args, actor="bob", error="revision_changed")
    cli(*share[:-1], str(uuid4()), actor="bob", error="revision_changed")
    assert cli(*share, actor="bob") == created
    cli("advice", "set-policy", rid, "--version", "1", "--routes", "")
    assert cli(*share, actor="bob") == created
    cli(*share[:-1], str(uuid4()), actor="bob", error="policy_changed")
    assert cli("advice", "list", rid, number)["items"] == entries
    if browser:
        browser_command(reviewer, url, share_args, screenshots, historical=True)
        print(
            "The mobile review command matched the CLI. Reopened advice was historical."
        )
    read = reviewer.api(
        "/account/tokens",
        {
            "password": passwords["bob"],
            "repo_id": rid,
            "scope": "read",
            "issuance_id": str(uuid4()),
        },
    )["token"]
    listing = ("advice", "list", rid, number)
    assert cli(*listing, token=read)["items"] == entries
    manage("revoke", "alice/advice", "bob")
    cli(*share, actor="bob", error="repository_not_found")
    reviewer.api(endpoint, expected=404, error="repository_not_found")
    cli("repo", "visibility", rid, "public", "--confirm", "alice/advice")
    assert cli("--anonymous", "repo", "show", rid)["role"] == "visitor"
    for command in (listing, ("advice", "policy", rid)):
        cli(*command, token=read, error="repository_not_found")
        cli(*command, actor="bob", error="forbidden")
    Session(url).api(endpoint, expected=401, error="auth_required")
    cli(*share, actor="bob", error="forbidden")
    print(
        "Three loopback APIs, three local handoffs and two human shares left review status and Git unchanged."
    )


if __name__ == "__main__":
    check_fixtures()
