"""Reproducible end-to-end performance benchmark for Git Platform.

Creates a disposable GIT_PLATFORM_DATA directory under TMPDIR, seeds
deterministic typical or large workloads, runs a live Waitress server,
measures cold/warm HTTP, concurrency, Git scanning, CLI, and static asset
timings, records server peak RSS, and validates exact response fingerprints.
"""

import argparse
import concurrent.futures
import gzip
import hashlib
import json
import os
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
FRONTEND = ROOT / "frontend"
PYTHON = BACKEND / ".venv" / "bin" / "python"
CLI = ROOT / "cli" / "gp.py"


def isolated_env(data_dir):
    return {
        "PATH": os.environ["PATH"],
        "HOME": str(data_dir.parent),
        "TMPDIR": str(data_dir.parent),
        "GIT_PLATFORM_DATA": str(data_dir),
    }


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def read_proc_rss_kib(pid: int) -> dict:
    info = {}
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith(("VmHWM:", "VmRSS:")):
                key, val = line.split(":", 1)
                info[key] = int(val.strip().split()[0])
    except OSError:
        pass
    return info


def canonical_digest(payload, *, volatile_keys=()) -> str:
    def scrub(obj):
        if isinstance(obj, dict):
            return {k: scrub(v) for k, v in sorted(obj.items()) if k not in volatile_keys}
        if isinstance(obj, list):
            return [scrub(x) for x in obj]
        return obj

    raw = json.dumps(scrub(payload), sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()[:16]


def seed_dataset(data_dir: Path, scale: str) -> dict:
    env = isolated_env(data_dir)
    subprocess.run(
        [str(PYTHON), "manage.py", "migrate", "--no-input"],
        cwd=BACKEND,
        env=env,
        check=True,
        stdout=subprocess.DEVNULL,
        timeout=90,
    )
    seed_script = f"""
import json, random, time, uuid
from datetime import datetime, timedelta, timezone as dt_tz
import django
django.setup()

from django.contrib.auth.models import User
from hosting.access import digest
from hosting.git import git, initialize
from hosting.models import (
    Comment, Decision, Estimate, Fork, Grant, Issue, LanguageCount, LatestChange,
    Notice, Pull, Reply, Repository, ReviewThread, Star, Team, TeamMember, Token
)

scale = {scale!r}
rng = random.Random(42)
# Fixed reference timestamp for deterministic fingerprints across runs.
now = datetime(2026, 12, 1, 12, 0, 0, tzinfo=dt_tz.utc)

if scale == "typical":
    n_users = 8
    n_repos = 40
    n_alice_repos = 10
    n_alice_grants = 10
    n_stars = 120
    n_grants = 60
    n_teams = 15
    n_activities = 200
    n_notices = 60
    n_git_extra = 5
    extra_git_files = 120
    big_repo_files = 1500
else:
    n_users = 40
    n_repos = 2500
    n_alice_repos = 400
    n_alice_grants = 350
    n_stars = 12000
    n_grants = 3500
    n_teams = 250
    n_activities = 6000
    n_notices = 1500
    n_git_extra = 6
    extra_git_files = 600
    big_repo_files = 15000

t0 = time.perf_counter()
users = [User(username=f"user{{i:03d}}", is_active=True) for i in range(n_users)]
for u in users:
    u.set_unusable_password()
User.objects.bulk_create(users)
users = list(User.objects.order_by("id"))
alice, bob = users[0], users[1]

raw_token = "A" * 43
Token.objects.create(user=alice, digest=digest(raw_token), scope="account")

fork_start = max(12, n_repos // 3)
fork_end = min(n_repos, fork_start + max(4, n_repos // 10))
repos = [
    Repository(
        owner=alice if i < n_alice_repos else users[1 + (i % (n_users - 1))],
        name=f"project-{{i:04d}}",
        visibility="public" if i % 3 != 0 else "private",
        ready=not (fork_start <= i < fork_end),
    )
    for i in range(n_repos)
]
Repository.objects.bulk_create(repos)
repos = list(Repository.objects.order_by("id"))

# A fork records its source before the repository becomes visible.
pub_orig = [r for r in repos[: max(10, n_repos // 3)] if r.visibility == "public"]
forks = [
    Fork(
        target=r,
        source=pub_orig[i % len(pub_orig)],
        owner=r.owner,
        request_id=uuid.UUID(int=100000 + i),
        staging_id=uuid.UUID(int=200000 + i),
    )
    for i, r in enumerate(repos[fork_start:fork_end])
    if pub_orig[i % len(pub_orig)].pk != r.pk
]
Fork.objects.bulk_create(forks)
Repository.objects.filter(ready=False).update(ready=True)
repos = list(Repository.objects.order_by("id"))

seen_g = set()
grants = []
for r in repos[n_alice_repos : n_alice_repos + n_alice_grants]:
    seen_g.add((r.pk, alice.pk))
    grants.append(Grant(repo=r, user=alice, role="writer"))
for _ in range(n_grants):
    r = rng.choice(repos)
    u = rng.choice(users)
    if u.pk != r.owner_id and (r.pk, u.pk) not in seen_g:
        seen_g.add((r.pk, u.pk))
        grants.append(Grant(repo=r, user=u, role=rng.choice(["reader", "writer"])))
Grant.objects.bulk_create(grants)

teams = [
    Team(repo=repos[i % len(repos)], name=f"team-{{i}}", role=rng.choice(["reader", "writer"]))
    for i in range(n_teams)
]
Team.objects.bulk_create(teams)
teams = list(Team.objects.order_by("id"))
tmembers = []
for t in teams:
    for u in rng.sample(users, min(6, len(users))):
        if u.pk != t.repo.owner_id:
            tmembers.append(TeamMember(team=t, user=u))
TeamMember.objects.bulk_create(tmembers, ignore_conflicts=True)

seen_s = set()
stars = []
for r in repos[: min(len(repos), max(20, n_repos // 3))]:
    if rng.random() < 0.5:
        seen_s.add((alice.pk, r.pk))
        stars.append(Star(user=alice, repo=r))
for _ in range(n_stars):
    u = rng.choice(users)
    r = rng.choice(repos)
    if (u.pk, r.pk) not in seen_s:
        seen_s.add((u.pk, r.pk))
        stars.append(Star(user=u, repo=r))
Star.objects.bulk_create(stars)

lang_pool = ["python", "typescript", "rust", "go", "javascript", "shell", "c", "cpp"]
LatestChange.objects.bulk_create([
    LatestChange(repo=r, at=now - timedelta(minutes=i * 19), kind="push")
    for i, r in enumerate(repos)
])
estimates = [
    Estimate(repo=r, visibility_version=0, tip=f"{{i:040x}}")
    for i, r in enumerate(repos)
    if i % 10 != 9
]
Estimate.objects.bulk_create(estimates)
lcounts = []
for est in estimates:
    for lang in rng.sample(lang_pool, rng.randint(1, 4)):
        lcounts.append(LanguageCount(estimate=est, language=lang, files=rng.randint(1, 400)))
LanguageCount.objects.bulk_create(lcounts)

main_repo = repos[0]


def populate_git_repo(repo_obj, n_files, with_pr_branch=False):
    initialize(repo_obj)
    stream = [
        b"commit refs/heads/main\\nmark :1\\ncommitter Alice <alice@localhost> 1700000000 +0000\\n",
        b"data 15\\nInitial commit\\n",
    ]
    readme = b"# " + repo_obj.name.encode() + b"\\n\\nOverview readme.\\n"
    stream.append(f"M 100644 inline README.md\\ndata {{len(readme)}}\\n".encode() + readme)
    exts = [".py", ".ts", ".rs", ".go", ".js"]
    for fi in range(n_files):
        folder = f"src/mod_{{fi % 25:02d}}"
        ext = exts[fi % len(exts)]
        content = (
            f"def compute_metric_{{fi}}(value):\\n"
            f"    # body line {{fi}}\\n"
            f"    return value * {{fi + 1}}\\n"
        ).encode()
        stream.append(
            f"M 100644 inline {{folder}}/file_{{fi:05d}}{{ext}}\\ndata {{len(content)}}\\n".encode()
            + content
        )
    stream.append(b"\\n")
    if with_pr_branch:
        stream.append(
            b"commit refs/heads/feat/perf\\nmark :2\\n"
            b"committer Alice <alice@localhost> 1700001000 +0000\\ndata 14\\nFeature patch\\nfrom :1\\n"
        )
        for fi in range(min(40, n_files)):
            folder = f"src/mod_{{fi % 25:02d}}"
            ext = exts[fi % len(exts)]
            content = (
                f"def compute_metric_{{fi}}(value):\\n"
                f"    # updated line {{fi}}\\n"
                f"    return value * {{fi + 2}}\\n"
            ).encode()
            stream.append(
                f"M 100644 inline {{folder}}/file_{{fi:05d}}{{ext}}\\ndata {{len(content)}}\\n".encode()
                + content
            )
        stream.append(b"\\n")
    stream.append(b"done\\n")
    git("fast-import", "--quiet", repo=repo_obj, body=b"".join(stream), timeout=60)


populate_git_repo(main_repo, big_repo_files, with_pr_branch=True)
for r in repos[-n_git_extra:]:
    populate_git_repo(r, extra_git_files, with_pr_branch=False)

base_oid = git("rev-parse", "refs/heads/main", repo=main_repo).decode().strip()
head_oid = git("rev-parse", "refs/heads/feat/perf", repo=main_repo).decode().strip()

pulls = [
    Pull(
        repo=main_repo,
        number=i,
        author=alice if i % 2 else bob,
        request_id=uuid.UUID(int=300000 + i),
        title=f"PR {{i}}",
        body="body " * 10,
        base="main",
        head="feat/perf",
    )
    for i in range(1, (20 if scale == "typical" else 101))
]
Pull.objects.bulk_create(pulls)
pr1 = Pull.objects.get(repo=main_repo, number=1)
Comment.objects.bulk_create([
    Comment(
        pull=pr1,
        author=rng.choice(users),
        request_id=uuid.UUID(int=400000 + i),
        body=f"Comment {{i}}",
        base_oid=base_oid,
        head_oid=head_oid,
    )
    for i in range(25)
])
Decision.objects.bulk_create([
    Decision(
        pull=pr1,
        actor=users[1 + (i % (n_users - 1))],
        generation=1,
        base_oid=base_oid,
        head_oid=head_oid,
        decision="approve",
        body="LGTM",
    )
    for i in range(min(15, n_users - 1))
])
threads = [
    ReviewThread(
        pull=pr1,
        author=bob,
        body=f"Thread {{i}}",
        base_oid=base_oid,
        head_oid=head_oid,
        merge_base_oid=base_oid,
        path=f"src/mod_{{i % 25:02d}}/file_{{i:05d}}.py",
        side="new",
        line=2,
        excerpt="    # updated",
        state="open",
    )
    for i in range(15)
]
ReviewThread.objects.bulk_create(threads)
threads = list(ReviewThread.objects.filter(pull=pr1))
Reply.objects.bulk_create([
    Reply(thread=t, author=alice, body="Fixed") for t in threads for _ in range(2)
])

Issue.objects.bulk_create([
    Issue(
        repo=repos[i % len(repos)],
        number=1000 + i,
        author=rng.choice(users),
        title=f"Issue {{i}}",
        body="b",
        state="open",
    )
    for i in range(n_activities)
])
Notice.objects.bulk_create([
    Notice(
        recipient=alice,
        actor=bob,
        repo=repos[i % len(repos)],
        kind="issue",
        number=1,
        title=f"Notice {{i}}",
        created_at=now - timedelta(minutes=i),
        state="inbox",
    )
    for i in range(n_notices)
])

# Normalize latestchange timestamps back to deterministic schedule after trigger inserts.
LatestChange.objects.all().delete()
LatestChange.objects.bulk_create([
    LatestChange(repo=r, at=now - timedelta(minutes=i * 19), kind="push")
    for i, r in enumerate(repos)
])

print(json.dumps({{
    "scale": scale,
    "seed_seconds": round(time.perf_counter() - t0, 2),
    "main_repo_id": main_repo.pk,
    "base_oid": base_oid,
    "head_oid": head_oid,
    "token": raw_token,
    "counts": {{
        "users": User.objects.count(),
        "repos": Repository.objects.count(),
        "stars": Star.objects.count(),
        "grants": Grant.objects.count(),
        "teams": Team.objects.count(),
        "activities": Issue.objects.count(),
        "notices": Notice.objects.count(),
        "language_counts": LanguageCount.objects.count(),
        "big_repo_files": big_repo_files,
    }},
}}))
"""
    proc = subprocess.run(
        [str(PYTHON), "-c", seed_script],
        check=False,
        cwd=BACKEND,
        env={**env, "DJANGO_SETTINGS_MODULE": "hosting.settings"},
        capture_output=True,
        text=True,
        timeout=120,
    )
    if proc.returncode != 0:
        print("SEED FAILED:\n", proc.stderr, file=sys.stderr)
        raise SystemExit(proc.returncode)
    return json.loads(proc.stdout.strip().splitlines()[-1])


def bench_languages_rebuild(data_dir: Path, main_repo_id: int, samples: int) -> dict:
    env = {
        **isolated_env(data_dir),
        "DJANGO_SETTINGS_MODULE": "hosting.settings",
    }
    code = f"""
import json, time
import django
django.setup()
from hosting import languages
from hosting.models import LanguageCount, Repository
from hosting.publication import locked

repo = Repository.objects.get(pk={main_repo_id})
times = []
for _ in range({samples}):
    with locked(repo) as work:
        t0 = time.perf_counter()
        languages.rebuild(work)
        times.append((time.perf_counter() - t0) * 1000)
counts = dict(LanguageCount.objects.filter(estimate_id=repo.pk).values_list("language", "files"))
print(json.dumps({{"times": times, "counts": counts}}))
"""
    proc = subprocess.run(
        [str(PYTHON), "-c", code],
        cwd=BACKEND,
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
    )
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    times = data["times"]
    return {
        "cold_ms": round(times[0], 2),
        "warm_med_ms": round(statistics.median(times[1:]) if len(times) > 1 else times[0], 2),
        "warm_min_ms": round(min(times[1:]) if len(times) > 1 else times[0], 2),
        "digest": canonical_digest(data["counts"]),
    }


def run_benchmark(scale: str, samples: int) -> dict:
    tmp_root = Path(tempfile.mkdtemp(prefix=f"gp-bench-{scale}-"))
    try:
        data_dir = tmp_root / "data"
        data_dir.mkdir(mode=0o700)
        meta = seed_dataset(data_dir, scale)

        # Benchmark languages.rebuild before starting server (exclusive writer lock).
        lang_result = bench_languages_rebuild(
            data_dir, meta["main_repo_id"], samples=max(4, samples // 2)
        )

        port = free_port()
        origin = f"http://127.0.0.1:{port}"
        srv_env = isolated_env(data_dir)
        client = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        server = subprocess.Popen(
            [str(PYTHON), "manage.py", "serve", "--port", str(port)],
            cwd=BACKEND,
            env=srv_env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                try:
                    with client.open(origin + "/api/v1/schema", timeout=1) as r:
                        if r.status == 200:
                            break
                except OSError:
                    time.sleep(0.05)
            else:
                raise RuntimeError("Server did not start")

            auth_headers = {"Authorization": f"Bearer {meta['token']}"}
            main_id = meta["main_repo_id"]
            base_oid = meta["base_oid"]
            head_oid = meta["head_oid"]

            def http_get(path, extra_headers=None):
                hdrs = {**auth_headers, **(extra_headers or {})}
                req = urllib.request.Request(origin + path, headers=hdrs)
                t0 = time.perf_counter()
                with client.open(req, timeout=20) as r:
                    raw = r.read()
                    ms = (time.perf_counter() - t0) * 1000
                    return r.status, raw, dict(r.headers), ms

            def http_post(path, payload):
                raw_body = json.dumps(payload).encode()
                req = urllib.request.Request(
                    origin + path,
                    data=raw_body,
                    headers={**auth_headers, "Content-Type": "application/json"},
                    method="POST",
                )
                t0 = time.perf_counter()
                with client.open(req, timeout=20) as r:
                    raw = r.read()
                    ms = (time.perf_counter() - t0) * 1000
                    return r.status, raw, ms

            # Read endpoints with correctness checks
            read_endpoints = [
                ("http_library_home", "/api/v1/library"),
                ("http_library_lang_stars", "/api/v1/library?language=python&sort=stars"),
                ("http_library_search_q", "/api/v1/library?q=project-00"),
                ("http_library_stars", "/api/v1/library/stars"),
                (
                    "http_library_stars_filt",
                    "/api/v1/library/stars?ownership=others&language=python",
                ),
                ("http_feed", "/api/v1/feed"),
                ("http_recent_switcher", "/api/v1/recent"),
                ("http_recent_switcher_q", "/api/v1/recent?q=project-00"),
                ("http_explore_original", "/api/v1/explore?kind=original"),
                ("http_activity", "/api/v1/activity"),
                ("http_person_profile", "/api/v1/people/user000"),
                ("http_notifications", "/api/v1/notifications?state=inbox"),
                ("http_repo_overview", f"/api/v1/repos/{main_id}/overview?ref=main"),
                ("http_repo_tree", f"/api/v1/repos/{main_id}/tree?ref=main&path=src/mod_00"),
                (
                    "http_repo_blob",
                    f"/api/v1/repos/{main_id}/blob?ref=main&path=src/mod_00/file_00000.py",
                ),
                (
                    "http_repo_search",
                    f"/api/v1/repos/{main_id}/search?ref=main&q="
                    + urllib.parse.quote("compute_metric_100("),
                ),
                (
                    "http_code_search_lit",
                    "/api/v1/search/code?mode=literal&q="
                    + urllib.parse.quote("compute_metric_100("),
                ),
                (
                    "http_code_search_regex",
                    "/api/v1/search/code?mode=regex&q="
                    + urllib.parse.quote(r"compute_metric_10[0-5]\("),
                ),
                ("http_pr_files", f"/api/v1/repos/{main_id}/pulls/1/files"),
                (
                    "http_pr_patch",
                    f"/api/v1/repos/{main_id}/pulls/1/patch?"
                    + urllib.parse.urlencode(
                        {
                            "path": "src/mod_00/file_00000.py",
                            "base_oid": base_oid,
                            "head_oid": head_oid,
                        }
                    ),
                ),
                ("http_pr_review", f"/api/v1/repos/{main_id}/pulls/1/review"),
                ("http_repos_list", "/api/v1/repos"),
            ]

            metrics = {"languages_rebuild": lang_result}
            for name, path in read_endpoints:
                times = []
                digest = None
                for _ in range(samples):
                    st, raw, _, ms = http_get(path)
                    assert st == 200, f"{name} returned {st}"
                    payload = json.loads(raw)
                    # Strip clone_url (contains ephemeral port) and created_at (wall-clock seed)
                    d = canonical_digest(payload, volatile_keys=("clone_url", "created_at"))
                    if digest is None:
                        digest = d
                    else:
                        assert digest == d, f"{name} non-deterministic output"
                    times.append(ms)
                metrics[name] = {
                    "cold_ms": round(times[0], 2),
                    "warm_med_ms": round(statistics.median(times[1:]), 2),
                    "warm_min_ms": round(min(times[1:]), 2),
                    "bytes": len(raw),
                    "digest": digest,
                }

            # Concurrent PR page load (5 parallel endpoints)
            pr_urls = [
                f"/api/v1/repos/{main_id}",
                f"/api/v1/repos/{main_id}/pulls/1",
                f"/api/v1/repos/{main_id}/pulls/1/files",
                f"/api/v1/repos/{main_id}/pulls/1/review",
                f"/api/v1/repos/{main_id}/pulls/1/threads",
            ]
            pr_batch = []
            for _ in range(samples):
                t0 = time.perf_counter()
                with concurrent.futures.ThreadPoolExecutor(max_workers=5) as ex:
                    res = list(ex.map(http_get, pr_urls))
                    assert all(r[0] == 200 for r in res)
                pr_batch.append((time.perf_counter() - t0) * 1000)
            metrics["http_pr_page_5x_par"] = {
                "cold_ms": round(pr_batch[0], 2),
                "warm_med_ms": round(statistics.median(pr_batch[1:]), 2),
                "warm_min_ms": round(min(pr_batch[1:]), 2),
            }

            # Concurrent discovery burst (8 reads across 4 workers)
            burst_urls = [
                "/api/v1/library",
                "/api/v1/library/stars",
                "/api/v1/feed",
                "/api/v1/recent",
                "/api/v1/activity",
                "/api/v1/explore?kind=original",
                "/api/v1/library?language=python&sort=stars",
                "/api/v1/people/user000",
            ]
            burst_times = []
            for _ in range(samples):
                t0 = time.perf_counter()
                with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
                    res = list(ex.map(http_get, burst_urls))
                    assert all(r[0] == 200 for r in res)
                burst_times.append((time.perf_counter() - t0) * 1000)
            metrics["http_8x_concurrent"] = {
                "cold_ms": round(burst_times[0], 2),
                "warm_med_ms": round(statistics.median(burst_times[1:]), 2),
                "warm_min_ms": round(min(burst_times[1:]), 2),
            }

            # Static asset delivery (main JS bundle with Accept-Encoding: gzip)
            dist_assets = FRONTEND / "dist" / "assets"
            js_files = sorted(dist_assets.glob("index-*.js"))
            if js_files:
                asset_path = "/assets/" + js_files[0].name
                asset_times = []
                expected_js = js_files[0].read_bytes()
                wire_bytes = 0
                for _ in range(samples):
                    st, raw, hdrs, ms = http_get(asset_path, {"Accept-Encoding": "gzip"})
                    assert st == 200
                    assert "no-store" in hdrs.get("Cache-Control", "")
                    decoded = (
                        gzip.decompress(raw) if hdrs.get("Content-Encoding") == "gzip" else raw
                    )
                    assert decoded == expected_js
                    wire_bytes = len(raw)
                    asset_times.append(ms)
                metrics["http_static_main_js"] = {
                    "cold_ms": round(asset_times[0], 2),
                    "warm_med_ms": round(statistics.median(asset_times[1:]), 2),
                    "warm_min_ms": round(min(asset_times[1:]), 2),
                    "bytes": wire_bytes,
                }

            # Live CLI timings
            cli_env = {
                **isolated_env(data_dir),
                "GIT_PLATFORM_URL": origin,
                "GIT_PLATFORM_TOKEN": meta["token"],
            }
            cli_cmds = [
                ("cli_help", [str(PYTHON), str(CLI), "--help"], False),
                ("cli_library_repos", [str(PYTHON), str(CLI), "--json", "library", "repos"], True),
                ("cli_feed", [str(PYTHON), str(CLI), "--json", "feed"], True),
                ("cli_recent", [str(PYTHON), str(CLI), "--json", "recent"], True),
                (
                    "cli_pr_review",
                    [str(PYTHON), str(CLI), "--json", "pr", "review", str(main_id), "1"],
                    True,
                ),
                (
                    "cli_code_search",
                    [
                        str(PYTHON),
                        str(CLI),
                        "--json",
                        "code-search",
                        "--mode",
                        "literal",
                        "--query",
                        "compute_metric_100(",
                    ],
                    True,
                ),
                (
                    "cli_api_paginate",
                    [
                        str(PYTHON),
                        str(CLI),
                        "api",
                        "/repos",
                        "--query",
                        "fields=id,name",
                        "--query",
                        "limit=25",
                        "--paginate",
                    ],
                    True,
                ),
            ]
            for name, cmd, is_json in cli_cmds:
                times = []
                digest = None
                for _ in range(max(4, samples - 1)):
                    t0 = time.perf_counter()
                    proc = subprocess.run(
                        cmd,
                        check=False,
                        cwd=tmp_root,
                        env=cli_env,
                        capture_output=True,
                        text=True,
                        timeout=45,
                    )
                    ms = (time.perf_counter() - t0) * 1000
                    assert proc.returncode == 0, f"{name} failed: {proc.stderr[:200]}"
                    if is_json:
                        lines = [json.loads(line) for line in proc.stdout.strip().splitlines()]
                        observed = canonical_digest(
                            lines, volatile_keys=("clone_url", "created_at")
                        )
                        assert digest in (None, observed), f"{name} non-deterministic output"
                        digest = observed
                    times.append(ms)
                entry = {
                    "cold_ms": round(times[0], 2),
                    "warm_med_ms": round(statistics.median(times[1:]), 2),
                    "warm_min_ms": round(min(times[1:]), 2),
                }
                if digest:
                    entry["digest"] = digest
                metrics[name] = entry

            # Write latency (POST /issues) — run last so read/CLI LatestChange timestamps stay deterministic
            write_times = []
            for i in range(samples):
                st, raw, ms = http_post(
                    f"/api/v1/repos/{main_id}/issues",
                    {
                        "title": f"Bench issue {i}",
                        "body": "benchmark body",
                        "request_id": str(uuid.uuid4()),
                    },
                )
                assert st == 200, f"POST /issues failed: {st}"
                write_times.append(ms)
            metrics["http_post_issue"] = {
                "cold_ms": round(write_times[0], 2),
                "warm_med_ms": round(statistics.median(write_times[1:]), 2),
                "warm_min_ms": round(min(write_times[1:]), 2),
            }

            rss = read_proc_rss_kib(server.pid)
        finally:
            server.terminate()
            try:
                server.wait(timeout=15)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait(timeout=10)

        database = data_dir / "platform.sqlite3"
        if database.is_dir():
            database = data_dir / "format-2/platform.sqlite3"
        db_bytes = database.stat().st_size
        return {
            "scale": scale,
            "samples": samples,
            "counts": meta["counts"],
            "resources": {
                "server_vm_hwm_kib": rss.get("VmHWM"),
                "server_vm_rss_kib": rss.get("VmRSS"),
                "db_bytes": db_bytes,
            },
            "metrics": metrics,
        }
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)


def print_report(result: dict, baseline: dict | None = None):
    print(
        f"\n=== Git Platform Performance Benchmark ({result['scale']}, samples={result['samples']}) ==="
    )
    print(f"Workload: {result['counts']}")
    res = result["resources"]
    print(
        f"Resources: server_peak_rss={res.get('server_vm_hwm_kib')} KiB, "
        f"server_rss={res.get('server_vm_rss_kib')} KiB, db={res.get('db_bytes')} B"
    )
    if baseline:
        print(
            f"{'Metric':<25} {'BaseMed':>9} {'CurrMed':>9} {'Speedup':>8} "
            f"{'BaseCold':>9} {'CurrCold':>9} {'Match':>6}"
        )
        mismatches = []
        for name, curr in result["metrics"].items():
            base = baseline["metrics"].get(name)
            if not base:
                continue
            sp = base["warm_med_ms"] / curr["warm_med_ms"] if curr["warm_med_ms"] > 0 else 0
            match = "ok" if "digest" in curr else "—"
            if base.get("digest") != curr.get("digest"):
                match = "DIFF!"
                mismatches.append(name)
            print(
                f"{name:<25} {base['warm_med_ms']:>8.2f}ms {curr['warm_med_ms']:>8.2f}ms "
                f"{sp:>7.2f}x {base['cold_ms']:>8.2f}ms {curr['cold_ms']:>8.2f}ms {match:>6}"
            )
            if name == "http_static_main_js" and "bytes" in base and "bytes" in curr:
                print(
                    f"  -> main JS wire bytes: {base['bytes']} B -> {curr['bytes']} B "
                    f"({base['bytes'] / curr['bytes']:.2f}x smaller)"
                )
        if mismatches:
            print(f"\nERROR: Response digest mismatch on: {mismatches}", file=sys.stderr)
            raise SystemExit(1)
    else:
        print(
            f"{'Metric':<25} {'Cold(ms)':>10} {'WarmMed':>10} {'WarmMin':>10} {'Bytes':>9} {'Digest':>17}"
        )
        for name, m in result["metrics"].items():
            b = str(m.get("bytes", "-"))
            d = m.get("digest", "-")
            print(
                f"{name:<25} {m['cold_ms']:>10.2f} {m['warm_med_ms']:>10.2f} "
                f"{m['warm_min_ms']:>10.2f} {b:>9} {d:>17}"
            )


def main():
    parser = argparse.ArgumentParser(description="Git Platform end-to-end performance benchmark.")
    parser.add_argument("--scale", choices=("typical", "large"), default="large")
    parser.add_argument("--samples", type=int, default=7)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--compare", type=Path)
    args = parser.parse_args()

    result = run_benchmark(args.scale, max(2, args.samples))
    if args.output:
        args.output.write_text(json.dumps(result, indent=2) + "\n")
    baseline = json.loads(args.compare.read_text()) if args.compare else None
    print_report(result, baseline)


if __name__ == "__main__":
    main()
