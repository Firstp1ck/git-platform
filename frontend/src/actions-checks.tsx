import { Link } from "react-router";
import { useRead } from "./api";
import { actionChecks, matchesReview, type ActionCheck } from "./action-checks";
import { unsupported, visible } from "./automation";
import type { ReviewSummary } from "./landing";
import { Loading } from "./ui";
import "./actions-checks.css";

function Jobs({ items, repository }: { items: ActionCheck[]; repository: string }) {
  return items.map(({ path, job, status, reason, run_id, attempt_number, cells }) => (
    <div key={path + ":" + job} className="merge-row stack">
      <code>
        <bdi>{visible(path)}</bdi>
      </code>
      <div className="row">
        <code>{job}</code>
        <strong className={status === "success" ? "new" : status === "pending" ? "" : "old"}>
          {status}
        </strong>
        {reason && (
          <code>
            <bdi>{visible(reason)}</bdi>
          </code>
        )}
      </div>
      {run_id && (
        <div className="row">
          <Link to={repository + "/actions/runs/" + run_id}>Run ID {run_id}</Link>
          <span>Observed attempt {attempt_number}</span>
        </div>
      )}
      {!!cells.length && (
        <details>
          <summary>
            {cells.length} {cells.length === 1 ? "cell" : "cells"}
          </summary>
          {cells.map((cell) => (
            <div className="row" key={cell.matrix_key}>
              {cell.matrix_key && (
                <code>
                  <bdi>{visible(cell.matrix_key)}</bdi>
                </code>
              )}
              <span>
                {cell.status} · conclusion {cell.conclusion || "not reported"}
              </span>
            </div>
          ))}
        </details>
      )}
    </div>
  ));
}

export function ActionsChecks({
  root,
  repository,
  number,
  summary,
}: {
  root: string;
  repository: string;
  number: number;
  summary: ReviewSummary;
}) {
  const { data, error } = useRead(root + "/required_jobs", actionChecks);
  return (
    <section className="panel pad stack actions-checks" aria-labelledby="actions-checks-title">
      <h2 id="actions-checks-title">Required Actions jobs</h2>
      {unsupported(error) ? (
        <span>Required Actions jobs are unavailable on this server.</span>
      ) : error ? (
        <span role="alert">
          {error.code === "bad_response"
            ? "Invalid Actions job results."
            : "Could not load required Actions jobs."}{" "}
          Refresh the review.
        </span>
      ) : !data ? (
        <Loading>Checking required Actions jobs</Loading>
      ) : !matchesReview(data, summary, number) ? (
        <p className="notice" role="status">
          Actions results do not match this review. Refresh the review.
        </p>
      ) : !data.items.length ? (
        <span>No Actions jobs required.</span>
      ) : (
        <>
          <p>Every required job must succeed. A linked run may show a newer attempt.</p>
          <h3>Pull request</h3>
          <Jobs items={data.items} repository={repository} />
          {data.queue && (
            <>
              <h3>Queue candidate</h3>
              <span>Merge attempt #{data.queue.attempt_id}</span>
              <code>{data.queue.commit}</code>
              <code>
                <bdi>{visible(data.queue.ref)}</bdi>
              </code>
              <Jobs items={data.queue.items} repository={repository} />
            </>
          )}
        </>
      )}
    </section>
  );
}
