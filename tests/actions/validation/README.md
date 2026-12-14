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

If the workflow named on the command line is missing, the command exits 2.
If the workflow exists but refers to a missing local action, it exits 1 and
points to the offending `uses` line.

For a refusal, look at `diagnostics`. Each entry names the source file,
one-based line and column, logical path, key, reason and capability. Invalid
input takes precedence when both kinds of issue occur. To see a refusal in a
job whose condition is false, run this example.

```sh
node tests/actions/validation/validate.mjs tests/actions/spike/repos/negative \
  .github/workflows/unsupported-on-skipped-branch.yml
```

Expect exit 1 and a diagnostic for `jobs.never.services` on line 14. Changing
the condition cannot make a service available.

## What the result covers

The checker uses the pinned GitHub workflow and action schemas. It checks
expression syntax without evaluating runtime values. It follows local calls
from the repository root, including reusable workflows and composite action
steps. Each local action directory needs exactly one of `action.yml` and
`action.yaml`. Node action metadata can be checked without loading its scripts.

The profile includes push, manual dispatch and local workflow calls with the
literal `ubuntu-latest` label for ordinary jobs. Permissions, concurrency,
job timeouts, environments, services and other runner pools are outside
this profile. The `files` array records byte counts and SHA-256 digests of
the YAML sources. The `pins` array records the reviewed external action
references and commits. The checker never downloads those actions.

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
