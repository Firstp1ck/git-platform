"""M4 item 27: file-command and log truncation, and local reads refused after cancellation.

Separate limits bound what a step leaves behind. The expectations below restate each one as a
test-owned literal instead of importing the production constant, so a changed limit fails here
rather than moving the expectation with it:

- `GITHUB_OUTPUT` is read whole up to 128 KiB; a larger file fails the step and leaves no outputs;
- its parsed outputs must encode to at most 385 KiB of JSON in the step observation, or they are
  discarded the same way, so they cannot crowd the 512 KiB log out of the 1 MiB request;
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
from workers.actions.client import SupervisorClient  # noqa: E402
from workers.actions.confinement import IsolatedJobWorkspace  # noqa: E402

KIB = 1024
VALUE_LIMIT = 64 * KIB
OUTPUT_FILE_LIMIT = 128 * KIB
OUTPUT_JSON_LIMIT = 384 * KIB + KIB
TRANSPORT_LIMIT = 1024 * KIB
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


class EncodedOutputBudgetTests(SimpleTestCase):
    """`executor.bounded_file_outputs`: the encoded size of a step's file outputs in its observation."""

    def test_supported_utf8_filling_the_file_fits_beside_a_full_log(self):
        value = E_ACUTE * ((OUTPUT_FILE_LIMIT - 2 * len("uX<<EOF\n\nEOF\n")) // 4)
        text = f"u1<<EOF\n{value}\nEOF\nu2<<EOF\n{value}\nEOF\n"
        self.assertLessEqual(len(text.encode()), OUTPUT_FILE_LIMIT)
        outputs, overflowed = executor.bounded_file_outputs(text)
        self.assertFalse(overflowed)
        self.assertEqual(outputs, {"u1": value, "u2": value})
        body = json.dumps(
            {
                "sequence": 1,
                "message_id": "m" * 64,
                "kind": "step_end",
                "job_digest": "d" * 64,
                "machine_id": "machine",
                "scope_id": "scope",
                "payload": {
                    "ordinal": 1,
                    "outputs": outputs,
                    "log": "l" * (STDOUT_LIMIT - 1) + "\n" + STDOUT_MARKER + "\n",
                },
            },
            separators=(",", ":"),
        )
        self.assertLess(len(body.encode()), TRANSPORT_LIMIT)

    def send_observation(self, outputs, log, *, expected_outputs=None):
        client = SupervisorClient("https://example.invalid", "test")
        payload = {"ordinal": 1, "outputs": outputs, "log": log, "exit_code": 0}
        with patch.object(client.opener, "open") as send:
            send.return_value.__enter__.return_value.read.return_value = b"{}"
            client.observe(
                "claim",
                sequence=1,
                message_id="test",
                kind="step_end",
                job_digest="d" * 64,
                machine_id="machine",
                scope_id="scope",
                payload=payload,
            )
        body = send.call_args.args[0].data
        self.assertLessEqual(len(body), TRANSPORT_LIMIT)
        self.assertEqual(payload["log"], log)
        decoded = json.loads(body)["payload"]
        self.assertEqual(
            decoded["outputs"], outputs if expected_outputs is None else expected_outputs
        )
        self.assertEqual(decoded["exit_code"], 0)
        return decoded["log"]

    def test_utf8_log_and_file_outputs_fit_together_on_the_wire(self):
        value = E_ACUTE * 30000
        outputs, overflowed = executor.bounded_file_outputs(f"a={value}\nb={value}\n")
        self.assertFalse(overflowed)
        log = E_ACUTE * (128 * KIB)
        self.assertEqual(self.send_observation(outputs, log), log)

    def test_escaped_log_is_shortened_only_when_the_complete_message_needs_it(self):
        outputs = {"a": "v" * VALUE_LIMIT, "b": "w" * (VALUE_LIMIT - 10)}
        outputs["_annotations"] = [{"message": "x" * 4096}]
        log = '"' * (490 * KIB) + GRIN
        self.assertEqual(self.send_observation({}, log), log)
        sent = self.send_observation(outputs, log)
        self.assertTrue(sent.endswith(STDOUT_MARKER + "\n"))
        self.assertTrue(sent.startswith('"' * (440 * KIB)))
        self.assertLess(len(sent), len(log))

    def test_oversized_annotations_leave_a_diagnostic_and_preserve_file_outputs(self):
        values = {"a": "v" * VALUE_LIMIT, "b": "w" * (VALUE_LIMIT - 10)}
        outputs = {**values, "_annotations": [{"message": "x" * 96}] * 8500}
        sent = self.send_observation(outputs, "log", expected_outputs=values)
        self.assertEqual(sent, "log\n[step annotations omitted: observation size limit]\n")
        self.assertIn("_annotations", outputs)

    def test_a_file_the_earlier_64_kib_read_admitted_stays_within_the_budget(self):
        # Six encoded bytes per raw byte is the worst case, here with a control-character key.
        text = "\x01=" + "\x01" * (64 * KIB - 2)
        outputs, overflowed = executor.bounded_file_outputs(text)
        self.assertFalse(overflowed)
        self.assertEqual(len(outputs["\x01"]), 64 * KIB - 2)

    def test_outputs_past_the_budget_are_discarded_whole(self):
        # Each control byte encodes as six; ASCII padding brings the JSON to the exact limit.
        room = OUTPUT_JSON_LIMIT - len('{"c1":"","c2":""}')
        controls, pad = divmod(room, 6)
        first = chr(1) * (controls // 2)
        second = chr(1) * (controls - controls // 2) + "a" * pad
        at_limit = {"c1": first, "c2": second}
        self.assertEqual(len(json.dumps(at_limit, separators=(",", ":"))), OUTPUT_JSON_LIMIT)
        self.assertEqual(
            executor.bounded_file_outputs(f"c1={first}\nc2={second}\n"), (at_limit, False)
        )
        over = f"c1={first}\nc2={second}a\n"
        self.assertEqual(executor.bounded_file_outputs(over), ({}, True))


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
# Repeats a character by binary doubling, so the count does not depend on the sandbox locale.
REPEAT = (
    "repeat() { s=; p=$1; n=$2; while [ $n -gt 0 ]; do "
    "[ $((n & 1)) = 1 ] && s=$s$p; p=$p$p; n=$((n >> 1)); done; }\n"
)


def fill(char, count):
    """A shell snippet that writes `count` copies of the one-byte `char`."""
    return f"head -c {count} /dev/zero | tr '\\0' '{char}'"


def report_file_bytes():
    return 'echo "file-bytes=$(wc -c < "$GITHUB_OUTPUT")"\n'


EXACT_STEP = (
    "{ echo first=a; printf 'fit<<EOF\\n'; " + fill("a", VALUE_LIMIT) + "; printf '\\nEOF\\n'; "
    'echo after=z; } >> "$GITHUB_OUTPUT"\n'
)
UTF8_EXACT_STEP = (
    REPEAT + f"repeat é {VALUE_LIMIT // 2}\n"
    "{ printf 'utf<<EOF\\n'; printf '%s' \"$s\"; printf '\\nEOF\\n'; echo tail=y; }"
    ' >> "$GITHUB_OUTPUT"\n'
)
MULTI_STEP = (
    "{ echo first=a; printf 'lines<<GP_EOF\\nlíne one\\n  indented ü\\n\\nlast\\nGP_EOF\\n'; "
    'echo last=z; } >> "$GITHUB_OUTPUT"\n'
)
# One byte over the value limit; the last two-byte character starts one byte before it.
OVER_STEP = (
    REPEAT + f"repeat é {VALUE_LIMIT // 2}\n"
    "{ echo first=a; printf 'big<<EOF\\na'; printf '%s' \"$s\"; printf '\\nEOF\\n'; echo after=z; }"
    ' >> "$GITHUB_OUTPUT"\n'
    "echo over-done\n"
)
# Two bytes over; the last four-byte character starts two bytes before the limit.
OVER4_STEP = (
    REPEAT + f"repeat {GRIN} {VALUE_LIMIT // 4}\n"
    "{ printf 'big4=ab%s\\n' \"$s\"; echo after4=w; }"
    ' >> "$GITHUB_OUTPUT"\n'
)
# Two heredoc keys whose framing (`eX<<EOF\n` and `\nEOF\n`) is 13 bytes each.
EDGE_FRAMING = 2 * len("ea<<EOF\n\nEOF\n")
EDGE_B = OUTPUT_FILE_LIMIT - EDGE_FRAMING - VALUE_LIMIT


def edge_step(prefix, b_count, tail=""):
    return (
        "{ printf '" + prefix + "a<<EOF\\n'; " + fill("a", VALUE_LIMIT) + "; "
        "printf '\\nEOF\\n"
        + prefix
        + "b<<EOF\\n'; "
        + fill("b", b_count)
        + "; printf '\\nEOF\\n'; }"
        ' >> "$GITHUB_OUTPUT"\n' + report_file_bytes() + tail
    )


EDGE_STEP = edge_step("e", EDGE_B)
BEYOND_STEP = edge_step("x", EDGE_B + 1, "echo beyond-done\n")
BEYOND_FAILING_STEP = edge_step("f", EDGE_B + 1, "exit 7\n")
# Within the file budget, but each control byte encodes as six (`\u0001`) in the observation.
ESCAPED_STEP = (
    "{ printf 'c1='; "
    + fill("\\1", 60000)
    + "; printf '\\nc2='; "
    + fill("\\1", 60000)
    + "; echo; }"
    ' >> "$GITHUB_OUTPUT"\n' + report_file_bytes()
)
LOUD_STEP = (
    'echo small=ok >> "$GITHUB_OUTPUT"\n'
    "head -c 600000 /dev/zero | tr '\\0' b\n"
    "echo\n"
    "echo loud-tail-line\n"
)
SEEN_NAMES = ("FIT", "UTF", "LINES", "BIG", "BIG4", "EA", "EB", "XA", "XB", "FA", "C1")
READ_STEP = (
    f'for name in {" ".join(SEEN_NAMES)}; do eval "v=\\$$name"; '
    "n=$(printf '%s' \"$v\" | wc -c); h=$(printf '%s' \"$v\" | sha256sum); "
    "e=$(printf '%s' \"$v\" | tail -c 14 | tr '\\n' '|'); "
    'echo "seen $name bytes=$((n)) sha=${h%% *} end=[$e]"; done\n'
    'echo "seen first=$FIRST after=$AFTER tail=$TAIL last=$LAST over-after=$OAFTER'
    ' after4=$AFTER4 small=$SMALL"\n'
)

EXACT_VALUE = "a" * VALUE_LIMIT
UTF8_EXACT_VALUE = E_ACUTE * (VALUE_LIMIT // 2)
LINES_VALUE = f"l{chr(0xED)}ne one\n  indented {chr(0xFC)}\n\nlast"
OVER_VALUE = "a" + E_ACUTE * (VALUE_LIMIT // 2 - 1) + VALUE_MARKER
OVER4_VALUE = "ab" + GRIN * (VALUE_LIMIT // 4 - 1) + VALUE_MARKER
EDGE_A = "a" * VALUE_LIMIT
EDGE_B_VALUE = "b" * EDGE_B
FILE_OVERFLOW = (
    f"[GITHUB_OUTPUT exceeded {OUTPUT_FILE_LIMIT} bytes; this step's file outputs were discarded]"
)
ENCODED_OVERFLOW = (
    f"[GITHUB_OUTPUT outputs exceeded {OUTPUT_JSON_LIMIT} encoded bytes;"
    " this step's file outputs were discarded]"
)


def seen_line(name, value):
    data = value.encode()
    end = data[-14:].replace(b"\n", b"|").decode("utf-8", errors="replace")
    return f"seen {name} bytes={len(data)} sha={digest_of(data)} end=[{end}]"


class ConfinedFileCommandTests(SimpleTestCase):
    """A live confined job: requires bwrap and a systemd user session, like the M2 confinement tests."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        steps = [
            {"ordinal": 1, "id": "exact", "name": "exact", "run": EXACT_STEP},
            {"ordinal": 2, "id": "utf", "name": "utf", "run": UTF8_EXACT_STEP},
            {"ordinal": 3, "id": "multi", "name": "multi", "run": MULTI_STEP},
            {"ordinal": 4, "id": "over", "name": "over", "run": OVER_STEP},
            {"ordinal": 5, "id": "over4", "name": "over4", "run": OVER4_STEP},
            {"ordinal": 6, "id": "edge", "name": "edge", "run": EDGE_STEP},
            {
                "ordinal": 7,
                "id": "beyond",
                "name": "beyond",
                "run": BEYOND_STEP,
                "continue_on_error": True,
            },
            {
                "ordinal": 8,
                "id": "failing",
                "name": "failing",
                "run": BEYOND_FAILING_STEP,
                "continue_on_error": True,
            },
            {
                "ordinal": 9,
                "id": "escaped",
                "name": "escaped",
                "run": ESCAPED_STEP,
                "continue_on_error": True,
            },
            {"ordinal": 10, "id": "loud", "name": "loud", "run": LOUD_STEP},
            {
                "ordinal": 11,
                "id": "read",
                "name": "read",
                "run": READ_STEP,
                "env": {
                    "FIT": "${{ steps.exact.outputs.fit }}",
                    "FIRST": "${{ steps.exact.outputs.first }}",
                    "AFTER": "${{ steps.exact.outputs.after }}",
                    "UTF": "${{ steps.utf.outputs.utf }}",
                    "TAIL": "${{ steps.utf.outputs.tail }}",
                    "LINES": "${{ steps.multi.outputs.lines }}",
                    "LAST": "${{ steps.multi.outputs.last }}",
                    "BIG": "${{ steps.over.outputs.big }}",
                    "OAFTER": "${{ steps.over.outputs.after }}",
                    "BIG4": "${{ steps.over4.outputs.big4 }}",
                    "AFTER4": "${{ steps.over4.outputs.after4 }}",
                    "EA": "${{ steps.edge.outputs.ea }}",
                    "EB": "${{ steps.edge.outputs.eb }}",
                    "XA": "${{ steps.beyond.outputs.xa }}",
                    "XB": "${{ steps.beyond.outputs.xb }}",
                    "FA": "${{ steps.failing.outputs.fa }}",
                    "C1": "${{ steps.escaped.outputs.c1 }}",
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
        log = self.ends[11]["log"]
        return {line.split()[1]: line for line in log.splitlines() if line.startswith("seen ")}

    def test_every_step_ran_and_only_the_overflowing_ones_failed(self):
        self.assertEqual(
            {n: e["exit_code"] for n, e in self.ends.items()},
            {**dict.fromkeys(range(1, 12), 0), 7: 1, 8: 7, 9: 1},
        )
        for n in (7, 8, 9):
            self.assertIs(self.ends[n]["cancelled"], False)
            self.assertIs(self.ends[n]["continue_on_error"], True)

    def test_an_exact_limit_value_and_its_siblings_reach_the_next_step_whole(self):
        seen = self.seen()
        self.assertEqual(seen["FIT"], seen_line("FIT", EXACT_VALUE))
        self.assertEqual(seen["UTF"], seen_line("UTF", UTF8_EXACT_VALUE))
        self.assertIn("first=a after=z tail=y ", seen["first=a"])
        self.assertEqual(self.ends[1]["outputs"], {"first": "a", "fit": EXACT_VALUE, "after": "z"})
        self.assertEqual(self.ends[2]["outputs"], {"utf": UTF8_EXACT_VALUE, "tail": "y"})
        self.assertNotIn(FILE_OVERFLOW, self.ends[1]["log"])

    def test_multiline_values_and_their_siblings_pass_unchanged(self):
        seen = self.seen()
        self.assertEqual(seen["LINES"], seen_line("LINES", LINES_VALUE))
        self.assertIn(" last=z ", seen["first=a"])
        self.assertEqual(self.ends[3]["outputs"], {"first": "a", "lines": LINES_VALUE, "last": "z"})

    def test_an_over_limit_value_is_cut_on_a_character_with_a_marker_and_keeps_later_keys(self):
        seen = self.seen()
        self.assertEqual(seen["BIG"], seen_line("BIG", OVER_VALUE))
        self.assertEqual(seen["BIG4"], seen_line("BIG4", OVER4_VALUE))
        self.assertTrue(seen["BIG"].endswith(f"end=[{VALUE_MARKER}]"))
        self.assertIn(" over-after=z after4=w ", seen["first=a"])
        self.assertEqual(self.ends[4]["outputs"], {"first": "a", "big": OVER_VALUE, "after": "z"})
        self.assertEqual(self.ends[5]["outputs"], {"big4": OVER4_VALUE, "after4": "w"})
        for n in (4, 5):
            for value in self.ends[n]["outputs"].values():
                self.assertNotIn("�", value)
        # The output limit leaves the step's log alone.
        self.assertIn("over-done", self.ends[4]["log"])
        self.assertNotIn(STDOUT_MARKER, self.ends[4]["log"])

    def test_a_file_at_the_whole_file_limit_is_kept(self):
        self.assertIn(f"file-bytes={OUTPUT_FILE_LIMIT}\n", self.ends[6]["log"])
        self.assertEqual(self.ends[6]["outputs"], {"ea": EDGE_A, "eb": EDGE_B_VALUE})
        seen = self.seen()
        self.assertEqual(seen["EA"], seen_line("EA", EDGE_A))
        self.assertEqual(seen["EB"], seen_line("EB", EDGE_B_VALUE))
        self.assertNotIn(FILE_OVERFLOW, self.ends[6]["log"])

    def test_a_file_one_byte_over_fails_the_step_and_leaves_no_outputs(self):
        log = self.ends[7]["log"]
        self.assertIn(f"file-bytes={OUTPUT_FILE_LIMIT + 1}\n", log)
        self.assertIn("beyond-done", log)
        self.assertEqual(log.count(FILE_OVERFLOW), 1)
        self.assertEqual(self.ends[7]["outputs"], {})
        self.assertNotIn("aaaa", log)
        seen = self.seen()
        self.assertEqual(seen["XA"], seen_line("XA", ""))
        self.assertEqual(seen["XB"], seen_line("XB", ""))

    def test_an_overflow_keeps_an_earlier_nonzero_exit(self):
        self.assertEqual(self.ends[8]["exit_code"], 7)
        self.assertEqual(self.ends[8]["outputs"], {})
        self.assertEqual(self.ends[8]["log"].count(FILE_OVERFLOW), 1)
        self.assertEqual(self.seen()["FA"], seen_line("FA", ""))

    def test_outputs_past_the_encoded_budget_fail_the_step_and_leave_no_outputs(self):
        log = self.ends[9]["log"]
        self.assertIn("file-bytes=120008\n", log)
        self.assertNotIn(FILE_OVERFLOW, log)
        self.assertEqual(log.count(ENCODED_OVERFLOW), 1)
        self.assertEqual(self.ends[9]["outputs"], {})
        self.assertEqual(self.seen()["C1"], seen_line("C1", ""))

    def test_stdout_past_the_step_limit_is_cut_with_a_marker_and_leaves_outputs_alone(self):
        log = self.ends[10]["log"]
        self.assertEqual(log.count("b"), STDOUT_LIMIT)
        self.assertNotIn("loud-tail-line", log)
        self.assertTrue(log.rstrip("\n").endswith(STDOUT_MARKER))
        self.assertEqual(self.ends[10]["outputs"], {"small": "ok"})
        # The next step's own log is not affected by the earlier truncation.
        self.assertNotIn(STDOUT_MARKER, self.ends[11]["log"])
        self.assertIn("small=ok", self.ends[11]["log"])

    def test_every_observation_fits_the_transport_body_limit(self):
        for kind, payload in self.client_double.observed:
            body = json.dumps({"payload": payload, "envelope": "x" * 512}, separators=(",", ":"))
            self.assertLess(len(body.encode()), TRANSPORT_LIMIT, kind)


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
