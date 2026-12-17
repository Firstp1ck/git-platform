import { useContext, useState } from "react";
import { Link, useLocation, useParams, useSearchParams } from "react-router";
import { Access, positiveId, useRead, type Failure, type Repo } from "./api";
import { unsupported } from "./automation";
import { shortSha } from "./action-policy";
import {
  elapsed,
  formatDuration,
  matchReviews,
  pendingReviews,
  runDetail,
  runsPage,
  consistentPage,
  stepPhases,
  tone,
  waitingForReview,
  words,
  type Attempt,
  type AttemptSummary,
  type Job,
  type Review,
  type Run,
  type Step,
} from "./action-runs";
import { StepAnnotations } from "./actions-annotations";
import { ReviewDecisions, useRunWrite } from "./actions-reviews";
import { RunControl } from "./actions-run-control";
import { DependencyGraph } from "./actions-graph";
import { RunArtifacts } from "./actions-artifacts";
import { Refresh } from "./actions";
import { cursor, signIn } from "./routes";
import { LeaveGuard, CopyValue, Loading, Missing, Pages, Person, Problem, Timestamp } from "./ui";
import "./actions.css";
import "./actions-runs.css";

const jobNote =
  "This list shows jobs from the latest attempt in the order they were recorded. It does not show dependencies.";

function Status({ value }: { value: string }) {
  return <strong className={"outcome " + tone(value)}>{words(value)}</strong>;
}
function Reason({ value }: { value: string }) {
  return value ? <span className="subtle">{words(value)}</span> : null;
}
function suffix(before: string | null) {
  return before ? "?before=" + before : "";
}

/** Shown instead of the Actions run pages to guests and signed-in people who are not members. */
export function ActionRunsUnavailable({
  signedIn,
  denied,
}: {
  signedIn: boolean;
  denied?: boolean;
}) {
  const location = useLocation();
  return (
    <p role="alert">
      {signedIn ? (
        <>
          Only repository members can view Actions runs. {denied && "Refresh access to try again."}
        </>
      ) : (
        <>
          Sign in as a repository member to view Actions runs.{" "}
          <Link to={signIn(location)}>Sign in</Link>
        </>
      )}
    </p>
  );
}

function Actors({ latest }: { latest: Attempt }) {
  return latest.actor === latest.triggering_actor ? (
    <>by {latest.actor}</>
  ) : (
    <>
      requested by {latest.actor} · attempt by {latest.triggering_actor}
    </>
  );
}

/** Paged YAML Actions runs. Callers must render it only for confirmed members. */
export function ActionRunsList({ repo }: { repo: Repo }) {
  const root = "/repos/" + repo.id;
  const path = root + "/actions/runs";
  const { generation, checking } = useContext(Access);
  const [params] = useSearchParams();
  const before = cursor(params);
  // A request made during a permission check could show data the check is about to revoke.
  const list = useRead(checking ? null : path + suffix(before), runsPage, true, null, {
    version: generation,
  });
  const legacy = unsupported(list.error);
  const data =
    list.data && consistentPage(list.data, before ? Number(before) : null) ? list.data : undefined;
  return (
    <div className="automation action-policies action-runs stack">
      <div className="heading">
        <h1>Actions runs</h1>
        <div className="row">
          <Link to={root + "/actions"}>Actions policies</Link>
          <Refresh label="Refresh Actions runs" />
        </div>
      </div>
      <p className="hint">
        YAML workflow runs, newest first. Native runs stay on the{" "}
        <Link to={root + "/runs"}>Runs</Link> page.
      </p>
      {legacy ? (
        <p className="notice" role="status">
          Actions runs are unavailable on this server.
        </p>
      ) : (
        list.error && <Problem error={list.error} retry={list.retry} />
      )}
      {!list.data && !list.error && <Loading>Loading Actions runs</Loading>}
      {list.data && !data && (
        <p role="alert">
          The server returned an inconsistent page of Actions runs. Nothing is shown.
        </p>
      )}
      {data && (
        <section className="panel" aria-labelledby="action-runs-title">
          <h2 className="sr" id="action-runs-title">
            Recorded runs
          </h2>
          {!data.items.length ? (
            <p className="pad">
              {before ? "No older Actions runs." : "No Actions runs recorded yet."}
            </p>
          ) : (
            <ol className="action-run-rows">
              {data.items.map((item) => (
                <RunRow key={item.id} item={item} href={path + "/" + item.id + suffix(before)} />
              ))}
            </ol>
          )}
          <Pages path={path} label="Actions run pages" before={before} next={data.next} />
        </section>
      )}
    </div>
  );
}

