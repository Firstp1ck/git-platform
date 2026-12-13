"""Upgrade a populated installation, then read the same choices after restart."""

import argparse
import json
import os
import secrets
import tempfile
from pathlib import Path
from uuid import uuid4

from acceptance import BACKEND, MANAGE, ROOT, run, server
from identity import Session

PATH = "/account/appearance"


def exercise(folder, browser):
    examples = json.loads((ROOT / "wiki/fixtures/appearance.json").read_bytes())
    data = folder / "data"
    catalog = folder / "themes.json"
    shared = examples["catalog"].copy()
    del shared["configuration"]
    catalog.touch(mode=0o600)
    catalog.write_text(json.dumps(shared))
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(folder),
        "TMPDIR": str(folder),
        "GIT_PLATFORM_DATA": str(data),
        "GIT_PLATFORM_THEMES": str(catalog),
    }

    def manage(*args, **options):
        return run(*MANAGE, *args, cwd=BACKEND, env=env, **options)

    password = secrets.token_urlsafe()
    manage("migrate", "hosting", "0015", "--noinput")
    manage("create_user", "lab", "--password-stdin", stdin=password + "\n")
    manage("migrate", "--noinput")
    write = {
        "request_id": str(uuid4()),
        "version": "0",
        "settings": json.dumps(examples["saved"]["settings"]),
    }
    with server(env) as url:
        first, second = Session(url), Session(url)
        assert first.api("/themes") == examples["catalog"]
        first.login("lab", password)
        second.login("lab", password)
        assert first.api(PATH) == examples["initial"]
        assert first.api(PATH, write) == examples["ack"]
        assert second.api(PATH) == examples["saved"]
        second.api(
            PATH,
            dict(write, request_id=str(uuid4())),
            expected=409,
            error="appearance_changed",
        )
        expected = examples["saved"]
        if browser:
            run(
                "node",
                ROOT / "tests/browser_appearance.mjs",
                stdin=json.dumps({"url": url, "password": password}),
                env=os.environ,
                timeout=45,
            )
            settings = expected["settings"]
            expected = dict(
                expected, version=2, settings=dict(settings, light=settings["dark"])
            )
            assert second.api(PATH) == expected
    refused = manage("migrate", "hosting", "0015", "--noinput", denied=True)
    assert "Restore the offline backup to remove saved themes." in refused
    catalog.unlink()
    with server(env) as url:
        client = Session(url)
        assert client.api("/themes")["configuration"] == "invalid"
        client.login("lab", password)
        assert client.api(PATH, write) == examples["ack"]
        assert client.api(PATH) == expected
    print(
        "Appearance upgrade, two sessions, downgrade refusal and receipt replay passed."
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--browser", action="store_true")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="gp-appearance-") as temp:
        exercise(Path(temp), args.browser)
