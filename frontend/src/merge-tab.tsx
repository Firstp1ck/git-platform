import { useContext, useEffect, useRef, useState } from "react";
import {
  Access,
  ack,
  type Failure,
  type Fork,
  type Repo,
  type Revision,
  useRead,
  useWrite,
  validLength,
} from "./api";
import { created } from "./discovery";
import {
  attempt,
  checkPattern,
  fingerprint,
  pin,
  type Attempt,
  type Receipt,
  matchesReceipt,
  newerStatus,
  type ReviewSummary,
} from "./landing";
import { AttemptBrowser, Evidence, Inputs, ReviewHistory } from "./merge-history";
import { ReviewAgents } from "./review-agents";
import { RunnerChecks } from "./runner-checks";
import { ActionsChecks } from "./actions-checks";
import { sameTips } from "./threads";
import { Loading, Person, Problem, Timestamp, WriteProblem } from "./ui";

const blockers = {
  recovery_required: "Ask the operator to reconcile this repository before making changes.",
  merged: "This pull request is recorded as merged. Check the evidence below.",
  closed: "Reopen this pull request to start a new review.",
  comparison_unavailable: "Restore the missing comparison and refresh both branches.",
  empty_change: "The source has no changes to merge. Push a change first.",
  active_attempt: "An attempt is active. Check its status below.",
  changes_requested: "Address the requested changes and ask for another review.",
  approvals_missing: "Ask an independent writer to approve this revision.",
  checks_required: "All required checks must pass before merging.",
  queue_only: "Branch protection requires the queue.",
  queue_waiting: "Another change is waiting for this target. Join the queue.",
};

function approvals(summary: ReviewSummary) {
  const count = summary.decisions.filter((item) => item.decision === "approve").length;
  const required = summary.policy.approvals;
  return (
    (required ? count + " of " + required : count) +
    " approval" +
    ((required || count) === 1 ? "" : "s")
  );
}
export function reviewStatus(summary: ReviewSummary) {
  const state = { open: "Open", closed: "Closed", merged: "Merged (recorded)" }[summary.state];
  if (summary.state !== "open") return state;
  if (!summary.revision) return state + " · comparison unavailable";
  const failure = summary.policy.checks.find(
    (name) => summary.checks.find((item) => item.name === name)?.status !== "success",
  );
  return [
    state,
    approvals(summary),
    summary.blockers.includes("checks_required") && "checks required",
    summary.blockers.includes("changes_requested") && "changes requested",
    failure &&
      failure + " " + (summary.checks.find((item) => item.name === failure)?.status ?? "missing"),
  ]
    .filter(Boolean)
    .join(" · ");
}

function Requirements({ summary }: { summary: ReviewSummary }) {
  const { policy, decisions, checks } = summary;
  const required = policy.checks;
  const optional = checks.filter((item) => !required.includes(item.name));
  function report(name: string) {
    const item = checks.find((check) => check.name === name);
    return (
      <div key={name} className="merge-row row">
        <code>{name}</code>{" "}
        <strong
          className={item?.status === "success" ? "new" : item?.status === "failure" ? "old" : ""}
        >
          {item?.status ?? "missing"}
        </strong>
        {item && (
          <>
            Manual · <Person user={item.actor} /> <Timestamp date={item.created_at} />
          </>
        )}
      </div>
    );
  }
  return (
    <section className="panel pad stack">
      <h2>Review requirements</h2>
      <span>
        <bdi>{policy.branch}</bdi> · {policy.protected ? "Protected" : "Unprotected"} ·{" "}
        {approvals(summary)}
      </span>
      {decisions.map((item) => (
        <div key={item.id} className="merge-row row">
          <Person user={item.actor} />{" "}
          <strong className={item.decision === "approve" ? "new" : "old"}>
            {item.decision === "approve" ? "Approved" : "Requested changes"}
          </strong>{" "}
          <Timestamp date={item.created_at} />
        </div>
      ))}
      <strong>Required manual checks</strong>
      {required.length ? required.map(report) : <span>None required.</span>}
      {!!optional.length && (
        <>
          <strong>Optional manual checks</strong>
          {optional.map((item) => report(item.name))}
        </>
      )}
    </section>
  );
}

