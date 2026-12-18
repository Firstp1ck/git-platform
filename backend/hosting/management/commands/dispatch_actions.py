"""Bounded operator dispatch command for approved M2 Actions workflows (30s deadline, max 32 ops)."""

import json
import time
import uuid
from pathlib import Path

from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from hosting.access import Principal, digest
from hosting.actions import definitions, scheduler, validator
from hosting.errors import Problem
from hosting.models import Repository, Token
from hosting.publication import locked

MAX_OPERATIONS = 32
MAX_DEADLINE_SECONDS = 30.0


class Command(BaseCommand):
    help = "Dispatch an approved workflow_dispatch Actions policy (30s deadline, max 32 ops)."

    def add_arguments(self, parser):
        parser.add_argument("repo_id", type=int)
        parser.add_argument("policy_id", type=int)
        parser.add_argument("--actor", required=True, help="Username of the authorizing actor.")
        parser.add_argument(
            "--token-file",
            default="",
            help="Optional file containing a revocable bearer token for manual non-owner dispatch.",
        )
        parser.add_argument("--ref", default="main", help="Git ref or commit SHA to dispatch.")
        parser.add_argument("--inputs", default="{}", help="JSON object of typed dispatch inputs.")
        parser.add_argument("--count", type=int, default=1, help="Number of dispatches (1..32).")

    def handle(self, *args, **options):
        count = options["count"]
        if not 1 <= count <= MAX_OPERATIONS:
            raise CommandError(f"--count must be between 1 and {MAX_OPERATIONS}.")
        try:
            raw_inputs = json.loads(options["inputs"])
        except ValueError as err:
            raise CommandError(f"Invalid --inputs JSON: {err}") from None
        if not isinstance(raw_inputs, dict):
            raise CommandError("--inputs must decode to a JSON object.")

        repo = Repository.objects.filter(pk=options["repo_id"], ready=True).first()
        if repo is None:
            raise CommandError("Repository not found.")
        user = User.objects.filter(username=options["actor"], is_active=True).first()
        if user is None:
            raise CommandError("Actor not found or inactive.")

        token_file = options["token_file"]
        if token_file:
            raw_tok = Path(token_file).read_text(encoding="utf-8").strip()
            tok = Token.objects.filter(user=user, digest=digest(raw_tok)).first()
            if tok is None:
                raise CommandError("Token not found for actor.")
            actor = Principal(user, token=tok)
            trigger_kind = "manual"
        else:
            if user.pk != repo.owner_id:
                raise CommandError(
                    "Non-owner CLI dispatch requires --token-file to bind a revocable credential."
                )
            actor = Principal(user)
            trigger_kind = "automatic"

        deadline = time.monotonic() + MAX_DEADLINE_SECONDS
        dispatched = []
        try:
            with locked(repo) as work:
                policy = definitions.lookup(repo, options["policy_id"])
                validated = validator.validate_at_commit(work, options["ref"], policy.path)
                for _ in range(count):
                    if time.monotonic() >= deadline:
                        break
                    with transaction.atomic():
                        result = scheduler.dispatch(
                            repo,
                            actor,
                            options["policy_id"],
                            validated,
                            raw_inputs,
                            str(uuid.uuid4()),
                            trigger_kind=trigger_kind,
                        )
                    scheduler.advance_after_commit(result)
                    dispatched.append(result["id"])
        except Problem as err:
            raise CommandError(f"{err.code}: {err.detail}") from None

        self.stdout.write(json.dumps({"dispatched_run_ids": dispatched, "count": len(dispatched)}))
