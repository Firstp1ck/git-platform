# M0 fixture freeze

These files are the M0 inputs and expected results from [the Actions plan](../../../plans/planned/github-actions.md#m0-prove-the-engine-boundary-first), frozen before any adapter exists. Revision `m0-freeze-2` corrects the first freeze and adds the approved privilege profile, the boundary probes and the trust-boundary diagram. Expected files are hand-derived; nothing under `expected/` or `negative/` describes how an engine behaved.

The single index is [`../compatibility/manifest.json`](../compatibility/manifest.json). It records the upstream sources, the action pins, the companion repository commits, the fixture IDs, the SHA-256 of every file in this directory and the compatibility rows. Every row starts as `unsupported`.

## Layout

| Path | Contents |
| --- | --- |
| `repos/<id>/` | The exact tree of each disposable companion repository. Each one is a single root commit on `main`. |
| `events/` | Synthetic `push` and `workflow_dispatch` payloads that point at those commits. |
| `expected/` | Hand-derived expectations: parsed jobs, recorded outputs, selected cells, per-cell steps, absent jobs, file bytes and hashes, process outcomes, transfer requests. |
| `negative/` | Observation sequences with required verdicts, refusal cases and the ADV-01 workspace and maximum-profile invariants. |
| `trust-boundaries.md` | Controller, supervisor, engine, observer, credentials and workflow authority for each candidate, written before testing. |
| `harness/`, `evidence/` | Experiment code and measured results. They are deliberately outside the frozen file list, so their changes never alter fixture hashes. |

## Rules for using the fixtures

- Engine output and snapshots taken from the implementation are never the oracle. Compare against `expected/` and `negative/`.
- Only the trusted observer's launch and wait records and the file bytes it reads count as evidence. Guest logs, timeline records and forwarded guest telemetry are supporting data.
- Engine bookkeeping steps (job set-up, completion) are recorded separately and never satisfy an expected user step.
- Changing a fixture means a new `manifest_version` and new hashes. Don't edit expectations to match an engine.
- The maximum-privilege probes in `repos/boundary/` are frozen with their hashes. Run them only inside an approved disposable guest.

## Reproduce the freeze

Run these from the repository root. On FirstpickEOS, wrap them in `t3-build` and keep scratch under its `TMPDIR`.

1. Check every file against the manifest:

   ```sh
   python3 -I -c 'import json,hashlib,sys; m=json.load(open("tests/actions/compatibility/manifest.json")); bad=[p for p,v in m["files"].items() if hashlib.sha256(open("tests/actions/"+p,"rb").read()).hexdigest()!=v["sha256"]]; print("mismatch:",bad) if bad else print("ok",len(m["files"])); sys.exit(1 if bad else 0)'
   ```

2. Rebuild a companion commit and compare it with `companion_repositories.repositories.<id>.commit`:

   ```sh
   d=$(mktemp -d); cp -a tests/actions/spike/repos/shared-matrix/. "$d"; cd "$d"
   git init -q -b main . && git add -A
   GIT_AUTHOR_NAME="Fixture Author" GIT_AUTHOR_EMAIL=fixture@example.invalid \
   GIT_COMMITTER_NAME="Fixture Author" GIT_COMMITTER_EMAIL=fixture@example.invalid \
   GIT_AUTHOR_DATE=2026-12-13T00:00:00+00:00 GIT_COMMITTER_DATE=2026-12-13T00:00:00+00:00 \
   git -c commit.gpgsign=false commit -q -m "fixture: shared-matrix" && git rev-parse HEAD
   ```

3. Re-derive the shared matrix example. Download the four github/docs files listed under `upstream_sources.shared-matrix.files` at the pinned commit and check their hashes. In the code block under "Using an output to define two matrices", remove `{% raw %}` and `{% endraw %}` and replace the two `{% data reusables.actions.action-*-artifact %}` tags with `actions/upload-artifact@v4` and `actions/download-artifact@v5`. The result must equal `repos/shared-matrix/.github/workflows/shared-matrix.yml` (SHA-256 `a0b177b8…95a5`, 1144 bytes). As a second check, the copy-button text on the live docs page matched on 2026-12-13.

4. Verify an action pin. Run `git fetch --depth 1 <repository> <commit>`, check out `FETCH_HEAD`, then compare `git rev-parse HEAD^{tree}` and the `entry_files_sha256` values. Bundles are not vendored here.

## Provenance and gaps

See [NOTICE.md](NOTICE.md) for attribution and licenses. The manifest's `resolved_decisions` and `deviations` record how freeze-2 settled the earlier open items. All four actions declare `node20`; M0 runs them on Node 24, as the pinned runner's handler selection does. The artifact and cache code treats any `GITHUB_SERVER_URL` host other than `github.com`, `*.ghe.com` or `*.localhost` as GHES, so M0 uses `https://actions.localhost` and keeps an unsupported origin as a negative case.
