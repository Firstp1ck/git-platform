"""Which finished Actions artifacts of another run a job may read through the REST API.

download-artifact with `run-id` and `github-token` lists a run's artifacts and downloads one by
ID through the local REST API with the job's API grant. A run's artifacts leave its own job graph
only once its latest attempt has succeeded, and only to jobs whose attempt has the same repository
visibility and mode generations as the producing attempt, so bytes made for a narrower audience
never reach a job that may publish more widely. The same rule holds for each artifact's own
producing attempt, because a partial rerun reuses jobs, and their artifacts, from attempts made
before the audience changed. Within such a run, only artifacts of jobs that succeeded are readable:
artifacts of failed or cancelled jobs are diagnostics for their own run. Each name resolves to its
newest attempt's artifact, as in the runtime service.
"""

from django.utils import timezone

from ..errors import Problem
from ..models import ActionJob, RunArtifact
from . import grants


def same_audience(reader):
    """Filter arguments limiting RunArtifact rows to producers of `reader`'s audience generations.

    `reader` is the reading job's attempt. Generations only grow, so equality excludes bytes made
    before a visibility or mode change as well as any made after the reader was admitted.
    """
    return {
        "reservation__job__attempt__visibility_version": reader.visibility_version,
        "reservation__job__attempt__mode_version": reader.mode_version,
    }


def passed_attempt(grant, run):
    """The latest attempt of `run` if `grant`'s job may read its artifacts; raises 403 otherwise."""
    latest = run.attempts.order_by("-attempt_number").first()
    if latest is None or latest.status != "succeeded":
        raise Problem(
            403,
            "artifact_run_not_passed",
            "Another run's artifacts are readable only after its latest attempt succeeded. "
            "A job reads its own run's artifacts without a run ID.",
        )
    reader = grant.job.attempt
    # A fork job's token never carries `actions: read`, so only trusted runs reach this check.
    if grants.untrusted_run(run):
        raise Problem(
            403,
            "artifact_untrusted_producer",
            "Artifacts of a fork pull request run are not readable by other runs.",
        )
    if (latest.visibility_version, latest.mode_version) != (reader.visibility_version, reader.mode_version):
        raise Problem(
            403,
            "artifact_audience_changed",
            "The repository's visibility or mode changed after that run, so its artifacts are not readable.",
        )
    return latest


def run_artifacts(grant, run):
    """Live artifacts of `run` readable by `grant`'s job, one per name, in ID order.

    Raises 403 from `passed_attempt` when the run's artifacts are not readable at all.
    """
    if run.repo_id != grant.repo_id:
        raise Problem(404, "run_not_found", "Workflow run not found.")
    attempt = passed_attempt(grant, run)
    jobs = ActionJob.objects.filter(attempt=attempt, status="succeeded").values_list("pk", "reused_from_id")
    producers = {pk for row in jobs for pk in row if pk is not None}
    rows = (
        RunArtifact.objects.select_related("reservation__job__attempt")
        .filter(
            reservation__job_id__in=producers,
            reservation__job__status="succeeded",
            purged=False,
            expires_at__gt=timezone.now(),
            **same_audience(grant.job.attempt),
        )
        .order_by("-reservation__job__attempt__attempt_number", "-pk")
    )
    seen, out = set(), []
    for row in rows:
        if row.filename not in seen:
            seen.add(row.filename)
            out.append(row)
    return sorted(out, key=lambda row: row.pk)


def find(repo, artifact_id):
    """The live or expired Actions artifact `artifact_id` of `repo`, or None. Native artifacts,
    including private space artifacts, are never returned."""
    return (
        RunArtifact.objects.select_related("reservation__job__attempt__run")
        .filter(pk=artifact_id, reservation__isnull=False, reservation__repo=repo)
        .first()
    )


def cross_run_readable(grant, row):
    """Whether `grant`'s job may still read Actions artifact `row` of another run."""
    if row.reservation_id is None or row.reservation.repo_id != grant.repo_id:
        return False
    try:
        readable = run_artifacts(grant, row.reservation.job.attempt.run)
    except Problem:
        return False
    return any(candidate.pk == row.pk for candidate in readable)
