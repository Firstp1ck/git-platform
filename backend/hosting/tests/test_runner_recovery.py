"""Exercise real committed claims across process death, outside TestCase's transaction."""

import fcntl
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from .base import git

SEED = """
from django.contrib.auth.models import User
from hosting.models import Repository,Workflow
owner=User.objects.create(username='operator')
repo=Repository.objects.create(name="test",owner=owner,ready=True)
steps=[dict(name="wait",argv=["/usr/bin/python3","-c","import time; print('started',flush=True); time.sleep(8)"],seconds=12)]
Workflow.objects.create(repo=repo,author=owner,name="check",version=1,
    definition=dict(branch='main',triggers=['branch'],interval=0,steps=steps),expanded=steps)
"""

# Exit without unwinding the launcher's finally blocks. The second process must
# recover using only the durable claim, never a Python handle to the old worker.
INTERRUPT = """
import os,sys,time,subprocess
from django.core.management import call_command
from hosting import admission,runner,sandbox
from hosting.models import Workflow
from hosting.git import git
flow=Workflow.objects.get()
oid=git('rev-parse','refs/heads/main',repo=flow.repo).decode().strip()
admission.admit(flow,"branch",oid)
point=os.environ['INTERRUPT_AT']
start=sandbox.start
execute=sandbox.execute
read=sandbox.read
update=runner.update
def register(run,**changes):
    if 'workspace' in changes and point=='staged':
        os._exit(76)
    update(run,**changes)
    if 'workspace' in changes and point=='registered':
        os._exit(76)
runner.update=register
if point=='export':
    runner.export=lambda *args: os._exit(76)
if point=='cleanup':
    def interrupted_export(*args):
        raise OSError()
    runner.export=interrupted_export
    remove=runner.remove
    def abandon(*args):
        popen=subprocess.Popen
        def hold(command,**opts):
            wrapper='''
import os,sys,time
until=time.monotonic()+4
while not os.path.exists(sys.argv[1]) and time.monotonic()<until:
    time.sleep(.01)
os.execv(sys.argv[2],sys.argv[2:])
'''
            release=os.path.join(os.environ['GIT_PLATFORM_DATA'],'release')
            popen([sys.executable,'-I','-S','-c',wrapper,release,*command],**opts)
            os._exit(76)
        subprocess.Popen=hold
        remove(*args)
    runner.remove=abandon
def delayed(*args,**kwargs):
    popen=subprocess.Popen
    def postpone(command,**opts):
        wrapper="import os,sys,time; time.sleep(1); os.execv(sys.argv[1],sys.argv[1:])"
        return popen([sys.executable,'-I','-S','-c',wrapper,*command],**opts)
    subprocess.Popen=postpone
    start(*args,**kwargs)
    os._exit(76)
def boundary(run,path,command,deadline,authorize,*rest):
    def permit(identity):
        if point=='ready':
            os._exit(76)
        authorize(identity)
        if point=='authorized':
            os._exit(76)
    return execute(run,path,command,deadline,permit,*rest)
def during(*args):
    data=read(*args)
    if data==b'started\\n':
        os._exit(76)
    return data
if point=='pending':
    sandbox.start=delayed
sandbox.execute=boundary
sandbox.read=during
call_command('process_automation','1')
"""


