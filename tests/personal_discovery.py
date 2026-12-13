"""Cross-check the library, Feed and public profile examples."""

import json
import os
import sys
from datetime import datetime
from pathlib import Path
from uuid import UUID, uuid4

FIXTURES = Path(__file__).resolve().parents[1] / "wiki/fixtures"


def languages(row):
    counts = row["languages"]
    assert counts == sorted(
        counts, key=lambda value: (-value["files"], value["language"])
    )
    keys = {value["language"] for value in counts}
    assert len(keys) == len(counts) and all(value["files"] > 0 for value in counts)
    return keys


def check_fixtures():
    cases = json.loads((FIXTURES / "personal-discovery.json").read_bytes())
    repo = json.loads((FIXTURES / "responses.json").read_bytes())["repo"]
    owned, private = cases["library"]["items"]
    assert private["repo"] == repo and private["languages"] is None
    assert owned["repo"]["visibility"] == "public"
    assert "python" in languages(owned)
    assert cases["python"] == {
        "items": [owned],
        "total": 1,
        "unknown": 1,
        "page": 1,
        "next": None,
    }
    (star,) = cases["stars"]["items"]
    assert star["fork"] and star["starred"] and star["repo"]["owner"] != repo["owner"]
    assert star["change"]["at"] > owned["change"]["at"]
    feed = cases["feed"]
    assert feed["signals"] == sorted(languages(owned))
    assert feed["unknown_sources"] == feed["unknown_candidates"] == 0
    (suggestion,) = feed["items"]
    assert cases["recent"] == {"items": [star, owned, private], "more": False}
    assert suggestion["repo"]["owner"] != repo["owner"] and not suggestion["starred"]
    assert suggestion["overlap"] == sorted(languages(owned) & languages(suggestion))
    save = cases["save_pins"]
    assert str(UUID(save["request_id"])) == save["request_id"]
    assert save["confirm"] == "public" and save["version"] == "0"
    pins = [star["repo"], owned["repo"]]
    assert cases["editor"] == {"version": 1, "items": pins}
    assert save["ids"] == ",".join(str(item["id"]) for item in pins)
    for item, guest in zip(pins, cases["guest_pins"]["items"], strict=True):
        assert item["visibility"] == "public" and item.keys() == repo.keys()
        assert guest == {
            **item,
            "role": "visitor",
            "can_push": False,
            "can_administer": False,
            "can_collaborate": False,
            "can_request_access": False,
        }
    overview = cases["overview"]
    assert overview["readme"]["name"] == "README.md"
    assert overview["items"][:2] == [
        {"name": "README", "kind": "blob"},
        {"name": "README.md", "kind": "blob"},
    ]
    assert overview["readme"]["text"].startswith("# Guide\n")
    assert cases["skipped"]["readme"] == {
        "name": "README.md",
        "kind": "unsupported",
        "text": None,
    }
    print("Library filters, language overlap, public pins and README examples agree.")


def check_discovery_catalog(document):
    from tooling import check_catalog

    check_catalog(document)
    operations = {(row["path"], row["method"]): row for row in document["operations"]}
    filters = "days kind language min_stars owner ownership page q role sort visibility"
    paging = {"cursor": "page", "order": "ascending", "max": 25, "opt_in": False}
    for path, access, query in (
        ("/library", "member", filters),
        ("/library/stars", "member", filters),
        ("/recent", "member", "q"),
        ("/feed", "account", ""),
        ("/account/pins", "account", ""),
        ("/people/{user}/pins", "public", ""),
        ("/repos/{id}/overview", "read", "ref"),
    ):
        row = operations[path, "GET"]
        assert row["client"] and row["access"] == access
        assert row["query"] == query.split()
        assert row["paging"] == (paging if query == filters else None)
        assert row["response"] == (
            "items" if path == "/people/{user}/pins" else "object"
        )
    save = operations["/account/pins", "POST"]
    assert not save["client"] and save["access"] == "account"
    assert save["replay"] == "receipt"
    assert save["body"] == ["confirm", "ids", "request_id", "version"]


