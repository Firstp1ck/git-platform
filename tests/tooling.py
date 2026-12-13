"""Cross-check the scripting catalog against existing public row shapes."""

import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

FIXTURES = Path(__file__).resolve().parents[1] / "docs/fixtures"


def fixture(name):
    return json.loads((FIXTURES / f"{name}.json").read_bytes())


def check_catalog(document, *, excerpt=False):
    examples = fixture("tooling")
    expected = examples["schema_example"]
    assert set(document) == set(expected)
    for key in ("version", "base", "limits"):
        assert document[key] == expected[key]
    rows = document["operations"]
    keys = [(row["path"], row["method"]) for row in rows]
    assert keys == sorted(set(keys))
    allowed = examples["generic_writes"]
    assert allowed == sorted(set(allowed))
    if not excerpt:
        assert [
            row["path"] for row in rows if row["method"] == "POST" and row["client"]
        ] == allowed
    for operation in expected["operations"]:
        assert operation in rows, operation["path"]
    for row in rows:
        assert set(row) == set(expected["operations"][0])
        assert row["method"] in ("GET", "POST")
        assert row["path"].startswith("/") and "//" not in row["path"]
        assert not any(mark in row["path"] for mark in ("?", "#", "%", ".."))
        for key in ("query", "body", "fields"):
            assert row[key] == sorted(set(row[key]))
        assert isinstance(row["client"], bool)
        if row["method"] == "GET":
            assert not row["body"] and row["replay"] == "none"
        elif row["client"]:
            assert row["path"] in allowed and "request_id" in row["body"]
        if row["replay"] in ("receipt", "pull", "comment"):
            assert "request_id" in row["body"]
        if row["paging"]:
            assert row["paging"]["cursor"] in row["query"]
        if row["fields"]:
            assert row["paging"]["opt_in"] and "fields" in row["query"]


def check_fixtures():
    examples = fixture("tooling")
    catalog = examples["schema_example"]
    check_catalog(catalog, excerpt=True)
    shapes = {
        "/repos": fixture("responses")["repo"],
        "/repos/{id}/issues": fixture("collaboration")["issues"]["items"][0],
        "/repos/{id}/pulls": fixture("landing")["pull"],
    }
    projected = {row["path"]: row for row in catalog["operations"] if row["fields"]}
    assert shapes.keys() == projected.keys()
    for path, example in shapes.items():
        assert projected[path]["fields"] == sorted(example), path
        page = examples[path.split("/")[-1]]
        assert page["items"][0].keys() <= example.keys()
    config = examples["config"]
    name = config["bindings"][examples["clone"]["directory"]]
    assert config["accounts"][name]["user"] == examples["identity"]["user"]
    assert examples["status"]["identity"] == examples["identity"]
    assert examples["doctor"]["status"] == examples["status"]
    assert examples["doctor"]["repo"] == shapes["/repos"]
    blob = urlsplit(examples["blob_link"]["url"])
    assert blob.path == "/repos/7"
    assert parse_qs(blob.query) == {
        "ref": [examples["push"]["branch"]],
        "path": ["notes.txt"],
        "oid": [fixture("responses")["blob"]["oid"]],
        "line": ["2"],
        "view": ["blob"],
    }
    for link in (examples["push"]["new_pull"], examples["browse"]["url"]):
        url = urlsplit(link)
        assert url.scheme + "://" + url.netloc == config["accounts"][name]["origin"]
        assert url.path.startswith("/repos/7/")
    print(
        "Account selection, schema examples and all three projection field sets agree."
    )


if __name__ == "__main__":
    check_fixtures()
