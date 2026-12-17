import { useContext, useEffect, useRef, useState } from "react";
import { Access, Failure, request } from "./api";
import { keepsAttempt } from "./action-approval";
import { refusal } from "./action-run-control";
import type { Run, PendingReviews } from "./action-runs";
import { Timestamp } from "./ui";
import {
  reviewBody,
  reviewGroups,
  reviewReceipt,
  validComment,
  type Decision,
  type Selection,
  type Submission,
  type Receipt,
} from "./action-reviews";
import "./actions-reviews.css";

// Both editors share a synchronous guard, including the interval before React renders.
export function useRunWrite() {
  const busy = useRef(false);
  const [locked, setLocked] = useState(false);
  return {
    locked,
    start(retry: boolean) {
      if (busy.current !== retry) return false;
      busy.current = true;
      setLocked(true);
      return true;
    },
    release() {
      busy.current = false;
      setLocked(false);
    },
  };
}
export type RunWrite = ReturnType<typeof useRunWrite>;

type Result =
  | { phase: "sending" | "uncertain"; submission: Submission }
  | { phase: "done"; submission: Submission; receipt: Receipt }
  | { phase: "failed"; message: string };

function describe(status: string) {
  switch (status) {
    case "approved":
      return "Approved. The job may still be waiting for its timer.";
    case "rejected":
      return "Rejected.";
    case "expired":
      return "Expired before the decision took effect.";
    case "invalidated":
      return "Invalidated because the environment or job changed.";
    default:
      return "Job already ended (" + status + "). No decision applied.";
  }
}

export function ReviewDecisions({
  api,
  write,
  run,
  list,
}: {
  api: string;
  write: RunWrite;
  run?: Run;
  list?: PendingReviews;
}) {
  const { checking, csrf, fail, checkPermissions } = useContext(Access);
  const [result, setResult] = useState<Result>();
  const sending = useRef<AbortController | null>(null);
  useEffect(() => () => sending.current?.abort(), []);
  async function send(submission: Submission, retry: boolean) {
    if (checking || !run || sending.current || !write.start(retry)) return;
    const controller = new AbortController();
    sending.current = controller;
    setResult({ phase: "sending", submission });
    try {
      const receipt = await request(api + "/pending_deployments", reviewReceipt(submission), {
        csrf,
        signal: controller.signal,
        post: reviewBody(submission),
      });
      if (controller.signal.aborted) return;
      setResult({ phase: "done", submission, receipt });
      write.release();
      checkPermissions?.();
    } catch (error) {
      if (controller.signal.aborted) return;
      if (!(error instanceof Failure)) throw error;
      if (keepsAttempt(error, retry)) setResult({ phase: "uncertain", submission });
      else {
        write.release();
        const changed =
          error.code === "actions_deployments_changed" ||
          error.code === "actions_environment_not_pending";
        setResult({
          phase: "failed",
          message: changed
            ? "Pending jobs changed. Check the refreshed gates before deciding again."
            : refusal(error),
        });
        if (changed) checkPermissions?.();
      }
      fail(error);
    } finally {
      sending.current = null;
    }
  }
  if (checking) return null;
  const groups = run && list ? reviewGroups(run, list) : undefined;
  return (
    <>
      {result && (
        <section
          className="panel pad stack tight review-decision"
          aria-label="Environment review request"
        >
          {result.phase === "failed" ? (
            <p role="alert">{result.message}</p>
          ) : (
            <>
              <h2>
                {result.phase === "done" ? "Review receipt" : "Environment review"} ·{" "}
                {result.submission.environment}
              </h2>
              <span>
                Attempt {result.submission.attempt} · Requested{" "}
                {result.submission.state === "approved" ? "approval" : "rejection"}
              </span>
              {result.phase === "done" ? (
                <>
                  <p role="status">
                    Recorded results may describe an earlier attempt. Check the refreshed run for
                    current progress.
                  </p>
                  {result.receipt.items.map((row) => (
                    <span key={row.id}>
                      Gate {row.id} ·{" "}
                      <code>
                        {row.job_id} {row.matrix_key}
                      </code>{" "}
                      · {describe(row.status)}
                    </span>
                  ))}
                </>
              ) : (
                <>
                  <GateList selection={result.submission} />
                  {result.phase === "sending" ? (
                    <strong role="status">Sending review…</strong>
                  ) : (
                    <>
                      <p role="alert">
                        The server did not confirm this review. Retry to recover the receipt. If no
                        decision was recorded, this may apply the original decision to the same
                        gates.
                      </p>
                      <div className="row">
                        <button
                          type="button"
                          disabled={!run}
                          onClick={() => send(result.submission, true)}
                        >
                          Retry original review
                        </button>
                      </div>
                    </>
                  )}
                </>
              )}
              <span className="subtle">
                Request ID <code>{result.submission.request_id}</code>
              </span>
            </>
          )}
        </section>
      )}
      {groups === null &&
        list?.attempt === run?.latest_attempt?.attempt_number &&
        list?.run_id === run?.id && (
          <p role="alert">
            The pending gates do not match the waiting jobs. Refresh the run before deciding.
          </p>
        )}
      {!write.locked &&
        groups?.map(
          (group) =>
            group.gates.every((g) => g.current_user_can_approve) && (
              <Editor
                key={JSON.stringify(group)}
                selection={group}
                submit={(s) => send(s, false)}
              />
            ),
        )}
    </>
  );
}

