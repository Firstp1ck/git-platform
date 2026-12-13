"""Verify the shared contribution examples and drive the live host."""

import json
from pathlib import Path
from uuid import UUID


def check_fixtures():
    path = Path(__file__).resolve().parents[1] / "docs/fixtures/community.json"
    rows = json.loads(path.read_bytes())
    keys = [row["request_id"] for row in rows.values() if "request_id" in row]
    assert len(keys) == len({UUID(key) for key in keys})
    topic = rows["topic"]
    (summary,) = rows["topics"]["items"]
    assert summary.items() <= topic.items()
    (answer,) = topic["messages"]
    assert answer["id"] == topic["answer_id"] == rows["replied"]["id"]
    assert answer["body"] == rows["reply"]["body"]
    assert topic["version"] == int(rows["answer"]["version"]) + 1
    for item in ("moderated", "hidden"):
        assert rows[item]["answer_id"] is None
        assert answer["body"] not in json.dumps(rows[item])
    assert rows["hidden"]["title"] is rows["hidden"]["body"] is None
    proposal = rows["publish"]
    for key, value in rows["preview"].items():
        if key not in ("merge_base_oid", "files"):
            assert proposal[key] == str(value)
    pull = rows["pull"]
    assert pull["head"] == pull["author"] + ":" + proposal["head"]
    assert proposal["head"] == proposal["base"] == pull["base"]
    assert rows["guest_fork"] == {
        **pull["fork"],
        "source_id": None,
        "can_comment": False,
        "can_update": False,
    }
    for action, receipt in (("publish", "opened"), ("update", "updated")):
        data = rows[action]
        assert rows[receipt] == {
            "number": pull["number"],
            "head_oid": data["head_oid"],
            "generation": int(data["generation"]) + 1,
        }
    assert pull["fork"]["head_oid"] == proposal["head_oid"]
    assert rows["updated"]["head_oid"] != proposal["head_oid"]
    print("Discussion redaction, answers and fork publication examples agree.")


if __name__ == "__main__":
    check_fixtures()
