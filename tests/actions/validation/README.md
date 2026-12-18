# Check an Actions workflow offline

Use this developer tool to check a workflow and its local YAML dependencies
without starting a job. It reads a stable directory on disk. Keep that directory
unchanged during the check. Run the tool from this checkout, outside the
repository being inspected.

## Run a check

Use Node.js 24.24.0 and npm with the four packages in the lockfile already
cached. From the Git Platform root, install the pinned dependencies and check
the [shared matrix example](../spike/repos/shared-matrix/.github/workflows/shared-matrix.yml).

```sh
npm ci --prefix tests/actions/validation --offline --ignore-scripts --no-audit --no-fund
node tests/actions/validation/validate.mjs tests/actions/spike/repos/shared-matrix \
  .github/workflows/shared-matrix.yml
```

For another repository, replace the first argument with its root directory
and the second with the repository-relative workflow path. The file must sit
directly under `.github/workflows/` and end in `.yml` or `.yaml`.

The command prints one JSON report. **Every report has `executable: false`.**
The checker cannot approve, schedule or run a job.

| Exit | Result | Meaning |
| --- | --- | --- |
| 0 | `valid` | The workflow passed the checks below. Runtime behavior remains unverified. |
| 1 | `invalid` | Fix a syntax, schema, expression, limit or local dependency error. |
| 1 | `unsupported` | A feature or reference falls outside the offline profile. |
| 2 | Command or setup error | Check the arguments, Node version and installed dependencies. |

Setup errors have an `error` object with a `code` and `reason`. A missing
workflow on the command line gives `root_not_found` and exit 2. A missing
local action in an existing workflow gives exit 1 and a diagnostic at the
offending `uses` line.

For a refusal, look at `diagnostics`. Each entry names the source file,
one-based line and column, logical path, key, reason and capability. Columns
count UTF-16 code units for decoded YAML and bytes for encoding errors.
Invalid input takes precedence when both kinds of issue occur. To see a
refusal in a job whose condition is false, run this example.

```sh
node tests/actions/validation/validate.mjs tests/actions/spike/repos/negative \
  .github/workflows/unsupported-on-skipped-branch.yml
```

Expect exit 1 and a diagnostic for `jobs.never.services` at line 14, column 5.
The missing capability is `job.services`. Changing the condition cannot make
a service available.

## What the result covers

The checker uses the pinned GitHub workflow and action schemas. It checks
expression syntax without evaluating runtime values. It follows local calls
from the repository root, including reusable workflows and composite action
steps. Each local action directory needs exactly one of `action.yml` and
`action.yaml`. Node action metadata can be checked without loading its scripts.

The profile covers unfiltered `push`, `workflow_dispatch` and local
`workflow_call`. Ordinary jobs use the literal `ubuntu-latest` label.
The checker recognizes `bash` and `sh` steps, composite actions and
`node20` or `node24` metadata. Permissions, concurrency, job timeouts,
environments, services and other runner pools fall outside this profile.

Use job-level `uses` to call a reusable workflow. Use step-level `uses` to
run an action. For example, `actions/upload-artifact@v4` in a job's `uses`
field is invalid because it lacks a workflow path. A complete remote call
such as `org/repo/.github/workflows/build.yml@v1` is unsupported.

For each local workflow call, the checker matches input names without
regard to case. It reports missing required inputs at `uses`, and unknown
names or mismatched boolean and number literals at the caller's `with` key
for that input. It leaves expression results and conversions to strings
unchecked. A skipped job still gets these checks.

The `files` array records byte counts and SHA-256 digests of the YAML sources.
It excludes scripts and other runtime files. The `pins` array records exact
matches in the [reviewed action list](../spike/harness/admission.mjs).
For example, the shared matrix resolves `actions/upload-artifact@v4` and
`actions/download-artifact@v5`. A different tag needs its own entry. The
checker never downloads actions or checks what their code does.

The [offline plan](../../../plans/planned/github-actions.md#offline-workflow-validation)
lists the file, graph and expansion limits. A successful check leaves the
[runtime compatibility results](../compatibility/manifest.json) unchanged.

## Run the tests

```sh
npm test --prefix tests/actions/validation
```

The [hand-written cases](cases.json) include expected errors in nested files.
The command tests also use the original [workflow examples](../spike/repos/)
and [expected refusals](../spike/negative/refusals.json).
