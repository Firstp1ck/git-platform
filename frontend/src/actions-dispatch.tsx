import { useContext, useEffect, useRef, useState } from "react";
import { Link, useLocation, useParams } from "react-router";
import { CircleCheck, Plus, RefreshCw, TriangleAlert, X } from "lucide-react";
import { Access, Failure, positiveId, request, useRead, type Repo } from "./api";
import { unsupported } from "./automation";
import { policies } from "./action-policy";
import { keepsAttempt } from "./action-approval";
import {
  buildInputs,
  dispatchBody,
  dispatchedFor,
  dispatchPath,
  dispatchTarget,
  explainDispatch,
  fullCommit,
  inputTypes,
  REQUEST_LIMIT,
  requestBytes,
  staleTarget,
  undispatchable,
  type DispatchAttempt,
  type DispatchTarget,
  type Dispatched,
  type InputName,
  type InputProblem,
  type InputRow,
  type InputType,
} from "./action-dispatch";
import { signIn } from "./routes";
import { CopyValue, LeaveGuard, Loading, Missing } from "./ui";
import "./actions.css";
import "./actions-dispatch.css";

/** A reviewed request: the attempt sent and the input names shown for confirmation. */
type Prepared = DispatchAttempt & { names: InputName[] };
type Slot =
  | { phase: "pending"; attempt: Prepared; requestId: string }
  | { phase: "uncertain"; attempt: Prepared; requestId: string; message: string }
  | { phase: "failed"; attempt: Prepared; message: string }
  | { phase: "done"; attempt: Prepared; receipt: Dispatched };
type Draft = { ref: string | null; rows: InputRow[]; next: number };
const emptyDraft: Draft = { ref: null, rows: [], next: 1 };
const typeLabel = (type: InputType) => inputTypes.find((t) => t.value === type)!.label;

/** Shown instead of the dispatch page to guests and to signed-in people who are not members. */
export function DispatchUnavailable({ signedIn, denied }: { signedIn: boolean; denied?: boolean }) {
  const location = useLocation();
  return (
    <p role="alert">
      {signedIn ? (
        <>
          Only repository members can view Actions policies.{" "}
          {denied && "Refresh access to try again."}
        </>
      ) : (
        <>
          Sign in as a repository writer to start a workflow run.{" "}
          <Link to={signIn(location)}>Sign in</Link>
        </>
      )}
    </p>
  );
}

export function ActionDispatchPage({ repo }: { repo: Repo }) {
  const { policyId } = useParams();
  if (!policyId || !positiveId.test(policyId) || String(Number(policyId)) !== policyId)
    return <Missing />;
  return <Dispatch key={policyId} id={policyId} repo={repo} />;
}

/**
 * Manual dispatch of one latest enabled policy, owned by this route alone.
 *
 * The draft, the open confirmation and any request outcome live here and are
 * keyed to the signed-in user. A routine permission check hides them and keeps
 * them; a confirmed loss of push access, another account, another policy or
 * leaving the page disposes of them and ignores any later reply.
 */