function RunRow({ item, href }: { item: Run; href: string }) {
  const latest = item.latest_attempt;
  const label = "action-run-path-" + item.id;
  return (
    <li className="run-item">
      <div className="stack tight">
        <Status value={item.status} />
        <Reason value={item.reason} />
      </div>
      <div className="stack tight">
        <span>
          <Link to={href} aria-describedby={label}>
            <strong>Run #{item.number}</strong>
          </Link>{" "}
          <span className="subtle">· ID {item.id}</span>
        </span>
        <bdi className="policy-path" id={label}>
          {item.path}
        </bdi>
        <span className="subtle">
          {item.event_name}
          {latest && (
            <>
              {" "}
              · {latest.trigger_kind} · <Actors latest={latest} />
            </>
          )}
        </span>
      </div>
      <div className="stack tight">
        <span>
          {latest ? "Attempt " + latest.attempt_number : "No attempt recorded"}
          {latest && latest.jobs.length > 0 && (
            <span className="subtle">
              {" "}
              · {latest.jobs.length} {latest.jobs.length === 1 ? "job" : "jobs"}
            </span>
          )}
        </span>
        <span>
          Commit{" "}
          <code title={item.source_commit} aria-label={"Commit " + item.source_commit}>
            {shortSha(item.source_commit)}
          </code>
        </span>
        <Timestamp date={item.created_at} />
      </div>
    </li>
  );
}

export function ActionRunPage({ repo }: { repo: Repo }) {
  const { user } = useContext(Access);
  const { runId } = useParams();
  // Larger IDs would round in JavaScript and could name another run.
  if (!runId || !positiveId.test(runId) || String(Number(runId)) !== runId) return <Missing />;
  return (
    <RunDetail
      key={JSON.stringify([repo.id, runId, user, repo.role, repo.can_push])}
      id={runId}
      repo={repo}
    />
  );
}

function RunDetail({ id, repo }: { id: string; repo: Repo }) {
  const root = "/repos/" + repo.id;
  const api = root + "/actions/runs/" + id;
  const { generation, checking, user } = useContext(Access);
  const [params] = useSearchParams();
  const before = cursor(params);
  const result = useRead(checking ? null : api, runDetail, true, null, { version: generation });
  const item = result.data?.id === Number(id) ? result.data : undefined;
  const write = useRunWrite();
  const current = checking || result.error || result.refreshing ? undefined : item;
  const waiting = waitingForReview(current?.latest_attempt ?? null).length > 0;
  // A review list is read only for a job that waits on one, and is keyed to this attempt.
  const reviews = useRead(
    waiting && !checking ? api + "/pending_deployments" : null,
    pendingReviews,
    false,
    String(current?.latest_attempt?.id),
    { version: generation },
  );
  const matched = reviews.data && current ? matchReviews(current, reviews.data) : undefined;
  const lookup: ReviewLookup = reviews.error
    ? { kind: "error", error: reviews.error, retry: reviews.retry }
    : matched === null
      ? { kind: "stale" }
      : matched
        ? { kind: "listed", items: matched }
        : { kind: "loading" };
  return (
    <div className="automation action-policies action-runs stack">
      <div className="row">
        <Link to={root + "/actions/runs" + suffix(before)}>Back to Actions runs</Link>
        <Refresh className="push" label="Refresh run" />
      </div>
      {result.error && (
        <Problem
          error={{
            ...result.error,
            message:
              result.error.code === "bad_response"
                ? "The server returned an unexpected response."
                : "Could not load the run.",
          }}
          retry={result.retry}
        >
          {unsupported(result.error) &&
            "This run could not be found. Check the run ID or server support."}
        </Problem>
      )}
      <LeaveGuard
        active={write.locked}
        message="Leaving discards the original request ID. The operation may still finish."
      />
      {item && <Summary item={item} root={root} />}
      {user && repo.role !== "visitor" && repo.can_push && (
        <RunControl write={write} user={user} api={api} item={current} />
      )}
      {user && repo.role !== "visitor" && (
        <ReviewDecisions api={api} write={write} run={current} list={reviews.data} />
      )}
      {user && repo.role !== "visitor" && (
        <DependencyGraph key={"graph:" + user} api={api} item={current} />
      )}
      {user &&
        repo.role !== "visitor" &&
        !checking &&
        item &&
        !result.error &&
        !result.refreshing && (
          <RunArtifacts key={"artifacts:" + user} api={api} run={item} writer={repo.can_push} />
        )}
      {!item ? (
        result.data ? (
          <p role="alert">The server returned a different run. Nothing is shown.</p>
        ) : (
          !result.error && <Loading>Loading run</Loading>
        )
      ) : (
        <>
          {item.latest_attempt && <Jobs lookup={lookup} latest={item.latest_attempt} api={api} />}
          <History attempts={item.attempts} />
        </>
      )}
    </div>
  );
}

