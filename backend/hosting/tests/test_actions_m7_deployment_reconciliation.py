"""M7f2 (item 39): reconciling deployment requests with the receiver's ledger, administrator
resolution after the attempt limit, and the member-visible request history."""

import hmac
import io
import json
import time
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management import CommandError
from django.db import transaction
from django.utils import timezone

from hosting import receiver
from hosting.actions import deployment_requests
from hosting.models import (
    ActionDeployment,
    ActionDeploymentAttempt,
    ActionDeploymentRequest,
    ActionDeploymentResolution,
    Audit,
)

from . import test_delivery as delivery_tests
from .test_actions_m7_deployment_requests import ReceiverCase
from .test_actions_m7_deployments import Job
from .test_actions_m7_environments import WORKFLOW
from .test_reviews import key

ACCEPTED = (200, b'{"state":"accepted"}')
REJECTED = (200, b'{"state": "rejected", "note": "ignored"}')
ABSENT = (404, None)
LOST = TimeoutError("private")


def reply(status, body=b"", **headers):
    lines = [f"HTTP/1.1 {status} X", *(f"{k.replace('_', '-')}: {v}" for k, v in headers.items())]
    return ("\r\n".join(lines) + "\r\n\r\n").encode() + body


class Stream:
    """A receiver connection that answers with fixed bytes."""

    def __init__(self, data):
        self.data = io.BytesIO(data)

    def settimeout(self, timeout):
        pass

    def recv(self, size):
        return self.data.read(size)


class ReconcileCase(ReceiverCase):
    def unresolved(self, *, artifact=False):
        """A deployment whose first send got no answer."""
        self.post_environment(receiver="builds")
        deployment = self.deploy(artifact=artifact)
        self.send(LOST)
        row = self.request_of(deployment)
        self.assertEqual((row.state, row.attempt_count), ("unresolved", 1))
        return row

    def exhaust(self, row):
        """Lose every answer until the attempt limit, with the ledger reporting 404 each time."""
        for number in range(row.attempt_count + 1, 5):
            self.send(LOST, query=[ABSENT])
            row.refresh_from_db()
            self.assertEqual(row.attempt_count, number)
        self.assertEqual(row.state, "unresolved")
        return row

    def resolve(self, deployment_id, client=None, *, request_id=None, **fields):
        body = {"state": "accepted", "comment": "Checked the receiver's own log.", "attempts": "4", **fields}
        return (client or self.owner).post(
            f"{self.actions_url}/deployments/{deployment_id}/resolve",
            json.dumps({"request_id": request_id or key(), **body}),
            content_type="application/json",
        )

    def deployment_view(self, deployment_id, client=None):
        resp = (client or self.member).get(f"{self.actions_url}/deployments/{deployment_id}")
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()