function Dispatch({ id, repo }: { id: string; repo: Repo }) {
  const root = "/repos/" + repo.id;
  const { generation, checking, user, csrf, fail } = useContext(Access);
  const writer = !checking && !!user && repo.role !== "visitor" && repo.can_push;
  const denied = !checking && !writer;
  // A request made during a permission check could show data the check is about to revoke.
  const list = useRead(writer ? root + "/actions" : null, policies, true, null, {
    version: generation,
  });
  const row = list.data?.items.find((item) => String(item.id) === id);
  const reason = row ? undispatchable(row) : null;
  const target = row && !reason ? dispatchTarget(row) : null;

  const [saved, setSaved] = useState<{ user: string | null; draft: Draft; slot: Slot | null }>({
    user,
    draft: emptyDraft,
    slot: null,
  });
  const mine = saved.user === user;
  const draft = mine ? saved.draft : emptyDraft;
  const slot = mine ? saved.slot : null;
  const update = (
    change: (previous: { draft: Draft; slot: Slot | null }) => {
      draft: Draft;
      slot: Slot | null;
    },
  ) =>
    setSaved((previous) => ({
      user,
      ...change(previous.user === user ? previous : { draft: emptyDraft, slot: null }),
    }));
  const setDraft = (change: (previous: Draft) => Draft) =>
    update((previous) => ({ ...previous, draft: change(previous.draft) }));
  const setSlot = (next: Slot | null) => update((previous) => ({ ...previous, slot: next }));

  const scope = useRef(Symbol());
  const sending = useRef(false);
  useEffect(() => {
    if (!denied) return;
    scope.current = Symbol();
    sending.current = false;
    setSaved({ user, draft: emptyDraft, slot: null });
  }, [denied, user]);
  useEffect(() => {
    scope.current = Symbol();
    sending.current = false;
    return () => {
      scope.current = Symbol();
      sending.current = false;
    };
  }, [user]);

  // A confirmation never outlives the permission check or account it opened under.
  const stamp = generation + "\0" + user;
  const [opened, setOpened] = useState<{ stamp: string; prepared: Prepared } | null>(null);
  const confirming = opened?.stamp === stamp && !!target ? opened.prepared : null;
  const [problem, setProblem] = useState<
    InputProblem | { key: 0; field: "ref" | "size"; message: string }
  >();

  const locked = slot?.phase === "pending" || slot?.phase === "uncertain";

  async function send(attempt: Prepared, requestId: string, retry: boolean) {
    if (denied || !user || sending.current) return;
    const current = scope.current;
    sending.current = true;
    setSlot({ phase: "pending", attempt, requestId });
    try {
      const receipt = await request(
        dispatchPath(root, attempt.target),
        dispatchedFor(attempt, user),
        {
          post: dispatchBody(attempt.ref, attempt.inputs, requestId),
          csrf,
        },
      );
      if (scope.current !== current) return;
      setSlot({ phase: "done", attempt, receipt });
    } catch (error) {
      if (scope.current !== current) return;
      if (!(error instanceof Failure)) throw error;
      const message = explainDispatch(error, attempt.target, retry);
      setSlot(
        keepsAttempt(error, retry)
          ? { phase: "uncertain", attempt, requestId, message }
          : { phase: "failed", attempt, message },
      );
      if (staleTarget(error)) list.retry();
      fail(error);
    } finally {
      if (scope.current === current) sending.current = false;
    }
  }

  function review() {
    if (!target || locked || confirming) return;
    const ref = draft.ref ?? target.source_commit;
    if (!fullCommit.test(ref)) {
      setProblem({
        key: 0,
        field: "ref",
        message: "Enter a full 40-character commit ID in lowercase hexadecimal.",
      });
      return;
    }
    const built = buildInputs(draft.rows);
    if ("problem" in built) {
      setProblem(built.problem);
      return;
    }
    if (requestBytes(ref, built.inputs) > REQUEST_LIMIT) {
      setProblem({
        key: 0,
        field: "size",
        message: "The request would exceed the server's 1 MiB limit. Shorten or remove inputs.",
      });
      return;
    }
    setProblem(undefined);
    setOpened({ stamp, prepared: { target, ref, inputs: built.inputs, names: built.names } });
  }

  function confirm() {
    if (!confirming || locked || sending.current || !writer) return;
    // The confirmation must still describe the target this page offers.
    if (confirming.target.id !== target?.id) return;
    setOpened(null);
    if (!crypto.randomUUID) {
      setSlot({
        phase: "failed",
        attempt: confirming,
        message: "Open this site over HTTPS or on loopback before starting runs.",
      });
      return;
    }
    void send(confirming, crypto.randomUUID(), false);
  }

  return (
    <div className="automation action-policies action-dispatch stack">
      <LeaveGuard
        active={locked}
        message="Leaving discards this run request and its request ID. The server may already have started the run, so check the repository's runs before starting another."
      />
      <div className="row">
        <Link to={root + "/actions"}>Back to Actions</Link>
        <button
          type="button"
          className="push"
          aria-disabled={checking || undefined}
          onClick={() => {
            if (!checking) list.retry();
          }}
        >
          <RefreshCw />
          Refresh policy
        </button>
      </div>
      <div className="heading">
        <h1>Run workflow</h1>
      </div>
      {checking ? (
        <Loading>Checking access</Loading>
      ) : denied ? (
        <p role="alert">
          Starting a workflow run needs write access to this repository.{" "}
          <Link to={root + "/actions"}>Back to Actions</Link>
        </p>
      ) : (
        <>
          {slot && (
            <DispatchStatus
              slot={slot}
              root={root}
              retry={() => {
                if (slot.phase === "uncertain") void send(slot.attempt, slot.requestId, true);
              }}
              clear={() => {
                if (slot.phase === "done" || slot.phase === "failed") setSlot(null);
              }}
            />
          )}
          {unsupported(list.error) ? (
            <p className="notice" role="status">
              Actions policies are unavailable on this server, so a run cannot be started here. Runs
              and automation settings remain available.
            </p>
          ) : list.error ? (
            <div className="problem row" role="alert">
              <TriangleAlert />
              <span>
                {list.error.message} The latest policy could not be checked, so a new run cannot be
                started.
              </span>
              <button type="button" onClick={list.retry}>
                <RefreshCw />
                Retry
              </button>
            </div>
          ) : !list.data ? (
            <Loading>Checking the latest policy</Loading>
          ) : !row ? (
            <p className="notice" role="status">
              Policy #{id} is not the latest version of a workflow in this repository, so it cannot
              start a run. Return to <Link to={root + "/actions"}>Actions</Link> and choose the
              current version.
            </p>
          ) : reason ? (
            <p className="notice" role="status">
              <bdi className="policy-path">{row.path}</bdi>, version {row.version} · policy #
              {row.id}{" "}
              {reason === "disabled"
                ? "is disabled. The owner must approve the workflow again before it can run."
                : "does not allow manual runs. Its approved triggers do not include workflow_dispatch."}{" "}
              <Link to={root + "/actions/" + row.id}>View revision</Link>
            </p>
          ) : (
            target && (
              <DispatchForm
                target={target}
                draft={draft}
                setDraft={(change) => {
                  setProblem(undefined);
                  setDraft(change);
                }}
                locked={locked}
                problem={problem}
                confirming={confirming}
                review={review}
                cancel={() => setOpened(null)}
                confirm={confirm}
                root={root}
              />
            )
          )}
        </>
      )}
    </div>
  );
}