function Summary({ item, root }: { item: Run; root: string }) {
  const latest = item.latest_attempt;
  return (
    <section className="panel pad stack" aria-labelledby="action-run-title">
      <div className="row">
        <Status value={item.status} />
        <h1 id="action-run-title">Run #{item.number}</h1>
        <span className="subtle">ID {item.id}</span>
      </div>
      <bdi className="policy-path">{item.path}</bdi>
      {item.reason && <span>Reason · {words(item.reason)}</span>}
      {item.status === "cancelling" && (
        <p className="notice">Cancellation was requested. Jobs stop when their runners confirm.</p>
      )}
      {item.status === "recovery_required" && (
        <p className="notice">An operator must reconcile this run before it can continue.</p>
      )}
      {item.status === "rejected" && (
        <p className="notice">The server did not admit this run, so no jobs were created.</p>
      )}
      <dl className="facts">
        <dt>Event</dt>
        <dd>
          {item.event_name}
          {latest && " · " + latest.trigger_kind}
        </dd>
        <dt>Commit</dt>
        <dd>
          <CopyValue label="run commit" value={item.source_commit} />
        </dd>
        <dt>Created</dt>
        <dd>
          <Timestamp date={item.created_at} />
        </dd>
        {latest ? (
          <>
            <dt>Requested by</dt>
            <dd>
              <Person user={latest.actor} />
            </dd>
            <dt>Latest attempt by</dt>
            <dd>
              <Person user={latest.triggering_actor} />
            </dd>
            <dt>Latest attempt</dt>
            <dd>
              Attempt {latest.attempt_number} of {item.attempt_count} · admission{" "}
              {latest.admission_id} · <Timestamp date={latest.created_at} />
            </dd>
            <dt>Policy</dt>
            <dd>
              {latest.policy_id !== null ? (
                <Link to={root + "/actions/" + latest.policy_id}>
                  Version {latest.policy_version} · Policy #{latest.policy_id}
                </Link>
              ) : (
                "None recorded"
              )}
            </dd>
            <dt>Engine</dt>
            <dd>
              <code>{latest.engine_revision}</code>
            </dd>
            <dt>Inputs</dt>
            <dd>
              {latest.input_count
                ? latest.input_count +
                  (latest.input_count === 1 ? " input" : " inputs") +
                  " (values hidden)"
                : "None"}
            </dd>
            {latest.diagnostic_count > 0 && (
              <>
                <dt>Diagnostics</dt>
                <dd>{latest.diagnostic_count} recorded</dd>
              </>
            )}
          </>
        ) : (
          <>
            <dt>Attempts</dt>
            <dd>None recorded</dd>
          </>
        )}
      </dl>
    </section>
  );
}

