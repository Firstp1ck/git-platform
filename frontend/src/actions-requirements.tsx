import { useContext, useEffect, useMemo, useRef, useState } from "react";
import { Link, useLocation } from "react-router";
import { CircleCheck, Plus, RefreshCw, TriangleAlert, X } from "lucide-react";
import { Access, branches, Failure, request, useRead, type Repo } from "./api";
import { unsupported } from "./automation";
import { keepsAttempt } from "./action-approval";
import {
  buildJobs,
  changes,
  clearTarget,
  explainRequire,
  MAX_REQUIRED,
  receiptFor,
  replaceTarget,
  requireBody,
  requirePath,
  requirementsPath,
  ruleRead,
  sameJobs,
  sendableBranch,
  staleRule,
  unchanged,
  type Requirement,
  type Row,
  type RowProblem,
  type Rule,
  type RuleRead,
  type Target,
} from "./action-requirements";
import { signIn } from "./routes";
import { CopyValue, LeaveGuard, Loading } from "./ui";
import "./actions.css";
import "./actions-requirements.css";

type Slot =
  | { phase: "pending"; target: Target; requestId: string }
  | { phase: "uncertain"; target: Target; requestId: string; message: string }
  | { phase: "failed"; target: Target; message: string }
  | { phase: "done"; target: Target; receipt: Rule };
/**
 * Unsaved edits to one branch's list, tied to the rule version they started from.
 * `queue` stays null until the administrator chooses, so a choice is never implied.
 */
type Draft = {
  branch: string;
  version: number;
  base: Requirement[];
  rows: Row[];
  next: number;
  queue: boolean | null;
};
type State = {
  user: string | null;
  input: string;
  branch: string | null;
  draft: Draft | null;
  slot: Slot | null;
};
const initial = (user: string | null): State => ({
  user,
  input: "",
  branch: null,
  draft: null,
  slot: null,
});
const unusedSchema = ruleRead("");

/**
 * True when focus rests on nothing in particular: the body, or a container such as the
 * focusable main region that browsers fall back to when the focused control is removed.
 */
function idle(active: Element | null, target: Element | null) {
  return !active || active === document.body || (!!target && active.contains(target));
}

function dirty(draft: Draft | null) {
  return (
    !!draft &&
    (draft.queue !== null ||
      !sameJobs(
        draft.rows.map(({ path, job }) => ({ path, job })),
        draft.base,
      ))
  );
}

/** Shown instead of the page to guests and to signed-in people who are not members. */
export function RequirementsUnavailable({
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
          Only repository members can view Actions policies.{" "}
          {denied && "Refresh access to try again."}
        </>
      ) : (
        <>
          Sign in as a repository administrator to manage required Actions jobs.{" "}
          <Link to={signIn(location)}>Sign in</Link>
        </>
      )}
    </p>
  );
}

export function ActionRequirementsPage({ repo }: { repo: Repo }) {
  return <Requirements key={repo.id} repo={repo} />;
}

/**
 * Required Actions jobs for one explicitly loaded branch, owned by this route alone.
 *
 * The selected branch, draft, confirmation and request outcome are keyed to the signed-in
 * user. A routine permission check hides them and keeps them; a confirmed loss of
 * administration, another account or leaving the page disposes of them and ignores any
 * later reply. Nothing is written without a reviewed confirmation.
 */