class ReconciliationTests(ReconcileCase):
    def test_another_sender_cannot_enter_during_a_ledger_query(self):
        row = self.unresolved()

        def query(target, delivery):
            self.assertEqual(delivery, row.deployment_id)
            with self.assertRaisesRegex(CommandError, "busy"):
                self.operate("deliver_deployments")
            return ACCEPTED

        send, _ = self.send(query=query)
        send.assert_not_called()
        self.assertEqual(self.queried.call_count, 1)
        row.refresh_from_db()
        self.assertEqual((row.state, row.attempts.get().checks), ("accepted", 1))

    def test_a_lost_answer_settles_from_the_ledger_with_one_effect(self):
        row = self.unresolved(artifact=True)
        send, output = self.send(query=[ACCEPTED])
        send.assert_not_called()
        self.assertIn("sent: 0, receiver checks: 1", output)
        self.assertEqual(self.queried.call_args.args[1], row.deployment_id)
        row.refresh_from_db()
        attempt = row.attempts.get()
        self.assertEqual(
            (row.state, attempt.outcome, attempt.checks, attempt.check_outcome, attempt.check_status),
            ("accepted", "timeout", 1, "accepted", 200),
        )
        self.assertEqual(row.resolved_at, attempt.checked_at)
        # Settled: no further query or send, and the environment is released.
        send, _ = self.send()
        send.assert_not_called()
        self.queried.assert_not_called()
        self.start()
        self.claim()

    def test_a_rejection_from_the_ledger_releases_the_environment(self):
        row = self.unresolved()
        self.send(query=[REJECTED])
        row.refresh_from_db()
        self.assertEqual((row.state, row.attempts.get().check_outcome), ("rejected", "rejected"))
        self.start()
        self.claim()

    def test_ambiguous_answers_keep_the_hold_without_a_resend(self):
        row = self.unresolved()
        answers = (
            ((500, None), "uncertain", 500),
            ((204, None), "uncertain", 204),
            ((302, None), "uncertain", 302),
            ((200, None), "invalid", 200),
            ((200, b"accepted"), "invalid", 200),
            ((200, b'{"state":"done"}'), "invalid", 200),
            ((200, b'{"state":"rejected","state":"accepted"}'), "invalid", 200),
            ((200, b'["accepted"]'), "invalid", 200),
            ((200, b"\xff"), "invalid", 200),
            ((200, b"[" * 1024), "invalid", 200),
            (LOST, "timeout", None),
            (ConnectionResetError("private"), "transport", None),
        )
        for checks, (answer, outcome, status) in enumerate(answers, start=1):
            with self.subTest(outcome=outcome, status=status):
                send, _ = self.send(query=[answer])
                send.assert_not_called()
                self.assertEqual(self.queried.call_count, 1)
                row.refresh_from_db()
                attempt = row.attempts.get()
                self.assertEqual(
                    (row.state, attempt.checks, attempt.check_outcome, attempt.check_status),
                    ("unresolved", checks, outcome, status),
                )
        self.start()
        self.nothing_claimable()

    def test_a_definitive_404_resends_the_same_body_under_the_same_id(self):
        row = self.unresolved(artifact=True)
        seen = []

        def accept(target, outgoing):
            seen.append((target.name, outgoing.delivery, outgoing.body))
            return 202

        send, output = self.send(accept, query=[ABSENT])
        self.assertIn("sent: 1, receiver checks: 1", output)
        self.assertEqual(seen, [("builds", row.deployment_id, row.body)])
        row.refresh_from_db()
        first, second = row.attempts.order_by("number")
        self.assertEqual((first.outcome, first.check_outcome, first.check_status), ("timeout", "absent", 404))
        self.assertEqual((second.number, second.outcome, second.checks), (2, "accepted", 0))
        self.assertEqual((row.state, row.attempt_count, row.resolved_at), ("accepted", 2, second.finished_at))

    def test_a_404_with_lapsed_authority_stops_instead_of_resending(self):
        row = self.unresolved()
        User.objects.filter(username="lab").update(is_active=False)
        send, _ = self.send(202, query=[ABSENT])
        send.assert_not_called()
        row.refresh_from_db()
        self.assertEqual((row.state, row.reason, row.attempt_count), ("stopped", "authority_revoked", 1))
        self.assertIsNotNone(row.resolved_at)
        User.objects.filter(username="lab").update(is_active=True)
        self.start()
        self.claim()

    def test_a_404_after_cancellation_stops_instead_of_resending(self):
        self.post_environment(receiver="builds")
        attempt = self.start()
        self.finish(self.claim())
        self.send(LOST)
        resp = self.owner.post(
            f"{self.actions_url}/runs/{attempt.run_id}/cancel",
            json.dumps({"request_id": key()}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        # A query alone takes no effect, so a cancelled run's request is still asked about.
        send, _ = self.send(202, query=[(503, None)])
        send.assert_not_called()
        self.assertEqual(ActionDeploymentRequest.objects.get().state, "unresolved")
        send, _ = self.send(202, query=[ABSENT])
        send.assert_not_called()
        row = ActionDeploymentRequest.objects.get()
        self.assertEqual((row.state, row.reason), ("stopped", "run_stopped"))

    def test_an_old_404_never_authorizes_a_later_resend(self):
        row = self.unresolved()
        # The command stopped after recording 404 (time ran out); the next run asks again first.
        self.assertEqual(deployment_requests.record_check(row, "absent", 404), 1)
        send, _ = self.send(202, query=[(503, None)])
        send.assert_not_called()
        row.refresh_from_db()
        self.assertEqual((row.attempt_count, row.attempts.get().check_outcome), (1, "uncertain"))
        self.assertIsNone(deployment_requests.admit(self.repo_row.pk, (), time.monotonic() + 60,
                                                    resend=(row.pk, 1, 1)))

    def test_an_interrupted_resend_is_unresolved_after_restart_and_asked_again(self):
        row = self.unresolved()
        with self.assertRaises(KeyboardInterrupt):
            self.send(KeyboardInterrupt(), query=[ABSENT])
        row.refresh_from_db()
        self.assertEqual((row.state, row.attempt_count), ("sending", 2))
        send, _ = self.send(202, query=[ACCEPTED])
        send.assert_not_called()
        row.refresh_from_db()
        last = row.attempts.get(number=2)
        self.assertEqual((row.state, last.outcome, last.check_outcome), ("accepted", "interrupted", "accepted"))

    def test_a_changed_destination_is_never_asked_and_keeps_the_hold(self):
        row = self.unresolved()
        self.configure(dict(self.target, generation=3), self.audit)
        send, output = self.send(202, query=[ACCEPTED])
        send.assert_not_called()
        self.queried.assert_not_called()
        self.assertIn("receiver checks: 0", output)
        row.refresh_from_db()
        self.assertEqual(row.state, "unresolved")
        self.config.write_text("{")
        with self.assertRaisesRegex(CommandError, "paused"):
            self.send(query=[ACCEPTED])
        self.queried.assert_not_called()

    def test_four_attempts_then_no_more_sends(self):
        row = self.exhaust(self.unresolved())
        self.assertEqual(
            list(row.attempts.order_by("number").values_list("number", "outcome", "check_outcome")),
            [(1, "timeout", "absent"), (2, "timeout", "absent"), (3, "timeout", "absent"), (4, "timeout", "")],
        )
        send, _ = self.send(202, query=[ABSENT])
        send.assert_not_called()
        row.refresh_from_db()
        self.assertEqual((row.state, row.attempt_count, row.attempts.get(number=4).check_outcome),
                         ("unresolved", 4, "absent"))
        self.start()
        self.nothing_claimable()
        # The ledger can still settle it after the last attempt.
        self.send(query=[ACCEPTED])
        row.refresh_from_db()
        self.assertEqual(row.state, "accepted")

    def test_a_check_after_an_administrator_resolved_is_discarded(self):
        row = self.exhaust(self.unresolved())
        self.assertEqual(self.resolve(row.deployment_id).status_code, 200)
        self.assertIsNone(deployment_requests.record_check(row, "rejected", 200))
        row.refresh_from_db()
        self.assertEqual((row.state, row.attempts.get(number=4).checks), ("accepted", 0))


class IndependentEnvironmentTests(ReconcileCase):
    workflow = WORKFLOW.replace(
        "  after:\n",
        "  stage:\n    needs: build\n    environment: staging\n    runs-on: ubuntu-latest\n"
        "    steps:\n      - run: echo stage\n  after:\n",
    )

    def test_two_older_requests_cannot_take_both_turns_in_a_batch(self):
        self.post_environment(receiver="builds")
        self.post_environment(name="staging", receiver="audit")
        runs = []
        for _ in range(2):
            self.start()
            jobs = [Job(self, next(self.scopes)) for _ in range(2)]
            runs.append({job.job.job_id: job for job in jobs})
        self.finish(runs[0]["deploy"])
        self.finish(runs[1]["deploy"])
        self.finish(runs[0]["stage"])

        send, _ = self.send(202, 202, limit=2)
        self.assertEqual([call.args[0].name for call in send.call_args_list], ["builds", "audit"])
        waiting = ActionDeploymentRequest.objects.get(state="pending")
        self.assertEqual(waiting.deployment.job_id, runs[1]["deploy"].job.pk)
        self.send(202)
        waiting.refresh_from_db()
        self.assertEqual(waiting.state, "accepted")

    def test_an_unresolved_environment_neither_holds_nor_starves_another(self):
        self.post_environment(receiver="builds")
        self.post_environment(name="staging", receiver="audit")
        attempt = self.start()
        jobs = {}
        for _ in range(2):
            job = Job(self, next(self.scopes))
            jobs[job.job.job_id] = job
        self.finish(jobs["deploy"])
        self.finish(jobs["stage"])
        production = self.request_of(ActionDeployment.objects.get(job=self.job(attempt)))
        staging = self.request_of(ActionDeployment.objects.get(job=self.job(attempt, "stage")))
        send, _ = self.send(LOST, limit=1)
        self.assertEqual(send.call_args.args[1].delivery, production.deployment_id)

        # Production was served last, so staging goes first; production is still asked once.
        order = []
        with (
            patch.object(receiver, "send", side_effect=lambda t, o: order.append(("send", t.name)) or 202),
            patch.object(receiver, "query", side_effect=lambda t, d: order.append(("query", t.name)) or (503, None)),
        ):
            self.operate("deliver_deployments")
        self.assertEqual(order, [("send", "audit"), ("query", "builds")])
        staging.refresh_from_db()
        production.refresh_from_db()
        self.assertEqual((staging.state, production.state), ("accepted", "unresolved"))

        _, output = self.send(query=[(503, None)], limit=1)
        self.assertIn("receiver checks: 1", output)
        self.assertEqual(ActionDeploymentAttempt.objects.get(request=production).checks, 2)


class ResolutionTests(ReconcileCase):
    def test_an_administrator_settles_an_exhausted_request_once_with_an_audit(self):
        row = self.exhaust(self.unresolved())
        before = self.deployment_view(row.deployment_id)["request"]
        self.assertTrue(before["resolvable"])
        request_id = key()
        resp = self.resolve(row.deployment_id, request_id=request_id, state="rejected")
        self.assertEqual(resp.status_code, 200, resp.content)
        body = resp.json()
        self.assertEqual(body["request"]["state"], "rejected")
        self.assertEqual(
            body["request"]["resolution"],
            {
                "state": "rejected",
                "comment": "Checked the receiver's own log.",
                "actor": "lab",
                "created_at": body["request"]["resolved_at"],
            },
        )
        self.assertEqual(body["statuses"][-1]["state"], "failure")
        self.assertEqual(body["state"], "failure")
        self.assertEqual(
            Audit.objects.filter(action="Resolve Actions deployment request").values_list("subject", flat=True).get(),
            f"{row.deployment_id} rejected",
        )
        # A retry with the same request ID replays; a new decision is refused.
        replay = self.resolve(row.deployment_id, request_id=request_id, state="rejected")
        self.assertEqual(replay.json(), body)
        self.error(self.resolve(row.deployment_id, request_id=request_id, state="accepted"), 409, "request_id_conflict")
        self.error(self.resolve(row.deployment_id), 409, "actions_deployment_not_resolvable")
        self.assertEqual(ActionDeploymentResolution.objects.count(), 1)
        self.start()
        self.claim()

    def test_resolution_needs_an_administrator_the_limit_and_valid_fields(self):
        row = self.unresolved()
        self.assertFalse(self.deployment_view(row.deployment_id)["request"]["resolvable"])
        self.error(self.resolve(row.deployment_id), 409, "actions_deployment_not_resolvable")
        self.exhaust(row)
        self.assertEqual(self.resolve(row.deployment_id, self.member).status_code, 403)
        for fields in ({"state": "stopped"}, {"comment": " "}, {"comment": "x" * 1001}, {"attempts": "3"},
                       {"comment": "a\x00b"}):
            with self.subTest(fields=fields):
                self.error(self.resolve(row.deployment_id, **fields), 400, "invalid_input")
        self.error(self.resolve(999999), 404, "not_found")
        row.refresh_from_db()
        self.assertEqual(row.state, "unresolved")
        self.assertFalse(Audit.objects.filter(action="Resolve Actions deployment request").exists())

    def test_a_request_the_ledger_settled_is_no_longer_resolvable(self):
        row = self.exhaust(self.unresolved())
        self.send(query=[ACCEPTED])
        self.error(self.resolve(row.deployment_id, state="rejected"), 409, "actions_deployment_not_resolvable")
        row.refresh_from_db()
        self.assertEqual(row.state, "accepted")

    def test_a_deployment_without_a_receiver_is_not_resolvable(self):
        self.post_environment()
        deployment = self.deploy()
        self.error(self.resolve(deployment.pk), 409, "actions_deployment_not_resolvable")
        self.assertIsNone(self.deployment_view(deployment.pk)["request"])


class HistoryTests(ReconcileCase):
    def test_only_an_accepted_replacement_retires_the_previous_deployment(self):
        self.post_environment(receiver="builds")
        original = self.deploy()
        self.send(202)
        rejected = self.deploy()
        self.assertEqual(self.deployment_view(original.pk)["state"], "success")
        self.send(403)
        self.assertEqual(self.deployment_view(original.pk)["state"], "success")
        replacement = self.deploy()
        self.send(LOST)
        self.assertEqual(self.deployment_view(original.pk)["state"], "success")
        self.send(query=[ACCEPTED])
        previous = self.deployment_view(original.pk)
        self.assertEqual(previous["state"], "inactive")
        self.assertEqual(previous["statuses"][-1]["description"], f"Replaced by deployment {replacement.pk}.")
        self.assertEqual(
            previous["statuses"][-1]["created_at"], self.deployment_view(replacement.pk)["request"]["resolved_at"]
        )
        self.assertEqual(self.deployment_view(rejected.pk)["state"], "failure")

    def test_overlapping_jobs_stay_pending_until_the_receiver_answers_in_order(self):
        self.post_environment(receiver="builds")
        self.start()
        slow = self.claim()
        self.start()
        fast = self.claim()
        self.finish(fast)
        self.finish(slow)
        first = ActionDeployment.objects.get(job=fast.job)
        second = ActionDeployment.objects.get(job=slow.job)
        self.assertEqual(self.deployment_view(first.pk)["state"], "pending")
        self.send(202)
        self.assertEqual(self.deployment_view(first.pk)["state"], "success")
        self.assertEqual(self.deployment_view(second.pk)["state"], "pending")
        self.send(202)
        self.assertEqual(self.deployment_view(first.pk)["state"], "inactive")
        self.assertEqual(self.deployment_view(second.pk)["state"], "success")

    def test_members_see_attempts_and_outcomes_without_destination_internals(self):
        row = self.unresolved(artifact=True)
        self.send(202, query=[ABSENT])
        body = self.deployment_view(row.deployment_id)
        request = body["request"]
        self.assertEqual(
            {k: request[k] for k in ("receiver", "state", "reason", "attempt_count", "attempt_limit", "resolvable")},
            {"receiver": "builds", "state": "accepted", "reason": "", "attempt_count": 2, "attempt_limit": 4,
             "resolvable": False},
        )
        self.assertEqual(
            [(a["number"], a["outcome"], a["http_status"], a["check_outcome"], a["check_status"], a["checks"])
             for a in request["attempts"]],
            [(1, "timeout", None, "absent", 404, 1), (2, "accepted", 202, None, None, 0)],
        )
        self.assertEqual(
            [(s["state"], s["source"]) for s in body["statuses"]],
            [("queued", "server"), ("in_progress", "server"), ("success", "server"),
             ("pending", "receiver"), ("success", "receiver")],
        )
        self.assertEqual(body["statuses"][-1]["created_at"], request["resolved_at"])
        times = [s["created_at"] for s in body["statuses"]]
        self.assertEqual(times, sorted(times))
        wire = json.dumps(body)
        for secret in (self.target["key"], self.target["host"], self.target["address"], self.target["path"]):
            self.assertNotIn(secret, wire)
        listed = self.member.get(f"{self.actions_url}/deployments").json()["items"]
        self.assertEqual([(d["id"], d["receiver_state"], d["state"]) for d in listed],
                         [(row.deployment_id, "accepted", "success")])

    def test_an_open_request_reads_as_pending(self):
        row = self.unresolved()
        body = self.deployment_view(row.deployment_id)
        self.assertEqual((body["state"], body["request"]["state"]), ("pending", "unresolved"))
        self.assertEqual(body["statuses"][-1]["description"], "Waiting for the receiver to confirm the deployment.")

    def test_a_stopped_request_reads_as_an_error(self):
        row = self.unresolved()
        User.objects.filter(username="lab").update(is_active=False)
        self.send(query=[ABSENT])
        User.objects.filter(username="lab").update(is_active=True)
        body = self.deployment_view(row.deployment_id)
        self.assertEqual(body["state"], "error")
        self.assertEqual(body["statuses"][-1]["description"],
                         "The receiver request was not sent again: authority_revoked.")
        self.assertEqual(self.member.get(f"{self.actions_url}/deployments").status_code, 200)


class TransportTests(ReconcileCase):
    disposable_receiver = delivery_tests.DeliveryTests.disposable_receiver

    def test_one_local_receiver_recovers_a_lost_post_reply_without_a_second_effect(self):
        self.post_environment(receiver="builds")
        deployment = self.deploy(artifact=True)
        pool, receive, client, _names = self.disposable_receiver()
        self.enterContext(patch.object(receiver, "trust", return_value=client))
        posted = pool.submit(receive, None)
        self.operate("deliver_deployments")
        method, headers, body = posted.result(timeout=4)
        self.assertEqual(method, "POST /deployments HTTP/1.1")
        delivery = headers["X-GP-Delivery"]
        self.assertEqual(int(delivery), deployment.pk)
        self.assertEqual(json.loads(body)["deployment_id"], deployment.pk)
        self.assertEqual(self.request_of(deployment).state, "unresolved")
        ledger = {delivery: {"state": "accepted"}}
        answer = json.dumps(ledger[delivery]).encode()
        checked = pool.submit(receive, reply(200, answer, Content_Length=len(answer)))
        self.operate("deliver_deployments")
        method, headers, body = checked.result(timeout=4)
        self.assertEqual((method, headers["X-GP-Delivery"], body), (f"GET /deployments/{delivery} HTTP/1.1", delivery, b""))
        request = self.request_of(deployment)
        self.assertEqual((request.state, request.attempt_count, request.attempts.get().checks), ("accepted", 1, 1))

    def test_a_signed_ledger_query_reaches_the_pinned_receiver(self):
        row = self.unresolved()
        pool, receive, client, names = self.disposable_receiver()
        self.enterContext(patch.object(receiver, "trust", return_value=client))
        answer = b'{"state":"accepted"}'
        future = pool.submit(receive, reply(200, answer, Content_Length=len(answer)))
        now = int(time.time())
        with patch.object(receiver.time, "time", return_value=now), patch.object(receiver, "send") as send:
            output = self.operate("deliver_deployments")
        send.assert_not_called()
        self.assertIn("receiver checks: 1", output)
        start, headers, body = future.result(timeout=4)
        self.assertEqual(start, f"GET /deployments/{row.deployment_id} HTTP/1.1")
        self.assertEqual((names, body, headers["Content-Length"]), (["builds.example.org"], b"", "0"))
        self.assertNotIn("Content-Type", headers)
        self.assertEqual(headers["X-GP-Delivery"], str(row.deployment_id))
        signed = f"{now}.{row.deployment_id}.".encode()
        signature = hmac.new(bytes.fromhex(self.target["key"]), signed, "sha256").hexdigest()
        self.assertTrue(hmac.compare_digest(headers["X-GP-Signature"], "sha256=" + signature))
        row.refresh_from_db()
        self.assertEqual(row.state, "accepted")

    def test_a_truncated_ledger_answer_stays_unresolved(self):
        row = self.unresolved()
        pool, receive, client, _names = self.disposable_receiver()
        self.enterContext(patch.object(receiver, "trust", return_value=client))
        future = pool.submit(receive, reply(200, b'{"state"', Content_Length=20))
        self.operate("deliver_deployments")
        future.result(timeout=4)
        row.refresh_from_db()
        self.assertEqual((row.state, row.attempts.get().check_outcome), ("unresolved", "transport"))

    def test_only_a_small_declared_body_is_read(self):
        deadline = time.monotonic() + 1
        for data, expected in (
            (reply(200, b"{}", Content_Length=2), (200, b"{}")),
            (reply(100) + reply(200, b"{}", Content_Length=2), (200, b"{}")),
            (reply(200, b"{}"), (200, None)),
            (reply(200, b"2\r\n{}\r\n0\r\n\r\n", Transfer_Encoding="chunked"), (200, None)),
            (reply(200, b"{}", Content_Length="2", content_length="2"), (200, None)),
            (reply(200, b"x" * 1025, Content_Length=1025), (200, None)),
            (reply(200, b"{}", Content_Length="+2"), (200, None)),
            (reply(200, b"{}xx", Content_Length=2), (200, None)),
            (reply(404, b"x" * 5000, Content_Length=5000), (404, None)),
        ):
            with self.subTest(data=data[:60]):
                self.assertEqual(receiver.query_response(Stream(data), deadline), expected)
        for data in (reply(200, b"{", Content_Length=2), b"HTTP/1.1 200 OK\r\n", reply(101)):
            with self.subTest(data=data[:60]), self.assertRaises(OSError):
                receiver.query_response(Stream(data), deadline)
        # The POST transport still reads only the status.
        self.assertEqual(receiver.response(Stream(reply(204, b"ignored")), deadline), 204)


class LedgerGuardTests(ReconcileCase):
    """The new transitions at the real database boundary."""

    def test_a_resend_needs_a_404_on_the_last_attempt(self):
        row = self.unresolved()
        now = timezone.now()
        self.refused(
            "action_deployment_attempt_insert",
            lambda: ActionDeploymentAttempt.objects.create(request=row, number=2, started_at=now),
        )
        deployment_requests.record_check(row, "uncertain", 503)
        self.refused(
            "action_deployment_attempt_insert",
            lambda: ActionDeploymentAttempt.objects.create(request=row, number=2, started_at=now),
        )
        self.refused(
            "action_deployment_request_update",
            lambda: ActionDeploymentRequest.objects.filter(pk=row.pk).update(
                state="stopped", reason="manual", resolved_at=now
            ),
        )
        deployment_requests.record_check(row, "absent", 404)
        self.refused(
            "action_deployment_attempt_insert",
            lambda: ActionDeploymentAttempt.objects.create(request=row, number=3, started_at=now),
        )
        with transaction.atomic():
            ActionDeploymentAttempt.objects.create(request=row, number=2, started_at=now)
            row.refresh_from_db()
            self.assertEqual((row.state, row.attempt_count), ("sending", 2))
            transaction.set_rollback(True)

    def test_checks_follow_the_status_rules_and_only_the_last_attempt(self):
        row = self.unresolved()
        attempt = row.attempts.get()
        now = timezone.now()
        for outcome, status in (
            ("accepted", 201),
            ("absent", 200),
            ("invalid", 404),
            ("uncertain", 200),
            ("uncertain", 404),
            ("timeout", 504),
            ("maybe", None),
            ("", None),
        ):
            with self.subTest(outcome=outcome, status=status):
                self.refused(
                    "action_deployment_attempt_update",
                    lambda o=outcome, s=status: ActionDeploymentAttempt.objects.filter(pk=attempt.pk).update(
                        checks=1, checked_at=now, check_outcome=o, check_status=s
                    ),
                )
        for changes in (
            {"checks": 2, "checked_at": now, "check_outcome": "absent", "check_status": 404},
            {"checks": 1, "checked_at": None, "check_outcome": "absent", "check_status": 404},
            {"checks": 1, "checked_at": now, "check_outcome": "absent", "check_status": 404, "outcome": "accepted",
             "http_status": 200},
        ):
            with self.subTest(changes=changes):
                self.refused(
                    "action_deployment_attempt_update",
                    lambda c=changes: ActionDeploymentAttempt.objects.filter(pk=attempt.pk).update(**c),
                )
        # A request can only be settled by a matching check or resolution.
        self.refused(
            "action_deployment_request_update",
            lambda: ActionDeploymentRequest.objects.filter(pk=row.pk).update(state="accepted", resolved_at=now),
        )
        self.assertEqual(deployment_requests.record_check(row, "accepted", 200), 1)
        row.refresh_from_db()
        self.assertEqual(row.state, "accepted")
        self.refused(
            "action_deployment_attempt_update",
            lambda: ActionDeploymentAttempt.objects.filter(pk=attempt.pk).update(
                checks=2, checked_at=timezone.now(), check_outcome="rejected", check_status=200
            ),
        )

    def test_a_resolution_needs_the_exhausted_unresolved_request_and_is_kept(self):
        row = self.unresolved()
        user = User.objects.get(username="lab")

        def create(**changes):
            fields = dict(request=row, state="accepted", comment="checked", actor=user, created_at=timezone.now())
            return ActionDeploymentResolution.objects.create(**{**fields, **changes})

        self.refused("action_deployment_resolution_insert", create)
        self.exhaust(row)
        for changes in ({"state": "stopped"}, {"comment": ""}, {"comment": "x" * 1001}):
            with self.subTest(changes=changes):
                self.refused("action_deployment_resolution_insert", lambda c=changes: create(**c))
        user.is_active = False
        user.save(update_fields=["is_active"])
        self.refused("action_deployment_resolution_insert", create)
        user.is_active = True
        user.save(update_fields=["is_active"])
        resolution = create()
        row.refresh_from_db()
        self.assertEqual((row.state, row.resolved_at), ("accepted", resolution.created_at))
        self.refused("action_deployment_resolution_insert", create)
        self.refused(
            "action_deployment_resolution_keep",
            lambda: ActionDeploymentResolution.objects.filter(pk=resolution.pk).update(state="rejected"),
        )
        self.refused(
            "action_deployment_resolution_delete",
            lambda: ActionDeploymentResolution.objects.filter(pk=resolution.pk).delete(),
        )


class CheckMeaningTests(ReconcileCase):
    def test_check_of(self):
        for status, body, outcome in (
            (200, b'{"state":"accepted"}', "accepted"),
            (200, b'{"state":"rejected","x":1}', "rejected"),
            (200, b'{"state":"ACCEPTED"}', "invalid"),
            (200, b'{"state":["accepted"]}', "invalid"),
            (200, None, "invalid"),
            (404, b'{"state":"accepted"}', "absent"),
            (410, None, "uncertain"),
            (500, None, "uncertain"),
        ):
            with self.subTest(status=status, body=body):
                self.assertEqual(deployment_requests.check_of(status, body), outcome)