function Jobs({ lookup, latest, api }: { lookup: ReviewLookup; latest: Attempt; api: string }) {
  const [params] = useSearchParams();
  return (
    <section className="panel pad stack" aria-labelledby="action-run-jobs">
      <h2 id="action-run-jobs">Jobs · attempt {latest.attempt_number}</h2>
      <p className="hint">{jobNote}</p>
      {!latest.jobs.length ? (
        <span>No jobs recorded for this attempt.</span>
      ) : (
        <ol className="action-jobs" aria-labelledby="action-run-jobs">
          {latest.jobs.map((job) => (
            <JobRow
              key={job.id}
              job={job}
              lookup={lookup}
              logPath={api + "/jobs/" + job.id + "/logs" + suffix(cursor(params))}
            />
          ))}
        </ol>
      )}
    </section>
  );
}

type ReviewLookup =
  | { kind: "loading" }
  | { kind: "stale" }
  | { kind: "error"; error: Failure; retry: () => void }
  | { kind: "listed"; items: Map<number, Review[]> };

function JobRow({ job, lookup, logPath }: { job: Job; lookup: ReviewLookup; logPath: string }) {
  const [expanded, setExpanded] = useState(false);
  const heading = "action-job-" + job.id;
  const duration = elapsed(job.started_at, job.finished_at);
  const pending = job.status === "waiting" && job.reason === "environment_pending";
  return (
    <li className="action-job stack tight" aria-labelledby={heading}>
      <div className="row">
        <Status value={job.status} />
        <h3 id={heading}>
          <bdi className="policy-path">{job.name}</bdi>
        </h3>
        {job.reused_from !== null && <span className="action-tag">Reused</span>}
      </div>
      <dl className="facts">
        <dt>Job</dt>
        <dd>
          <code>{job.job_id}</code> · ID {job.id}
          {job.call_path !== "." && (
            <>
              {" "}
              · call <code>{job.call_path}</code>
            </>
          )}
        </dd>
        {job.matrix_key && (
          <>
            <dt>Matrix</dt>
            <dd>
              <code>{job.matrix_key}</code>
            </dd>
          </>
        )}
        <dt>State</dt>
        <dd>
          {words(job.status)}
          {job.conclusion && " · conclusion " + job.conclusion}
          {job.reason && " · " + words(job.reason)}
          {job.cancel_requested && " · cancellation requested"}
        </dd>
        <dt>Runner label</dt>
        <dd>
          <code>{job.runner_label || "none"}</code>
        </dd>
        {job.reused_from !== null && (
          <>
            <dt>Reused</dt>
            <dd>
              Kept from job ID {job.reused_from} of an earlier attempt. Its steps and logs belong to
              that job.
            </dd>
          </>
        )}
        <dt>Time</dt>
        <dd>
          {job.started_at ? (
            <>
              Started <Timestamp date={job.started_at} />
            </>
          ) : job.finished_at ? (
            <>
              Finished <Timestamp date={job.finished_at} />
            </>
          ) : (
            "Not started"
          )}
          {job.started_at && job.finished_at && (
            <>
              {" "}
              · finished <Timestamp date={job.finished_at} />
            </>
          )}
          {duration !== null && " · " + formatDuration(duration)}
        </dd>
        {job.claim_generation > 0 && (
          <>
            <dt>Cleanup</dt>
            <dd>
              {job.cleanup_verified ? "Verified" : "Not verified"} · claim {job.claim_generation}
            </dd>
          </>
        )}
        <dt>Logs</dt>
        <dd>
          {job.logs_available && (
            <>
              <Link to={logPath}>
                View log<span className="sr"> for job {job.id}</span>
              </Link>
              {" · "}
            </>
          )}
          {job.logs_available ? (
            job.log_expires_at ? (
              <>
                Available until <Timestamp date={job.log_expires_at} />
              </>
            ) : (
              "Available"
            )
          ) : job.logs_expired ? (
            "Expired"
          ) : (
            "Not published"
          )}
        </dd>
      </dl>
      {pending && <ReviewState lookup={lookup} job={job} />}
      {job.steps.length > 0 ? (
        <details
          className="action-steps"
          onToggle={(event) => setExpanded(event.currentTarget.open)}
        >
          <summary>
            Steps · {job.steps.length}
            <span className="sr"> for {job.name}</span>
          </summary>
          <ol>
            {ordered(job.steps).map((step) => (
              <StepRow key={step.phase + "\0" + step.ordinal} step={step} expanded={expanded} />
            ))}
          </ol>
        </details>
      ) : (
        <span className="subtle">No steps recorded.</span>
      )}
    </li>
  );
}

