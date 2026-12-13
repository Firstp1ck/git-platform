"""Cross-check the library, Feed and public profile examples."""

import json
from pathlib import Path
from uuid import UUID

FIXTURES = Path(__file__).resolve().parents[1] / "docs/fixtures"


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


if __name__ == "__main__":
    check_fixtures()