@unittest.skipUnless(os.environ.get("GIT_PLATFORM_RUNNER") == "1", "requires operator sandbox")
class InterruptionTests(unittest.TestCase):
    def manage(self, *args, point="", code=0):
        result = subprocess.run(
            [sys.executable, "manage.py", *args],
            env=dict(os.environ, GIT_PLATFORM_DATA=str(self.root), INTERRUPT_AT=point),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=20,
        )
        self.assertEqual(result.returncode, code, result.stderr[-512:])

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.manage("migrate", "--noinput", "--verbosity=0")
        git(self.root, "init", "--bare", "--initial-branch=main", "repos/1.git")
        git(self.root, "init", "-b", "main", "work")
        git(self.root / "work", "commit", "--allow-empty", "-m", "initial")
        git(self.root / "work", "push", str(self.root / "repos/1.git"), "HEAD")
        self.manage("shell", "-c", SEED)
        self.db = self.enterContext(
            closing(sqlite3.connect(self.root / "format-2/platform.sqlite3"))
        )
        self.db.row_factory = sqlite3.Row

    def latest(self):
        return self.db.execute("SELECT * FROM hosting_run ORDER BY id DESC LIMIT 1").fetchone()

    def test_concurrent_scanners_converge(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(self.manage, "scan_workflows", "1") for _ in range(2)]
            for job in jobs:
                job.result(timeout=25)
        self.assertEqual(self.db.execute("SELECT count(*) FROM hosting_run").fetchone()[0], 1)

    def test_interrupted_launcher_and_worker(self):
        claims = set()
        for point in ("pending", "ready", "authorized", "executing"):
            with self.subTest(point=point):
                self.manage("shell", "-c", INTERRUPT, point=point, code=76)
                row = self.latest()
                self.assertEqual(row["status"], "running")
                self.assertNotIn(row["claim"], claims)
                claims.add(row["claim"])
                self.assertEqual(
                    row["launch"], "pending" if point in ("pending", "ready") else "authorized"
                )
                self.assertTrue(Path(self.root, f".run-1-{row['claim']}").is_dir())
                self.manage("reconcile_automation", "1")
                if point == "pending":
                    time.sleep(1.2)
                self.manage("reconcile_automation", "1")
                self.assertEqual(self.latest()["reason"], "interrupted")
                self.assertFalse(Path(row["cgroup"]).exists())
                self.assertFalse(list(self.root.glob(".run-*")))
                self.assertEqual(
                    self.db.execute("SELECT count(*) FROM hosting_runlog").fetchone()[0], 0
                )

    def test_death_around_workspace_registration(self):
        for point in ("staged", "registered", "export"):
            with self.subTest(point=point):
                self.manage("shell", "-c", INTERRUPT, point=point, code=76)
                row = self.latest()
                self.assertEqual(row["status"], "running")
                self.assertIsNone(row["launch"])
                final = self.root / f".run-1-{row['claim']}"
                (directory,) = self.root.glob(".run-*")
                info = directory.lstat()
                self.assertEqual(info.st_mode & 0o777, 0o700)
                self.assertFalse(list(directory.iterdir()))
                self.assertEqual(
                    row["workspace"], None if point == "staged" else f"{info.st_dev}:{info.st_ino}"
                )
                self.assertEqual(directory == final, point == "export")
                self.manage("reconcile_automation", "1")
                self.manage("reconcile_automation", "1")
                self.assertEqual(self.latest()["reason"], "interrupted")
                self.assertFalse(list(self.root.glob(".run-*")))

    def test_unregistered_stage_with_content_is_preserved(self):
        self.manage("shell", "-c", INTERRUPT, point="staged", code=76)
        (directory,) = self.root.glob(".run-*")
        sentinel = directory / "unexpected"
        sentinel.write_text("preserve")
        self.manage("reconcile_automation", "1", code=1)
        self.assertEqual(self.latest()["status"], "recovery_required")
        self.assertEqual(sentinel.read_text(), "preserve")
        sentinel.unlink()
        self.manage("reconcile_automation", "1")
        self.assertEqual(self.latest()["reason"], "interrupted")

    def test_orphan_cleanup_retains_the_execution_lock(self):
        self.manage("shell", "-c", INTERRUPT, point="cleanup", code=76)
        with (self.root / ".execution-1.lock").open("rb") as lock:
            try:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.manage("reconcile_automation", "1", code=1)
                self.assertEqual(self.latest()["status"], "running")
            finally:
                (self.root / "release").touch()
            until = time.monotonic() + 6
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= until:
                        self.fail("Cleanup did not release the execution lock")
                    time.sleep(0.02)
        self.assertFalse(list(self.root.glob(".run-*")))
        self.manage("reconcile_automation", "1")
        self.assertEqual(self.latest()["reason"], "interrupted")