// The server orders steps by phase name; people read them in execution order.
function ordered(steps: Step[]) {
  return steps
    .map((step, index) => ({ step, index }))
    .sort(
      (a, b) =>
        stepPhases.indexOf(a.step.phase) - stepPhases.indexOf(b.step.phase) || a.index - b.index,
    )
    .map(({ step }) => step);
}

function StepRow({ step, expanded }: { step: Step; expanded: boolean }) {
  const duration = elapsed(step.started_at, step.finished_at);
  const result = step.conclusion || step.outcome;
  return (
    <li className="action-step">
      <Status value={step.status} />
      <div className="stack tight">
        <span>
          <bdi className="policy-path">{step.name || "Unnamed step"}</bdi>
          {step.step_id && (
            <>
              {" "}
              <code className="policy-path">{step.step_id}</code>
            </>
          )}
        </span>
        <span className="subtle">
          {step.phase} {step.ordinal}
          {result && " · " + words(result)}
          {step.exit_code !== null && " · exit " + step.exit_code}
          {step.signal_num !== null && " · signal " + step.signal_num}
          {duration !== null && " · " + formatDuration(duration)}
          {step.output_count > 0 &&
            " · " + step.output_count + (step.output_count === 1 ? " output" : " outputs")}
        </span>
        {expanded && step.annotations !== undefined && <StepAnnotations items={step.annotations} />}
      </div>
    </li>
  );
}

function ReviewState({ lookup, job }: { lookup: ReviewLookup; job: Job }) {
  const unknown = "This does not mean the job was approved.";
  if (lookup.kind === "loading") return <Loading>Checking pending reviews</Loading>;
  if (lookup.kind === "error")
    return (
      <Problem
        error={{ ...lookup.error, message: "The review lookup failed." }}
        retry={lookup.retry}
      >
        {unsupported(lookup.error)
          ? "Pending reviews are unavailable. " + unknown
          : "Could not load pending reviews. " + unknown}
      </Problem>
    );
  if (lookup.kind === "stale")
    return (
      <p className="notice">
        The review list belongs to another attempt. Refresh the run to check again. {unknown}
      </p>
    );
  const items = lookup.items.get(job.id);
  if (!items?.length)
    return (
      <p className="notice">
        Waiting for an environment, but no pending review was listed for this job. {unknown}
      </p>
    );
  return (
    <ul className="action-reviews" aria-label={"Pending reviews for " + job.name}>
      {items.map((review) => (
        <li key={review.id} className="notice stack tight">
          <span>
            Waiting for review in <strong className="policy-path">{review.environment}</strong>
          </span>
          {review.wait_timer_ends_at && (
            <span>
              Wait timer ends <Timestamp date={review.wait_timer_ends_at} />
            </span>
          )}
          <span>
            Expires <Timestamp date={review.expires_at} />
          </span>
          <span className="subtle">
            {review.current_user_can_approve
              ? "Your account is a reviewer who may decide this request."
              : "Your account cannot decide this request."}
          </span>
        </li>
      ))}
    </ul>
  );
}

function History({ attempts }: { attempts: AttemptSummary[] }) {
  return (
    <section className="panel pad stack" aria-labelledby="action-run-history">
      <h2 id="action-run-history">Attempt history</h2>
      {!attempts.length ? (
        <span>No attempts recorded.</span>
      ) : (
        <ol className="policy-list" aria-labelledby="action-run-history">
          {attempts.map((row, index) => (
            <li key={row.id} className="row">
              <Status value={row.status} />
              <strong aria-current={index === 0 ? "true" : undefined}>
                Attempt {row.attempt_number}
                {index === 0 && " (latest)"}
              </strong>
              <span className="subtle">
                {row.reason && words(row.reason) + " · "}admission {row.admission_id} ·{" "}
                <Timestamp date={row.created_at} />
              </span>
            </li>
          ))}
        </ol>
      )}
    </section>
  );
}
