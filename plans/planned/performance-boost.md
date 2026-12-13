# Overall performance boost

Start at `241bdd698332c089b5a8be58e05768f15e53356a` on `feat/research-workflows`.
Profiled end-to-end workflows across the Django/SQLite backend, Git adapter,
Waitress server, Python CLI, and React/Vite frontend on both a typical dataset
(40 repos, 115 stars, 315 activities, 1.5k-file repo) and a realistic large
dataset (2,500 repos, 12k stars, 3.5k grants, 250 teams, 6k activities,
1.5k notices, 15k-file repo).

## Checkable problem statements

1. Personal discovery (`/library`, `/library/stars`, `/feed`, `/recent`) and
   social feeds (`/activity`, `/explore`, `/people`) annotate star counts via
   `Count("star", distinct=True)` LEFT JOINs, `visible_forks()` full scans, and
   redundant role subqueries onto every candidate repository before paging or
   counting (producing a `hosting_star × hosting_languagecount` Cartesian
   product on `/feed` and triple full scans on `/library`).
2. SQLite runs in `DELETE` journal mode with `CONN_MAX_AGE=0`, and
   `transaction_mode=IMMEDIATE` causes every `atomic_read=True` GET endpoint to
   acquire the SQLite writer lock, serializing concurrent reads across Waitress
   worker threads and performing 3–4 fsyncs per write.
3. Git-backed endpoints (`pr_review`, `pr_patch`, `pr_files`, `repo_overview`,
   `repo_tree`, `repo_blob`, `code_search`, `languages.scan`) spawn redundant
   `git` subprocesses (`show-ref --exists` + `show-ref --verify`, redundant
   `check-ref-format`, full-PR `diff --raw` on single-file patch, sequential
   multi-repo `code_search`), allocate a temporary file on disk for every empty
   stdin `git()` call, and call `time.monotonic()` per file in `languages.scan`.
4. The Python CLI spends ~50 ms on startup eagerly importing all feature
   modules and constructing 175 `argparse` subparsers (`gettext.find` 529
   times) before executing any single command, and opens a fresh TCP/TLS
   connection for every HTTP request in multi-call or paginated flows.
5. The frontend ships one monolithic 707 KB JS bundle served uncompressed by
   Waitress on every load.

## Targets (hypotheses, not promises)

- Backend SQL discovery & concurrency: 3x–8x faster on large `/feed`,
  `/library`, `/library/stars`, `/recent`, `/activity`, and 8x concurrent reads;
  2x–3x faster writes (`POST /issues`).
- Git & scanning workflows: 2x–5x faster `languages.rebuild`, `code_search`,
  `pr_review`, `pr_patch`, `pr_files`, and `repo_overview`.
- CLI startup & pagination: 2x–3x faster single-command CLI latency and
  paginated `gp api --paginate`.
- Frontend: smaller initial JS chunk via route code splitting + gzipped static
  asset delivery (preserving `Cache-Control: no-store` and avoiding BREACH on
  dynamic/authenticated responses).

## Implementation workstreams

1. **Reproducible benchmark (`tests/perf_bench.py`)**:
   - Disposable datasets under `TMPDIR`.
   - Supports `--scale typical|large`, repeated cold & warm samples, live
     Waitress sequential + concurrent HTTP, write latency, `languages.rebuild`,
     CLI startup & paginated commands, and correctness + RSS memory assertions.
   - Capture full baseline JSON before production edits.
2. **Backend SQL & SQLite concurrency**:
   - `backend/hosting/settings.py`: enable SQLite `WAL` mode (keeping default
     `synchronous=FULL` for full crash/power-loss durability), `cache_size=-32000`,
     `temp_store=MEMORY`, and bounded connection reuse (`CONN_MAX_AGE = 60` with
     `connections.close_all()` on Waitress shutdown in `serve.py`).
   - `backend/hosting/api.py` (and read-only snapshots in `code_search.py`,
     `landing.py`, `distribution.py`): add `read_snapshot()` using SQLite
     `BEGIN DEFERRED` so read-only snapshot transactions run concurrently in
     WAL mode while every write transaction keeps `BEGIN IMMEDIATE`.
   - `backend/hosting/access.py` & `discovery.py`: lean membership/readable ID
     helpers (using `Grant`/`TeamMember` `user_id` indexes) without unnecessary
     correlated role annotations in nested subqueries (`visible_forks`,
     `activity`, `notifications`, `recent`), plus fast `repo_data` serialization
     without `dataclasses.asdict()`.
   - `backend/hosting/library.py`: filter/count/page first with lean queries
     (no unneeded star/fork joins or double `COUNT(DISTINCT)`), combine `total`
     and `unknown` counts when unfiltered by language, then batch-hydrate
     stars, forks, own-star, permissions, and languages only for the <=25
     returned page rows.
   - `backend/hosting/reviews.py`: `select_related("author", "lifecycle")` in
     `get_pull()`.
3. **Git subprocesses & scanning**:
   - `backend/hosting/git.py`: use `stdin=subprocess.DEVNULL` when `body` is
     empty instead of creating an unlinked temp file on disk per call.
   - `backend/hosting/browse.py`, `code_search.py`, `publication.py`: add
     conservative ASCII fast-path branch validator falling back to
     `git check-ref-format` for non-trivial names.
   - `backend/hosting/publication.py`: batch ref lookups via `for-each-ref`,
     batch tree resolution in `empty()`, batch type checks in `verify_commit()`,
     and batch evidence ref lookups in `evidence()`.
   - `backend/hosting/reviews.py`: scope `changes()` in `revision_patch()` to
     the target `path`.
   - `backend/hosting/code_search.py`: bounded `ThreadPoolExecutor(max_workers=4)`
     scanning up to 5 repos concurrently under the shared deadline, preserving
     deterministic output order, visibility checks, and error handling.
   - `backend/hosting/languages.py`: check deadline periodically (every 256
     entries) and streamline bytes parsing in `scan()`.