function DispatchForm({
  target,
  draft,
  setDraft,
  locked,
  problem,
  confirming,
  review,
  cancel,
  confirm,
  root,
}: {
  target: DispatchTarget;
  draft: Draft;
  setDraft: (change: (previous: Draft) => Draft) => void;
  locked: boolean;
  problem?: { key: number; field: string; message: string };
  confirming: Prepared | null;
  review: () => void;
  cancel: () => void;
  confirm: () => void;
  root: string;
}) {
  const frozen = locked || !!confirming;
  const ref = draft.ref ?? target.source_commit;
  const reviewButton = useRef<HTMLButtonElement>(null);
  const fields = useRef<HTMLDivElement>(null);
  const wasConfirming = useRef(false);
  useEffect(() => {
    if (!confirming && wasConfirming.current) {
      const active = document.activeElement;
      if (!active || active === document.body) reviewButton.current?.focus();
    }
    wasConfirming.current = !!confirming;
  }, [confirming]);
  useEffect(() => {
    if (!problem) return;
    const selector =
      problem.field === "ref"
        ? "[name=commit]"
        : problem.field === "size"
          ? null
          : `[data-input="${problem.key}"][data-field="${problem.field}"]`;
    if (selector) fields.current?.querySelector<HTMLElement>(selector)?.focus();
  }, [problem]);
  const invalid = (key: number, field: string) =>
    problem && problem.key === key && problem.field === field ? true : undefined;
  const editRow = (key: number, change: Partial<InputRow>) =>
    setDraft((previous) => ({
      ...previous,
      rows: previous.rows.map((row) => (row.key === key ? { ...row, ...change } : row)),
    }));
  return (
    <>
      <section className="panel pad stack" aria-labelledby="dispatch-target">
        <h2 id="dispatch-target">
          <bdi className="policy-path">{target.path}</bdi>
        </h2>
        <p className="subtle">
          Version {target.version} ·{" "}
          <Link to={root + "/actions/" + target.id}>Policy #{target.id}</Link> · approved commit{" "}
          <code className="policy-path">{target.source_commit}</code>
        </p>
        {/* No form element: Enter in a field must never start a review or a run. */}
        <div ref={fields} className="stack dispatch-fields" role="group" aria-label="Run settings">
          <label>
            Commit
            <input
              name="commit"
              value={ref}
              spellCheck={false}
              autoCapitalize="off"
              autoComplete="off"
              readOnly={frozen}
              aria-invalid={invalid(0, "ref")}
              aria-describedby="dispatch-commit-hint"
              onChange={(e) => {
                const value = e.target.value;
                setDraft((previous) => ({ ...previous, ref: value }));
              }}
            />
          </label>
          <p className="hint" id="dispatch-commit-hint">
            A full commit ID. It starts as the approved commit. Another commit runs only if its
            workflow and local dependencies match this approval.
          </p>
          {ref !== target.source_commit && (
            <div className="row dispatch-commit-note">
              <span className="approval-changed">This differs from the approved commit.</span>
              <button
                type="button"
                aria-disabled={frozen || undefined}
                onClick={() => {
                  if (!frozen) setDraft((previous) => ({ ...previous, ref: null }));
                }}
              >
                Use approved commit
              </button>
            </div>
          )}
          <fieldset className="dispatch-inputs stack">
            <legend>Inputs</legend>
            <p className="notice dispatch-warning">
              Inputs are recorded with the run and visible to repository members. Never enter
              secrets here. Use repository secrets instead.
            </p>
            <p className="hint">
              Add only inputs you want to set. The server applies the workflow's defaults and
              rejects unknown names or values of the wrong type. Use Text for choice inputs.
            </p>
            {draft.rows.length === 0 && <p className="subtle">No inputs. Defaults apply.</p>}
            {draft.rows.map((row, index) => {
              const n = index + 1;
              return (
                <div className="dispatch-input" key={row.key}>
                  <label>
                    Name
                    <input
                      aria-label={"Input " + n + " name"}
                      data-input={row.key}
                      data-field="name"
                      value={row.name}
                      spellCheck={false}
                      autoCapitalize="off"
                      autoComplete="off"
                      readOnly={frozen}
                      aria-invalid={invalid(row.key, "name")}
                      onChange={(e) => editRow(row.key, { name: e.target.value })}
                    />
                  </label>
                  <label>
                    Type
                    <select
                      aria-label={"Input " + n + " type"}
                      value={row.type}
                      disabled={frozen}
                      onChange={(e) => editRow(row.key, { type: e.target.value as InputType })}
                    >
                      {inputTypes.map((type) => (
                        <option key={type.value} value={type.value}>
                          {type.label}
                        </option>
                      ))}
                    </select>
                  </label>
                  {row.type === "boolean" ? (
                    <label>
                      Value
                      <select
                        aria-label={"Input " + n + " value"}
                        data-input={row.key}
                        data-field="value"
                        value={String(row.flag)}
                        disabled={frozen}
                        onChange={(e) => editRow(row.key, { flag: e.target.value === "true" })}
                      >
                        <option value="false">false</option>
                        <option value="true">true</option>
                      </select>
                    </label>
                  ) : (
                    <label>
                      Value
                      <input
                        aria-label={"Input " + n + " value"}
                        data-input={row.key}
                        data-field="value"
                        value={row.text}
                        inputMode={row.type === "number" ? "decimal" : undefined}
                        spellCheck={false}
                        autoCapitalize="off"
                        autoComplete="off"
                        readOnly={frozen}
                        aria-invalid={invalid(row.key, "value")}
                        placeholder={row.type === "number" ? "0" : "Empty text"}
                        onChange={(e) => editRow(row.key, { text: e.target.value })}
                      />
                    </label>
                  )}
                  <button
                    type="button"
                    className="icon"
                    aria-label={"Remove input " + n}
                    title={"Remove input " + n}
                    aria-disabled={frozen || undefined}
                    onClick={() => {
                      if (frozen) return;
                      setDraft((previous) => ({
                        ...previous,
                        rows: previous.rows.filter((item) => item.key !== row.key),
                      }));
                    }}
                  >
                    <X />
                  </button>
                </div>
              );
            })}
            <div className="row">
              <button
                type="button"
                aria-disabled={frozen || undefined}
                onClick={() => {
                  if (frozen) return;
                  setDraft((previous) => ({
                    ...previous,
                    next: previous.next + 1,
                    rows: [
                      ...previous.rows,
                      { key: previous.next, name: "", type: "text", text: "", flag: false },
                    ],
                  }));
                }}
              >
                <Plus />
                Add input
              </button>
            </div>
          </fieldset>
          {problem && (
            <div className="problem row" role="alert">
              <TriangleAlert />
              <span>{problem.message}</span>
            </div>
          )}
          {locked && (
            <p className="hint">
              The fields stay locked until the result of the run request is known.
            </p>
          )}
          {!confirming && !locked && (
            <div className="row">
              <button ref={reviewButton} type="button" className="primary" onClick={review}>
                Review run
              </button>
            </div>
          )}
        </div>
      </section>
      {confirming && (
        <DispatchConfirm prepared={confirming} cancel={cancel} confirm={confirm} blocked={locked} />
      )}
    </>
  );
}

