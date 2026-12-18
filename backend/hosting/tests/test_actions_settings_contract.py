"""Compare shared Actions settings examples with Django responses and gp."""

import json
import os
import secrets
from argparse import Namespace
from unittest import TestCase

from .test_actions_cli_contract import ROOT, cli_validator
from .test_actions_m7_deployment_requests import ReceiverCase
from .test_actions_m7_secrets import SecretCase
from .test_reviews import key

EXAMPLES = json.loads((ROOT / "wiki/fixtures/actions-settings.json").read_text())


def secret_args(verb, environment=None, version=0):
    return Namespace(
        action=f"actions_secret_{verb}",
        name="deploy",
        environment=environment,
        version=str(version),
    )


def environment_args(verb, version=0):
    return Namespace(action=f"actions_environment_{verb}", name="production", version=str(version))


class SettingsContractTests(ReceiverCase, SecretCase):
    def check_response(self, response, args, expected):
        self.assertEqual(response.status_code, 200)
        data = response.json()
        validate = cli_validator().validate
        self.assertTrue(validate(args, data), args.action)
        self.assertTrue(validate(args, expected), args.action)
        if "items" in expected:
            self.assertEqual(len(data["items"]), len(expected["items"]))
            rows = zip(data["items"], expected["items"], strict=True)
        else:
            rows = [(data, expected)]
        for actual, example in rows:
            for field in ("created_at", "updated_at"):
                if field in example:
                    actual[field] = example[field]
        self.assertEqual(data, expected)

    def test_environment_rules_and_secret_metadata(self):
        self.write_keys("temporary", {"temporary": os.urandom(32)})
        self.check_response(
            self.post_environment(), environment_args("set"), {"name": "production", "version": 1}
        )
        self.check_response(
            self.put("deploy", secrets.token_hex(24), 0), secret_args("set"), EXAMPLES["secret_set"]
        )
        self.check_response(
            self.put_env("deploy", secrets.token_hex(24), 1),
            secret_args("set", "production", 1),
            EXAMPLES["environment_secret_set"],
        )

        # Replacing the rules advances the environment but leaves both secret rows unchanged.
        self.check_response(
            self.post_environment(
                version=3,
                reviewers="lab,alex",
                wait_timer="17",
                branch_policy="selected",
                patterns="tag:v*\nbranch:main",
                receiver="builds",
            ),
            environment_args("set", 3),
            EXAMPLES["environment_set"],
        )
        url = f"{self.actions_url}/environments"
        rules = EXAMPLES["environment_show"]
        self.check_response(self.member.get(url), environment_args("list"), {"items": [rules]})
        self.check_response(self.member.get(f"{url}/production"), environment_args("show"), rules)
        self.check_response(
            self.member.get(self.secrets_url), secret_args("list"), EXAMPLES["secret_list"]
        )
        self.check_response(
            self.member.get(self.env_url()),
            secret_args("list", "production"),
            EXAMPLES["environment_secret_list"],
        )
        self.check_response(
            # Repository deletion consumes revision 5 without changing the environment.
            self.remove("deploy", 2),
            secret_args("delete", version=2),
            EXAMPLES["secret_deleted"],
        )
        self.check_response(
            self.remove_env("deploy", 4),
            secret_args("delete", "production", 4),
            EXAMPLES["environment_secret_deleted"],
        )
        self.check_response(
            self.owner.post(
                f"{url}/production/delete",
                {"request_id": key(), "version": "6"},
                content_type="application/json",
            ),
            environment_args("delete", 6),
            EXAMPLES["environment_deleted"],
        )


class SettingsValidationTests(TestCase):
    def test_gp_rejects_mismatched_settings(self):
        validate = cli_validator().validate
        rules = EXAMPLES["environment_show"].copy()
        del rules["receiver"]
        self.assertFalse(validate(environment_args("show"), rules))
        self.assertFalse(validate(environment_args("set", 4), EXAMPLES["environment_set"]))
        scoped = EXAMPLES["environment_secret_list"]
        self.assertFalse(validate(secret_args("list"), scoped))
        self.assertFalse(validate(secret_args("list", "other"), scoped))
        self.assertFalse(validate(secret_args("list", "production"), dict(scoped, version=2)))
        self.assertFalse(
            validate(secret_args("delete", "production", 6), EXAMPLES["environment_secret_deleted"])
        )
        for prefix, environment in (("", None), ("environment_", "production")):
            with self.subTest(environment=environment):
                listing = EXAMPLES[prefix + "secret_list"]
                row = listing["items"][0]
                missing = row.copy()
                del missing["updated_by"]
                for invalid in (missing, dict(row, value=None), dict(row, version=0)):
                    self.assertFalse(
                        validate(secret_args("list", environment), dict(listing, items=[invalid]))
                    )
                receipt = EXAMPLES[prefix + "secret_set"]
                self.assertFalse(
                    validate(
                        secret_args("set", environment, 1 if environment else 0),
                        dict(receipt, name="OTHER"),
                    )
                )
