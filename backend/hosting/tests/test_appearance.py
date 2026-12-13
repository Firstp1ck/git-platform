import json
import os
import tempfile
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from .base import BackendCase
from .test_accounts import TOKENS, bearer, browser, issuance, sign_in

FIXTURES = Path(__file__).resolve().parents[3] / "wiki/fixtures"
SAMPLE = json.loads((FIXTURES / "appearance.json").read_bytes())
CONTRACT = json.loads((FIXTURES / "appearance-contract.json").read_bytes())
ACCOUNT = "/api/v1/account/appearance"
CATALOG = "/api/v1/themes"


def change(settings, version=0):
    return dict(settings=json.dumps(settings), version=str(version), request_id=str(uuid4()))


class AppearanceTests(BackendCase):
    def setUp(self):
        super().setUp()
        self.file = Path(self.enterContext(tempfile.TemporaryDirectory())) / "themes.json"
        self.enterContext(patch.dict(os.environ, GIT_PLATFORM_THEMES=str(self.file)))
        self.file.touch(mode=0o600)
        self.catalog = deepcopy(SAMPLE["catalog"])
        del self.catalog["configuration"]
        self.file.write_text(json.dumps(self.catalog))
        self.saved = deepcopy(SAMPLE["saved"]["settings"])

    def test_save_replay_and_conflict_across_devices(self):
        first, second = sign_in(), sign_in()
        self.assertEqual(first.get(ACCOUNT).json(), SAMPLE["initial"])
        data = change(self.saved)
        self.assertEqual(self.post(first, ACCOUNT, **data).json(), SAMPLE["ack"])
        self.assertEqual(second.get(ACCOUNT).json(), SAMPLE["saved"])
        self.error(self.post(second, ACCOUNT, **change(self.saved)), 409, "appearance_changed")
        updated = dict(self.saved, light="builtin:forest")
        self.assertEqual(self.post(second, ACCOUNT, **change(updated, 1)).json(), {"version": 2})
        self.assertEqual(self.post(first, ACCOUNT, **data).json(), SAMPLE["ack"])
        self.assertEqual(
            first.get(ACCOUNT).json(), dict(SAMPLE["saved"], version=2, settings=updated)
        )
        data["settings"] = json.dumps(updated)
        self.error(self.post(first, ACCOUNT, **data), 409, "request_id_conflict")
        self.assertEqual(self.member.get(ACCOUNT).json(), dict(SAMPLE["initial"], user="alex"))
        self.assertEqual(browser().get(CATALOG).json(), SAMPLE["catalog"])

    def test_permissions(self):
        guest, owner = browser(), sign_in()
        token = self.post(owner, TOKENS, **issuance(repo_id=str(self.repo["id"]))).json()["token"]
        restricted = bearer(token)
        for client, status, code in [(guest, 401, "auth_required"), (restricted, 403, "forbidden")]:
            self.error(client.get(ACCOUNT), status, code)
            self.error(self.post(client, ACCOUNT, **change(self.saved)), status, code)
        owner.defaults["HTTP_X_CSRFTOKEN"] = "invalid"
        self.error(self.post(owner, ACCOUNT, **change(self.saved)), 403, "csrf_failed")
        self.assertEqual(self.owner.get(ACCOUNT).json(), SAMPLE["initial"])

    def test_removed_theme_does_not_prevent_unrelated_edits(self):
        settings = dict(self.saved, dark="shared:harbor")
        self.assertEqual(self.post(self.owner, ACCOUNT, **change(settings)).status_code, 200)
        self.file.unlink()
        settings["light"] = "builtin:contrast"
        self.assertEqual(self.post(self.owner, ACCOUNT, **change(settings, 1)).status_code, 200)
        self.assertEqual(self.owner.get(ACCOUNT).json()["settings"], settings)
        self.error(self.post(self.member, ACCOUNT, **change(settings)), 400, "invalid_input")
        self.assertEqual(self.client.get(CATALOG).json()["themes"], [])

    def test_file_validation_and_public_fallback(self):
        self.assertEqual(self.client.get(CATALOG).json(), SAMPLE["catalog"])
        self.file.chmod(0o644)
        self.assertEqual(self.client.get(CATALOG).json()["configuration"], "invalid")
        self.file.chmod(0o600)
        for value in (
            "{",
            "[]",
            json.dumps(dict(self.catalog, light="shared:harbor")),
            json.dumps(dict(self.catalog, extra="not public")),
            " " * 65537,
        ):
            self.file.write_text(value)
            self.assertEqual(
                self.client.get(CATALOG).json(),
                dict(
                    configuration="invalid", light="builtin:stock", dark="builtin:stock", themes=[]
                ),
            )
        del os.environ["GIT_PLATFORM_THEMES"]
        self.assertEqual(self.client.get(CATALOG).json()["configuration"], "absent")

    def test_reject_unsafe_or_inconsistent_documents(self):
        item = self.saved["themes"][0]
        for invalid in (
            dict(self.saved, other=[]),
            dict(self.saved, dark="builtin:unknown"),
            dict(self.saved, themes=[]),
            dict(self.saved, themes=[item, item]),
            dict(self.saved, dark="shared:missing"),
        ):
            self.error(self.post(self.owner, ACCOUNT, **change(invalid)), 400, "invalid_input")
        for edits in (
            {"css": "body {}"},
            {"version": True},
            {"appearance": "system"},
            {"canvas": "url(example)"},
            {"colors": {"background": "#ff0000"}},
            {"name": "a" * 65},
            {"variants": {"light": {"extra": "#101010"}}},
            {"colors": {"text": "#161c26"}},
            {"accent": "#ffffff\n"},
        ):
            palette = dict(item["palette"], **edits)
            settings = dict(self.saved, themes=[dict(item, palette=palette)])
            self.error(self.post(self.owner, ACCOUNT, **change(settings)), 400, "invalid_input")
        self.assertEqual(self.owner.get(ACCOUNT).json(), SAMPLE["initial"])

    def test_contract(self):
        from hosting import appearance

        self.assertEqual(set(CONTRACT["roles"]), appearance.ROLES)
        self.assertEqual({"builtin:" + key for key in CONTRACT["builtins"]}, appearance.BUILTINS)
        self.assertEqual(CONTRACT["limits"]["themes"], appearance.MAX_THEMES)
        self.assertEqual(CONTRACT["limits"]["paletteBytes"], appearance.MAX_PALETTE_BYTES)
        self.assertEqual(self.client.get(CATALOG).json(), SAMPLE["catalog"])
        self.error(
            self.post(
                self.owner,
                ACCOUNT,
                version="0",
                request_id=str(uuid4()),
                settings='{"light":"default","light":"builtin:stock","dark":"default","themes":[]}',
            ),
            400,
            "invalid_input",
        )

    def test_slot_coverage_after_variant_removal(self):
        selected = dict(self.saved, light=self.saved["dark"], dark="shared:harbor")
        self.assertEqual(self.post(self.owner, ACCOUNT, **change(selected)).json(), SAMPLE["ack"])
        self.catalog["themes"][0]["palette"]["appearance"] = "light"
        self.catalog["dark"] = "builtin:stock"
        self.file.write_text(json.dumps(self.catalog))
        self.assertEqual(self.client.get(CATALOG).json()["configuration"], "ready")
        self.error(self.post(self.member, ACCOUNT, **change(selected)), 400, "invalid_input")
        selected["themes"][0]["palette"].pop("variants")
        self.error(self.post(self.owner, ACCOUNT, **change(selected, 1)), 400, "invalid_input")
        selected["light"] = "builtin:paper"
        self.assertEqual(
            self.post(self.owner, ACCOUNT, **change(selected, 1)).json(), {"version": 2}
        )
        self.assertEqual(self.owner.get(ACCOUNT).json()["settings"], selected)

    def test_library_limit_and_unsafe_opposite_variant(self):
        item = self.saved["themes"][0]
        for _ in range(CONTRACT["limits"]["themes"] - 1):
            self.saved["themes"].append(dict(item, id="personal:" + str(uuid4())))
        self.assertEqual(self.post(self.owner, ACCOUNT, **change(self.saved)).json(), SAMPLE["ack"])
        excess = dict(item, id="personal:" + str(uuid4()))
        too_many = dict(self.saved, themes=[*self.saved["themes"], excess])
        self.error(self.post(self.owner, ACCOUNT, **change(too_many, 1)), 400, "invalid_input")
        item["palette"]["variants"]["light"]["focus"] = "#EEEEEE"
        self.error(self.post(self.owner, ACCOUNT, **change(self.saved, 1)), 400, "invalid_input")
        self.assertEqual(self.owner.get(ACCOUNT).json()["version"], 1)

    def test_catalog_is_public_only_for_the_configured_operator_file(self):
        for path in (self.root / "themes.json", self.file.with_name("alias.json")):
            if path.parent == self.root:
                path.touch(mode=0o600)
                path.write_bytes(self.file.read_bytes())
            else:
                path.symlink_to(self.file)
            with patch.dict(os.environ, GIT_PLATFORM_THEMES=str(path)):
                result = browser().get(CATALOG)
                self.assertEqual(result.json()["configuration"], "invalid")
                self.assertEqual(result.json()["themes"], [])
                self.assertNotIn(str(path).encode(), result.content)

    def test_explicit_surface_contrast_in_both_libraries(self):
        for colors in CONTRACT["invalidContrast"]:
            with self.subTest(colors=colors):
                self.saved["themes"][0]["palette"]["colors"] = colors
                self.error(
                    self.post(self.owner, ACCOUNT, **change(self.saved)), 400, "invalid_input"
                )
                self.catalog["themes"][0]["palette"]["colors"] = colors
                self.file.write_text(json.dumps(self.catalog))
                self.assertEqual(browser().get(CATALOG).json()["configuration"], "invalid")

    def test_catalog_directory_does_not_leak_descriptors(self):
        directory = self.file.parent
        with patch.dict(os.environ, GIT_PLATFORM_THEMES=str(directory)):
            for _ in range(3):
                self.assertEqual(browser().get(CATALOG).json()["configuration"], "invalid")
        self.assertFalse(any(fd.resolve() == directory for fd in Path("/proc/self/fd").iterdir()))
