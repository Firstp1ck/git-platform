"""Verify the review preview and provider examples without a provider account."""

import hashlib
import json
from pathlib import Path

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


if __name__ == "__main__":
    check_fixtures()
