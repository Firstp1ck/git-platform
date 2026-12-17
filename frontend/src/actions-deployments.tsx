import { useContext, useEffect, useMemo, useState } from "react";
import { Link, useLocation, useParams, useSearchParams } from "react-router";
import { Access, useRead, type Failure, type Repo } from "./api";
import { deploymentPage, deploymentDetail, jobResult, type Deployment } from "./action-deployments";
import { validEnvironment } from "./action-variables";
import { Refresh } from "./actions";
import { deploymentQuery, signIn, validLogId } from "./routes";
import { Loading, Missing, Pages, Timestamp } from "./ui";
import "./actions-deployments.css";

export function ActionDeployments({ repo, allowed }: { repo: Repo; allowed: boolean }) {
  const { user } = useContext(Access);
  const { id, deploymentId } = useParams();
  const location = useLocation();
  const query = deploymentQuery(location.search);
  const path = "/repos/" + repo.id + "/actions/deployments";
  if (id !== String(repo.id) || !validLogId(id) || (deploymentId && !validLogId(deploymentId)))
    return <Missing />;
  if (!query)
    return (
      <p role="alert">
        Invalid deployment filter or cursor. <Link to={path}>View all deployments</Link>
      </p>
    );
  if (!allowed)
    return (
      <p role="alert">
        {user ? (
          "Only repository members can view deployments. Refresh access to try again."
        ) : (
          <>
            Sign in as a repository member to view deployments.{" "}
            <Link to={signIn(location)}>Sign in</Link>
          </>
        )}
      </p>
    );
  return (
    <div
      className="automation action-policies deployments stack"
      key={JSON.stringify([user, id, deploymentId])}
    >
      <div className="heading">
        <h1>{deploymentId ? "Deployment #" + deploymentId : "Deployments"}</h1>
        <div className="row">
          {deploymentId ? (
            <Link to={path + location.search}>Back to deployments</Link>
          ) : (
            <Link to={"/repos/" + id + "/actions"}>Back to Actions</Link>
          )}
          <Refresh label={deploymentId ? "Refresh deployment" : "Refresh deployments"} />
        </div>
      </div>
      {deploymentId ? (
        <RecordView path={path + "/" + deploymentId} id={deploymentId} repo={repo.id} />
      ) : (
        <List path={path} {...query} />
      )}
    </div>
  );
}

function ReadError({ error, detail = false }: { error: Failure; detail?: boolean }) {
  if (error.status === 404)
    return (
      <p role="alert">
        {detail
          ? "Deployment not found. Check the deployment ID or server support."
          : "Deployment history is unavailable on this server."}
      </p>
    );
  return (
    <p role="alert">
      {error.code === "bad_response"
        ? "The server returned invalid deployment data."
        : "Could not load deployment history. Refresh to try again."}
    </p>
  );
}

function List({
  path,
  environment,
  before,
}: {
  path: string;
  environment: string | null;
  before: string | null;
}) {
  const { checking, generation } = useContext(Access);
  const { search } = useLocation();
  const [, setParams] = useSearchParams();
  const [filter, setFilter] = useState(environment ?? "");
  const [filtering, setFiltering] = useState(false);
  useEffect(() => {
    setFilter(environment ?? "");
    setFiltering(false);
  }, [search, environment]);
  const schema = useMemo(() => deploymentPage(before, environment), [before, environment]);
  const { data, error } = useRead(checking ? null : path + search, schema, false, null, {
    version: generation,
  });
  const invalid = !!filter && !validEnvironment(filter);
  return (
    <>
      <form
        className="row"
        onSubmit={(e) => {
          e.preventDefault();
          if (invalid) return;
          // Retire old links while the router is still committing the new query.
          if (before || filter !== (environment ?? "")) setFiltering(true);
          setParams(filter ? { environment: filter } : {});
        }}
      >
        <label>
          Environment
          <input
            placeholder="All environments"
            value={filter}
            onChange={(e) => setFilter(e.target.value)}
            aria-invalid={invalid}
          />
        </label>
        <button disabled={invalid}>Filter</button>
        {(environment || before) && <Link to={path}>All deployments</Link>}
      </form>
      {invalid && (
        <p role="alert">
          Use up to 255 letters, digits, dots, underscores or hyphens. Include a character other
          than a dot.
        </p>
      )}
      {filtering ? (
        <Loading>Loading deployments</Loading>
      ) : error ? (
        <ReadError error={error} />
      ) : !data ? (
        <Loading>Loading deployments</Loading>
      ) : (
        <section className="panel pad" aria-label="Deployment history">
          {!data.items.length ? (
            <p>
              {before
                ? "No older deployments."
                : environment
                  ? "No deployments for this environment."
                  : "No deployments recorded yet."}
            </p>
          ) : (
            <ol className="policy-list">
              {data.items.map((row) => (
                <li className="stack tight" key={row.id}>
                  <div className="row">
                    <Link to={path + "/" + row.id + search}>
                      <strong>Deployment #{row.id}</strong>
                    </Link>
                    <strong>{row.environment}</strong>
                    <Timestamp date={row.created_at} />
                  </div>
                  <span>
                    Latest status <strong>{row.state}</strong> · Receiver{" "}
                    <strong>{row.receiver_state ?? "No request"}</strong>
                  </span>
                  <span className="subtle">
                    {row.job} {row.matrix_key} · Run ID {row.run_id} · Attempt {row.attempt_number}{" "}
                    · by {row.actor}
                  </span>
                </li>
              ))}
            </ol>
          )}
          <Pages
            label="Deployment pages"
            path={path + (environment ? "?environment=" + environment : "")}
            before={before}
            next={data.next}
          />
        </section>
      )}
    </>
  );
}