type Action = "merge" | "queue" | "close" | "reopen" | "cancel";
const actionNames = {
  merge: "Merge now",
  queue: "Add to queue",
  close: "Close pull request",
  reopen: "Reopen pull request",
  cancel: "Cancel attempt",
};
type Props = {
  repo: Repo;
  root: string;
  pull: { number: number; head: string; base: string; fork?: Fork };
  summary: ReviewSummary;
  stale: boolean;
  revision?: Revision;
  hasChanges: boolean;
  comparison: number;
  changed: boolean;
  refresh: () => void;
  dirty: (value: boolean) => void;
};

export function MergeTab({
  repo,
  root,
  pull,
  summary,
  stale,
  revision,
  hasChanges,
  comparison,
  changed,
  refresh,
  dirty,
}: Props) {
  const { checking, generation = 0, user, automationDenied } = useContext(Access);
  const [running, setRunning] = useState(false);
  const member = !!user && repo.role !== "visitor" && !automationDenied;
  const { state, attempt: snapshot } = summary;
  const repository = "/repos/" + repo.id;
  const canDecide = repo.can_push && summary.can_decide;
  const canReport = repo.can_administer && summary.can_report;
  const canManage = repo.can_push && summary.can_manage;
  const vote = useWrite(root + "/decisions", ack, true, canDecide);
  const report = useWrite(root + "/checks", ack, true, canReport);
  const manage = useWrite("", ack, true, canManage);
  const publish = useWrite("", created, true, canManage);
  const [body, setBody] = useState("");
  const [decision, setDecision] = useState("approve");
  const [context, setContext] = useState("");
  const [status, setStatus] = useState("pending");
  const [method, setMethod] = useState("merge");
  const [message, setMessage] = useState("");
  const [action, setAction] = useState<Action>();
  const [submitted, setReceipt] = useState<Receipt>();
  const receipt = submitted?.id;
  const result = useRead(receipt ? repository + "/merges/" + receipt : null, attempt, true, null, {
    version: generation,
  });
  const latest =
    snapshot &&
    snapshot.number === pull.number &&
    (!submitted || snapshot.id !== receipt || matchesReceipt(snapshot, pull.number, submitted))
      ? snapshot
      : null;
  const detail =
    result.data && submitted && matchesReceipt(result.data, pull.number, submitted)
      ? result.data
      : undefined;
  const [known, setKnown] = useState<Attempt>();
  // The summary can move to a different attempt before this receipt's GET catches up.
  const matching = latest && latest.id === receipt ? latest : undefined;
  const observed = detail && matching ? newerStatus(detail, matching) : (detail ?? matching);
  const prior = known && known.id === receipt ? known : undefined;
  const received = observed && prior ? newerStatus(observed, prior) : (observed ?? prior);
  useEffect(() => setKnown(received), [received]);
  const current = received && (!latest || latest.id <= received.id) ? received : latest;
  const [confirm, setConfirm] = useState<Action>();
  const trigger = useRef<HTMLButtonElement>(null);
  const cancel = useRef<HTMLButtonElement>(null);
  const feedback = useRef<HTMLDivElement>(null);
  const announce = useRef(false);
  const pair = pin(summary);
  const key = fingerprint(summary);
  // A permission refresh can also reveal a new generation, even with identical tips.
  const [reviewed, setReviewed] = useState({ key, comparison });
  const [draftKey, setDraftKey] = useState<string>();
  const hasDraft =
    !!pull.fork && (!!body || !!context || decision !== "approve" || status !== "pending");
  useEffect(() => {
    if (!hasDraft) setDraftKey(undefined);
    else if (!draftKey) setDraftKey(key);
  }, [hasDraft, draftKey, key]);
  const reassignment = hasDraft && !!draftKey && draftKey !== key;
  useEffect(() => {
    if (!stale && comparison !== reviewed.comparison && (!pull.fork || revision))
      setReviewed({ key, comparison });
  }, [comparison, reviewed.comparison, key, stale, pull.fork, revision]);
  const [rejectedComparison, setRejectedComparison] = useState<number>();
  const moved =
    state === "open" &&
    !!summary.revision &&
    (changed ||
      rejectedComparison === comparison ||
      key !== reviewed.key ||
      (!!revision && !sameTips(revision, summary.revision)));
  const recovery =
    summary.blockers.includes("recovery_required") || current?.status === "recovery_required";
  const suspended = !!checking || stale;
  const active =
    current && ["waiting", "publishing", "recovery_required", "merged"].includes(current.status);
  const unknown = !!receipt && (!detail || !!result.error || result.refreshing);
  const blocked = summary.blockers.some(
    (reason) => reason !== "queue_only" && reason !== "queue_waiting",
  );
  const locked =
    (member && repo.can_push && running) ||
    vote.locked ||
    report.locked ||
    manage.locked ||
    publish.locked;
  const canSubmit = !!pair && state === "open" && !moved;
  const canLand = canSubmit && !blocked && !unknown && !active;
  const disabled = suspended || recovery || locked || reassignment;
  function readiness() {
    if (stale) return "Review out of date";
    if (state === "merged") return "Recorded merge";
    if (state === "closed") return "Closed pull request";
    if (publish.locked || unknown) return "Check submission status";
    if (!canLand) return "Merge blocked";
    return summary.blockers.length ? "Queue available" : "Ready to submit";
  }
  const pending = vote.pending || report.pending || manage.pending || publish.pending;
  const unsaved = !!body || !!context || locked || hasDraft;
  useEffect(() => dirty(unsaved), [dirty, unsaved]);
  useEffect(() => {
    if (!canDecide) {
      vote.clearError();
      setBody("");
      setDecision("approve");
    }
  }, [canDecide]);
  useEffect(() => {
    if (!canReport) {
      report.clearError();
      setContext("");
      setStatus("pending");
    }
  }, [canReport]);
  useEffect(() => {
    if (!canManage) {
      publish.clearError();
      manage.clearError();
      setMethod("merge");
      setAction(undefined);
    }
  }, [canManage]);
  useEffect(() => {
    if (!confirm || !cancel.current) return;
    const panel = cancel.current.closest("section");
    if (panel && panel.offsetHeight + 120 <= window.innerHeight) {
      panel.scrollIntoView({ block: "center" });
    }
    cancel.current.focus();
  }, [confirm]);
  useEffect(() => {
    setConfirm(undefined);
  }, [
    key,
    comparison,
    canManage,
    state,
    current?.id,
    current?.status,
    summary.policy.version,
    changed,
  ]);
  const problem = vote.error ?? report.error ?? manage.error ?? publish.error;
  const refused = problem?.status === 503 && problem.code === "recovery_required";
  useEffect(() => {
    if (!suspended && announce.current && (problem || message)) {
      feedback.current?.focus();
      announce.current = false;
    }
  }, [problem, message, suspended]);
  function reject(error: Failure) {
    if (["revision_changed", "comparison_unavailable", "state_changed"].includes(error.code))
      setRejectedComparison(comparison);
    if (error.status === 409 || error.code === "recovery_required") refresh();
  }
  function success(text: string) {
    setMessage(text);
    refresh();
  }
  function start() {
    announce.current = true;
    setMessage("");
    vote.clearError();
    report.clearError();
    manage.clearError();
    publish.clearError();
  }
  function decide() {
    if (!pair && !vote.attempt) return;
    start();
    vote.send(
      vote.attempt?.payload ?? { ...pair!, decision, body },
      () => {
        setBody("");
        setDecision("approve");
        success("Decision recorded.");
      },
      reject,
    );
  }
  function attest() {
    if (!pair && !report.attempt) return;
    start();
    report.send(
      report.attempt?.payload ?? { ...pair!, name: context, status },
      () => {
        setContext("");
        setStatus("pending");
        success("Manual check recorded.");
      },
      reject,
    );
  }
  function submit(next: Action) {
    start();
    setAction(next);
    setConfirm(undefined);
    if (next === "merge" || next === "queue") {
      if (!publish.attempt && (!canLand || (next === "merge" && summary.blockers.length))) return;
      const payload = publish.attempt?.payload ?? { ...pair!, method };
      publish.send(
        payload,
        (data) => {
          setReceipt({ id: data.id, queued: next === "queue", payload });
          success("Submission accepted. Check attempt #" + data.id + " for the result.");
        },
        reject,
        root + "/" + next,
      );
    } else {
      const cancelling = next === "cancel";
      manage.send(
        manage.attempt?.payload ??
          (cancelling
            ? {}
            : {
                state: next === "close" ? "closed" : "open",
                generation: String(summary.generation),
              }),
        () => success(cancelling ? "Cancellation confirmed." : "State change confirmed."),
        reject,
        cancelling ? repository + "/merges/" + current?.id + "/cancel" : root + "/state",
      );
    }
  }
  function button(next: Action, unavailable = false) {
    return (
      <button
        className={
          next === "merge" || (next === "queue" && summary.blockers.length) ? "primary" : ""
        }
        disabled={unavailable}
        onClick={(e) => {
          trigger.current = e.currentTarget;
          setConfirm(next);
        }}
      >
        {actionNames[next]}
      </button>
    );
  }
  function dismiss() {
    setConfirm(undefined);
    requestAnimationFrame(() => trigger.current?.focus());
  }
  const publishing = confirm === "merge" || confirm === "queue";
  const retry = vote.attempt
    ? decide
    : report.attempt
      ? attest
      : action && (manage.attempt || publish.attempt)
        ? () => submit(action)
        : undefined;
  const retryLabel = vote.attempt
    ? "decision"
    : report.attempt
      ? "manual check"
      : action && actionNames[action].toLowerCase();
  const validBody = validLength(body, 4000) && (decision !== "request_changes" || !!body.trim());
  return (
    <div className="merge-tab stack">
      <section className="panel pad stack readiness">
        <div className="row">
          <h2>{readiness()}</h2>
          <span>Generation {summary.generation}</span>
          <button className="push" onClick={refresh} disabled={stale && !!checking}>
            Refresh review
          </button>
        </div>
        {stale && <span role="status">Showing the previous review. New actions are paused.</span>}
        {moved && (
          <p className="problem" role="alert">
            The comparison or generation changed. Refresh the comparison and review the new inputs
            before submitting.
          </p>
        )}
        {reassignment && (
          <div className="notice row">
            The revision changed while you were preparing this review. Check the new comparison
            before using your draft.
            <button disabled={suspended || moved || locked} onClick={() => setDraftKey(key)}>
              Use draft for this revision
            </button>
          </div>
        )}
        {!!summary.blockers.length && (
          <ul>
            {summary.blockers.map((reason) => (
              <li key={reason}>
                {blockers[reason]}{" "}
                {reason === "changes_requested" &&
                  summary.decisions
                    .filter((item) => item.decision === "request_changes")
                    .map((item) => <Person key={item.id} user={item.actor} />)}
              </li>
            ))}
          </ul>
        )}
      </section>
      <div ref={feedback} tabIndex={-1} className="merge-feedback">
        {message && (
          <p className="notice" role="status">
            {message}
          </p>
        )}
        {pending && <Loading>Submitting change</Loading>}
        <WriteProblem
          error={problem}
          attempt={vote.attempt ?? report.attempt ?? manage.attempt ?? publish.attempt}
        />
        {refused && (
          <p role="alert">
            Contact the operator to recover repository #{repo.id} before submitting again.
          </p>
        )}
        {publish.attempt && (
          <div className="notice stack">
            <strong>
              Original {publish.attempt.path.endsWith("/queue") ? "queued" : "immediate"}{" "}
              {publish.attempt.payload.method} · Generation {publish.attempt.payload.generation}
            </strong>
            <Inputs
              pair={{
                base_oid: publish.attempt.payload.base_oid!,
                head_oid: publish.attempt.payload.head_oid!,
              }}
              source={pull.head}
              target={pull.base}
            />
          </div>
        )}
        {retry && (
          <button disabled={!!checking || pending || (!!pull.fork && stale)} onClick={retry}>
            Retry {retryLabel}
          </button>
        )}
      </div>
      <div className="merge-grid">
        <div className="stack">
          {(receipt || latest) && (
            <section className="panel pad stack">
              <div className="row">
                <h2>Publication</h2>
                <button className="push" onClick={refresh}>
                  Refresh attempt
                </button>
              </div>
              {receipt && (
                <>
                  <span>Receipt for attempt #{receipt}</span>
                  {result.error ? (
                    <Problem error={result.error}>
                      Status unknown. Refresh attempt #{receipt} without resubmitting.
                    </Problem>
                  ) : result.refreshing || !result.data ? (
                    <Loading>Checking attempt #{receipt}</Loading>
                  ) : (
                    !detail && <p role="alert">The response did not match this receipt.</p>
                  )}
                  {received && (
                    <>
                      {result.error && <strong>Last known evidence</strong>}
                      <Evidence root={repository} item={received} />
                    </>
                  )}
                </>
              )}
              {latest && latest.id !== received?.id && (
                <>
                  {receipt === latest.id && <strong>From the review summary</strong>}
                  <Evidence root={repository} item={latest} />
                </>
              )}
            </section>
          )}
          {pair && (
            <section className="panel pad stack">
              <h2>Review inputs</h2>
              <Inputs pair={pair} source={pull.head} target={pull.base} />
            </section>
          )}
          {pair && state === "open" ? (
            <Requirements summary={summary} />
          ) : (
            !pair && (
              <p className="notice">
                No current comparison. History and recorded attempts remain available.
              </p>
            )
          )}
          {member && (
            <RunnerChecks
              root={root}
              repo={repo}
              pull={pull}
              summary={summary}
              stale={stale}
              paused={disabled || !canSubmit || !revision}
              refresh={refresh}
              dirty={setRunning}
            />
          )}
          {member && !suspended && !moved && (
            <ActionsChecks
              key={JSON.stringify([root, user, generation])}
              root={root}
              repository={repository}
              number={pull.number}
              summary={summary}
            />
          )}
          {member && (
            <ReviewAgents
              root={root}
              repo={repo}
              number={pull.number}
              summary={summary}
              current={
                !suspended &&
                canSubmit &&
                !!revision &&
                hasChanges &&
                !summary.blockers.includes("empty_change") &&
                !summary.blockers.includes("comparison_unavailable")
              }
            />
          )}
          <ReviewHistory root={root} summary={summary} version={generation} />
          <AttemptBrowser root={repository} version={generation} />
        </div>
        {(canDecide || canReport || canManage) && state !== "merged" && (
          <aside className="stack">
            {confirm && canManage && (
              <section
                className="panel pad stack confirm-action"
                onKeyDown={(e) => {
                  if (e.key === "Escape") dismiss();
                }}
              >
                <h2>{actionNames[confirm]}?</h2>
                <span>
                  PR #{pull.number} · Generation {summary.generation}
                </span>
                {publishing && pair && (
                  <>
                    <strong>
                      {confirm === "merge" ? "Immediate" : "Queued"} {method}
                    </strong>
                    <Inputs pair={pair} source={pull.head} target={pull.base} />
                    {confirm === "queue" && (
                      <span>
                        An operator runs the queue. The original session and permissions must still
                        be valid at dispatch.
                      </span>
                    )}
                  </>
                )}
                {confirm === "close" && <span>Closing cancels any waiting attempt.</span>}
                {confirm === "reopen" && (
                  <span>
                    Reopening starts a new generation and requires fresh reviews and checks.
                  </span>
                )}
                {confirm === "cancel" && (
                  <span>Stop waiting attempt #{current?.id}. This cannot undo a publication.</span>
                )}
                <div className="row">
                  <button ref={cancel} onClick={dismiss}>
                    Cancel
                  </button>
                  <button
                    className="primary"
                    disabled={
                      disabled ||
                      (publishing &&
                        (!canLand || (confirm === "merge" && !!summary.blockers.length))) ||
                      (confirm === "cancel" && current?.status !== "waiting")
                    }
                    onClick={() => submit(confirm)}
                  >
                    Confirm {actionNames[confirm].toLowerCase()}
                  </button>
                </div>
              </section>
            )}
            <fieldset className="stack" disabled={disabled || !!confirm}>
              {canDecide && state === "open" && (
                <form
                  className="panel pad stack"
                  onSubmit={(e) => {
                    e.preventDefault();
                    if (canSubmit && validBody) decide();
                  }}
                >
                  <h2>Your review</h2>
                  <label>
                    Decision
                    <select value={decision} onChange={(e) => setDecision(e.target.value)}>
                      <option value="approve">Approve</option>
                      <option value="request_changes">Request changes</option>
                      <option value="withdraw">Withdraw decision</option>
                    </select>
                  </label>
                  <label>
                    Review message
                    <textarea
                      rows={3}
                      value={body}
                      onChange={(e) => setBody(e.target.value)}
                      aria-describedby="message-help"
                      aria-invalid={!validBody}
                    />
                  </label>
                  <span id="message-help" className="hint" role={!validBody ? "alert" : undefined}>
                    Up to 4,000 characters. Required when requesting changes.
                  </span>
                  <button className="primary" disabled={!canSubmit || !validBody}>
                    Submit decision
                  </button>
                </form>
              )}
              {canReport && state === "open" && (
                <form
                  className="panel pad stack"
                  onSubmit={(e) => {
                    e.preventDefault();
                    if (canSubmit) attest();
                  }}
                >
                  <h2>Manual check</h2>
                  {!!summary.policy.checks.length && (
                    <label>
                      Required check
                      <select
                        value={summary.policy.checks.includes(context) ? context : ""}
                        onChange={(e) => setContext(e.target.value)}
                      >
                        <option value="">Choose or enter a name</option>
                        {summary.policy.checks.map((name) => (
                          <option key={name}>{name}</option>
                        ))}
                      </select>
                    </label>
                  )}
                  <label>
                    Check name
                    <input
                      required
                      pattern={checkPattern}
                      value={context}
                      autoCapitalize="none"
                      spellCheck={false}
                      onChange={(e) => setContext(e.target.value)}
                    />
                  </label>
                  <span className="hint">
                    Use 1–32 lowercase letters, digits, hyphens or underscores. Start with a letter
                    or digit.
                  </span>
                  <label>
                    Manual result
                    <select value={status} onChange={(e) => setStatus(e.target.value)}>
                      <option value="pending">Pending</option>
                      <option value="success">Success</option>
                      <option value="failure">Failure</option>
                      <option value="cancelled">Cancelled</option>
                    </select>
                  </label>
                  <button disabled={!canSubmit}>Report manual check</button>
                </form>
              )}
              {canManage && (
                <section className="panel pad stack">
                  {state === "open" && (
                    <>
                      <h2>Merge options</h2>
                      <label>
                        Method
                        <select value={method} onChange={(e) => setMethod(e.target.value)}>
                          <option value="merge">Merge commit</option>
                          <option value="squash">Squash</option>
                        </select>
                      </label>
                      <span className="hint">
                        {method === "merge"
                          ? "Two parents, target first and source second."
                          : "One parent, the target. Combine the source changes into one commit."}
                      </span>
                      <div className="row">
                        {button("merge", !canLand || !!summary.blockers.length)}
                        {button("queue", !canLand)}
                      </div>
                      <span>
                        An operator runs the queue. Keep this session active and authorized until
                        dispatch.
                      </span>
                      {current?.status === "waiting" && button("cancel")}
                    </>
                  )}
                  {button(state === "closed" ? "reopen" : "close")}
                  <span className="hint">
                    {state === "closed"
                      ? "Reopening requires fresh reviews and checks."
                      : "Closing cancels waiting work."}
                  </span>
                </section>
              )}
            </fieldset>
          </aside>
        )}
      </div>
    </div>
  );
}
