import { useContext, useEffect, useRef, useState, type FormEvent, type ReactNode } from "react";
import { Link } from "react-router";
import { ChevronRight, TriangleAlert } from "lucide-react";
import { Access, Failure, request } from "./api";
import {
  changeFields,
  previewFor,
  validRef,
  validWorkflowPath,
  type Dependency,
  type Diagnostic,
  type Job,
  type PreviewReport,
} from "./action-preview";
import { approvalTarget, ineligible } from "./action-approval";
import { ApprovalOffer, ApprovalStatus, type Approval } from "./actions-approve";
import { CopyValue, Loading } from "./ui";

/** Draft fields that survive permission checks while the list stays open. */
export type PreviewDraft = { open: boolean; path: string; ref: string };
export const emptyDraft: PreviewDraft = { open: false, path: "", ref: "" };

type Outcome =
  | { kind: "idle" }
  | { kind: "pending" }
  | { kind: "report"; report: PreviewReport; ref: string; epoch: number }
  | { kind: "error"; message: string };

const statusLabel = {
  valid: "Valid",
  invalid: "Invalid",
  unsupported: "Unsupported",
} as const;

// Validation is a read, so the message never suggests checking for a partial change.
function explain(error: Failure) {
  switch (error.code) {
    case "not_found":
      return "This server cannot preview Actions workflows. The policy list is unchanged.";
    case "bad_response":
      return "The server returned a preview that does not match this request. Nothing is shown.";
    case "forbidden":
      return "Only the repository owner can preview workflows. Access is being checked again.";
    case "auth_required":
      return "Your session ended. Sign in again to preview workflows.";
    case "csrf_failed":
      return "The session check failed. Validate again after the session refreshes.";
    default:
      return error.message;
  }
}

/**
 * Owner-only preview of a YAML workflow at a branch, ref or commit.
 *
 * Callers must render it only for the confirmed owner and remount it (via key)
 * when the repository, user or access generation changes, so a reply to an
 * earlier request can never appear. It sends exactly {path, ref} to the
 * validation endpoint on explicit submission and nothing else. Approval state
 * comes from the parent so it survives the remounts; only the confirm button of
 * a valid, unedited report submits it.
 *
 * The parent owns the confirmation so that only one policy confirmation is
 * open on the page. `epoch` changes whenever another write may have changed a
 * policy; a report from an earlier epoch is stale and needs a new comparison.
 * `blocked` keeps approval inert while another policy write is unresolved.
 */