function visibleText(value: string) {
  return value.replace(
    /[\p{Cc}\p{Cf}\p{Zl}\p{Zp}]/gu,
    (c) => "\\u" + c.codePointAt(0)!.toString(16).padStart(4, "0"),
  );
}

const sources = { server: "Server", job: "Job report", receiver: "Receiver" };
function RecordView({ path, id, repo }: { path: string; id: string; repo: number }) {
  const { checking, generation } = useContext(Access);
  const schema = useMemo(() => deploymentDetail(id), [id]);
  const { data: d, error } = useRead(checking ? null : path, schema, false, null, {
    version: generation,
  });
  if (error) return <ReadError error={error} detail />;
  if (!d) return <Loading>Loading deployment</Loading>;
  return (
    <>
      <section className="panel pad stack">
        <h2>
          {d.environment} · version {d.revision}
        </h2>
        <dl className="facts">
          <dt>Latest status</dt>
          <dd>{d.state}</dd>
          <dt>Job outcome</dt>
          <dd>{jobResult(d.statuses)?.state ?? "No final outcome recorded"}</dd>
          <dt>Receiver delivery</dt>
          <dd>{d.receiver_state ?? "No request"}</dd>
          <dt>Run</dt>
          <dd>
            <Link to={"/repos/" + repo + "/actions/runs/" + d.run_id}>Run ID {d.run_id}</Link> ·
            Original attempt {d.attempt_number}. The run may show a later attempt.
          </dd>
          <dt>Job key</dt>
          <dd>{d.job}</dd>
          <dt>Job row</dt>
          <dd>{d.job_id}</dd>
          <dt>Matrix key</dt>
          <dd>{d.matrix_key || "None"}</dd>
          <dt>Actor</dt>
          <dd>{d.actor}</dd>
          <dt>Created</dt>
          <dd>{d.created_at}</dd>
          <dt>Ref</dt>
          <dd>{d.ref || "None"}</dd>
          <dt>Commit</dt>
          <dd>
            <code>{d.sha}</code>
          </dd>
          <dt>Approval digest</dt>
          <dd>
            <code>{d.digest}</code>
          </dd>
          <dt>Reviewer</dt>
          <dd>
            {d.reviewer ?? "None"} {d.decided_at}
          </dd>
          {d.comment && (
            <>
              <dt>Review comment</dt>
              <dd>{visibleText(d.comment)}</dd>
            </>
          )}
          <dt>Environment URL</dt>
          <dd>{d.url || "None"}</dd>
        </dl>
      </section>
      <section className="panel pad stack">
        <h2>Status history</h2>
        <ol className="policy-list">
          {d.statuses.map((s, i) => (
            <li key={i} className="stack tight">
              <div className="row">
                <strong>
                  {sources[s.source]} · {s.state}
                </strong>
                <time dateTime={s.created_at}>{s.created_at}</time>
              </div>
              {s.description && <span>{visibleText(s.description)}</span>}
              {s.environment_url && <span>Environment URL · {s.environment_url}</span>}
              {s.log_url && <span>Log URL · {s.log_url}</span>}
            </li>
          ))}
        </ol>
      </section>
      {d.request && <Delivery request={d.request} />}
    </>
  );
}

function Delivery({ request: r }: { request: NonNullable<Deployment["request"]> }) {
  const resolution = r.resolution;
  return (
    <section className="panel pad stack">
      <h2>Receiver request</h2>
      <dl className="facts">
        <dt>Receiver</dt>
        <dd>{r.receiver}</dd>
        <dt>Delivery</dt>
        <dd>
          {r.state}
          {r.reason && " · " + r.reason}
        </dd>
        <dt>Requested</dt>
        <dd>{r.created_at}</dd>
        <dt>Resolved</dt>
        <dd>{r.resolved_at ?? "Not resolved"}</dd>
        <dt>Attempts</dt>
        <dd>
          {r.attempt_count} of {r.attempt_limit}
        </dd>
      </dl>
      {r.resolvable && <p>The attempt limit was reached. Delivery remains unresolved.</p>}
      <ol className="policy-list">
        {r.attempts.map((a) => (
          <li key={a.number} className="stack tight">
            <strong>
              Attempt {a.number} · {a.outcome}
              {a.http_status && " · HTTP " + a.http_status}
            </strong>
            <span>Started {a.started_at}</span>
            <span>{a.finished_at ? "Finished " + a.finished_at : "In progress"}</span>
            <span>Ledger checks · {a.checks}</span>
            {a.checked_at && (
              <span>
                Latest check · {a.check_outcome}
                {a.check_status && " · HTTP " + a.check_status} · {a.checked_at}
              </span>
            )}
          </li>
        ))}
      </ol>
      {resolution && (
        <div className="stack tight">
          <h3>Administrator resolution</h3>
          <span>
            {resolution.state} · {resolution.actor} · {resolution.created_at}
          </span>
          <span>{visibleText(resolution.comment)}</span>
        </div>
      )}
    </section>
  );
}
