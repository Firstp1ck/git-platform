"""Report on, rotate and publish the signing keys of deployment proofs (M7f3).

The same actions as `actions_oidc`, on the separate file `GIT_PLATFORM_ACTIONS_DEPLOYMENT_KEYS`.
`jwks` prints only the public JWK set, for the operator to distribute to receivers; nothing serves
it. `add KID` publishes a new key without activating it (unless it is the first), so receivers
can trust it before it signs; `activate KID` makes it sign; `remove KID` retires a key once its
last proof has expired (60 seconds). Destinations need no change during a rotation.

`status` and `jwks` refuse a file that shares a key with the OIDC key file, under any key ID, or
holds one key twice. Rotation stays available on distinct files to replace a shared key.
"""

import json

from django.core.management.base import CommandError

from hosting.actions import deployment_proof, oidc
from hosting.errors import Problem

from .actions_oidc import KeyRingCommand


class Command(KeyRingCommand):
    help = "Report (status), rotate (add, activate, remove) or publish (jwks) Actions deployment proof keys."

    setting = "ACTIONS_DEPLOYMENT_KEYS"
    other_setting = "ACTIONS_OIDC_KEYS"
    variable = "GIT_PLATFORM_ACTIONS_DEPLOYMENT_KEYS"
    label = deployment_proof.LABEL
    actions = ("status", "add", "activate", "remove", "jwks")

    def problem(self, detail):
        return deployment_proof.key_file_problem(detail)

    def load(self):
        try:
            return deployment_proof.load_keys()
        except deployment_proof.Unavailable as error:
            raise CommandError(error.detail) from None

    def check_file(self):
        # Only the file's own form: a rotation must be able to remove a key shared with the OIDC
        # file, which the full load refuses.
        try:
            oidc.load_ring(self.configured(), self.label, self.problem)
        except Problem as problem:
            raise CommandError(problem.detail) from None

    def handle(self, *args, **options):
        if options["action"] == "jwks":
            self.stdout.write(json.dumps(oidc.jwks(self.load())))
            return
        super().handle(*args, **options)