function Requirements({ repo }: { repo: Repo }) {
  const root = "/repos/" + repo.id;
  const { generation, checking, user, csrf, fail } = useContext(Access);
  const admin = !checking && !!user && repo.role !== "visitor" && repo.can_administer;
  const denied = !checking && !admin;

  const [saved, setSaved] = useState<State>(() => initial(user));
  const state = saved.user === user ? saved : initial(user);
  const update = (change: (previous: State) => Partial<State>) =>
    setSaved((previous) => {
      const base = previous.user === user ? previous : initial(user);
      return { ...base, ...change(base), user };
    });
  const { input, branch, draft, slot } = state;

  const scope = useRef(Symbol());
  const sending = useRef(false);
  useEffect(() => {
    if (!denied) return;
    scope.current = Symbol();
    sending.current = false;
    setSaved(initial(user));
  }, [denied, user]);
  useEffect(() => {
    scope.current = Symbol();
    sending.current = false;
    return () => {
      scope.current = Symbol();
      sending.current = false;
    };
  }, [user]);

  // A request made during a permission check could show data the check is about to revoke.
  const refs = useRead(admin ? root + "/branches" : null, branches, true, null, {
    version: generation,
  });
  const schema = useMemo(() => (branch === null ? unusedSchema : ruleRead(branch)), [branch]);
  const read = useRead(
    admin && branch !== null ? requirementsPath(root, branch) : null,
    schema,
    true,
    null,
    { version: generation },
  );
  const loaded: RuleRead | undefined =
    read.data && read.data.branch === branch ? read.data : undefined;
  // Only a fresh, successful read may start a proposal.
  const fresh =
    loaded?.kind === "current" && !read.refreshing && !read.error ? (loaded as Rule) : null;
  const rule = loaded?.kind === "current" ? (loaded as Rule) : null;

  const stamp = generation + "\0" + user;
  const [opened, setOpened] = useState<{ stamp: string; target: Target } | null>(null);
  const confirming = opened?.stamp === stamp ? opened.target : null;
  const [problem, setProblem] = useState<RowProblem>();
  const [switching, setSwitching] = useState<string | null>(null);
  const [branchProblem, setBranchProblem] = useState<string>();
  useEffect(() => {
    if (!denied) return;
    setProblem(undefined);
    setSwitching(null);
    setBranchProblem(undefined);
  }, [denied, user]);

  const locked = slot?.phase === "pending" || slot?.phase === "uncertain";
  const unsaved = dirty(draft);
  const stale = !!draft && !!fresh && draft.version !== fresh.version;

  async function send(target: Target, requestId: string, retry: boolean) {
    if (denied || !user || sending.current) return;
    const current = scope.current;
    sending.current = true;
    update(() => ({ slot: { phase: "pending", target, requestId } }));
    try {
      const receipt = await request(requirePath(root), receiptFor(target), {
        post: requireBody(target, requestId),
        csrf,
      });
      if (scope.current !== current) return;
      update((previous) => ({
        slot: { phase: "done", target, receipt },
        // The saved draft is no longer unsaved work.
        draft: previous.draft?.branch === target.branch ? null : previous.draft,
      }));
      read.retry();
    } catch (error) {
      if (scope.current !== current) return;
      if (!(error instanceof Failure)) throw error;
      const message = explainRequire(error, target, retry);
      update(() => ({
        slot: keepsAttempt(error, retry)
          ? { phase: "uncertain", target, requestId, message }
          : { phase: "failed", target, message },
      }));
      if (staleRule(error)) read.retry();
      fail(error);
    } finally {
      if (scope.current === current) sending.current = false;
    }
  }

  function load(name: string) {
    if (confirming) return;
    // Reading the current rule again never touches an unresolved request.
    if (name === branch && branch !== null) {
      setBranchProblem(undefined);
      read.retry();
      return;
    }
    if (locked) return;
    if (!sendableBranch(name)) {
      setBranchProblem(
        "Enter a branch name of at most 255 UTF-8 bytes without control characters.",
      );
      return;
    }
    setBranchProblem(undefined);
    if (unsaved) {
      setSwitching(name);
      return;
    }
    choose(name);
  }
  function choose(name: string) {
    if (locked || confirming) return;
    setSwitching(null);
    setProblem(undefined);
    update((previous) => ({
      branch: name,
      input: name,
      draft: null,
      // A settled outcome belongs to the branch it named.
      slot: previous.slot && !locked ? null : previous.slot,
    }));
  }

  function edit() {
    if (!fresh || locked || draft) return;
    const rows = fresh.jobs.map((job, index) => ({ key: index + 1, ...job }));
    update(() => ({
      draft: {
        branch: fresh.branch,
        version: fresh.version,
        base: fresh.jobs,
        rows: rows.length ? rows : [{ key: 1, path: "", job: "" }],
        next: Math.max(rows.length, 1) + 1,
        queue: null,
      },
      slot: slot && !locked ? null : slot,
    }));
  }
  function setDraft(change: (previous: Draft) => Draft) {
    setProblem(undefined);
    update((previous) => ({ draft: previous.draft && change(previous.draft) }));
  }

  function review() {
    if (!draft || locked || confirming) return;
    if (!fresh || fresh.branch !== draft.branch || stale) return;
    const built = buildJobs(draft.rows);
    if ("problem" in built) {
      setProblem(built.problem);
      return;
    }
    if (draft.queue === null) {
      setProblem({
        key: 0,
        field: "list",
        message: "Choose whether queued merges must pass these jobs again.",
      });
      return;
    }
    const target = replaceTarget(fresh, built.jobs, draft.queue);
    if (unchanged(target)) {
      setProblem({
        key: 0,
        field: "list",
        message: "These jobs and the queue choice already match the current rule. Nothing to save.",
      });
      return;
    }
    openReview(target);
  }
  function openReview(target: Target) {
    setSwitching(null);
    setBranchProblem(undefined);
    setProblem(undefined);
    update(() => ({ input: target.branch }));
    setOpened({ stamp, target });
  }
  function reviewClear() {
    if (!fresh || locked || confirming || draft) return;
    if (!fresh.jobs.length) return;
    openReview(clearTarget(fresh));
  }

  function confirm() {
    if (!confirming || locked || sending.current || !admin) return;
    // The confirmation must still describe the rule this page shows.
    if (
      !fresh ||
      fresh.branch !== confirming.branch ||
      fresh.version !== confirming.version ||
      !sameJobs(fresh.jobs, confirming.before.jobs) ||
      fresh.queue !== confirming.before.queue
    )
      return;
    setOpened(null);
    if (!crypto.randomUUID) {
      update(() => ({
        slot: {
          phase: "failed",
          target: confirming,
          message: "Open this site over HTTPS or on loopback before changing required jobs.",
        },
      }));
      return;
    }
    void send(confirming, crypto.randomUUID(), false);
  }

  // A stale confirmation closes instead of submitting an outdated proposal.
  useEffect(() => {
    if (!confirming || !rule) return;
    if (rule.version !== confirming.version) setOpened(null);
  }, [confirming, rule]);

  return (
    <div className="automation action-policies action-requirements stack">
      <LeaveGuard
        active={locked || unsaved || !!confirming}
        message={
          locked
            ? "Leaving discards this change request and its request ID. The server may already have recorded it, so load the branch rule again before changing it."
            : "Leaving discards your unsaved changes to the required jobs."
        }
      />
      <div className="row">
        <Link to={root + "/actions"}>Back to Actions</Link>
      </div>
      <div className="heading">
        <h1>Required jobs</h1>
      </div>
      {checking ? (
        <Loading>Checking access</Loading>
      ) : denied ? (
        <p role="alert">
          Managing required Actions jobs needs repository administration.{" "}
          <Link to={root + "/actions"}>Back to Actions</Link>
        </p>
      ) : (
        <>
          <p className="hint">
            Pull requests into a protected branch wait until each required Actions job has succeeded
            for their current base and head. Native required workflows and manual checks are managed
            in the repository settings.
          </p>
          {slot && (
            <RequireStatus
              slot={slot}
              retry={() => {
                if (slot.phase === "uncertain") void send(slot.target, slot.requestId, true);
              }}
              clear={() => {
                if (slot.phase === "done" || slot.phase === "failed")
                  update(() => ({ slot: null }));
              }}
            />
          )}
          <section className="panel pad stack" aria-labelledby="requirements-branch-title">
            <h2 id="requirements-branch-title">Branch</h2>
            {/* No form element: Enter in a field must never load, review or save. */}
            <div className="row requirements-branch" role="group" aria-label="Choose a branch">
              <label>
                Branch name
                <input
                  name="branch"
                  list="requirements-branches"
                  value={input}
                  spellCheck={false}
                  autoCapitalize="off"
                  autoComplete="off"
                  readOnly={locked || !!confirming}
                  aria-invalid={branchProblem ? true : undefined}
                  aria-describedby="requirements-branch-hint"
                  onChange={(e) => {
                    const value = e.target.value;
                    setSwitching(null);
                    setBranchProblem(undefined);
                    update(() => ({ input: value }));
                  }}
                />
              </label>
              <datalist id="requirements-branches">
                {refs.data?.items.map((item) => (
                  <option key={item.name} value={item.name} />
                ))}
              </datalist>
              <button
                type="button"
                aria-disabled={(locked && input !== branch) || !!confirming || undefined}
                onClick={() => load(input)}
              >
                <RefreshCw />
                {branch !== null && input === branch ? "Reload rule" : "Load rule"}
              </button>
            </div>
            <p className="hint" id="requirements-branch-hint">
              Enter the exact branch name. The rule loads only when you choose Load rule.
            </p>
            {refs.error && (
              <p className="subtle">Branch suggestions are unavailable. Enter the exact name.</p>
            )}
            {branchProblem && (
              <div className="problem row" role="alert">
                <TriangleAlert />
                <span>{branchProblem}</span>
              </div>
            )}
            {locked && (
              <p className="hint">
                The branch stays fixed until the result of the change request is known.
              </p>
            )}
            {switching !== null && (
              <SwitchConfirm
                from={draft?.branch ?? ""}
                to={switching}
                cancel={() => setSwitching(null)}
                discard={() => choose(switching)}
              />
            )}
          </section>
          {branch !== null && (
            <CurrentRule
              branch={branch}
              read={read}
              loaded={loaded}
              fresh={fresh}
              locked={locked}
              editing={!!draft}
              confirming={!!confirming}
              edit={edit}
              reviewClear={reviewClear}
            />
          )}
          {draft && draft.branch === branch && (
            <Editor
              draft={draft}
              setDraft={setDraft}
              current={rule}
              fresh={!!fresh}
              stale={stale}
              locked={locked}
              confirming={!!confirming}
              problem={problem}
              review={review}
              rebase={() => {
                if (!fresh || locked || confirming) return;
                setDraft((previous) => ({
                  ...previous,
                  version: fresh.version,
                  base: fresh.jobs,
                  queue: null,
                }));
              }}
              discard={() => {
                if (locked || confirming) return;
                setSwitching(null);
                setProblem(undefined);
                update(() => ({ draft: null }));
              }}
            />
          )}
          {confirming && (
            <RequireConfirm
              target={confirming}
              cancel={() => setOpened(null)}
              confirm={confirm}
              blocked={locked}
            />
          )}
        </>
      )}
    </div>
  );
}

