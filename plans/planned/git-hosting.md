# Git hosting and code review

Build a Git hosting application grounded in the GitHub research. The first milestone
must demonstrate a real repository workflow that a developer can reproduce locally.
Keep the current research intact and use the template selectively.

1. Collect independent architecture and frontend proposals from Astra.
2. Reconcile the proposals and confirm the first release boundary. Ask Astra,
   Neon and Opus to review the same design before starting implementation.
3. Assign the agreed work to Astra workers. Keep frontend-design active for UI work.
4. Integrate and exercise the web, Git and API contracts. Have Sol review the
   integrated changes, resolve verified findings and rerun affected checks.

## Problems

The research moved into docs/github-research before planning. The seven files
match the committed originals byte for byte. Keep this move outside implementation
commits.

## Confirmed scope and acceptance

The user chose private repositories on a self-hosted loopback server, Git
over HTTP, browsing, pull requests and review through the web and CLI.
Use real local repositories and disposable accounts. No public deployment.

- Create a private repository. Push a main branch and a topic branch from a
  normal Git client. A second authorized account can clone and fetch both.
- Browse a nested source file on each branch through the website and CLI.
  A failed load must look different from an empty repository.
- Open a pull request from one client, inspect its diff and comment from the
  other. Reload and verify the same author, revision and comment. Repeat in
  the opposite direction.
- Revoke the second account's only grant. Previously valid credentials
  must no longer give access to new requests through any client, including
  an existing clone's next fetch. The owner's access must still work.
- Check browser navigation and keyboard use at desktop and phone widths.
  Exercise a failed comment and confirm the draft survives without a duplicate.

The research move was committed separately with permission in 2599fe4.
Context7 reported an exhausted monthly quota. Use upstream documentation
and check the relevant behavior against installed tools.

## Work split

Review docs/architecture.md, docs/frontend.md and docs/contract.md together.
The first two summarize the independent read-only Astra proposals. The contract
settles shared wire types. Keep the application loopback-only and document
bounds. A review means inspecting the diff and leaving a revision-bound
comment. No merge button, inline threads, public signup or external deployment.

After council agreement, assign separate worktrees for backend/ (Django,
storage, access, Git, reviews, tests), frontend/ (frontend-design, UI,
production build, interaction tests) and cli/ (Python client and tests).
Integrate the backend first, then each client when ready. The parent owns top-level setup, documentation,
cross-client verification and the review ledger. Use fresh Sol reviews
for server correctness and client integration.

## Council decisions

Round 1 reviewed 3256db3. Astra scored 7/10. Accepted all three findings.

- A push can race the database write. Define freshness at the Git tip
  check and store exactly those IDs, even if a push follows immediately.
- A missing branch must preserve discussion. Return a comparison conflict
  after checking access, separate from losing repository access.
- A string alone did not specify the two diff gutters. Use unified Git
  patches, an unsupported kind and the shared change.diff fixture.

Opus scored 6/10. Accepted numeric IDs for direct links, exact sizes and
errors, a shared patch format, and a reproducible build and test layout.
The patch format overlaps Astra's finding. Removed the redundant Open label
since there is no lifecycle transition. Branch links follow the branch and
display the returned ID. Comparison failure is already distinct from denial.

A disposable transport probe on Linux used Git 2.56.1, Python 3.13, Django
5.2.20 and Waitress 3.0.2. With http.postBuffer set to 65536, the trace
confirmed chunked transfer. Django received 2,098,188 bytes on the main RPC
and the remote tip matched the source. Repeat through the authenticated
implementation. This probe did not test permissions or the finished server.

Neon scored 7/10. Accepted all four contract concerns. The contract now
names the JSON errors, limits and preview states, distinguishes missing
and changed comparisons, scopes replay keys per actor and operation, and
names CLI flags. Readers can comment but cannot open new pull requests.
Use one comparison_unavailable code for either missing branch or missing
ancestor because both clients take the same recovery action. The client
fixtures and build layout let each worker start independently. Defer the
executable end-to-end script until the operator and CLI commands exist.

## Integration layout

Use Python 3.13 with uv and a locked backend environment. Run Django 5.2
through Waitress 3 on loopback. Backend owns backend/manage.py, including a
serve command that takes --port. Use GIT_PLATFORM_DATA for a private state
directory. Serve frontend/dist/assets under /assets/ and the built index for
web routes. Never fall through to the index on API, asset or Git errors.

Use Bun 1.4.5, Node 26 and Vite for frontend/dist. Keep local fonts in the
bundle. Use Python 3.13 standard library for cli/gp.py. Use the response
examples in docs/fixtures/responses.json for client tests. Keep environment
and build ignores within each worker's directory.

- Backend runs uv sync --locked, uv run python manage.py test and
  uv run python manage.py makemigrations --check --dry-run in backend.
- Frontend runs bun install --frozen-lockfile, bun run typecheck,
  bun run test and bun run build in frontend. Use Playwright Chromium
  for headless integration on disposable data.
- CLI runs python3 -m unittest discover -s cli/tests from the project root.
- Parent runs the integrated acceptance sequence above after all three
  builds exist. Use an isolated data directory and port, exercise a 2 MiB
  incompressible push with a 64 KiB post buffer, compare the resulting ref
  and stop the server on all exits. No live accounts or external services.

## Approval and implementation handoff

All three members agreed to proceed on 59afadf. Astra scored 10/10,
Neon 9/10 and Opus 8/10. For a path outside a valid comparison use
404 path_not_found. Pin CLI verification to Python 3.13 via uv. These
clarifications use the existing error table and runtime.

Use these commands for integration. Run the management commands from
backend with uv run python manage.py. Use stdin for noninteractive test
passwords and print a newly issued token to the operator only once.

- create_user USER --password-stdin
- issue_token USER
- revoke_token USER (revoke all of this user's tokens)
- grant OWNER/REPO USER reader or writer
- revoke OWNER/REPO USER
- serve --port PORT

Use cli/gp.py --json before the command name. Pass repository IDs and
pull request numbers as positional arguments in that order. Use repo list,
repo create NAME, branches ID, tree ID --ref REF --path PATH, blob with
the same arguments, pr list ID, pr create ID --base REF --head REF
--title TITLE --body BODY, pr show ID NUMBER, pr files ID NUMBER,
pr patch ID NUMBER --path PATH and pr comment ID NUMBER --body BODY.
Patch and comment require the two OID flags. Accept --request-id for
both PR creation and comments.

## Integrated behavior

The backend (b150697) and CLI (861ab17) were ready together. Their paths
are independent of the web build, so both landed before the frontend.
The real CLI and authenticated Git test passed on 088e807, including a
2 MiB transfer, read-only access, push followed by comment replay, stale
revision rejection, grant removal, an existing clone's denied fetch and a
stopped-server restore. Browser checks and independent Sol reviews remain.
