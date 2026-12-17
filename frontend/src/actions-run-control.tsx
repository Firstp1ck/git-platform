import { useContext, useEffect, useRef, useState } from "react";
import { Access, Failure, request } from "./api";
import { LeaveGuard } from "./ui";
import { keepsAttempt } from "./action-approval";
import { words, type Run } from "./action-runs";
import {
  controlBody,
  controlReceipt,
  finished,
  parseJobs,
  refusal,
  type Selection,
  type Target,
} from "./action-run-control";

type Mode = Exclude<Selection["kind"], "cancel">;
type Submission = { target: Target; requestId: string };
type Outcome = Submission &
  (
    | { phase: "pending" | "uncertain" }
    | { phase: "failed"; message: string }
    | { phase: "done"; receipt: { number: number; status: string; reason: string } }
  );
const cancellation =
  "Jobs may still run cleanup. Jobs selected by always() or cancelled() can still start.";
const timing =
  "A new request applies to the latest attempt when the server handles it, even if that attempt has changed.";

function Scope({ selection }: { selection: Selection }) {
  switch (selection.kind) {
    case "cancel":
      return <>Request cancellation of the entire run. {cancellation}</>;
    case "full":
      return <>Scope · Whole workflow</>;
    case "failed":
      return <>Scope · Failed and cancelled jobs, all their matrix cells and dependent jobs</>;
    case "jobs":
      return (
        <>
          Scope · <code>{selection.jobs.join(", ")}</code>, including all matrix cells, jobs inside
          selected calls and dependent jobs
        </>
      );
  }
}

function Review({ target }: { target: Target }) {
  return (
    <>
      <strong>
        Run #{target.number} · ID {target.id} · observed attempt {target.attempt_count}
      </strong>
      <code>{target.path}</code>
      <span>
        Commit <code>{target.source_commit}</code>
      </span>
      <p>
        <Scope selection={target.selection} />
      </p>
    </>
  );
}

/** The route and writer own recovery. A run refresh may temporarily remove the read document. */
export function RunControl({ item, api, user }: { item?: Run; api: string; user: string }) {
  const { checking, csrf, fail, checkPermissions } = useContext(Access);
  const [outcome, setOutcome] = useState<Outcome>();
  const [mode, setMode] = useState<Mode>("full");
  const [keys, setKeys] = useState("");
  const sending = useRef<AbortController | null>(null);
  useEffect(() => () => sending.current?.abort(), []);
  const locked = outcome?.phase === "pending" || outcome?.phase === "uncertain";
  async function send(submission: Submission, retry: boolean) {
    if (checking || sending.current) return;
    const { target, requestId } = submission;
    const controller = new AbortController();
    sending.current = controller;
    setOutcome({ ...submission, phase: "pending" });
    try {
      const receipt = await request(
        api + (target.selection.kind === "cancel" ? "/cancel" : "/rerun"),
        controlReceipt(target, user),
        {
          csrf,
          signal: controller.signal,
          post: controlBody(target.selection, requestId),
        },
      );
      if (controller.signal.aborted) return;
      setOutcome({ ...submission, phase: "done", receipt });
      checkPermissions?.();
    } catch (error) {
      if (controller.signal.aborted) return;
      if (!(error instanceof Failure)) throw error;
      setOutcome(
        keepsAttempt(error, retry)
          ? { ...submission, phase: "uncertain" }
          : { ...submission, phase: "failed", message: refusal(error) },
      );
      fail(error);
    } finally {
      sending.current = null;
    }
  }
  return (
    <>
      <LeaveGuard
        active={locked}
        message="Leaving discards the original request ID. The operation may still finish."
      />
      {!checking && outcome && (
        <section className="panel pad stack tight" aria-label="Run request">
          {outcome.phase === "failed" ? (
            <p role="alert">{outcome.message}</p>
          ) : outcome.phase === "done" ? (
            <>
              <strong role="status">
                {outcome.target.selection.kind === "cancel"
                  ? "Cancellation requested"
                  : "Rerun admitted"}
              </strong>
              <span>
                Recorded attempt {outcome.receipt.number} · {words(outcome.receipt.status)}{" "}
                {outcome.receipt.reason && "· " + words(outcome.receipt.reason)}
              </span>
              <p>
                {outcome.target.selection.kind === "cancel" ? (
                  cancellation
                ) : (
                  <>
                    <Scope selection={outcome.target.selection} />
                    <br />
                    The scheduler creates new jobs after admission.
                  </>
                )}
              </p>
              <p className="hint">
                This receipt may describe an earlier attempt. Use Refresh run to check current
                progress.
              </p>
            </>
          ) : (
            <>
              <strong role="status">
                {outcome.phase === "pending"
                  ? "Sending request…"
                  : "The server did not confirm this request."}
              </strong>
              <Review target={outcome.target} />
              {outcome.phase === "uncertain" && (
                <>
                  <p>
                    Retry with the same request ID to recover a saved receipt. If nothing was
                    recorded, this can still start a new operation. {timing}
                  </p>
                  <div className="row">
                    <button type="button" onClick={() => send(outcome, true)}>
                      Retry original request
                    </button>
                  </div>
                </>
              )}
            </>
          )}
          <span className="subtle">
            Request ID <code>{outcome.requestId}</code>
          </span>
        </section>
      )}
      {!checking && !locked && item?.latest_attempt && (
        <Editor
          key={item.latest_attempt.id}
          item={item}
          mode={mode}
          keys={keys}
          setMode={setMode}
          setKeys={setKeys}
          submit={(target) => send({ target, requestId: crypto.randomUUID() }, false)}
        />
      )}
    </>
  );
}