function SwitchConfirm({
  from,
  to,
  cancel,
  discard,
}: {
  from: string;
  to: string;
  cancel: () => void;
  discard: () => void;
}) {
  const cancelButton = useRef<HTMLButtonElement>(null);
  useEffect(() => cancelButton.current?.focus(), []);
  return (
    <div
      className="approval-confirm requirements-switch stack"
      role="group"
      aria-label="Discard unsaved changes"
      onKeyDown={(event) => {
        if (event.key === "Escape") {
          event.stopPropagation();
          cancel();
        }
      }}
    >
      <p>
        Discard the unsaved changes for <bdi className="policy-path">{from}</bdi> and load{" "}
        <bdi className="policy-path">{to}</bdi>?
      </p>
      <div className="row">
        <button ref={cancelButton} type="button" onClick={cancel}>
          Keep editing
        </button>
        <button type="button" className="danger" onClick={discard}>
          Discard and load
        </button>
      </div>
    </div>
  );
}

function JobList({ jobs, label }: { jobs: Requirement[]; label: string }) {
  return (
    <ul className="requirements-jobs" aria-label={label}>
      {jobs.map((job) => (
        <li key={job.path + "\0" + job.job}>
          <span className="requirements-field">Workflow path</span>
          <code className="policy-path">{job.path}</code>
          <span className="requirements-field">Job ID</span>
          <code className="policy-path">{job.job}</code>
        </li>
      ))}
    </ul>
  );
}