def exercise_personal(
    folder, url, passwords, cli, git, manage, *, browser_token, screenshots
):
    from acceptance import ROOT, run
    from identity import Session

    check_fixtures()
    alice, bob, guest = Session(url), Session(url), Session(url)
    check_discovery_catalog(guest.api("/schema"))
    alice.login("alice", passwords["alice"])
    bob.login("bob", passwords["bob"])

    def write(session, route, **body):
        return session.api(route, dict(body, request_id=str(uuid4())))

    def visibility(repo, audience):
        write(
            alice,
            f"/repos/{repo['id']}/visibility",
            visibility=audience,
            confirm="alice/" + repo["name"],
        )

    def ids(page):
        return [item["repo"]["id"] for item in page["items"]]

    # Put the oldest repository on the first Stars page and its neighbor on page two.
    repos = []
    for i in range(26):
        repo = alice.api("/repos", {"name": f"guide-{i:02}"})
        visibility(repo, "public")
        repos.append(repo)
    all_ids = [r["id"] for r in repos]
    starred = all_ids[1:] + all_ids[:1]
    for key in starred:
        write(bob, f"/repos/{key}/star", state="starred")
    first = cli("library", "stars", actor="bob")
    second = cli("library", "stars", "--page", "2", actor="bob")
    assert first["total"] == 26 and first["next"] == 2 and second["next"] is None
    assert ids(first) + ids(second) == starred[::-1]
    assert cli("api", "/library/stars", "--query", "page=2", actor="bob") == second
    assert cli("api", "/library") == alice.api("/library")
    assert ids(cli("library", "repos", "--sort", "name", "--page", "2")) == all_ids[-1:]
    assert ids(cli("library", "stars", "--q", "guide-01", actor="bob")) == all_ids[1:2]
    assert ids(cli("recent", actor="bob")) == all_ids[::-1][:15]
    assert bob.api("/recent")["more"] is True
    assert ids(cli("recent", "--q", "GUIDE-00", actor="bob")) == all_ids[:1]
    print(
        "Search found a star beyond the first 25 results and the 15 switcher entries."
    )

    guide = repos[0]
    rid = str(guide["id"])
    checkout = folder / "source"
    git("init", "-b", "main", checkout)

    def local(*args, actor="alice"):
        return git(
            "-C",
            checkout,
            "-c",
            "user.name=Alice",
            "-c",
            "user.email=alice@example.invalid",
            *args,
            actor=actor,
        )

    readme = (
        "# Guide\n\n"
        + "    code\n" * 45
        + "\n![external](https://example.invalid/badge)\n"
    )
    (checkout / "README.md").write_text(readme)
    (checkout / "README").write_text("Fallback")
    (checkout / ".go").write_text("No stem.")
    (checkout / "index.PY").write_text("print(42)\n")
    (checkout / "index.ts").write_text("export const answer = 42\n")
    (checkout / "link.js").symlink_to("index.ts")
    local("add", ".")
    local("commit", "-m", "Write the guide")
    local("push", guide["clone_url"], "main")
    overview = cli("--anonymous", "overview", rid, "--ref", "main")
    assert overview["oid"] == local("rev-parse", "HEAD")
    assert overview["readme"] == {"kind": "text", "name": "README.md", "text": readme}
    assert any(item["name"] == "link.js" for item in overview["items"])
    filtered = cli(
        "library",
        "stars",
        "--q",
        "guide",
        "--owner",
        "alice",
        "--ownership",
        "others",
        "--role",
        "visitor",
        "--visibility",
        "public",
        "--min-stars",
        "1",
        "--days",
        "7",
        "--language",
        "python",
        actor="bob",
    )
    assert ids(filtered) == [int(rid)] and filtered["unknown"] == 0
    assert languages(filtered["items"][0]) == {"python", "typescript"}
    current = cli("recent", actor="bob")["items"][0]
    assert current == filtered["items"][0] and current["change"]["kind"] == "push"
    manage("refresh_discovery", rid)
    assert bob.api("/recent")["items"][0] == current

    cli("profile", "edit", "--bio", "I collect guides.", actor="bob")
    guest.api("/people/bob", expected=404, error="not_found")
    keys = list(map(str, all_ids[:12]))
    pins = ",".join(keys)
    attempt = (
        "pins",
        "set",
        "--version",
        "0",
        "--ids",
        pins,
        "--confirm-public",
        "--request-id",
        str(uuid4()),
    )
    bob.api(
        "/account/pins",
        {"request_id": str(uuid4()), "version": "0", "ids": pins, "confirm": ""},
        expected=400,
        error="invalid_input",
    )
    assert cli(*attempt, actor="bob") == {"ok": True}
    assert guest.api("/people/bob") == {
        "user": "bob",
        "bio": "I collect guides.",
        "repositories": 0,
        "contributions": 0,
    }
    public = cli("--anonymous", "profile", "pins", "bob")
    assert cli("--anonymous", "api", "/people/bob/pins") == public
    assert [r["id"] for r in public["items"]] == all_ids[:12]

    def read_token(key):
        return alice.api(
            "/account/tokens",
            {
                "repo_id": str(key),
                "scope": "read",
                "issuance_id": str(uuid4()),
                "password": passwords["alice"],
            },
        )["token"]

    # Bob qualifies only through his pins. Alice owns both projects, but
    # neither credential may use a pin outside its own repository.
    scoped = read_token(rid)
    unrelated = read_token(all_ids[-1])
    selection = cli(
        "library", "repos", "--ownership", "mine", "--role", "reader", token=scoped
    )
    assert ids(selection) == [int(rid)] and selection["total"] == 1
    assert selection["unknown"] == 0 and selection["next"] is None
    assert cli("library", "repos", "--role", "owner", token=scoped)["total"] == 0
    assert ids(cli("recent", token=scoped)) == [int(rid)]
    cli("feed", token=scoped, error="forbidden")
    cli("pins", "show", token=scoped, error="forbidden")
    assert cli("profile", "show", "bob", token=scoped)["bio"] == "I collect guides."
    (visible,) = cli("profile", "pins", "bob", token=scoped)["items"]
    assert visible == selection["items"][0]["repo"]
    for command in ("show", "pins", "repos", "activity"):
        cli("profile", command, "bob", token=unrelated, error="not_found")
    print(
        "Scoped reads confined library counts, pins and biography access to one project."
    )

    bob.api(
        "/account/pins",
        {
            "request_id": str(uuid4()),
            "version": "1",
            "ids": pins + "," + str(all_ids[12]),
            "confirm": "public",
        },
        expected=413,
        error="limit_exceeded",
    )
    cli("pins", "set", "--version", "1", "--ids", ",".join(reversed(keys)), actor="bob")
    cli(*attempt, actor="bob")
    cli("pins", "set", "--version", "1", "--clear", actor="bob", error="pins_changed")
    assert [r["id"] for r in bob.api("/account/pins")["items"]] == all_ids[:12][::-1]
    visibility(guide, "private")
    guest.api(f"/repos/{rid}/overview?ref=main", expected=401, error="auth_required")
    assert not ids(bob.api("/recent?q=guide-00"))
    cli("profile", "pins", "bob", token=scoped, error="not_found")
    visibility(guide, "public")
    cli("profile", "show", "bob", token=scoped, error="not_found")
    cli("repo", "unstar", str(all_ids[1]), actor="bob")
    cli("repo", "star", str(all_ids[1]), actor="bob")
    editor = cli("pins", "show", actor="bob")
    assert editor["version"] == 4
    assert [r["id"] for r in editor["items"]] == all_ids[2:12][::-1]
    cli("pins", "set", "--version", "4", "--clear", actor="bob")
    guest.api("/people/bob/pins", expected=404, error="not_found")
    guest.api("/people/bob", expected=404, error="not_found")
    print("Twelve external pins, stale saves, replay, unpublishing and unstar passed.")

    cli("pins", "set", "--version", "5", "--ids", rid, "--confirm-public", actor="bob")
    assert guest.api("/people/bob")["bio"] == "I collect guides."
    if browser_token:
        run(
            "node",
            ROOT / "tests/browser_pins.mjs",
            env=os.environ,
            stdin=json.dumps(
                {
                    "url": url,
                    "rid": rid,
                    "python": sys.executable,
                    "script": str(ROOT / "cli/gp.py"),
                    "token": browser_token,
                    "home": str(folder),
                }
            ),
            timeout=35,
        )
        print("A guest lost the biography when the last pin disappeared between reads.")
    else:
        cli("repo", "unstar", rid, actor="bob")
    assert bob.api("/account/pins") == {"version": 7, "items": []}
    bob.api(
        "/account/pins",
        {"request_id": str(uuid4()), "version": "6", "ids": keys[1], "confirm": ""},
        expected=409,
        error="pins_changed",
    )
    guest.api("/people/bob", expected=404, error="not_found")
    cli("--anonymous", "profile", "pins", "bob", error="not_found")
    source = cli("repo", "create", "manual", actor="bob")
    local("push", source["clone_url"], "main", actor="bob")
    assert bob.api("/feed")["signals"] == []
    cli(
        "repo",
        "visibility",
        str(source["id"]),
        "public",
        "--confirm",
        "bob/manual",
        actor="bob",
    )
    feed = cli("feed", actor="bob")
    assert feed["signals"] == ["python", "typescript"]
    assert ids(feed) == [int(rid)] and feed["items"][0]["overlap"] == feed["signals"]
    if browser_token:
        run(
            "node",
            ROOT / "tests/browser_personal.mjs",
            env=os.environ,
            stdin=json.dumps(
                {
                    "url": url,
                    "password": passwords["bob"],
                    "owned": source["id"],
                    "guide": guide["id"],
                    "older": all_ids[1],
                    "screenshots": str(screenshots) if screenshots else None,
                }
            ),
            timeout=60,
        )
        saved = bob.api("/account/pins")
        assert saved["version"] == 8
        order = [all_ids[1], source["id"]]
        assert [r["id"] for r in saved["items"]] == order
        published = guest.api("/people/bob/pins")["items"]
        assert [r["id"] for r in published] == order
        assert all(r["role"] == "visitor" and not r["can_push"] for r in published)
        print(
            "Sign-in, filters, Feed, README, keyboard switching and public pin order passed."
        )
    cli("repo", "star", rid, actor="bob")
    assert not bob.api("/feed")["items"]
    write(alice, f"/repos/{rid}/issues", title="Improve the guide", body="")
    assert bob.api("/recent")["items"][0]["change"]["kind"] == "issue"
    local("tag", "v1")
    local("push", guide["clone_url"], "refs/tags/v1")
    tagged = bob.api("/recent")["items"][0]["change"]
    assert tagged["kind"] == "push"
    local("push", guide["clone_url"], ":refs/tags/v1")
    removed = bob.api("/recent")["items"][0]["change"]
    assert removed["kind"] == "push"
    assert datetime.fromisoformat(removed["at"]) > datetime.fromisoformat(tagged["at"])
    print(
        "README selection, language estimates, public suggestions and tag deletion passed."
    )


if __name__ == "__main__":
    check_fixtures()