export function PreviewWorkflow({
  root,
  paths,
  draft,
  setDraft,
  approval,
  confirming,
  setConfirming,
  epoch,
  blocked,
}: {
  root: string;
  paths: string[];
  draft: PreviewDraft;
  setDraft: (update: (previous: PreviewDraft) => PreviewDraft) => void;
  approval: Approval;
  confirming: boolean;
  setConfirming: (open: boolean) => void;
  epoch: number;
  blocked: boolean;
}) {
  const { csrf, fail } = useContext(Access);
  const [outcome, setOutcome] = useState<Outcome>({ kind: "idle" });
  const { locked } = approval;
  const stale = outcome.kind === "report" && outcome.epoch !== epoch;
  const inflight = useRef<AbortController | undefined>(undefined);
  const form = useRef<HTMLFormElement>(null);
  useEffect(() => () => inflight.current?.abort(), []);

  function discard() {
    inflight.current?.abort();
    inflight.current = undefined;
    setConfirming(false);
    setOutcome({ kind: "idle" });
    approval.clear();
  }
  function edit(field: "path" | "ref", value: string) {
    if (locked) return;
    discard();
    setDraft((previous) => ({ ...previous, [field]: value }));
  }
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (inflight.current || locked) return;
    setConfirming(false);
    approval.clear();
    const { path, ref } = draft;
    if (!validWorkflowPath(path) || !validRef(ref)) {
      setOutcome({
        kind: "error",
        message: !validWorkflowPath(path)
          ? "Enter a workflow path such as .github/workflows/ci.yml (at most 255 bytes)."
          : "Enter a branch name, a full ref such as refs/heads/main, or a 40-character commit.",
      });
      return;
    }
    const controller = new AbortController();
    inflight.current = controller;
    const started = epoch;
    setOutcome({ kind: "pending" });
    try {
      const report = await request(root + "/actions/validate", previewFor(path, ref), {
        post: { path, ref },
        csrf,
        signal: controller.signal,
      });
      if (inflight.current !== controller) return;
      setOutcome({ kind: "report", report, ref, epoch: started });
    } catch (error) {
      if (inflight.current !== controller) return;
      if (!(error instanceof Failure)) throw error;
      setOutcome({ kind: "error", message: explain(error) });
      // Session and permission failures follow the shared recheck path.
      fail(error);
    } finally {
      if (inflight.current === controller) inflight.current = undefined;
    }
  }

  function approve() {
    if (locked || blocked || stale || outcome.kind !== "report" || ineligible(outcome.report))
      return;
    // The report must still describe the draft; an old report never acts on a new one.
    if (outcome.report.path !== draft.path || outcome.ref !== draft.ref) return;
    const target = approvalTarget(outcome.report, outcome.ref);
    setConfirming(false);
    setOutcome({ kind: "idle" });
    approval.submit(target);
  }

  const pending = outcome.kind === "pending";
  const slot = approval.slot;
  return (
    <section className="panel action-preview" aria-label="Workflow preview">
      {/* A controlled button keeps closing synchronous. Native details toggle
          events can coalesce a quick close and reopen into no event at all. */}
      <button
        type="button"
        className="disclosure"
        aria-expanded={draft.open}
        aria-controls="action-preview-body"
        aria-disabled={locked || undefined}
        onClick={() => {
          if (locked) return;
          if (draft.open) discard();
          setDraft((previous) => ({ ...previous, open: !draft.open }));
        }}
      >
        <ChevronRight aria-hidden="true" />
        Preview workflow
      </button>
      {draft.open && (
        <div id="action-preview-body" className="stack pad">
          <p className="hint">
            Check a workflow at a branch, ref or commit. A preview creates no policy, receipt or
            run.
          </p>
          <form ref={form} className="preview-form" onSubmit={submit} noValidate>
            <label>
              Workflow path
              <input
                name="path"
                value={draft.path}
                list="action-workflow-paths"
                placeholder=".github/workflows/ci.yml"
                spellCheck={false}
                autoCapitalize="off"
                autoComplete="off"
                readOnly={locked}
                onChange={(e) => edit("path", e.target.value)}
              />
            </label>
            <datalist id="action-workflow-paths">
              {paths.map((path) => (
                <option key={path} value={path} />
              ))}
            </datalist>
            <label>
              Branch, ref or commit
              <input
                name="ref"
                value={draft.ref}
                placeholder="main"
                spellCheck={false}
                autoCapitalize="off"
                autoComplete="off"
                readOnly={locked}
                onChange={(e) => edit("ref", e.target.value)}
              />
            </label>
            <button type="submit" className="primary" aria-disabled={pending || locked}>
              {pending ? "Validating…" : "Validate"}
            </button>
          </form>
          {paths.length > 0 && (
            <p className="hint">Suggestions list the workflow paths that already have a policy.</p>
          )}
          {pending && <Loading>Validating workflow</Loading>}
          {outcome.kind === "error" && (
            <div className="problem row" role="alert">
              <TriangleAlert />
              <span>{outcome.message}</span>
            </div>
          )}
          {locked && (
            <p className="hint">The fields stay locked until the approval result is known.</p>
          )}
          {slot ? (
            <Report
              report={slot.target.report}
              requested={slot.target.requested}
              root={root}
              submitted
            >
              <ApprovalStatus
                approval={{ ...approval, slot }}
                root={root}
                revalidate={() => form.current?.requestSubmit()}
              />
            </Report>
          ) : (
            outcome.kind === "report" &&
            (stale ? (
              <p className="notice" role="status">
                A workflow policy changed after this preview. Validate again to compare with the
                current version.
              </p>
            ) : (
              <Report report={outcome.report} requested={outcome.ref} root={root}>
                <ApprovalOffer
                  report={outcome.report}
                  root={root}
                  confirming={confirming}
                  setConfirming={setConfirming}
                  blocked={blocked}
                  onConfirm={approve}
                />
              </Report>
            ))
          )}
        </div>
      )}
    </section>
  );
}

