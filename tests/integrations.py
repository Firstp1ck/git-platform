"""Check integration examples independently of either client or the host."""

import hashlib
import hmac
import json
import secrets
from datetime import datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

from identity import Session

EXAMPLES = Path(__file__).resolve().parents[1] / "docs/fixtures/integrations.json"


def verify_event(body, headers, key):
    stamp = headers["X-GP-Time"]
    identifier = headers["X-GP-Delivery"]
    assert str(UUID(identifier)) == identifier
    assert stamp.isascii() and stamp.isdecimal()
    message = f"{stamp}.{identifier}.".encode("ascii") + body
    expected = "sha256=" + hmac.new(key, message, hashlib.sha256).hexdigest()
    assert hmac.compare_digest(headers["X-GP-Signature"], expected)
    data = json.loads(body)
    assert data["delivery"] == identifier
    assert set(data) == {
        "delivery",
        "event",
        "occurred_at",
        "repo_id",
        "subject_id",
        "oid",
    }
    assert body == json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    return data


def check_fixtures():
    examples = json.loads(EXAMPLES.read_bytes())
    signed = examples["signature"]
    event = verify_event(signed["body"].encode(), signed["headers"], bytes(range(32)))
    for name in (
        "initial",
        "delivery",
        "sending",
        "delivered",
        "stopped",
        "expired",
        "retryable",
    ):
        row = examples[name]
        assert all(row[k] == v for k, v in event.items() if k != "repo_id")
        attempts = row["attempts"]
        assert row["attempt_count"] == len(attempts) <= 4
        assert row["last"] == (attempts[-1] if attempts else None)
        assert (row["next_at"] is not None) == (row["status"] == "waiting")
        for i, attempt in enumerate(attempts, 1):
            assert attempt["number"] == i
            outcome = attempt["outcome"]
            assert attempt["uncertain"] == (
                outcome in {"timeout", "transport", "interrupted"}
            )
            assert (attempt["http_status"] is not None) == (
                outcome in {"accepted", "rejected"}
            )
            assert (attempt["outcome"] == "sending") == (attempt["finished_at"] is None)
    first = examples["delivery"]
    assert examples["deliveries"]["items"] == [
        {key: value for key, value in first.items() if key != "attempts"}
    ]
    assert datetime.fromisoformat(first["next_at"]) == datetime.fromisoformat(
        first["last"]["finished_at"]
    ) + timedelta(seconds=30)
    for read, write in (("hooks", "subscribe"), ("policy", "submit")):
        assert examples[read]["visibility"] == examples[write]["visibility"]
        assert (
            str(examples[read]["visibility_version"])
            == examples[write]["visibility_version"]
        )
    assert (
        examples["subscribe"]["revision"]
        == examples["hooks"]["destinations"][0]["revision"]
    )
    print("Signed body, delivery transitions and confirmed audiences agree.")


def configure_destination(folder, env):
    # Only queue inspection runs here. The delivery command and network stay off.
    assert "GIT_PLATFORM_DELIVERY" not in env
    target = {
        "name": "events",
        "generation": 1,
        "host": "receiver.invalid",
        "port": 443,
        "address": "1.1.1.1",
        "path": "/events",
        "key": secrets.token_hex(32),
    }
    config = folder / "destinations.json"
    config.touch(mode=0o600, exist_ok=False)
    config.write_text(json.dumps({"destinations": [target]}))
    env["GIT_PLATFORM_DESTINATIONS"] = str(config)


def exercise_contributions(url, passwords, manage, cli):
    repo = cli("repo", "create", "events")
    rid = str(repo["id"])
    name = "alice/events"
    manage("grant", name, "bob", "reader")
    settings = cli("hook", "list", rid)
    assert settings["configuration"] == "ready"
    (target,) = settings["destinations"]
    assert target["origin"] == "https://receiver.invalid"
    subscribe = (
        "hook",
        "subscribe",
        rid,
        target["name"],
        "--origin",
        target["origin"],
        "--revision",
        target["revision"],
        "--generation",
        str(target["generation"]),
        "--visibility",
        settings["visibility"],
        "--visibility-version",
        str(settings["visibility_version"]),
        "--events",
        "issue.opened",
        "--request-id",
        str(uuid4()),
    )
    hook = cli(*subscribe)
    assert cli(*subscribe) == hook
    cli("hook", "list", rid, actor="bob", error="forbidden")
    sponsor = Session(url)
    sponsor.login("bob", passwords["bob"])
    endpoint = f"/repos/{rid}/integrations/contributions"
    policy = cli("contribution", "policy", rid, actor="bob")
    assert policy["mode"] == "hold" and policy["version"] == 0
    payload = {
        "kind": "issue",
        "tool": "formatter",
        "title": "Formatting check",
        "body": "Check the formatter version.",
        "visibility": policy["visibility"],
        "visibility_version": str(policy["visibility_version"]),
        "version": str(policy["version"]),
        "request_id": str(uuid4()),
    }
    receipt = sponsor.api(endpoint, payload)
    assert sponsor.api(endpoint, payload) == receipt
    assert cli("issue", "list", rid)["items"] == []
    sponsor.api("/logout", {})
    cid = str(receipt["id"])
    detail = cli("contribution", "show", rid, cid)
    assert detail["state"] == "pending" and detail["number"] is None
    assert detail["sponsor"] == "bob" and detail["body"] == payload["body"]
    decision = (
        "contribution",
        "decide",
        rid,
        cid,
        "accept",
        "--request-id",
        str(uuid4()),
    )
    assert cli(*decision) == cli(*decision) == {"ok": True}
    accepted = cli("contribution", "show", rid, cid, actor="bob")
    assert accepted["number"] == 1 and accepted["state"] == "accepted"
    assert cli("issue", "show", rid, "1")["author"] == "bob"
    assert cli("contribution", "attribution", rid, "issue", "1") == {
        "tool": "formatter"
    }
    assert cli("hook", "deliveries", rid)["items"] == []
    print(
        "Owner approval survived sponsor logout and replay, retaining one attributed issue."
    )

    submit = (
        "contribution",
        "submit",
        rid,
        "issue",
        "--tool",
        "formatter",
        "--title",
        "Second proposal",
        "--body",
        "Hold this one.",
        "--visibility",
        "private",
        "--visibility-version",
        str(policy["visibility_version"]),
        "--version",
        "0",
    )
    second = cli(*submit, actor="bob")
    manage("revoke_token", "bob")
    decide = ("contribution", "decide", rid, str(second["id"]))
    cli(*decide, "accept", error="contribution_stale")
    assert cli(*decide, "reject") == {"ok": True}
    human = cli("issue", "create", rid, "--title", "Manual issue")
    (queued,) = cli("hook", "deliveries", rid)["items"]
    assert queued["event"] == "issue.opened" and queued["subject_id"] == human["number"]
    assert queued["hook"] == hook["id"] and queued["attempt_count"] == 0
    assert queued["status"] == "waiting"
    for visibility in ("public", "private"):
        cli("repo", "visibility", rid, visibility, "--confirm", name)
    cli(*submit, error="visibility_changed")
    assert len(cli("issue", "list", rid)["items"]) == 2
    stopped = cli("hook", "show", rid, str(queued["id"]))
    assert stopped["status"] == "stopped" and stopped["attempts"] == []
    print("Revoked authorship and an outdated audience both prevented publication.")


if __name__ == "__main__":
    check_fixtures()