function DispatchConfirm({
  prepared,
  cancel,
  confirm,
  blocked,
}: {
  prepared: Prepared;
  cancel: () => void;
  confirm: () => void;
  blocked: boolean;
}) {
  const cancelButton = useRef<HTMLButtonElement>(null);
  useEffect(() => cancelButton.current?.focus(), []);
  const { target, ref, names } = prepared;
  return (
    <section
      className="approval-confirm dispatch-confirm stack"
      aria-labelledby="dispatch-confirm-title"
      onKeyDown={(event) => {
        if (event.key === "Escape") {
          event.stopPropagation();
          cancel();
        }
      }}
    >
      <h2 id="dispatch-confirm-title">Start this workflow run?</h2>
      <dl className="facts">
        <dt>Workflow path</dt>
        <dd>
          <code className="policy-path">{target.path}</code>
        </dd>
        <dt>Policy</dt>
        <dd>
          Version {target.version} · Policy #{target.id}
        </dd>
        <dt>Commit</dt>
        <dd>
          <code className="policy-path">{ref}</code>
          {ref !== target.source_commit && (
            <span className="approval-changed"> · differs from the approved commit</span>
          )}
        </dd>
        <dt>Inputs</dt>
        <dd>
          {names.length ? (
            <ul className="pairs">
              {names.map(({ name, type }) => (
                <li key={name}>
                  <code className="policy-path">{name}</code> {typeLabel(type).toLowerCase()}
                </li>
              ))}
            </ul>
          ) : (
            "None. The workflow's defaults apply."
          )}
        </dd>
      </dl>
      <ul className="approval-consequences">
        <li>
          The server records a new manual run in your name and queues its jobs for an eligible
          runner. Whether and when a job runs depends on the runners.
        </li>
        <li>
          The server checks the workflow at this commit against the approved revision and refuses a
          mismatch.
        </li>
        <li>
          Input values are stored with the run and visible to repository members. Do not include
          secrets.
        </li>
        <li>This page cannot undo the run. Use the Actions API to cancel it.</li>
      </ul>
      {blocked && <p className="hint">Wait for the earlier run request to finish.</p>}
      <div className="row">
        <button ref={cancelButton} type="button" onClick={cancel}>
          Cancel
        </button>
        <button
          type="button"
          className="primary"
          aria-disabled={blocked || undefined}
          onClick={() => {
            if (!blocked) confirm();
          }}
        >
          Start run
        </button>
      </div>
    </section>
  );
}