function Report({
  report,
  requested,
  root,
  submitted = false,
  children,
}: {
  report: PreviewReport;
  requested: string;
  root: string;
  submitted?: boolean;
  children: ReactNode;
}) {
  return (
    <section className="stack preview-report" aria-labelledby="preview-title">
      <div className="row">
        <strong className={"outcome preview-" + report.status}>{statusLabel[report.status]}</strong>
        <h2 id="preview-title">
          <bdi className="policy-path">{report.path}</bdi>
        </h2>
      </div>
      <dl className="facts">
        <dt>Requested</dt>
        <dd>
          <code className="policy-path">{requested}</code>
        </dd>
        <dt>Resolved commit</dt>
        <dd>
          <CopyValue label="resolved commit" value={report.source_commit} />
        </dd>
        <dt>Approval fingerprint</dt>
        <dd>
          <CopyValue label="preview approval fingerprint" value={report.approval_fingerprint} />
        </dd>
        <dt>Workflow file sha256</dt>
        <dd>
          {report.root_sha256 ? (
            <CopyValue label="preview workflow file sha256" value={report.root_sha256} />
          ) : (
            "None"
          )}
        </dd>
        <dt>Dependency graph sha256</dt>
        <dd>
          <CopyValue label="preview dependency graph sha256" value={report.graph_sha256} />
        </dd>
        <dt>Engine</dt>
        <dd>
          <code>{report.engine_revision}</code>
        </dd>
        <dt>Triggers</dt>
        <dd>{report.triggers.length ? report.triggers.join(", ") : "No triggers"}</dd>
        {submitted ? (
          <>
            <dt>Policy at preview</dt>
            <dd>
              {report.current_policy ? (
                <Link to={root + "/actions/" + report.current_policy.id}>
                  Version {report.current_policy.version} · Policy #{report.current_policy.id}
                </Link>
              ) : (
                "None (version 0)"
              )}
            </dd>
          </>
        ) : (
          <Current report={report} root={root} />
        )}
      </dl>
      {report.status !== "valid" && (
        <p className="notice">
          This workflow is {report.status}. The diagnostics below list each problem with its
          location.
        </p>
      )}
      {children}
      <Diagnostics rows={report.diagnostics} />
      <Changes report={report} submitted={submitted} />
      <Jobs rows={report.jobs} />
      <div className="policy-columns">
        <Pins report={report} />
        <Scope report={report} />
      </div>
      <Files report={report} />
    </section>
  );
}

function Current({ report, root }: { report: PreviewReport; root: string }) {
  const current = report.current_policy;
  if (!current)
    return (
      <>
        <dt>Current policy</dt>
        <dd>None. The current version is 0.</dd>
      </>
    );
  return (
    <>
      <dt>Current policy</dt>
      <dd className="stack tight">
        <span>
          <Link to={root + "/actions/" + current.id}>
            Version {current.version} · Policy #{current.id}
          </Link>{" "}
          · {current.enabled ? "Approved" : "Disabled"}
        </span>
        <strong className={current.matches_active_approval ? "preview-match" : undefined}>
          {current.matches_active_approval
            ? "The active approval matches this preview."
            : "The active approval does not match this preview."}
        </strong>
        <span>
          Recorded commit <CopyValue label="current policy commit" value={current.source_commit} />
        </span>
        <span>
          Recorded fingerprint{" "}
          <CopyValue label="current policy fingerprint" value={current.approval_fingerprint} />
        </span>
      </dd>
    </>
  );
}

function location(row: Diagnostic) {
  let where = row.file || "Unknown file";
  if (row.line != null) {
    where += ":" + row.line;
    if (row.column != null) where += ":" + row.column;
  }
  return where;
}

