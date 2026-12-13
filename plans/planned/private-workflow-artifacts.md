# Private workflow artifacts

A successful build currently discards its files. Keep declared output private
until a reader downloads it or a publisher explicitly copies it to a release.
Astra owns the change on `feat/private-workflow-artifacts` based on the demo
launcher at be4b711. Sol independently reviews the integrated changes.

## Contract

- Add an optional command property `artifact` with a portable filename.
  The trusted step helper reads only that single regular file under its own
  /tmp after exit zero. Keep the source read-only, the step network disabled,
  and binary bytes separate from logs. Reject missing, empty, oversized or
  nonregular output. Cap a step at 8 MiB and a run at 16 MiB. Require unique
  names after expansion. Existing commands and run responses stay unchanged.
- Repository members can read the default output, even on a public project.
  For a smaller audience the owner can bind an output to an active Hybrid
  space and its reviewed audience version. Check that binding on publication.
  Keep space identifiers out of other members' workflow responses. Space files
  follow current space roles. A project grant alone cannot open them.
  Workflows still use ordinary Git sources. Private space Git and credentials
  never enter the job. Logs and commands remain readable by project members.
- Publish all outputs together only after runner cleanup and final claim,
  source and access checks. Keep immutable bytes below DATA/artifacts, including
  demo/data/artifacts, with run-linked metadata in SQLite. Verify size and
  SHA-256 before serving a download and recheck authorization. Enforce expiry
  on reads independently of cleanup. Default to 30 days and 128 MiB per
  repository with operator overrides. Reclaim expired and interrupted files.
- Expose separate metadata and binary endpoints in the API catalog. The run
  page displays filename, size, digest, audience, expiry and a verified
  download. The space Files page serves its own audience. Handle loading,
  unavailable, expired and denied states without retaining stale links.
  Confirm release, audience and checksum before copying an ordinary artifact
  to a release at the exact tested commit. Reuse existing publish permissions,
  idempotency, quotas and audit. Never automatically publish space output.
- Ship the additive migration, workers, API, web and CLI validators together.
  Stop old workers before enabling declarations. Back up the full installation.
  Refuse a downgrade that loses artifacts or leaves incompatible definitions.

## Verification

Run focused model, API, runner, CLI and browser checks. Cover private, public
and Hybrid access, membership and seat loss, audience changes, corrupt or
expired downloads, interrupted jobs, quota failure, replay, stale publication
and workflows without artifacts. Exercise a real sandbox and download in the
disposable demo. Inspect desktop and phone views, document settings and
restore behavior, review Sol's findings and rerun affected checks.

## Problems