4. **CLI startup & connection reuse**:
   - `cli/gp.py`: command-scoped lazy subparser construction (build only the
     invoked top-level command's parser; build top-level command list for
     top-level `--help` / unknown commands) and lazy feature-module imports
     while preserving public symbols imported by tests and identical help/error
     behavior.
   - `cli/gp_http.py`: persistent keep-alive `HTTPConnection`/`HTTPSConnection`
     (and cached SSLContext) on `Client` with safe close and retry on stale
     keep-alive socket for GETs.
5. **Frontend & static asset delivery**:
   - `frontend/src/library-pages.tsx`: reuse module-level `Intl.ListFormat` instead
     of constructing a new instance per Feed row.
   - `backend/hosting/http.py`: cache in-memory gzipped responses for static
     `/assets/*.js` and `/assets/*.css` when the client sends
     `Accept-Encoding: gzip`, preserving `Cache-Control: no-store`,
     `Vary: Accept-Encoding`, path-traversal checks, and zero compression on
     dynamic/authenticated API responses. (Route-level `React.lazy` + `Suspense`
     was tested and rejected because React 19's Suspense fallback throttling
     regressed real Headless Chromium navigation to `/repos/:id` and PR review
     from ~105 ms to ~805 ms; serving the single bundle gzipped achieves a 3.4x
     wire-size reduction with zero navigation penalty.)

## Invariants and non-goals

- Preserve all authorization, token scoping, revocation, visibility version
  rechecks, CSRF, `no-store` headers, size/count bounds, idempotent replay
  receipts, merge/receive recovery, cancellation, and API/CLI contracts.
- Keep `synchronous=FULL` and `BEGIN IMMEDIATE` for all SQL writes; do not add
  incompatible migrations that break `test_upgrade.py` or `tests/upgrade.py`.
- No speculative refactors or feature additions.

## Acceptance checks

1. Reproducible benchmark `tests/perf_bench.py` run before (baseline) and after
   on identical `--scale typical` and `--scale large` workloads with repeated
   samples, reporting cold/warm timings, speedups, RSS memory, and payload
   correctness assertions.
2. Backend unit & integration tests: `uv run --locked python manage.py test`
   and `makemigrations --check --dry-run`.
3. CLI tests: `backend/.venv/bin/python -m unittest discover -s cli/tests`.
4. Frontend checks: `bun run typecheck`, `bun run test` (unit + build +
   Playwright specs).
5. End-to-end & recovery suites: `tests/upgrade.py`, `tests/acceptance.py`
   (including `--personal`, `--landing`, `--tooling`, `--browser`),
   `tests/distribution.py --browser`, `tests/receive.py --personal`.

## Problems

1. `permissions(actor, repo)` initially evaluated `repo.direct` eagerly before
   checking `repo.owner_id == actor.user.pk`, which raised `AttributeError` on
   newly created unannotated `Repository` instances in `POST /api/v1/repos`.
   Fixed by short-circuiting on `repo.owner_id == actor.user.pk`.
2. `Publication.outcome()` initially used `for-each-ref` via `refs_map()`, which
   silently skips unreadable/corrupt loose refs instead of failing like
   `show-ref --exists`. Caught by `test_unreadable_evidence_never_proves_absence`;
   restored `show-ref --exists` in `Publication.ref()` and `outcome()` while
   keeping batched `refs_map()` for `comparison()` and `evidence()`.
3. Lazy CLI submodule imports initially relied on `cli/` remaining on `sys.path`,
   which broke `test_tooling.py` when tests popped `cli/` after `import gp`.
   Fixed by temporarily ensuring `cli/` is on `sys.path` inside `_Lazy` and
   `gp_accounts._worktree()`.
4. Route-level `React.lazy` + `<Suspense>` reduced initial JS chunk size to
   453 KB (141 KB gzip), but live Headless Chromium profiling revealed React 19
   Suspense fallback throttling added ~700 ms to `/repos/:id` and PR review
   navigation (~105 ms -> ~805 ms). Reverted `React.lazy` and kept static asset
   gzip delivery in `http.py` (707 KB -> 208 KB over the wire, 3.4x smaller)
   with zero navigation delay.

5. Independent Sol review found that a first anonymous read could start
   before the SQLite connection was initialized. A connection kept idle
   by the server could also lose the next CLI write. First-use and idle
   connection tests now cover both fixes. Writes always open a fresh socket.
6. Batch reads needed exact fallbacks for broken refs. A follow-up check
   showed that an unreadable current branch could obscure historical
   evidence. Verify the retained evidence independently. Defer PR lifecycle
   reads through reconciliation, use a subquery for unpublished merges,
   preserve the CLI option separator and vary static responses on encoding.
7. Context7 was quota-limited. The installed, locked Django source confirmed
   the SQLite connection initialization order.

## Verification

One Neon worker implemented the changes. Two independent Sol reviews
and a focused recheck led to regression tests and the fixes above. The
post-review run passed 313 Django tests including operator sandbox cases,
187 CLI tests and both benchmark scales. The benchmark now uses disposable
accounts and homes, ignores proxies and verifies repeated CLI and static
responses. See docs/performance.md for the before and after measurements.
The frontend worker checks passed 37 unit and 192 headless browser tests.
The HTTPS and interrupted receive checks passed, including the surviving
Git writer lock. A 63 MiB fork completed in 2.59 s. Four 16 MiB transfers
and a comment completed in 2.69 s with 322.4 MiB peak server RSS.