function Diagnostics({ rows }: { rows: Diagnostic[] }) {
  return (
    <section className="stack" aria-labelledby="preview-diagnostics">
      <h3 id="preview-diagnostics">Diagnostics · {rows.length}</h3>
      {!rows.length ? (
        <span>No diagnostics.</span>
      ) : (
        <ul className="policy-list">
          {rows.map((row, index) => (
            <li key={index} className="stack tight">
              <span>
                <strong className={"outcome preview-" + row.kind}>
                  {row.kind === "invalid" ? "Invalid" : "Unsupported"}
                </strong>{" "}
                <code className="policy-path">{location(row)}</code>
              </span>
              <span className="preview-reason">{row.reason}</span>
              <span className="subtle">
                Code <code>{row.code}</code>
                {row.path ? (
                  <>
                    {" "}
                    · Field <code className="policy-path">{row.path}</code>
                  </>
                ) : null}
                {row.key ? (
                  <>
                    {" "}
                    · Key <code className="policy-path">{row.key}</code>
                  </>
                ) : null}
                {row.capability ? (
                  <>
                    {" "}
                    · Capability <code className="policy-path">{row.capability}</code>
                  </>
                ) : null}
              </span>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

const changeLabels: Record<(typeof changeFields)[number], string> = {
  files_added: "Files added",
  files_removed: "Files removed",
  files_modified: "Files changed",
  pins_added: "Action pins added",
  pins_removed: "Action pins removed",
  pins_modified: "Action pins changed",
};

function Changes({ report, submitted }: { report: PreviewReport; submitted: boolean }) {
  const shown = changeFields.filter((key) => report.changed_pins[key].length);
  return (
    <section className="stack" aria-labelledby="preview-changes">
      <h3 id="preview-changes">
        {submitted
          ? "Changes at preview"
          : report.current_policy
            ? "Changes from the current policy"
            : "Changes from no policy"}
      </h3>
      {!shown.length ? (
        <span>No file or action pin changes.</span>
      ) : (
        <dl className="facts">
          {shown.map((key) => (
            <ChangeGroup key={key} label={changeLabels[key]} values={report.changed_pins[key]} />
          ))}
        </dl>
      )}
    </section>
  );
}
function ChangeGroup({ label, values }: { label: string; values: string[] }) {
  return (
    <>
      <dt>
        {label} · {values.length}
      </dt>
      <dd>
        <ul className="pairs">
          {values.map((value) => (
            <li key={value}>
              <code className="policy-path">{value}</code>
            </li>
          ))}
        </ul>
      </dd>
    </>
  );
}

function displayLabel(label: string) {
  return label.trim() === label ? label : JSON.stringify(label);
}

function runsOn(value: Job["runs_on"]) {
  if (value === null) return "none";
  return typeof value === "string" ? displayLabel(value) : value.map(displayLabel).join(", ");
}

function Jobs({ rows }: { rows: Job[] }) {
  return (
    <section className="stack" aria-labelledby="preview-jobs">
      <h3 id="preview-jobs">Jobs · {rows.length}</h3>
      {!rows.length ? (
        <span>No jobs.</span>
      ) : (
        <ul className="policy-list">
          {rows.map((row, index) => (
            <li key={index} className="stack tight">
              <span>
                <strong>
                  <code className="policy-path">{row.id}</code>
                </strong>{" "}
                <span className="subtle">
                  · <bdi className="policy-path">{row.file}</bdi>
                </span>
              </span>
              <span>
                Runs on <code className="policy-path">{runsOn(row.runs_on)}</code>
              </span>
              {row.uses && (
                <span>
                  Uses <code className="policy-path">{row.uses}</code>
                </span>
              )}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

function TreeDigests({
  row,
  label,
}: {
  row: Dependency | PreviewReport["files"][number];
  label: string;
}) {
  return (
    <>
      {row.tree_oid && (
        <span>
          Local tree <CopyValue label={"tree ID for " + label} value={row.tree_oid} />
        </span>
      )}
      {row.tree_sha256 && (
        <span>
          Tree sha256 <CopyValue label={"tree sha256 for " + label} value={row.tree_sha256} />
        </span>
      )}
      {row.content_tree_sha256 && (
        <span>
          Content tree sha256{" "}
          <CopyValue label={"content tree sha256 for " + label} value={row.content_tree_sha256} />
        </span>
      )}
    </>
  );
}

function Pins({ report }: { report: PreviewReport }) {
  const local = report.local_dependencies;
  return (
    <section className="stack" aria-labelledby="preview-pins">
      <h3 id="preview-pins">Action references</h3>
      {!report.pins.length && !local.length && <span>No action references.</span>}
      <ul className="policy-list">
        {report.pins.map((pin) => (
          <li key={"remote\0" + pin.ref} className="stack tight">
            <span>
              <strong>Reviewed pin</strong> <span className="subtle">· remote action</span>
            </span>
            <span>
              Requested <code className="policy-path">{pin.ref}</code>
            </span>
            <span>
              Resolved{" "}
              <CopyValue label={"preview resolved commit for " + pin.ref} value={pin.commit} />
            </span>
            {pin.content_sha256 ? (
              <span>
                Content sha256{" "}
                <CopyValue
                  label={"preview content sha256 for " + pin.ref}
                  value={pin.content_sha256}
                />
              </span>
            ) : (
              <span className="subtle">Content digest not recorded.</span>
            )}
          </li>
        ))}
        {local.map((row, index) => (
          <li key={"local\0" + index} className="stack tight">
            <span>
              <strong>Repository file</strong>{" "}
              <span className="subtle">
                · {row.kind.replace("_", " ")}
                {row.kind === "local_action" && row.using ? " · " + row.using : ""}
              </span>
            </span>
            <span>
              <code className="policy-path">{row.file}</code>{" "}
              <span className="subtle">· {row.bytes.toLocaleString()} bytes</span>
            </span>
            <span>
              sha256{" "}
              <CopyValue label={"preview sha256 for dependency " + row.file} value={row.sha256} />
            </span>
            <TreeDigests row={row} label={"dependency " + row.file} />
          </li>
        ))}
      </ul>
    </section>
  );
}

function Pairs({ values }: { values: [string, string | number][] }) {
  if (!values.length) return <>None</>;
  return (
    <ul className="pairs">
      {values.map(([key, value]) => (
        <li key={key}>
          <code>{key}</code> {String(value).replaceAll("_", " ")}
        </li>
      ))}
    </ul>
  );
}

function Scope({ report }: { report: PreviewReport }) {
  const sorted = <T,>(record: Record<string, T>) =>
    Object.entries(record).sort(([a], [b]) => (a < b ? -1 : 1));
  return (
    <section className="stack" aria-labelledby="preview-scope">
      <h3 id="preview-scope">Permissions and pools</h3>
      <dl className="facts">
        <dt>Maximum permissions</dt>
        <dd>
          <Pairs values={sorted(report.max_permissions)} />
        </dd>
        <dt>Runner pools</dt>
        <dd>
          {report.runner_pools.length ? (
            <ul className="pairs">
              {report.runner_pools.map((pool) => (
                <li key={pool}>
                  <code>{displayLabel(pool)}</code>
                </li>
              ))}
            </ul>
          ) : (
            "None"
          )}
        </dd>
        <dt>Validation limits</dt>
        <dd>
          <Pairs values={sorted(report.limits)} />
        </dd>
      </dl>
    </section>
  );
}

function Files({ report }: { report: PreviewReport }) {
  return (
    <section className="stack" aria-labelledby="preview-files">
      <h3 id="preview-files">Files · {report.files.length}</h3>
      {!report.files.length && <span>No files.</span>}
      <ul className="policy-list">
        {report.files.map((row) => (
          <li key={row.file} className="stack tight">
            <span>
              <code className="policy-path">{row.file}</code>{" "}
              <span className="subtle">· {row.bytes.toLocaleString()} bytes</span>
            </span>
            <span>
              sha256 <CopyValue label={"preview sha256 for " + row.file} value={row.sha256} />
            </span>
            <TreeDigests row={row} label={row.file} />
          </li>
        ))}
      </ul>
    </section>
  );
}
