"""Report on and rotate the signing keys of Actions job identity tokens.

`status` lists key IDs, the active key and RFC 7638 thumbprints, never key material. `add KID`
generates a 3072-bit RSA key; it becomes active only when it is the first key, so verifiers can
fetch it from JWKS before it signs anything. `activate KID` makes a published key sign new
tokens. `remove KID` drops a key that no longer signs, which invalidates its tokens once
verifiers refresh JWKS; wait until its last token has expired (5 minutes) before removing it.
Changes hold a lock file beside the key file, so concurrent commands apply one after another.
"""

import json
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from hosting.actions import keyfile, oidc
from hosting.errors import Problem


class KeyRingCommand(BaseCommand):
    """Report on and rotate one operator signing key file. Subclasses name the file's setting,
    environment variable and label, and how the server loads it."""

    setting = "ACTIONS_OIDC_KEYS"
    other_setting = "ACTIONS_DEPLOYMENT_KEYS"
    variable = "GIT_PLATFORM_ACTIONS_OIDC_KEYS"
    label = "OIDC key file"
    actions = ("status", "add", "activate", "remove")

    def problem(self, detail):
        return oidc.key_file_problem(detail)

    def load(self):
        """The keys after every check the server applies; CommandError otherwise."""
        try:
            return oidc.load_keys()
        except Problem as problem:
            raise CommandError(problem.detail) from None

    def check_file(self):
        """The checks a change needs before it rewrites the file."""
        self.load()

    def configured(self):
        return getattr(settings, self.setting)

    def require_separate_file(self, path):
        other = getattr(settings, self.other_setting)
        if not other:
            return
        try:
            # Resolve parent aliases before first creation. Existing files can also be hard links.
            shared = path.resolve() == Path(other).resolve()
            if not shared:
                try:
                    shared = path.samefile(other)
                except FileNotFoundError:
                    return
        except (OSError, RuntimeError, ValueError):
            raise CommandError("Could not confirm that OIDC and deployment keys use separate files.") from None
        if shared:
            raise CommandError("Configure separate files for OIDC and deployment keys before rotation.")

    def add_arguments(self, parser):
        parser.add_argument("action", choices=self.actions)
        parser.add_argument("kid", nargs="?", help="Key ID: 1 to 32 of a-z, 0-9 and -.")

    def handle(self, *args, **options):
        action, kid = options["action"], options["kid"]
        if action == "status":
            keys = self.load()
            summary = {
                "active": keys.active,
                "keys": [{"kid": k, "thumbprint": oidc.thumbprint(keys.keys[k])} for k in sorted(keys.keys)],
            }
            self.stdout.write(json.dumps(summary))
            return
        if not kid or not keyfile.KEY_ID.match(kid):
            raise CommandError("Give a key ID of 1 to 32 of a-z, 0-9 and -.")
        if not self.configured():
            raise CommandError(f"Set {self.variable} to the key file path first.")
        try:
            path = keyfile.checked_path(self.configured(), self.label, self.problem)
        except Problem as problem:
            raise CommandError(problem.detail) from None
        self.require_separate_file(path)
        try:
            with keyfile.locked(path):
                result = self._change(path, action, kid)
        except TimeoutError:
            raise CommandError(
                f"Another {self.command_name} command held the key file lock for {keyfile.LOCK_SECONDS:g} "
                "seconds; try again once it has finished."
            ) from None
        except keyfile.WriteError as error:
            hint = (
                "The new file may already be in place; run status before retrying."
                if error.visible
                else "The key file is unchanged."
            )
            raise CommandError(f"Could not {error.operation} for the key file. {hint}") from None
        except OSError:
            raise CommandError("Could not open the key file's lock beside it; check its directory.") from None
        self.stdout.write(json.dumps(result))

    def _change(self, path, action, kid):
        """One read-modify-write under the lock, so concurrent commands cannot undo each other."""
        if action == "add" and not path.exists() and not path.is_symlink():
            keyfile.write(path, kid, {kid: oidc.new_key_pem()})
            return {"added": kid, "active": kid}
        active, entries = self._entries()
        if action == "add":
            if kid in entries:
                raise CommandError(f"Key {kid} already exists.")
            if len(entries) >= oidc.MAX_KEYS:
                raise CommandError(f"The key file holds at most {oidc.MAX_KEYS} keys; remove one first.")
            entries[kid] = oidc.new_key_pem()
        elif kid not in entries:
            raise CommandError(f"Key {kid} is not in the key file.")
        elif action == "activate":
            active = kid
        elif kid == active:
            raise CommandError("The active key cannot be removed; activate another key first.")
        else:
            del entries[kid]
        keyfile.write(path, active, entries)
        return {action if action != "add" else "added": kid, "active": active}

    def _entries(self):
        """The current file's PEM entries, after the same checks the server applies."""
        self.check_file()
        try:
            return keyfile.read(self.configured(), self.label, self.problem, max_keys=oidc.MAX_KEYS)
        except Problem as problem:
            raise CommandError(problem.detail) from None

    @property
    def command_name(self):
        return self.__module__.rsplit(".", 1)[-1]


class Command(KeyRingCommand):
    help = "Report (status) or rotate (add, activate, remove) Actions OIDC signing keys."
