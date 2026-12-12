"""Cross-client access checks on a disposable installation."""

import json
import secrets
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener
from uuid import uuid4


class Session:
    def __init__(self, origin, *handlers):
        self.origin = origin
        self.cookies = HTTPCookieProcessor()
        self.http = build_opener(ProxyHandler({}), self.cookies, *handlers)
        self.csrf = self.api("/session")["csrf"]

    def api(self, path, data=None, *, expected=200, error=None):
        request = Request(
            self.origin + "/api/v1" + path,
            data=json.dumps(data).encode() if data is not None else None,
            headers={
                "Content-Type": "application/json",
                "Origin": self.origin,
                "X-CSRFToken": getattr(self, "csrf", ""),
            },
        )
        try:
            response = self.http.open(request, timeout=8)
        except HTTPError as exc:
            response = exc
        with response:
            assert response.status == expected, (path, response.status, expected)
            result = json.load(response)
            if error:
                assert result["code"] == error, (path, result["code"])
            return result

    def login(self, user, password):
        result = self.api("/login", {"username": user, "password": password})
        assert result["user"] == user
        self.csrf = result["csrf"]


def legacy_access(origin, owner_password):
    owner = Session(origin)
    owner.login("alice", owner_password)
    grants = owner.api("/repos/1/access")
    assert len(grants["members"]) == 1000 and grants["next"] == "legacy-0998"
    tail = owner.api("/repos/1/access?after=" + grants["next"])
    assert tail["members"] == [{"user": "legacy-0999", "role": "writer"}]
    assert tail["next"] is None
    ids = []
    path = "/account/tokens"
    for _ in range(21):
        page = owner.api(path)
        for item in page["items"]:
            assert item == {
                "id": item["id"],
                "scope": "account",
                "repo_id": None,
                "issuance_id": None,
            }
            ids.append(item["id"])
        if page["next"] is None:
            break
        assert len(page["items"]) == 50 and page["next"] == ids[-1]
        path = "/account/tokens?before=" + str(page["next"])
    assert page["next"] is None and ids == [*range(1002, 2, -1), 1]
    owner.api(
        "/account/tokens",
        {
            "repo_id": "1",
            "scope": "read",
            "issuance_id": str(uuid4()),
            "password": owner_password,
        },
        expected=413,
        error="limit_exceeded",
    )
    owner.api("/account/tokens/1/revoke", {"password": owner_password})
    assert owner.api(path) == {"items": [], "next": None}
    for role in ("reader", "none"):
        owner.api(
            "/repos/1/access",
            {"user": "legacy-0999", "role": role, "request_id": str(uuid4())},
        )
    assert owner.api("/repos/1/access")["next"] is None
    print("Legacy grants and tokens paged and reduced above the new limit.")