/** The state of a submitted run request, kept until the writer dismisses it. */
function DispatchStatus({
  slot,
  root,
  retry,
  clear,
}: {
  slot: Slot;
  root: string;
  retry: () => void;
  clear: () => void;
}) {
  const panel = useRef<HTMLElement>(null);
  useEffect(() => {
    // Follow the action that changed the phase without pulling focus from
    // another control, such as Refresh, after a remount.
    const active = document.activeElement;
    const page = panel.current?.closest(".action-dispatch");
    if (
      !active ||
      active === document.body ||
      panel.current?.contains(active) ||
      (page?.querySelector(".dispatch-confirm, .dispatch-fields")?.contains(active) ?? false)
    )
      panel.current?.focus();
  }, [slot.phase]);
  const { target, ref, names } = slot.attempt;
  return (
    <section
      ref={panel}
      tabIndex={-1}
      className={"approval-status dispatch-status stack approval-phase-" + slot.phase}
      aria-labelledby="dispatch-status-title"
    >
      <h2 id="dispatch-status-title">
        {slot.phase === "pending"
          ? "Starting run"
          : slot.phase === "uncertain"
            ? "Run result unknown"
            : slot.phase === "failed"
              ? "Run request refused"
              : "Run recorded"}
      </h2>
      <p className="subtle">
        <code className="policy-path">{target.path}</code>, version {target.version} · policy #
        {target.id} at commit <code className="policy-path">{ref}</code>
        {names.length
          ? ", with " + names.length + (names.length === 1 ? " input." : " inputs.")
          : "."}
      </p>
      {slot.phase === "pending" && <Loading>Starting run</Loading>}
      {slot.phase === "uncertain" && (
        <>
          <div className="problem row" role="alert">
            <TriangleAlert />
            <span>{slot.message}</span>
          </div>
          <p className="notice">
            Retry sends the same request ID, commit and inputs for policy #{target.id}, so the
            server returns the original run instead of starting a second one. It never targets a
            newer version. <CopyValue value={slot.requestId} label="run request ID" />
          </p>
          <div className="row">
            <button type="button" className="primary" onClick={retry}>
              Retry run request
            </button>
          </div>
        </>
      )}
      {slot.phase === "failed" && (
        <>
          <div className="problem row" role="alert">
            <TriangleAlert />
            <span>{slot.message}</span>
          </div>
          <div className="row">
            <button type="button" onClick={clear}>
              Dismiss
            </button>
          </div>
        </>
      )}
      {slot.phase === "done" && <Receipt receipt={slot.receipt} clear={clear} root={root} />}
    </section>
  );
}

