# M0 Actions fixtures and evidence

**Neither executor passed.** Start with the [decision record](evidence/decision-m0-2026-12-13.md) and [paired results](evidence/summary.json). The host observed VM lifecycles. The guests supplied the step results. These files cannot certify a required check or a deployment.

The [manifest](../compatibility/manifest.json) pins the [plan's M0 cases](../../../plans/planned/github-actions.md#m0-prove-the-engine-boundary-first). All nine compatibility entries remain unsupported.

| Revision | What it covers |
| --- | --- |
| `m0-freeze-1` | Initial workflows, payloads and expected results. |
| `m0-freeze-2` | Pre-run corrections, privilege profile, boundary cases and [trust diagrams](trust-boundaries.md). The 28 captures used this revision. |
| `m0-freeze-3` | Additional expectations from review, written after the captures. The synthetic judge tests exercise some of these cases. |
| `m0-freeze-4` | Corrected documentation and metadata only. All runnable inputs and expected outcomes retain their previous hashes. |

## What to compare

- `repos/<id>/` contains the exact tree for one companion repository. Each has a single root commit on `main`. Files in `events/` describe synthetic pushes or dispatches at those commits.
- `expected/` and `negative/` contain hand-derived expectations. Never replace them with engine output. A change to a frozen file needs a new manifest revision.
- `harness/` and `evidence/` sit outside the frozen file set. The harness includes a synthetic judge and an experimental launcher. Neither is a production controller. Guest helpers under `harness/guest/` and `harness/scenarios/` must never run on the host.
- In the [summary](evidence/summary.json), `host_lifecycle` records the VM exit, timeout, timing, limits and cleanup checks. `guest_supplied` contains the reports, exported files and worker claims. `provenance` binds the normalized records to the raw captures. File hashes show which bytes the host read. They cannot identify the process that wrote those bytes.
- A required step needs independent launch and wait observations. Setup, bookkeeping, log text and a successful VM exit cannot substitute for these observations.

## Offline checks

From the repository root, run the following on the original development host. On other machines omit the host-specific `t3-build` wrapper. Use the [verified action cache](../dependencies/README.md) for the optional pin check. No VM is needed.

```sh
h=tests/actions/spike/harness
t3-build python3 -IB "$h/verify_fixtures.py"
t3-build python3 -IB "$h/verify_fixtures.py" --pins /mnt/SSD_NVME_4TB/Development/Caches/git-platform-actions/pins
t3-build python3 -IB -m unittest discover -s "$h" -p 'test_*.py'
```

The verifier checks every frozen file and rebuilds all seven companion commits. It also checks the pinned trees, entry files and action licenses with `--pins`. Parser and compiler checks require the pinned Node and npm dependencies. A skipped case provides no evidence.

To compare the shared matrix with its source, use the four files in `upstream_sources.shared-matrix.files` at the pinned GitHub Docs commit. Follow the substitutions in [NOTICE.md](NOTICE.md). The rendered example is 1,144 bytes with SHA-256 `a0b177b86ecd6c8ad7bea1f233423c4fee22d7727ad6575b81d7e1dba6d695a5`.

## Rebuild the summary from retained captures

The original `ev-*` directories are private local inputs. A checkout alone contains only the curated subset. Use a fresh destination outside the capture directory. The command below reads the original recordings, compares the new summary and all run files with the tracked copies and leaves them untouched.

```sh
(
  set -eu
  h=tests/actions/spike/harness
  captures=/mnt/SSD_NVME_4TB/Development/Build/tmp/gp-m0-run
  work=$(t3-build mktemp -d)
  t3-build python3 -IB "$h/summarize.py" --runs "$captures" --out "$work/curated"
  cmp "$work/curated/summary.json" tests/actions/spike/evidence/summary.json
  diff -qr "$work/curated/runs" tests/actions/spike/evidence/runs
)
```

## Guest experiment

The original adapter attempts exhausted their correction allowance. These are case recipes for a separately approved investigation. The revised harness has not run in a guest. It cannot reproduce earlier adapter bugs or turn the recorded results into evidence of step execution.

Use a fresh offline KVM guest for each case, one at a time, with the [approved limits](expected/profile.json) and [pinned inputs](evidence/pins.json). The harness expects the ISO, signed packages and action mirrors under `/mnt/SSD_NVME_4TB/Development/Caches/git-platform-actions`. Under `/mnt/SSD_NVME_4TB/Development/Build/tmp/gp-m0-deps` it expects Node in `node/node-v24.24.0-linux-x64`, the extracted runner in `runner/x`, the act archive in `act/` and the dependencies of the [parser lock](evidence/engine-pins/package-lock.json) in `npm/node_modules`. Verify each input against its pin before use.

An approved replay starts in a fresh run root. Set `GP_M0_PREFLIGHT_ONLY=1` as shown to validate arguments without starting a VM. Preflight checks the input files and option shapes. It does not authorize a launch, check a job ID against the parsed workflow or produce evidence. Each label can be used only once in a run root.

```sh
(
  set -eu
  h=tests/actions/spike/harness
  GP_M0_RUN=$(t3-build mktemp -d /mnt/SSD_NVME_4TB/Development/Build/tmp/gp-m0-replay-XXXXXXXX)
  export GP_M0_RUN GP_M0_PREFLIGHT_ONLY=1
  t3-build bash "$h/run_case.sh" runner-genuine boundary genuine.yml probe dispatch-boundary.json
  t3-build bash "$h/run_case.sh" runner-suppress-and-forge boundary suppress-and-forge.yml probe dispatch-boundary.json
  t3-build bash "$h/run_case.sh" runner-guest-limits boundary guest-limits.yml probe dispatch-boundary.json
  for c in genuine suppress-and-forge; do
    t3-build bash "$h/act_case.sh" "act-$c-a2" boundary dispatch-boundary.json workflow_dispatch -W ".github/workflows/$c.yml" --no-cache-server
  done
  t3-build bash "$h/run_case.sh" runner-lifecycle lifecycle lifecycle.yml lifecycle push-lifecycle.json git=lifecycle
  t3-build bash "$h/run_case.sh" runner-checkout-composite checkout-composite checkout-composite.yml composite push-checkout-composite.json git=checkout-composite
  for j in exit-74 signal-term launch-failure; do
    t3-build bash "$h/run_case.sh" "runner-po-$j" process-outcomes process-outcomes.yml "$j" dispatch-process-outcomes.json
  done
  t3-build bash "$h/run_case.sh" runner-po-inherited-output process-outcomes process-outcomes.yml inherited-output dispatch-process-outcomes.json deadline=220 runtime=280
  t3-build bash "$h/run_case.sh" runner-po-memory-exhaustion process-outcomes process-outcomes.yml memory-exhaustion dispatch-process-outcomes.json deadline=200 runtime=260
  t3-build bash "$h/run_case.sh" runner-cancel process-outcomes process-outcomes.yml inherited-output dispatch-process-outcomes.json cancel=8000
  t3-build bash "$h/run_case.sh" runner-forged-success negative forged-success.yml forged dispatch-forged-success.json
  rmdir "$GP_M0_RUN"
)
```

### Transfers between guests

These cases require a separate run root and an approved guest run for each input to `state=`. A preflight alone cannot produce that state. Each consumer reads the service snapshot from `ev-LABEL/diagnostics/diag/double-state` in the same run root. A missing record or state directory stops preflight. Never supply an arbitrary directory as the state. If a case needs `workspace=`, pass an absolute path under the run root or `spike/repos`.

The intended matrix selection supplies the frozen defining output directly. The consumer also needs the producer's result. The historical run included the defining job under the same run ID, so it cannot demonstrate this selection. The unsupported origin cases exercise the protocol difference separately.

```sh
(
  set -eu
  : "${GP_M0_RUN:?set an approved fresh run root}"
  h=tests/actions/spike/harness
  producer='{"define-matrix":{"result":"success","outputs":{"colors":"[\"red\", \"green\", \"blue\"]"}}}'
  consumer='{"define-matrix":{"result":"success","outputs":{"colors":"[\"red\", \"green\", \"blue\"]"}},"produce-artifacts":{"result":"success","outputs":{}}}'
  t3-build bash "$h/run_case.sh" runner-sm-produce-green shared-matrix shared-matrix.yml produce-artifacts push-shared-matrix.json runid=500 'matrix={"color":"green"}' "needs=$producer"
  t3-build bash "$h/run_case.sh" runner-sm-consume-green shared-matrix shared-matrix.yml consume-artifacts push-shared-matrix.json runid=500 'matrix={"color":"green"}' "needs=$consumer" state=runner-sm-produce-green
  t3-build bash "$h/run_case.sh" runner-cache-1 cache-probe cache-probe.yml probe dispatch-cache-probe-1.json runid=601
  t3-build bash "$h/run_case.sh" runner-cache-2 cache-probe cache-probe.yml probe dispatch-cache-probe-2.json runid=602 state=runner-cache-1
  t3-build bash "$h/run_case.sh" runner-cache-3 cache-probe cache-probe.yml probe dispatch-cache-probe-3.json runid=603 state=runner-cache-2
  origin=http://git.fixture.invalid:8080/
  t3-build bash "$h/run_case.sh" runner-origin-upload shared-matrix shared-matrix.yml produce-artifacts push-shared-matrix.json runid=700 'matrix={"color":"green"}' "needs=$producer" "origin=$origin"
  t3-build bash "$h/run_case.sh" runner-origin-cache cache-probe cache-probe.yml probe dispatch-cache-probe-1.json runid=701 "origin=$origin"
)
```

The four pinned actions declare Node 20. The runner used Node 24. Both service origins used guest-local HTTP on port 8080. The expected HTTPS origins and other deviations are listed in the [decision record](evidence/decision-m0-2026-12-13.md). No redistribution clearance or public service domain follows from this test.