def public_access(
    url, repo, number, cli, git, guest_git, passwords, comment, done, check_web=None
):
    rid = str(repo["id"])
    remote = repo["clone_url"]
    show = ["repo", "show", rid]
    anonymous = ["--anonymous", *show]
    assert repo["visibility"] == "private" and repo["can_administer"]
    cli(*anonymous, error="auth_required")
    assert cli("--anonymous", "explore")["items"] == []
    guest_git("ls-remote", remote, denied=True)
    visibility = ["repo", "visibility", rid]
    cli(*visibility, "public", "--confirm", "wrong/name", error="usage")
    owner = Session(url)
    owner.login("alice", passwords["alice"])
    owner.api(
        f"/repos/{rid}/visibility",
        {"visibility": "public", "confirm": "wrong/name", "request_id": str(uuid4())},
        expected=400,
        error="invalid_input",
    )
    assert cli(*show)["visibility"] == "private"
    publish = [
        *visibility,
        "public",
        "--confirm",
        "alice/relay",
        "--request-id",
        str(uuid4()),
    ]
    cli(*publish)
    cli(*show, token=secrets.token_urlsafe(32), error="invalid_credentials")
    guest = cli(*anonymous)
    assert guest["role"] == "visitor" and guest["visibility"] == "public"
    assert not any(value for key, value in guest.items() if key.startswith("can_"))
    assert cli("--anonymous", "explore") == {"items": [guest], "next": None}
    assert cli("--anonymous", "pr", "threads", rid, number) == cli(
        "pr", "threads", rid, number
    )
    assert cli(*show, actor="bob")["can_request_access"]
    assert cli("repo", "list", actor="bob")["items"] == []
    assert cli("notifications", "list", actor="bob")["items"] == []
    cli(*comment, actor="bob", error="forbidden")
    cli(*done, actor="bob", error="not_found")
    guest_git("clone", remote, "public-clone")
    assert guest_git("-C", "public-clone", "rev-parse", "HEAD") == git(
        "-C", "source", "rev-parse", "main"
    )
    guest_git(
        "-C", "public-clone", "push", "origin", "HEAD:refs/heads/guest", denied=True
    )
    if check_web:
        original_tokens = cli("auth", "tokens")
        check_web()
        assert cli(*anonymous)["visibility"] == "public"
        assert cli("auth", "tokens") == original_tokens
        print("Guest access loss and revocation after a lost token response passed.")

    request = ["access", "request", rid, "--request-id", str(uuid4())]
    cli(*request, actor="bob")
    cli(*request, actor="bob")
    assert [r["user"] for r in cli("access", "list", rid)["requests"]] == ["bob"]
    cli("access", "decide", rid, "bob", "approve")
    cli(*request, actor="bob", error="forbidden")
    assert cli(*show, actor="bob")["role"] == "reader"
    for team, role in (("reviewers", "reader"), ("maintainers", "writer")):
        cli("team", "set", rid, team, role)
        cli("team", "member", rid, team, "bob", "add")
    cli("access", "set", rid, "bob", "none")
    assert cli(*show, actor="bob")["can_push"]
    stop = [*visibility, "private", "--confirm", "alice/relay"]
    cli(*stop)
    cli(*publish)
    assert cli(*show)["visibility"] == "private"
    cli(*anonymous, error="auth_required")
    guest_git("-C", "public-clone", "fetch", denied=True)
    print(
        "Private defaults, publication, guest clone, approval, team union and unpublishing passed."
    )

    browser = Session(url)
    browser.login("bob", passwords["bob"])
    credentials = {
        "repo_id": rid,
        "password": passwords["bob"],
        "scope": "read",
        "issuance_id": str(uuid4()),
    }
    read = browser.api("/account/tokens", credentials)
    browser.api(
        "/account/tokens", credentials, expected=409, error="request_id_conflict"
    )
    write = browser.api(
        "/account/tokens", dict(credentials, scope="write", issuance_id=str(uuid4()))
    )
    assert read["issuance_id"] == credentials["issuance_id"]
    assert all(
        "token" not in item for item in cli("auth", "tokens", actor="bob")["items"]
    )
    scoped = cli(*show, token=read["token"])
    assert scoped["role"] == "reader" and not scoped["can_collaborate"]
    cli(*comment, token=read["token"], error="forbidden")
    cli("auth", "tokens", token=write["token"], error="forbidden")
    git("ls-remote", remote, actor="bob", token=read["token"])
    push = ["-C", "review", "push", remote, "HEAD:refs/heads/verified"]
    git(*push, actor="bob", token=read["token"], denied=True)
    git(*push, actor="bob", token=write["token"])
    cli("team", "set", rid, "maintainers", "none")
    reduced = cli(*show, token=write["token"])
    assert reduced["can_collaborate"] and not reduced["can_push"]
    git(*push, actor="bob", token=write["token"], denied=True)
    cli("team", "member", rid, "reviewers", "bob", "remove")
    cli(*show, token=write["token"], error="repository_not_found")
    assert cli("repo", "list", token=read["token"])["items"] == []
    assert read["id"] in [row["id"] for row in browser.api("/account/tokens")["items"]]
    browser.api(f"/account/tokens/{read['id']}/revoke", {"password": passwords["bob"]})
    cli(*show, token=read["token"], error="invalid_credentials")
    cli(*visibility, "public", "--confirm", "alice/relay")
    assert cli(*show, actor="bob")["role"] == "visitor"
    cli(*show, token=write["token"], error="repository_not_found")
    assert cli("explore", token=write["token"])["items"] == []
    cli(*stop)
    assert any(entry["actor"] is None for entry in cli("access", "audit", rid)["items"])
    print(
        "Token scope, downgrade, revocation without membership and operator audit passed."
    )

    code = browser.api("/account/recovery", {"password": passwords["bob"]})["code"]
    recovery = Session(url)
    change = {"username": "bob", "code": code, "password": secrets.token_urlsafe(24)}
    recovery.api(
        "/recover", dict(change, password="short"), expected=400, error="invalid_input"
    )
    recovery.api("/recover", change)
    assert browser.api("/session")["user"] is None
    assert recovery.api("/session")["user"] is None
    recovery.api("/recover", change, expected=401, error="invalid_credentials")
    cli(*show, token=write["token"], error="invalid_credentials")
    cli("repo", "list", actor="bob", error="invalid_credentials")
    recovery.login("bob", change["password"])
    print("Single-use recovery invalidated sessions, scoped and account credentials.")