function Receipt({
  receipt,
  clear,
  root,
}: {
  receipt: Dispatched;
  clear: () => void;
  root: string;
}) {
  const first = receipt.latest_attempt;
  const inputs = Object.keys(first.inputs as object).length;
  return (
    <>
      <p className="approval-done row" role="status">
        <CircleCheck aria-hidden="true" />
        <span>
          The server recorded run #{receipt.number} (ID {receipt.id}) with status{" "}
          <strong>{receipt.status.replaceAll("_", " ")}</strong>.
        </span>
      </p>
      <dl className="facts">
        <dt>Run</dt>
        <dd>
          #{receipt.number} · ID {receipt.id}
        </dd>
        <dt>Commit</dt>
        <dd>
          <CopyValue label="run commit" value={receipt.source_commit} />
        </dd>
        <dt>Attempt</dt>
        <dd>
          Attempt {first.attempt_number} · admission {first.admission_id} · manual by {first.actor}
        </dd>
        <dt>Policy</dt>
        <dd>
          Version {first.policy_version} · Policy #{first.policy_id}
        </dd>
        <dt>Recorded inputs</dt>
        <dd>
          {inputs
            ? inputs + (inputs === 1 ? " value" : " values") + ", including defaults"
            : "None"}
        </dd>
        <dt>Jobs at admission</dt>
        <dd>None recorded</dd>
      </dl>
      <p className="hint">
        This status was recorded when the server admitted the run and may have changed since. It
        does not show that a job has run.
      </p>
      <div className="row">
        <Link to={root + "/actions/runs/" + receipt.id}>View Actions run #{receipt.number}</Link>
        <button type="button" onClick={clear}>
          Done
        </button>
      </div>
    </>
  );
}
