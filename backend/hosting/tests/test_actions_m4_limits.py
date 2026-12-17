"""M4 item 27: file-command and log truncation, and local reads refused after cancellation.

Three separate limits bound what a step leaves behind. The expectations below restate each one
as a test-owned literal instead of importing the production constant, so a changed limit fails
here rather than moving the expectation with it:

- a file command (`GITHUB_OUTPUT`, `GITHUB_ENV`, ...) is read from the sandbox up to 64 KiB;
- the parser cuts one value at 64 KiB on a character boundary and appends `...[truncated]`;
- a step's stdout is kept up to 512 KiB, then `[step output truncated]` is appended;
- the control plane stores at most the pool's `log_bytes_max` per claim, then one
  `[log truncated: exceeded job log byte limit]` line.

The cancellation tests use the ordinary run cancel route and the supervisor heartbeat. Assertions
compare status codes, error codes and digests, so a failure prints no token, signed URL or fixture
bytes.
"""

import hashlib
import itertools
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from hosting import artifact_store
from hosting.actions import bundles
from hosting.actions import workers as actions_workers
from hosting.models import ActionAttempt, ActionGrant

from . import test_actions_m4_grant_lifetime as lifetime
from . import test_actions_m5 as m5
from .test_actions_m2 import IMAGE_DIGEST
from .test_actions_m4 import _make_pre_main_post_bundle
from .test_actions_m6_artifact_rpc import ZIP, ArtifactRpcHelpers, Running
from .test_landing import LandingCase
from .test_reviews import key

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from workers.actions import actions_runtime, executor  # noqa: E402
from workers.actions.confinement import IsolatedJobWorkspace  # noqa: E402

KIB = 1024
VALUE_LIMIT = 64 * KIB
FILE_LIMIT = 64 * KIB
STDOUT_LIMIT = 512 * KIB
VALUE_MARKER = "...[truncated]"
STDOUT_MARKER = "[step output truncated]"
LOG_MARKER = "[log truncated: exceeded job log byte limit]"
E_ACUTE = "é"  # two bytes in UTF-8
GRIN = "\U0001f600"  # four bytes in UTF-8
TOKEN = "ghs_m4_limits_job_token_4471"


def sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def digest_of(data):
    return hashlib.sha256(data).hexdigest()


# Parser.


