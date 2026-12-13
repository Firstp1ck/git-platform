import os
import subprocess
import time
import unittest
from unittest.mock import patch

from django.core.management.base import CommandError

from hosting import runner, sandbox

from .test_automation import AutomationCase, step


@unittest.skipUnless(os.environ.get("GIT_PLATFORM_RUNNER") == "1", "requires operator sandbox")
class RunnerLimitTests(AutomationCase):
    def test_registration_never_replaces_an_unverified_empty_directory(self):
        run = self.dispatch(self.publish(steps=[step("print('never')")]))
        update = runner.update
        existing = {}

        def collide(row, **changes):
            update(row, **changes)
            if "workspace" in changes:
                path = runner.workspace(row)
                path.mkdir(mode=0o700)
                existing[path] = path.stat().st_ino

        with patch.object(runner, "update", collide), self.assertRaises(CommandError):
            self.process()
        self.assertEqual(self.data(run)["status"], "recovery_required")
        with self.assertRaises(CommandError):
            self.operate("reconcile_automation")
        ((path, inode),) = existing.items()
        self.assertEqual(path.stat().st_ino, inode)
        path.rmdir()
        self.operate("reconcile_automation")
        self.assertEqual(self.data(run)["reason"], "interrupted")

    def test_exec_failure_and_actual_exit_74(self):
        start = sandbox.start

        def missing_interpreter(row, workspace, command):
            # Supply a deterministic broken shebang inside the real sandbox, independent
            # of which executables the host has installed under /usr/bin.
            script = workspace / "broken"
            script.write_text("#!/no/such/interpreter\n")
            script.chmod(0o700)
            return start(row, workspace, command | {"argv": ["/src/broken"]})

        pk = self.publish(steps=[step("print('ran');raise SystemExit(74)")])
        broken = self.dispatch(pk)
        with patch.object(sandbox, "start", missing_interpreter):
            self.process()
        result = self.data(broken)
        self.assertEqual(result["reason"], "isolation")
        self.assertIsNone(result["steps"][0]["exit_code"])
        self.assertFalse(any(chunk["text"] for chunk in self.log(broken)["chunks"]))

        real = self.dispatch(pk)
        self.process()
        result = self.data(real)
        self.assertEqual(result["reason"], "exit")
        self.assertEqual(result["steps"][0]["exit_code"], 74)
        self.assertEqual(self.log(real)["chunks"][0]["text"], "ran\n")

    def test_child_holding_stdout_cannot_delay_next_step(self):
        command = "import os,time; time.sleep(8) if os.fork() == 0 else print('done')"
        run = self.dispatch(self.publish(steps=[step(command, seconds=2), step("pass", "two")]))
        self.process()
        self.assertEqual(self.data(run)["status"], "success")
        self.assertEqual(self.log(run)["chunks"][0]["text"], "done\n")

    def test_signal_is_not_an_exit_code(self):
        command = "import signal; signal.signal(signal.SIGPIPE, signal.SIG_DFL); signal.raise_signal(signal.SIGPIPE)"
        run = self.dispatch(self.publish(steps=[step(command)]))
        self.process()
        result = self.data(run)
        self.assertEqual(result["reason"], "exit")
        self.assertIsNone(result["steps"][0]["exit_code"])

    def test_cancellation_before_pending_launch_skips_step(self):
        run = self.dispatch(self.publish(steps=[step("print('never')")]))
        location = sandbox.location

        def cancel(*args):
            result = location(*args)
            self.write(f"{self.runs}/{run}/cancel")
            return result

        with patch.object(sandbox, "location", cancel):
            self.process()
        result = self.data(run)
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(result["steps"][0]["status"], "skipped")
        self.assertFalse(self.log(run)["chunks"])

    def test_cancellation_while_waiting_for_permit_skips_step(self):
        run = self.dispatch(self.publish(steps=[step("print('never')")]))
        invocation = sandbox.invocation

        def cancel(*args):
            identity = invocation(*args)
            self.write(f"{self.runs}/{run}/cancel")
            return identity

        with patch.object(sandbox, "invocation", cancel):
            self.process()
        result = self.data(run)
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(result["steps"][0]["status"], "skipped")
        self.assertFalse(self.log(run)["chunks"])

    def test_cancellation_preserves_overflow_before_and_during_publication(self):
        pk = self.publish(steps=[step("import os; os.write(1,b'x'*262145)")])
        for owner, method in ((sandbox, "cleanup"), (runner, "publish")):
            with self.subTest(method=method):
                run = self.dispatch(pk)
                original = getattr(owner, method)

                def cancel(*args, run=run, original=original):
                    self.write(f"{self.runs}/{run}/cancel")
                    return original(*args)

                with patch.object(owner, method, cancel):
                    self.process()
                self.assertEqual(self.data(run)["status"], "cancelled")
                saved = self.log(run)
                self.assertEqual(saved["chunks"][0]["text"], "x" * 262144)
                self.assertTrue(saved["truncated"])

    def test_expiry_before_commit_rolls_back_success_and_log(self):
        run = self.dispatch(self.publish(steps=[step("print('private')")]))
        finish = runner.finish
        with patch.object(runner, "time", wraps=time) as clock:

            def expire(*args, **kwargs):
                finish(*args, **kwargs)
                clock.monotonic.return_value = time.monotonic() + 181

            with patch.object(runner, "finish", expire), self.assertRaises(CommandError):
                self.process()
        self.assertEqual(self.data(run)["status"], "recovery_required")
        self.assertFalse(self.log(run)["chunks"])
        self.operate("reconcile_automation")
        self.assertEqual(self.data(run)["reason"], "interrupted")

    def test_commit_must_have_time_to_wait_for_sqlite_readers(self):
        run = self.dispatch(self.publish(steps=[step("print('private')")]))
        finish = runner.finish
        with patch.object(runner, "time", wraps=time) as clock:
            before_deadline = time.monotonic() + runner.RUN_SECONDS - 0.1

            def near_limit(*args, **kwargs):
                finish(*args, **kwargs)
                clock.monotonic.return_value = before_deadline

            with patch.object(runner, "finish", near_limit), self.assertRaises(CommandError):
                self.process()
        self.assertEqual(self.data(run)["status"], "recovery_required")
        self.assertFalse(self.log(run)["chunks"])
        self.operate("reconcile_automation")

    def test_writer_lock_wait_respects_run_deadline(self):
        with runner.locked(self.repo_row):
            start = time.monotonic()
            with self.assertRaises(runner.Busy):
                with runner.locked(self.repo_row, deadline=start + 0.05):
                    self.fail("writer lock unexpectedly acquired")
            self.assertLess(time.monotonic() - start, 1)

    def test_stalled_cleanup_respects_remaining_run_budget(self):
        run = self.dispatch(self.publish(steps=[step("print('private')")]))
        remove, popen = runner.remove, subprocess.Popen
        children = []

        def stall(command, **options):
            child = popen(["/usr/bin/sleep", "10"], **options)
            children.append(child)
            return child

        def near_expiry(*args):
            nonlocal entered
            entered = time.monotonic()
            with patch.object(runner, "time", wraps=time) as clock:
                clock.monotonic.side_effect = lambda: started + 179.5 + time.monotonic() - entered
                with patch.object(subprocess, "Popen", stall):
                    return remove(*args)

        started = time.monotonic()
        entered = started
        with patch.object(runner, "remove", near_expiry), self.assertRaises(CommandError):
            self.process()
        self.assertLess(time.monotonic() - entered, 2)
        self.assertEqual(len(children), 1)
        self.assertIsNotNone(children[0].poll())
        self.assertEqual(self.data(run)["status"], "recovery_required")
        self.assertFalse(self.log(run)["chunks"])
        self.operate("reconcile_automation")
        self.assertFalse(list(self.root.glob(".run-*")))
