import { useEffect, useRef, useState } from "react";
import { Link } from "react-router";
import { ack, branches, useRead, useWrite } from "./api";
import { checkPattern, policies, policy, type Policy } from "./landing";
import { CopyValue, Loading, Problem, WriteProblem } from "./ui";

const validCheck = new RegExp("^" + checkPattern + "$");
type Draft = { version: number; approvals: string; checks: string; queue: boolean };
function fields(rule: Policy): Draft {
  return {
    version: rule.version,
    approvals: String(rule.approvals),
    checks: rule.checks.join(","),
    queue: rule.queue_only,
  };
}

export function MergePolicy({
  root,
  version,
  refreshAudit,
  dirty,
}: {
  root: string;
  version: number;
  refreshAudit: () => void;
  dirty: (value: boolean) => void;
}) {
  const path = root + "/merge-policy";
  const rules = useRead(path, policies, true, null, { version });
  const refs = useRead(root + "/branches", branches, true, null, { version });
  const [branch, setBranch] = useState("");
  const [manual, setManual] = useState("");
  const current = useRead(
    branch ? path + "?" + new URLSearchParams({ branch }) : null,
    policy,
    true,
    null,
    { version },
  );
  const rule = current.data?.branch === branch ? current.data : undefined;
  const [draft, setDraft] = useState<Draft>();
  const [confirm, setConfirm] = useState<string>();
  const [saved, setSaved] = useState(false);
  const save = useWrite(path, ack, true);
  const [conflict, setConflict] = useState(false);
  const cancel = useRef<HTMLButtonElement>(null);
  const remove = useRef<HTMLButtonElement>(null);
  const feedback = useRef<HTMLDivElement>(null);
  const pending = save.locked || confirm !== undefined || !!draft;
  useEffect(() => dirty(pending), [dirty, pending]);
  useEffect(() => setConfirm(undefined), [rule?.version]);
  useEffect(() => {
    if (confirm !== undefined) cancel.current?.focus();
  }, [confirm !== undefined]);
  useEffect(() => {
    if (saved || save.error) feedback.current?.focus();
  }, [saved, save.error, current.refreshing]);
  const names = new Set(refs.data?.items.map((item) => item.name));
  const protectedNames = new Set(rules.data?.items.map((item) => item.branch));
  const choices = [...new Set([...protectedNames, ...names])];
  function choose(value: string) {
    setBranch(value);
    setManual(value);
    setSaved(false);
    save.clearError();
    setConflict(false);
    if (value === branch) current.retry();
  }
  function submit(payload: Record<string, string>) {
    setSaved(false);
    setConfirm(undefined);
    save.send(
      payload,
      () => {
        setDraft(undefined);
        setConflict(false);
        setSaved(true);
        current.retry();
        rules.retry();
        refreshAudit();
      },
      (error) => {
        if (error.code === "policy_changed") {
          setConflict(true);
          current.retry();
          rules.retry();
        }
      },
    );
  }
  const outdated = draft && rule && draft.version !== rule.version;
  const values = draft ?? (rule && fields(rule));
  function change(next: Partial<Draft>) {
    if (values) setDraft({ ...values, ...next });
    setSaved(false);
    save.clearError();
  }
  function close() {
    setConfirm(undefined);
    requestAnimationFrame(() => remove.current?.focus());
  }
  const checks = values?.checks ? values.checks.split(",") : [];
  const valid =
    checks.length <= 16 &&
    new Set(checks).size === checks.length &&
    checks.every((name) => validCheck.test(name));
  const unavailable = current.refreshing || !!current.error || save.locked;
  return (
    <section className="panel pad stack policy">
      <h2>Branch protection</h2>
      <span>
        Protected branches require a pull request. Even owners cannot push directly or delete them.
      </span>
      {rules.error && (
        <Problem error={rules.error} retry={rules.retry}>
          Could not list protected branches.
        </Problem>
      )}
      {refs.error && (
        <Problem error={refs.error} retry={refs.retry}>
          Could not list live branches. Enter the exact name below.
        </Problem>
      )}
      {((!rules.data && !rules.error) ||
        (!refs.data && !refs.error) ||
        rules.refreshing ||
        refs.refreshing) && <Loading>Loading branches and rules</Loading>}
      <label>
        Branch
        <select value={branch} disabled={pending} onChange={(e) => choose(e.target.value)}>
          <option value="">Choose a branch</option>
          {branch && !choices.includes(branch) && <option value={branch}>{branch}</option>}
          {choices.map((name) => (
            <option key={name} value={name}>
              {name}
              {protectedNames.has(name) ? " · protected" : ""}
              {refs.data && !refs.error && !names.has(name) ? " · missing" : ""}
            </option>
          ))}
        </select>
      </label>
      {refs.error && (
        <form
          className="row grant"
          onSubmit={(e) => {
            e.preventDefault();
            choose(manual);
          }}
        >
          <label>
            Exact branch name
            <input
              required
              disabled={pending}
              value={manual}
              autoCapitalize="none"
              spellCheck={false}
              onChange={(e) => setManual(e.target.value)}
            />
          </label>
          <button disabled={pending}>Load rule</button>
        </form>
      )}
      <div ref={feedback} tabIndex={-1}>
        <WriteProblem {...save} />
        {save.error?.code === "requirements_present" && (
          <Link to={root + "/settings?" + new URLSearchParams({ tab: "automation", branch })}>
            Clear runner requirements in Automation
          </Link>
        )}
        {save.error?.code === "recovery_required" && (
          <p role="alert">
            Ask the operator to reconcile the repository before changing protection.
          </p>
        )}
        {save.pending && <Loading>Updating protection</Loading>}
        {save.attempt && (
          <button disabled={save.pending} onClick={() => submit(save.attempt!.payload)}>
            Retry policy change
          </button>
        )}
        {saved && <p role="status">Policy change confirmed. Check the current rule below.</p>}
        {current.error && (
          <Problem error={current.error} retry={current.retry}>
            Could not load the rule for {branch}.
          </Problem>
        )}
        {branch && ((!current.data && !current.error) || current.refreshing) && (
          <Loading>Loading current rule</Loading>
        )}
        {current.data && !rule && <p role="alert">The rule did not match the selected branch.</p>}
      </div>
      {rule && values && (
        <>
          <div className="notice stack">
            {(conflict || outdated) && (
              <strong role="alert">Review the current rule before saving again.</strong>
            )}
            <strong>
              <bdi>{branch}</bdi> · Version {rule.version} ·{" "}
              {rule.protected ? "Protected" : "Unprotected"}
            </strong>
            {rule.protected && (
              <span>
                {rule.approvals} required {rule.approvals === 1 ? "approval" : "approvals"} ·{" "}
                {rule.checks.join(", ") || "No manual checks"} ·{" "}
                {rule.queue_only ? "Queue only" : "Immediate or queued"}
              </span>
            )}
          </div>
          {outdated && !save.locked && (
            <button
              disabled={unavailable}
              onClick={() => {
                setDraft({ ...draft, version: rule.version });
                setConflict(false);
                save.clearError();
              }}
            >
              Apply my draft to version {rule.version}
            </button>
          )}
          <fieldset className="stack" disabled={unavailable || confirm !== undefined}>
            <form
              className="stack"
              onSubmit={(e) => {
                e.preventDefault();
                if (valid && !outdated && !unavailable)
                  submit({
                    branch,
                    version: String(values.version),
                    protected: "true",
                    approvals: values.approvals,
                    checks: values.checks,
                    queue_only: String(values.queue),
                  });
              }}
            >
              <label>
                Required approvals
                <input
                  required
                  type="number"
                  min="0"
                  max="10"
                  value={values.approvals}
                  onChange={(e) => change({ approvals: e.target.value })}
                />
              </label>
              <label>
                Required manual checks
                <input
                  value={values.checks}
                  aria-invalid={!valid}
                  aria-describedby="checks-hint"
                  autoCapitalize="none"
                  spellCheck={false}
                  onChange={(e) => change({ checks: e.target.value })}
                />
              </label>
              <span id="checks-hint" className="hint" role={!valid ? "alert" : undefined}>
                Up to 16 unique names separated by commas, without spaces. Use 1–32 lowercase
                letters, digits, hyphens or underscores per name. Start with a letter or digit.
              </span>
              <label className="row">
                <input
                  type="checkbox"
                  checked={values.queue}
                  onChange={(e) => change({ queue: e.target.checked })}
                />
                Require the merge queue
              </label>
              <div className="row">
                <button className="primary" disabled={!valid || outdated}>
                  {rule.protected ? "Save rule" : "Protect branch"}
                </button>
                {draft && (
                  <button
                    type="button"
                    onClick={() => {
                      setDraft(undefined);
                      save.clearError();
                      setConflict(false);
                    }}
                  >
                    Discard edits
                  </button>
                )}
              </div>
            </form>
            {rule.protected && (
              <button
                className="danger"
                ref={remove}
                disabled={!!draft}
                onClick={() => setConfirm("")}
              >
                Remove protection
              </button>
            )}
          </fieldset>
          {confirm !== undefined && rule.protected && (
            <form
              className="notice stack"
              onKeyDown={(e) => {
                if (e.key === "Escape") close();
              }}
              onSubmit={(e) => {
                e.preventDefault();
                if (confirm === branch)
                  submit({
                    branch,
                    version: String(rule.version),
                    protected: "false",
                    approvals: "0",
                    checks: "",
                    queue_only: "false",
                  });
              }}
            >
              <span>
                Allow direct pushes and deletion. Type{" "}
                <CopyValue value={branch} label="branch name" /> to confirm.
              </span>
              <label>
                Confirm branch name
                <input
                  required
                  autoComplete="off"
                  autoCapitalize="none"
                  spellCheck={false}
                  value={confirm}
                  onChange={(e) => setConfirm(e.target.value)}
                />
              </label>
              <div className="row">
                <button type="button" ref={cancel} onClick={close}>
                  Cancel
                </button>
                <button className="danger" disabled={unavailable || confirm !== branch}>
                  Confirm removal
                </button>
              </div>
            </form>
          )}
        </>
      )}
    </section>
  );
}