function CurrentRule({
  branch,
  read,
  loaded,
  fresh,
  locked,
  editing,
  confirming,
  edit,
  reviewClear,
}: {
  branch: string;
  read: { error?: Failure; refreshing: boolean; retry: () => void };
  loaded?: RuleRead;
  fresh: Rule | null;
  locked: boolean;
  editing: boolean;
  confirming: boolean;
  edit: () => void;
  reviewClear: () => void;
}) {
  const rule = loaded?.kind === "current" ? (loaded as Rule) : null;
  const idle = !locked && !editing && !confirming;
  return (
    <section className="panel pad stack" aria-labelledby="requirements-current-title">
      <h2 id="requirements-current-title">Current rule</h2>
      {unsupported(read.error) ? (
        <p className="notice" role="status">
          This server cannot manage required Actions jobs from the web. Use gp actions require, or
          ask the operator to update the server.
        </p>
      ) : (
        read.error && (
          <div className="problem row" role="alert">
            <TriangleAlert />
            <span>
              {read.error.message} The rule for <bdi>{branch}</bdi> could not be read, so no change
              can be proposed.
            </span>
            <button type="button" onClick={read.retry}>
              <RefreshCw />
              Retry
            </button>
          </div>
        )
      )}
      {!loaded && !read.error && <Loading>Loading the rule for {branch}</Loading>}
      {loaded?.kind === "legacy" && (
        <p className="notice" role="status">
          This server does not report queue checks for required jobs, so a change could drop them.
          Ask the operator to update the server before changing required jobs here.
        </p>
      )}
      {rule && (
        <>
          {read.refreshing && <Loading>Checking the current rule again</Loading>}
          <dl className="facts">
            <dt>Branch</dt>
            <dd>
              <bdi className="policy-path">{rule.branch}</bdi>
            </dd>
            <dt>Rule version</dt>
            <dd>{rule.version}</dd>
            <dt>Queue checks</dt>
            <dd>
              {rule.queue
                ? "On. Queued merges must pass these jobs again on the merge commit."
                : "Off"}
            </dd>
            <dt>Required jobs</dt>
            <dd>
              {rule.jobs.length ? (
                <JobList jobs={rule.jobs} label={"Required jobs for " + rule.branch} />
              ) : (
                "None. Merges into this branch do not wait for Actions jobs."
              )}
            </dd>
          </dl>
          <p className="hint">
            The version counts every change to this branch rule, including merge policy changes.
            This list does not show whether the branch is protected; the server checks that when you
            save.
          </p>
          {fresh && idle && (
            <div className="row">
              <button type="button" className="primary" onClick={edit}>
                {fresh.jobs.length ? "Edit required jobs" : "Add required jobs"}
              </button>
              {fresh.jobs.length > 0 && (
                <button type="button" className="danger" onClick={reviewClear}>
                  Clear required jobs
                </button>
              )}
            </div>
          )}
        </>
      )}
    </section>
  );
}