function GateList({ selection }: { selection: Selection }) {
  return (
    <ul className="action-reviews">
      {selection.gates.map((g) => (
        <li key={g.id} className="stack tight">
          <strong>
            Gate {g.id} · {g.job_name}
          </strong>
          <code>
            Job {g.job_id}
            {g.matrix_key && " · Matrix " + g.matrix_key}
          </code>
          <span>
            {g.wait_timer_ends_at ? (
              <>
                Wait timer ends <Timestamp date={g.wait_timer_ends_at} />
              </>
            ) : (
              "No wait timer"
            )}{" "}
            · Expires <Timestamp date={g.expires_at} />
          </span>
        </li>
      ))}
    </ul>
  );
}

function Editor({ selection, submit }: { selection: Selection; submit: (s: Submission) => void }) {
  const [state, setState] = useState<Decision>();
  const [comment, setComment] = useState("");
  const opener = useRef<HTMLButtonElement | null>(null);
  const cancel = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (state) cancel.current?.focus();
  }, [state]);
  function close() {
    setState(undefined);
    opener.current?.focus();
  }
  const { environment, attempt } = selection;
  const valid = validComment(comment);
  return (
    <section
      className="panel pad stack review-decision"
      aria-label={"Review " + environment}
      onKeyDown={(e) => {
        if (state && e.key === "Escape") {
          e.preventDefault();
          close();
        }
      }}
    >
      <h2>
        Review {environment} · Attempt {attempt}
      </h2>
      <GateList selection={selection} />
      {!crypto.randomUUID ? (
        <p>Use HTTPS or loopback to create a review request ID.</p>
      ) : (
        <>
          <div className="row">
            {(["approved", "rejected"] as const).map((choice) => (
              <button
                key={choice}
                type="button"
                aria-disabled={!!state}
                onClick={(event) => {
                  if (!state) {
                    opener.current = event.currentTarget;
                    setState(choice);
                  }
                }}
              >
                {choice === "approved" ? "Approve" : "Reject"} {environment}
              </button>
            ))}
          </div>
          {state && (
            <>
              <label className="stack tight">
                Review comment (optional)
                <textarea
                  value={comment}
                  rows={3}
                  aria-invalid={!valid}
                  onChange={(e) => setComment(e.target.value)}
                />
              </label>
              {!valid && (
                <span role="alert">
                  Use up to 1,000 characters without nulls or incomplete Unicode characters.
                </span>
              )}
              <p>
                {state === "approved"
                  ? "Approve all listed gates? Jobs may still wait for timers."
                  : "Reject all listed gates? This fails the affected jobs."}
              </p>
              <div className="row">
                <button type="button" ref={cancel} onClick={close}>
                  Cancel review
                </button>
                <button
                  type="button"
                  className={state === "approved" ? "primary" : "danger"}
                  disabled={!valid}
                  onClick={() => {
                    if (valid)
                      submit({ ...selection, state, comment, request_id: crypto.randomUUID() });
                  }}
                >
                  {state === "approved" ? "Confirm approval" : "Confirm rejection"}
                </button>
              </div>
            </>
          )}
        </>
      )}
    </section>
  );
}