class FileCommandParserTests(SimpleTestCase):
    """`parse_kv_file_bounded` on its own, as the composite and stdout paths reach it."""

    def parse(self, text):
        return actions_runtime.parse_kv_file_bounded(text)

    def test_values_at_the_limit_stay_whole(self):
        ascii_value = "a" * VALUE_LIMIT
        two_byte = E_ACUTE * (VALUE_LIMIT // 2)
        four_byte = GRIN * (VALUE_LIMIT // 4)
        text = f"plain={ascii_value}\ntwo<<EOF\n{two_byte}\nEOF\nfour={four_byte}\n"
        values, truncated = self.parse(text)
        self.assertEqual(truncated, [])
        self.assertEqual(sha(values["plain"]), sha(ascii_value))
        self.assertEqual(sha(values["two"]), sha(two_byte))
        self.assertEqual(sha(values["four"]), sha(four_byte))
        self.assertEqual([len(v.encode()) for v in values.values()], [VALUE_LIMIT] * 3)

    def test_one_byte_over_is_cut_at_the_limit_with_a_marker(self):
        values, truncated = self.parse("plain=" + "a" * (VALUE_LIMIT + 1) + "\n")
        self.assertEqual(truncated, ["plain"])
        self.assertEqual(values["plain"], "a" * VALUE_LIMIT + VALUE_MARKER)

    def test_a_character_crossing_the_limit_is_dropped_whole(self):
        # The last character starts one byte before the limit, so none of it fits.
        crossing_two = "a" * (VALUE_LIMIT - 1) + E_ACUTE
        crossing_four = "a" * (VALUE_LIMIT - 2) + GRIN
        values, truncated = self.parse(f"two={crossing_two}\nfour={crossing_four}\n")
        self.assertEqual(truncated, ["two", "four"])
        self.assertEqual(values["two"], "a" * (VALUE_LIMIT - 1) + VALUE_MARKER)
        self.assertEqual(values["four"], "a" * (VALUE_LIMIT - 2) + VALUE_MARKER)
        for value in values.values():
            self.assertNotIn("�", value)

    def test_an_over_limit_multiline_value_leaves_its_siblings_alone(self):
        lines = [f"l{n:05d}-{E_ACUTE}" for n in range(VALUE_LIMIT // 8)]
        body = "\n".join(lines)
        self.assertGreater(len(body.encode()), VALUE_LIMIT)
        text = (
            f"before=1\nbig<<GP_EOF\n{body}\nGP_EOF\nsmall<<X\nline one\n\n{E_ACUTE}\nX\nafter=2\n"
        )
        values, truncated = self.parse(text)
        self.assertEqual(truncated, ["big"])
        self.assertEqual(values["before"], "1")
        self.assertEqual(values["after"], "2")
        self.assertEqual(values["small"], f"line one\n\n{E_ACUTE}")
        expected = body.encode()[:VALUE_LIMIT].decode("utf-8", errors="ignore") + VALUE_MARKER
        self.assertEqual(sha(values["big"]), sha(expected))
        self.assertTrue(values["big"].endswith(VALUE_MARKER))
        self.assertEqual(values["big"].count("\n"), expected.count("\n"))


# The confined executor.


class _FakeClient:
    """Answers the control-plane calls `execute_claimed_job` makes and records what it is told."""

    def __init__(self):
        self.observed = []

    def request_permit(self, claim_id, **_kw):
        return {"permit_id": "permit-m4-limits", "grants": {"github_token": TOKEN}}

    def observe(self, claim_id, *, kind, payload, **_kw):
        self.observed.append((kind, payload))
        return {"ok": True}

    def heartbeat(self, claim_id, **_kw):
        return {}


# The sandbox has no Python, `yes` or `od`, so the scripts use bash, `head`, `tr`, `wc` and `sha256sum`.
FIT_STEP = (
    "{ printf 'fit<<EOF\\n'; head -c 65522 /dev/zero | tr '\\0' a; printf '\\nEOF\\n'; }"
    ' >> "$GITHUB_OUTPUT"\n'
)
# Repeats a character by binary doubling, so the count does not depend on the sandbox locale.
REPEAT = (
    "repeat() { s=; p=$1; n=$2; while [ $n -gt 0 ]; do "
    "[ $((n & 1)) = 1 ] && s=$s$p; p=$p$p; n=$((n >> 1)); done; }\n"
)
UTF8_FIT_STEP = (
    # 32761 two-byte characters fill the file exactly with the heredoc framing.
    REPEAT + "repeat é 32761\n"
    "{ printf 'utf<<EOF\\n'; printf '%s' \"$s\"; printf '\\nEOF\\n'; } >> \"$GITHUB_OUTPUT\"\n"
)
MULTI_STEP = (
    "{ echo first=a; printf 'lines<<GP_EOF\\nlíne one\\n  indented ü\\n\\nlast\\nGP_EOF\\n'; "
    'echo last=z; } >> "$GITHUB_OUTPUT"\n'
)
OVER_STEP = (
    REPEAT + "repeat é 32768\n"
    "{ echo first=a; printf 'big<<EOF\\n'; printf '%s' \"$s\"; printf '\\nEOF\\n'; echo after=z; }"
    ' >> "$GITHUB_OUTPUT"\n'
    "echo over-done\n"
)
LOUD_STEP = (
    'echo small=ok >> "$GITHUB_OUTPUT"\n'
    "head -c 600000 /dev/zero | tr '\\0' b\n"
    "echo\n"
    "echo loud-tail-line\n"
)
READ_STEP = (
    'for name in FIT UTF LINES BIG; do eval "v=\\$$name"; '
    "n=$(printf '%s' \"$v\" | wc -c); h=$(printf '%s' \"$v\" | sha256sum); "
    'echo "seen $name bytes=$((n)) sha=${h%% *}"; done\n'
    'echo "seen first=$FIRST last=$LAST after=[$AFTER] small=$SMALL"\n'
)

FIT_VALUE = "a" * (FILE_LIMIT - len("fit<<EOF\n") - len("\nEOF\n"))
UTF8_FIT_VALUE = E_ACUTE * ((FILE_LIMIT - len("utf<<EOF\n") - len("\nEOF\n")) // 2)
LINES_VALUE = f"l{chr(0xED)}ne one\n  indented {chr(0xFC)}\n\nlast"
# The file is cut at the read limit, 17 bytes of framing in. That lands inside a character.
OVER_RAW = (E_ACUTE * 32768).encode()[: FILE_LIMIT - len(b"first=a\nbig<<EOF\n")]
OVER_SEEN = OVER_RAW.decode("utf-8", errors="replace")


class ConfinedFileCommandTests(SimpleTestCase):
    """A live confined job: requires bwrap and a systemd user session, like the M2 confinement tests."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        steps = [
            {"ordinal": 1, "id": "fit", "name": "fit", "run": FIT_STEP},
            {"ordinal": 2, "id": "utf", "name": "utf", "run": UTF8_FIT_STEP},
            {"ordinal": 3, "id": "multi", "name": "multi", "run": MULTI_STEP},
            {"ordinal": 4, "id": "over", "name": "over", "run": OVER_STEP},
            {"ordinal": 5, "id": "loud", "name": "loud", "run": LOUD_STEP},
            {
                "ordinal": 6,
                "id": "read",
                "name": "read",
                "run": READ_STEP,
                "env": {
                    "FIT": "${{ steps.fit.outputs.fit }}",
                    "UTF": "${{ steps.utf.outputs.utf }}",
                    "LINES": "${{ steps.multi.outputs.lines }}",
                    "BIG": "${{ steps.over.outputs.big }}",
                    "FIRST": "${{ steps.over.outputs.first }}",
                    "LAST": "${{ steps.multi.outputs.last }}",
                    "AFTER": "${{ steps.over.outputs.after }}",
                    "SMALL": "${{ steps.loud.outputs.small }}",
                },
            },
        ]
        plan = {
            "limits": {
                "vcpus": 1,
                "memory_mib": 256,
                "pids_max": 64,
                "scratch_mib": 16,
                "egress_policy": "deny",
            },
            "env": {},
            "steps": steps,
            "job_outputs": {},
            "repository": "owner/repo",
            "job_id": "limits",
        }
        cls.client_double = _FakeClient()
        with tempfile.TemporaryDirectory() as scratch:
            os.chmod(scratch, 0o700)
            executor.execute_claimed_job(
                cls.client_double,
                claim_info={"claim_id": "claim-m4-limits-1", "job_digest": "d" * 64, "plan": plan},
                machine_id="machine-m4-limits",
                scope_id="scope-m4-limits-1",
                scratch_root=scratch,
                workspace_factory=IsolatedJobWorkspace,
            )
        cls.ends = {
            payload["ordinal"]: payload
            for kind, payload in cls.client_double.observed
            if kind == "step_end" and payload.get("phase") == "main"
        }

    def seen(self):
        log = self.ends[6]["log"]
        return {line.split()[1]: line for line in log.splitlines() if line.startswith("seen ")}

    def test_every_step_ran_and_succeeded(self):
        self.assertEqual(
            {n: e["exit_code"] for n, e in self.ends.items()}, dict.fromkeys(range(1, 7), 0)
        )

    def test_values_that_fill_the_file_exactly_reach_the_next_step_whole(self):
        seen = self.seen()
        self.assertEqual(seen["FIT"], f"seen FIT bytes={FILE_LIMIT - 14} sha={sha(FIT_VALUE)}")
        self.assertEqual(seen["UTF"], f"seen UTF bytes={FILE_LIMIT - 14} sha={sha(UTF8_FIT_VALUE)}")
        self.assertEqual(sha(self.ends[1]["outputs"]["fit"]), sha(FIT_VALUE))
        self.assertEqual(sha(self.ends[2]["outputs"]["utf"]), sha(UTF8_FIT_VALUE))

    def test_multiline_values_and_their_siblings_pass_unchanged(self):
        seen = self.seen()
        self.assertEqual(
            seen["LINES"], f"seen LINES bytes={len(LINES_VALUE.encode())} sha={sha(LINES_VALUE)}"
        )
        self.assertEqual(self.ends[3]["outputs"], {"first": "a", "lines": LINES_VALUE, "last": "z"})

    def test_an_over_limit_file_command_is_cut_by_the_file_read_limit_without_a_marker(self):
        """Observed at bc914f8 and reported for scoping: the 64 KiB command-file read stops before
        the parser's value limit can apply. The value loses its tail without `...[truncated]`,
        the character crossing the cut becomes U+FFFD, and the sibling written after it is lost.
        The value stays bounded and the sibling written before it survives."""
        seen = self.seen()
        self.assertEqual(
            seen["BIG"], f"seen BIG bytes={len(OVER_SEEN.encode())} sha={sha(OVER_SEEN)}"
        )
        self.assertEqual(seen["first=a"], "seen first=a last=z after=[] small=ok")
        big = self.ends[4]["outputs"]["big"]
        self.assertEqual(sha(big), sha(OVER_SEEN))
        self.assertTrue(big.endswith("�"))
        self.assertNotIn(VALUE_MARKER, big)
        self.assertLessEqual(len(big.encode()), FILE_LIMIT)
        self.assertEqual(sorted(self.ends[4]["outputs"]), ["big", "first"])
        # The output limit leaves the step's log alone.
        self.assertIn("over-done", self.ends[4]["log"])
        self.assertNotIn(STDOUT_MARKER, self.ends[4]["log"])

    def test_stdout_past_the_step_limit_is_cut_with_a_marker_and_leaves_outputs_alone(self):
        log = self.ends[5]["log"]
        self.assertEqual(log.count("b"), STDOUT_LIMIT)
        self.assertNotIn("loud-tail-line", log)
        self.assertTrue(log.rstrip("\n").endswith(STDOUT_MARKER))
        self.assertEqual(self.ends[5]["outputs"], {"small": "ok"})
        # The next step's own log is not affected by the earlier truncation.
        self.assertNotIn(STDOUT_MARKER, self.ends[6]["log"])
        self.assertIn("small=ok", self.ends[6]["log"])


# The control plane's job log limit.

LOGS_PATH = ".github/workflows/logs.yml"
LOGS = """name: Logs
on:
  workflow_dispatch:
jobs:
  noisy:
    runs-on: ubuntu-latest
    steps:
      - run: echo one
      - run: echo two
      - run: echo three
"""


class JobLogLimitTests(ArtifactRpcHelpers, m5.M5Helpers, LandingCase):
    LIMIT = 40

    def setUp(self):
        super().setUp()
        self.enterContext(override_settings(ACTIONS_ENABLED=True))
        commit = self.commit_files({LOGS_PATH: LOGS}, "add logs workflow")
        policy = self.approve(LOGS_PATH, commit)
        pool = actions_workers.enroll_pool(
            name="linux-default",
            labels=["ubuntu-latest"],
            eligible_repos=[self.repo_row.pk],
            image_digest=IMAGE_DIGEST,
            enabled=True,
            memory_mib=4096,
            scratch_mib=16384,
            log_bytes_max=self.LIMIT,
        )
        _sup, self.token = actions_workers.enroll_supervisor(pool, "sup-1", machine_id="m-durable")
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.dispatch(policy["id"], ref=commit)
        self.assertEqual(resp.status_code, 200, resp.content)
        self.running = Running(self, "m4-log-limit")

    def test_the_job_log_stops_at_the_pool_limit_with_one_marker(self):
        first = "a" * 30 + "\n"
        # Nine bytes remain: eight `b` and the first byte of a two-byte character.
        second = "b" * 8 + E_ACUTE + "-tail\n"
        third = "c-later\n"
        for ordinal, text in ((1, first), (2, second), (3, third)):
            self.running.observe("step_start", {"ordinal": ordinal, "phase": "main"})
            self.running.observe(
                "step_end", {"ordinal": ordinal, "phase": "main", "exit_code": 0, "log": text}
            )
        self.running.observe(
            "cleanup_proof",
            {"workspace_removed": True, "scope_stopped": True, "residual_processes": 0},
        )
        self.running.observe("complete", {})

        resp = self.owner.get(
            f"{self.actions_url}/runs/{self.running.job.attempt.run_id}/logs?job={self.running.job.pk}"
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        logs = resp.json()
        self.assertTrue(logs["truncated"])
        self.assertEqual(
            [(c["step_ordinal"], c["content"], c["truncated"]) for c in logs["chunks"]],
            [(1, first, False), (2, "b" * 8 + "\n" + LOG_MARKER + "\n", True)],
        )
        combined = "".join(c["content"] for c in logs["chunks"])
        self.assertEqual(combined.count(LOG_MARKER), 1)
        self.assertNotIn(E_ACUTE, combined)
        self.assertNotIn("c-later", combined)
        self.assertNotIn("�", combined)


# Reads refused after cancellation.

READER_PATH = ".github/workflows/reader.yml"
READER = """name: Reader
on:
  workflow_dispatch:
permissions:
  actions: read
  contents: read
jobs:
  fetch:
    runs-on: ubuntu-latest
    steps:
      - run: echo fetch
"""


class CancelledReadTests(ArtifactRpcHelpers, m5.M5Helpers, LandingCase):
    # Probes borrowed through the module so its tests are not collected a second time here.
    g = lifetime.GrantLifetimeTests
    claim = g.claim
    beat = g.beat
    listing = g.listing
    rest = g.rest
    bundle = g.bundle
    renew = g.renew
    signed = g.signed
    download = g.download
    assert_no_fixture_bytes = g.assert_no_fixture_bytes

    def setUp(self):
        super().setUp()
        self.enterContext(override_settings(ACTIONS_ENABLED=True))
        self.commit = self.commit_files({READER_PATH: READER}, "add reader")
        self.policy = self.approve(READER_PATH, self.commit)
        self.scopes = (f"m4-cancel-{n}" for n in itertools.count())
        self.beats = itertools.count(1)
        owner, name = self.repo_row.owner.username, self.repo_row.name
        self.api = f"/_actions/api/v3/repos/{owner}/{name}"
        self.graphql_query = (
            f'{{ repository(owner: "{owner}", name: "{name}") '
            "{ nameWithOwner defaultBranchRef { target { oid } } } }"
        )
        archive_bytes = _make_pre_main_post_bundle()
        self.bundle_digest = digest_of(archive_bytes)
        bundles.register_bundle(
            repository="lab/lifecycle",
            requested_ref=self.commit,
            resolved_commit=self.commit,
            archive_bytes=archive_bytes,
            reviewed_by=self.repo_row.owner,
        )
        pool = actions_workers.enroll_pool(
            name="linux-default",
            labels=["ubuntu-latest"],
            eligible_repos=[self.repo_row.pk],
            image_digest=IMAGE_DIGEST,
            enabled=True,
            memory_mib=4096,
            scratch_mib=16384,
            max_concurrent_jobs=4,
        )
        _sup, self.token = actions_workers.enroll_supervisor(pool, "sup-1", machine_id="m-durable")

    def start_job(self):
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.dispatch(self.policy["id"], ref=self.commit)
        self.assertEqual(resp.status_code, 200, resp.content)
        running = Running(self, next(self.scopes))
        self.upload(running, "dist")
        return running

    def cancel(self, running):
        resp = self.owner.post(
            f"{self.actions_url}/runs/{running.job.attempt.run_id}/cancel",
            json.dumps({"request_id": key()}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["status"], "cancelling")

    def graphql(self, running):
        resp = self.client.post(
            "/_actions/graphql",
            json.dumps({"query": self.graphql_query}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {running.github_token}",
        )
        if resp.status_code == 200:
            oid = resp.json()["data"]["repository"]["defaultBranchRef"]["target"]["oid"]
            self.assertEqual(oid, self.commit)
        else:
            self.assertNotIn(self.commit.encode(), resp.content)
            self.assertNotIn(b"nameWithOwner", resp.content)
        return resp.status_code

    def reads(self, running, download_url):
        """Every read a running job may make, as (status, ...) tuples that hold no credential."""
        return {
            "runtime": self.listing(running),
            "rest": self.rest(running),
            "graphql": self.graphql(running),
            "bundle": self.bundle(running.transfer_token),
            "download": self.download(download_url)[:2],
        }

    def allowed(self):
        return {"runtime": 200, "rest": 200, "graphql": 200, "bundle": 200, "download": (200, None)}

    def refused(self):
        return {
            "runtime": 401,
            "rest": 401,
            "graphql": 401,
            "bundle": 401,
            "download": (403, "AuthenticationFailed"),
        }

    def assert_rest_body_withheld(self, running):
        resp = self.client.get(self.api, HTTP_AUTHORIZATION=f"Bearer {running.github_token}")
        self.assertEqual(resp.status_code, 401)
        self.assertNotIn(self.repo_row.name.encode() + b'"', resp.content)
        self.assertNotIn(self.commit.encode(), resp.content)

    def test_reads_work_while_running_and_stop_after_the_run_is_cancelled(self):
        job = self.start_job()
        other = self.start_job()
        url, other_url = self.signed(job), self.signed(other)
        self.assertEqual(self.reads(job, url), self.allowed())
        self.assertEqual(self.download(url)[2], digest_of(ZIP))

        # Negative control: cancelling another run leaves this job's reads untouched.
        self.cancel(other)
        self.assertEqual(self.reads(job, url), self.allowed())
        self.assertEqual(self.reads(other, other_url), self.refused())

        self.cancel(job)
        self.assertTrue(self.beat(job)["cancel_requested"])
        self.assertEqual(self.reads(job, url), self.refused())
        self.assertEqual(self.renew(job.transfer_token)[0], 401)
        self.assert_rest_body_withheld(job)
        refused = self.blob("get", url)
        self.assert_no_fixture_bytes(refused.content)
        self.assertFalse(
            ActionGrant.objects.filter(claim=self.claim(job), revoked_at__isnull=True).exists()
        )

        # The supervisor finishes the cancelled job through its ordinary reports. Nothing reopens.
        job.observe(
            "cleanup_proof",
            {"workspace_removed": True, "scope_stopped": True, "residual_processes": 0},
        )
        job.observe("complete", {})
        attempt = ActionAttempt.objects.get(pk=job.job.attempt_id)
        self.assertEqual(attempt.status, "cancelled")
        self.assertEqual(self.reads(job, url), self.refused())

    def test_cancelling_during_a_signed_download_releases_no_bytes(self):
        job = self.start_job()
        other = self.start_job()
        url = self.signed(job)
        real_content = artifact_store.content

        def cancelling(target):
            def read(row):
                data = real_content(row)
                self.cancel(target)
                return data

            return read

        # Positive control: another run is cancelled while this download reads, and the bytes arrive.
        with patch.object(artifact_store, "content", side_effect=cancelling(other)):
            self.assertEqual(self.download(url), (200, None, digest_of(ZIP)))

        # The job's own run is cancelled after the bytes are read and before the response is built.
        with patch.object(artifact_store, "content", side_effect=cancelling(job)) as read:
            refused = self.blob("get", url)
        self.assertEqual(read.call_count, 1)
        self.assertEqual(
            (refused.status_code, refused.get("x-ms-error-code")), (403, "AuthenticationFailed")
        )
        self.assert_no_fixture_bytes(refused.content)
        self.assertNotEqual(digest_of(refused.content), digest_of(ZIP))
        job.job.refresh_from_db()
        self.assertTrue(job.job.cancel_requested)
        self.assertEqual(self.reads(job, url), self.refused())