function Editor({
  item,
  mode,
  keys,
  setMode,
  setKeys,
  submit,
}: {
  item: Run;
  mode: Mode;
  keys: string;
  setMode: (mode: Mode) => void;
  setKeys: (keys: string) => void;
  submit: (target: Target) => void;
}) {
  const [target, setTarget] = useState<Target>();
  const [problem, setProblem] = useState("");
  const review = useRef<HTMLButtonElement>(null);
  const cancel = useRef<HTMLButtonElement>(null);
  const field = useRef<HTMLInputElement>(null);
  const rerun = finished.has(item.status);
  const editingKeys = rerun && mode === "jobs" && !target;
  useEffect(() => {
    if (target) cancel.current?.focus();
  }, [target]);
  if (!crypto.randomUUID)
    return (
      <p className="notice">
        This browser cannot create request IDs here. Open the site over HTTPS or on loopback to
        cancel or rerun workflows.
      </p>
    );
  function close() {
    setTarget(undefined);
    review.current?.focus();
  }
  function prepare() {
    if (!item.latest_attempt || target) return;
    let selection: Selection;
    if (!rerun) selection = { kind: "cancel" };
    else if (mode === "jobs") {
      const jobs = parseJobs(keys);
      if (typeof jobs === "string") {
        setProblem(jobs);
        field.current?.focus();
        return;
      }
      selection = { kind: "jobs", jobs };
    } else selection = { kind: mode };
    const { id, number, path, source_commit, attempt_count } = item;
    setTarget({
      id,
      number,
      path,
      source_commit,
      attempt_count,
      attemptId: item.latest_attempt.id,
      selection,
    });
  }
  return (
    <div className="stack tight">
      <div className="row run-control-fields">
        {rerun && (
          <label>
            Rerun scope
            <select
              disabled={!!target}
              value={mode}
              onChange={(e) => {
                setMode(e.target.value as typeof mode);
                setProblem("");
              }}
            >
              <option value="full">Whole run</option>
              <option value="failed">Failed and cancelled jobs</option>
              <option value="jobs">Selected jobs or calls</option>
            </select>
          </label>
        )}
        {editingKeys && (
          <label>
            Job or call keys
            <input
              ref={field}
              autoComplete="off"
              spellCheck={false}
              value={keys}
              aria-describedby={problem ? "run-key-help run-key-error" : "run-key-help"}
              aria-invalid={!!problem}
              onChange={(e) => {
                setKeys(e.target.value);
                setProblem("");
              }}
            />
          </label>
        )}
        <button type="button" aria-disabled={!!target} ref={review} onClick={prepare}>
          {rerun ? "Review rerun" : "Cancel run"}
        </button>
      </div>
      {editingKeys && (
        <>
          <p className="hint" id="run-key-help">
            Separate keys with commas, for example <code>test, call/build</code>. Copy the key
            before the ID in each Job row below. For calls without rows, check the workflow YAML.
          </p>
          {problem && (
            <p id="run-key-error" role="alert">
              {problem}
            </p>
          )}
        </>
      )}
      {target && (
        <section
          className="approval-confirm stack"
          aria-labelledby="run-confirm-title"
          onKeyDown={(e) => {
            if (e.key === "Escape") close();
          }}
        >
          <h2 id="run-confirm-title">{rerun ? "Rerun workflow?" : "Request cancellation?"}</h2>
          <Review target={target} />
          <p>{timing}</p>
          <div className="row">
            <button type="button" ref={cancel} onClick={close}>
              Cancel
            </button>
            <button
              type="button"
              className={rerun ? "primary" : "danger"}
              onClick={() => submit(target)}
            >
              {rerun ? "Confirm rerun" : "Confirm cancellation"}
            </button>
          </div>
        </section>
      )}
    </div>
  );
}