function Editor({
  draft,
  setDraft,
  current,
  fresh,
  stale,
  locked,
  confirming,
  problem,
  review,
  rebase,
  discard,
}: {
  draft: Draft;
  setDraft: (change: (previous: Draft) => Draft) => void;
  current: Rule | null;
  fresh: boolean;
  stale: boolean;
  locked: boolean;
  confirming: boolean;
  problem?: RowProblem;
  review: () => void;
  rebase: () => void;
  discard: () => void;
}) {
  const frozen = locked || confirming;
  const reviewButton = useRef<HTMLButtonElement>(null);
  const fields = useRef<HTMLDivElement>(null);
  const wasConfirming = useRef(false);
  const focusRow = useRef<number | null>(null);
  useEffect(() => {
    if (!confirming && wasConfirming.current) {
      const active = document.activeElement;
      if (idle(active, reviewButton.current)) reviewButton.current?.focus();
    }
    wasConfirming.current = confirming;
  }, [confirming]);
  useEffect(() => {
    if (!problem) return;
    const selector =
      problem.field === "list"
        ? null
        : `[data-row="${problem.key}"][data-field="${problem.field}"]`;
    if (selector) fields.current?.querySelector<HTMLElement>(selector)?.focus();
  }, [problem]);
  useEffect(() => {
    if (focusRow.current === null) return;
    fields.current
      ?.querySelector<HTMLElement>(`[data-row="${focusRow.current}"][data-field="path"]`)
      ?.focus();
    focusRow.current = null;
  });
  const invalid = (key: number, field: string) =>
    problem && problem.key === key && problem.field === field ? true : undefined;
  const editRow = (key: number, change: Partial<Row>) =>
    setDraft((previous) => ({
      ...previous,
      rows: previous.rows.map((row) => (row.key === key ? { ...row, ...change } : row)),
    }));
  const full = draft.rows.length >= MAX_REQUIRED;
  const blocked = frozen || stale || !fresh;
  return (
    <section className="panel pad stack" aria-labelledby="requirements-edit-title">
      <h2 id="requirements-edit-title">
        Edit required jobs for <bdi className="policy-path">{draft.branch}</bdi>
      </h2>
      <p className="subtle">
        Based on rule version {draft.version}. Saving replaces the complete list.
      </p>
      {stale && current && (
        <div className="problem stack" role="alert">
          <span className="row">
            <TriangleAlert />
            <span>
              The rule changed to version {current.version} after you started editing version{" "}
              {draft.version}. Your rows are kept but cannot be saved against the old version.
              Compare them with the current rule above, then continue with version {current.version}{" "}
              or discard them.
            </span>
          </span>
          <div className="row">
            <button type="button" onClick={rebase} aria-disabled={frozen || undefined}>
              Continue with version {current.version}
            </button>
          </div>
        </div>
      )}
      {!fresh && !stale && (
        <p className="notice" role="status">
          The current rule is not confirmed. Reload it before reviewing these changes.
        </p>
      )}
      <ul className="hint requirements-rules">
        <li>
          Only a protected branch can require jobs, and each workflow path needs an enabled,
          approved policy that runs on <code>pull_request</code>.
        </li>
        <li>
          Use the exact job ID from the workflow file, not its display name. For a job inside a
          called workflow, join the IDs with a slash, such as <code>call/build</code>.
        </li>
        <li>
          A job that a run does not plan, skips or fails blocks the merge, including after a rename.
        </li>
      </ul>
      {/* No form element: Enter in a field must never review or save. */}
      <div ref={fields} className="stack requirements-fields" role="group" aria-label="Job list">
        <fieldset className="requirements-rows stack">
          <legend>
            Jobs ({draft.rows.length} of {MAX_REQUIRED})
          </legend>
          {draft.rows.length === 0 && (
            <p className="subtle">
              No jobs. Add at least one, or use Clear required jobs to remove them all.
            </p>
          )}
          {draft.rows.map((row, index) => {
            const n = index + 1;
            return (
              <div className="requirements-row" key={row.key}>
                <label>
                  Workflow path
                  <input
                    aria-label={"Job " + n + " workflow path"}
                    data-row={row.key}
                    data-field="path"
                    value={row.path}
                    placeholder=".github/workflows/ci.yml"
                    spellCheck={false}
                    autoCapitalize="off"
                    autoComplete="off"
                    readOnly={frozen}
                    aria-invalid={invalid(row.key, "path")}
                    onChange={(e) => editRow(row.key, { path: e.target.value })}
                  />
                </label>
                <label>
                  Job ID
                  <input
                    aria-label={"Job " + n + " ID"}
                    data-row={row.key}
                    data-field="job"
                    value={row.job}
                    placeholder="test"
                    spellCheck={false}
                    autoCapitalize="off"
                    autoComplete="off"
                    readOnly={frozen}
                    aria-invalid={invalid(row.key, "job")}
                    onChange={(e) => editRow(row.key, { job: e.target.value })}
                  />
                </label>
                <button
                  type="button"
                  className="icon"
                  aria-label={"Remove job " + n}
                  title={"Remove job " + n}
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
              aria-disabled={frozen || full || undefined}
              onClick={() => {
                if (frozen || full) return;
                focusRow.current = draft.next;
                setDraft((previous) => ({
                  ...previous,
                  next: previous.next + 1,
                  rows: [...previous.rows, { key: previous.next, path: "", job: "" }],
                }));
              }}
            >
              <Plus />
              Add job
            </button>
            {full && <span className="subtle">The list holds at most {MAX_REQUIRED} jobs.</span>}
          </div>
        </fieldset>
        <fieldset className="requirements-queue stack">
          <legend>Queue checks</legend>
          <p className="hint">
            Currently {current?.queue ? "on" : "off"}. Choose again for this change. Queue checks
            run these jobs again on the exact merge commit before a queued merge is published. They
            need a branch rule that merges only through the queue, an enabled policy for each path
            that runs on <code>merge_group</code>, and a repository that is not in Hybrid mode.
          </p>
          <label className="requirements-choice">
            <input
              type="radio"
              name="requirements-queue"
              checked={draft.queue === false}
              disabled={frozen}
              onChange={() => setDraft((previous) => ({ ...previous, queue: false }))}
            />
            Off: queued merges do not run these jobs again
          </label>
          <label className="requirements-choice">
            <input
              type="radio"
              name="requirements-queue"
              checked={draft.queue === true}
              disabled={frozen}
              onChange={() => setDraft((previous) => ({ ...previous, queue: true }))}
            />
            On: queued merges must pass these jobs again
          </label>
        </fieldset>
        {problem && (
          <div className="problem row" role="alert">
            <TriangleAlert />
            <span>{problem.message}</span>
          </div>
        )}
        {locked && (
          <p className="hint">The list stays locked until the result of the change is known.</p>
        )}
        {!confirming && !locked && (
          <div className="row">
            <button
              ref={reviewButton}
              type="button"
              className="primary"
              aria-disabled={blocked || undefined}
              onClick={() => {
                if (!blocked) review();
              }}
            >
              Review change
            </button>
            <button type="button" onClick={discard}>
              Discard changes
            </button>
          </div>
        )}
      </div>
    </section>
  );
}

function Changed({ target }: { target: Target }) {
  const { added, removed, kept } = changes(target.before.jobs, target.jobs);
  return (
    <>
      {added.length > 0 && (
        <>
          <dt>Added ({added.length})</dt>
          <dd>
            <JobList jobs={added} label="Added jobs" />
          </dd>
        </>
      )}
      {removed.length > 0 && (
        <>
          <dt>Removed ({removed.length})</dt>
          <dd>
            <JobList jobs={removed} label="Removed jobs" />
          </dd>
        </>
      )}
      {kept.length > 0 && (
        <>
          <dt>Unchanged ({kept.length})</dt>
          <dd>
            <JobList jobs={kept} label="Unchanged jobs" />
          </dd>
        </>
      )}
    </>
  );
}

const onOff = (value: boolean) => (value ? "on" : "off");

function RequireConfirm({
  target,
  cancel,
  confirm,
  blocked,
}: {
  target: Target;
  cancel: () => void;
  confirm: () => void;
  blocked: boolean;
}) {
  const cancelButton = useRef<HTMLButtonElement>(null);
  useEffect(() => cancelButton.current?.focus(), []);
  const clearing = target.kind === "clear";
  const queueChange = target.before.queue !== target.queue;
  return (
    <section
      className="approval-confirm requirements-confirm stack"
      aria-labelledby="requirements-confirm-title"
      onKeyDown={(event) => {
        if (event.key === "Escape") {
          event.stopPropagation();
          cancel();
        }
      }}
    >
      <h2 id="requirements-confirm-title">
        {clearing ? "Clear every required job on " : "Replace the required jobs on "}
        <bdi className="policy-path">{target.branch}</bdi>?
      </h2>
      <dl className="facts">
        <dt>Branch</dt>
        <dd>
          <bdi className="policy-path">{target.branch}</bdi>
        </dd>
        <dt>Rule version</dt>
        <dd>
          {target.version}, saved as {target.version + 1}
        </dd>
        <dt>Queue checks</dt>
        <dd>
          {queueChange ? (
            <span className="approval-changed">
              {onOff(target.before.queue)} → {onOff(target.queue)}
            </span>
          ) : (
            "Stays " + onOff(target.queue)
          )}
        </dd>
        <Changed target={target} />
      </dl>
      <ul className="approval-consequences">
        {clearing ? (
          <li>
            Pull requests into this branch no longer wait for any Actions job, and queue checks are
            turned off with them.
          </li>
        ) : (
          <>
            <li>
              Pull requests into this branch are blocked until every listed job has succeeded for
              their current base and head. A job missing from the run blocks the merge.
            </li>
            <li>
              The server checks that the branch is protected and that each path has an enabled
              policy that runs on <code>pull_request</code>
              {target.queue && (
                <>
                  {" "}
                  and <code>merge_group</code>, that the rule merges only through the queue, and
                  that the repository is not in Hybrid mode
                </>
              )}
              . It refuses the change otherwise.
            </li>
            {target.queue && (
              <li>Queued merges must pass these jobs again on the exact merge commit.</li>
            )}
          </>
        )}
        <li>
          If another change reaches this branch rule first, the server refuses this one and nothing
          is saved.
        </li>
      </ul>
      {blocked && <p className="hint">Wait for the earlier change request to finish.</p>}
      <div className="row">
        <button ref={cancelButton} type="button" onClick={cancel}>
          Cancel
        </button>
        <button
          type="button"
          className={clearing ? "danger" : "primary"}
          aria-disabled={blocked || undefined}
          onClick={() => {
            if (!blocked) confirm();
          }}
        >
          {clearing ? "Clear required jobs" : "Replace required jobs"}
        </button>
      </div>
    </section>
  );
}

/** The state of a submitted change, kept until the administrator dismisses it. */
function RequireStatus({
  slot,
  retry,
  clear,
}: {
  slot: Slot;
  retry: () => void;
  clear: () => void;
}) {
  const panel = useRef<HTMLElement>(null);
  useEffect(() => {
    // Follow the action that changed the phase without pulling focus from another control.
    const active = document.activeElement;
    const page = panel.current?.closest(".action-requirements");
    if (
      idle(active, panel.current) ||
      panel.current?.contains(active) ||
      (page?.querySelector(".requirements-confirm, .requirements-fields")?.contains(active) ??
        false)
    )
      panel.current?.focus();
  }, [slot.phase]);
  const { target } = slot;
  const summary =
    target.kind === "clear"
      ? "Clear every required job"
      : "Replace with " +
        target.jobs.length +
        (target.jobs.length === 1 ? " job" : " jobs") +
        ", queue checks " +
        onOff(target.queue);
  return (
    <section
      ref={panel}
      tabIndex={-1}
      className={"approval-status requirements-status stack approval-phase-" + slot.phase}
      aria-labelledby="requirements-status-title"
    >
      <h2 id="requirements-status-title">
        {slot.phase === "pending"
          ? "Saving required jobs"
          : slot.phase === "uncertain"
            ? "Change result unknown"
            : slot.phase === "failed"
              ? "Change refused"
              : "Change recorded"}
      </h2>
      <p className="subtle">
        <bdi className="policy-path">{target.branch}</bdi> at rule version {target.version}:{" "}
        {summary}.
      </p>
      {slot.phase === "pending" && <Loading>Saving required jobs</Loading>}
      {slot.phase === "uncertain" && (
        <>
          <div className="problem row" role="alert">
            <TriangleAlert />
            <span>{slot.message}</span>
          </div>
          <JobList jobs={target.jobs} label="Jobs in this request" />
          <p className="notice">
            Retry sends the same request ID, branch, version, jobs and queue choice, so the server
            returns the original result instead of applying the change twice. It never targets a
            newer rule. <CopyValue value={slot.requestId} label="change request ID" />
          </p>
          <div className="row">
            <button type="button" className="primary" onClick={retry}>
              Retry change request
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
      {slot.phase === "done" && <Receipt target={target} receipt={slot.receipt} clear={clear} />}
    </section>
  );
}

function Receipt({ target, receipt, clear }: { target: Target; receipt: Rule; clear: () => void }) {
  const same = receipt.version === target.version;
  return (
    <>
      <p className="approval-done row" role="status">
        <CircleCheck aria-hidden="true" />
        <span>
          {same
            ? "The rule already matched at version " + receipt.version + ". Nothing changed."
            : "The server recorded rule version " + receipt.version + "."}
        </span>
      </p>
      <dl className="facts">
        <dt>Branch</dt>
        <dd>
          <bdi className="policy-path">{receipt.branch}</bdi>
        </dd>
        <dt>Queue checks</dt>
        <dd>{receipt.queue ? "On" : "Off"}</dd>
        <dt>Required jobs</dt>
        <dd>
          {receipt.jobs.length ? <JobList jobs={receipt.jobs} label="Recorded jobs" /> : "None"}
        </dd>
      </dl>
      <p className="hint">
        This is what the server recorded for this request. The current rule is read again separately
        and may already differ.
      </p>
      <div className="row">
        <button type="button" onClick={clear}>
          Done
        </button>
      </div>
    </>
  );
}
