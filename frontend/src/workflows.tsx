import { useContext, useEffect, useState } from "react";
import { Link } from "react-router";
import { Access, useRead, useWrite } from "./api";
import { history, type Workflow, type Definition } from "./automation";
import { branchTip, receipt } from "./distribution";
import { CopyValue, Loading, Problem, Timestamp, WriteProblem } from "./ui";

export function Commands({
  definition,
  expanded,
}: {
  definition: Definition;
  expanded: Workflow["expanded"];
}) {
  const { branch, interval, triggers, steps } = definition;
  return (
    <div className="commands stack">
      <div>
        <strong>Target</strong> <bdi>{branch}</bdi> · {triggers.join(", ") || "Reusable only"}
        {interval > 0 && " · Every " + interval + " minutes (UTC)"}
      </div>
      {steps.map((s, i) =>
        "uses" in s ? (
          <span key={i}>
            Step {i + 1} uses revision #{s.uses}
          </span>
        ) : null,
      )}
      <strong>
        Expanded commands · {expanded.reduce((total, c) => total + c.seconds, 0)} seconds maximum
      </strong>
      {expanded.map((c) => (
        <div key={c.name}>
          <div>
            {c.name} · {c.seconds}s
          </div>
          {c.artifact && (
            <div className="hint">
              Save <code>/tmp/{c.artifact.filename}</code> ·{" "}
              {"space" in c.artifact
                ? "Private space " + c.artifact.space + " · Audience v" + c.artifact.version
                : "restricted" in c.artifact
                  ? "Private space"
                  : "Repository members"}
            </div>
          )}
          <CopyValue label={c.name + " arguments"} value={JSON.stringify(c.argv)} />
        </div>
      ))}
    </div>
  );
}

function Version({ item }: { item: Workflow }) {
  return (
    <details className="workflow-version">
      <summary>
        {item.name} v{item.version} · #{item.id} ·{" "}
        {item.enabled ? "Enabled" : "Disabled or blocked"}
      </summary>
      <div className="stack">
        <span>
          {item.author} · <Timestamp date={item.created_at} />
        </span>
        {item.next_at && <span>Next schedule · {item.next_at}</span>}
        <Commands {...item} />
        <span>
          Definition{" "}
          <CopyValue label={"definition #" + item.id} value={JSON.stringify(item.definition)} />
        </span>
      </div>
    </details>
  );
}

export function Versions({ path, item }: { path: string; item: Workflow }) {
  const [before, setBefore] = useState<number>();
  const [open, setOpen] = useState(false);
  const { generation } = useContext(Access);
  const page = useRead(
    open ? path + "/" + item.id + "/history" + (before ? "?before=" + before : "") : null,
    history,
    false,
    null,
    { version: generation },
  );
  return (
    <div className="stack">
      <Version item={item} />
      <button aria-expanded={open} onClick={() => setOpen(!open)}>
        {open ? "Hide history" : "Version history"} · {item.name}
      </button>
      {open && (
        <section className="stack" aria-label={item.name + " history"}>
          {page.error ? (
            <Problem error={page.error} retry={page.retry} />
          ) : !page.data ? (
            <Loading>Loading history</Loading>
          ) : page.data.items.length ? (
            page.data.items.map((v) => <Version key={v.id} item={v} />)
          ) : (
            <span>No older versions.</span>
          )}
          <div className="row">
            {before && <button onClick={() => setBefore(undefined)}>Newest versions</button>}
            {page.data?.next && (
              <button onClick={() => setBefore(page.data!.next!)}>Older versions</button>
            )}
          </div>
        </section>
      )}
    </div>
  );
}

type PullPin = {
  path: string;
  number: number;
  base: string;
  generation: string;
  base_oid: string;
  head_oid: string;
};
export function Dispatch({
  root,
  items,
  pull,
  returnQuery = "",
  paused,
  refresh,
  dirty,
}: {
  root: string;
  items: Workflow[];
  pull?: PullPin;
  returnQuery?: string;
  paused: boolean;
  refresh: () => void;
  dirty: (v: boolean) => void;
}) {
  const { checking, generation } = useContext(Access);
  const [selection, setSelection] = useState("");
  const choices = items.filter(
    (w) =>
      w.enabled &&
      (pull
        ? w.definition.triggers.includes("pull") && w.definition.branch === pull.base
        : w.definition.triggers.includes("manual")),
  );
  const current = choices.find((w) => String(w.id) === selection);
  const branch = current?.definition.branch;
  const tip = useRead(
    !pull && branch ? root + "/branch?" + new URLSearchParams({ name: branch }) : null,
    branchTip,
    false,
    null,
    { version: generation },
  );
  const oid = pull?.head_oid ?? (tip.data?.name === branch ? tip.data?.oid : undefined);
  const [accepted, setAccepted] = useState<number>();
  const write = useWrite("", receipt, true);
  useEffect(() => {
    dirty(write.locked);
    return () => dirty(false);
  }, [write.locked, dirty]);
  const [confirmed, setConfirmed] = useState("");
  const key = [selection, oid, pull?.generation, pull?.base_oid].join("/");
  const ready = !!current && !!oid && !paused && !checking;
  function submit() {
    if (!write.attempt && (!ready || confirmed !== key)) return;
    setAccepted(undefined);
    write.send(
      write.attempt?.payload ??
        (pull
          ? {
              workflow_id: selection,
              generation: pull.generation,
              base_oid: pull.base_oid,
              head_oid: pull.head_oid,
            }
          : { oid: oid! }),
      (result) => {
        setAccepted(result.id);
        setConfirmed("");
        refresh();
      },
      (problem) => {
        setConfirmed("");
        if (!problem.uncertain && [404, 409].includes(problem.status ?? 0)) refresh();
      },
      pull?.path ?? root + "/automation/workflows/" + selection + "/dispatch",
    );
  }
  if (!choices.length && !write.locked && !accepted && !write.error)
    return paused ? null : (
      <span className="subtle">
        {pull
          ? "No enabled pull workflows target this branch."
          : "No workflows allow manual branch runs."}
      </span>
    );
  return (
    <div className="stack dispatch">
      <h2>{pull ? "Run a pull request check" : "Run a workflow"}</h2>
      {write.attempt ? (
        <div className="notice stack">
          <strong>
            Original revision #
            {write.attempt.payload.workflow_id ?? write.attempt.path.split("/").at(-2)}
          </strong>
          <CopyValue
            label="original commit"
            value={(write.attempt.payload.oid ?? write.attempt.payload.head_oid)!}
          />
          {write.attempt.payload.base_oid && (
            <span>
              Generation {write.attempt.payload.generation} · Base {write.attempt.payload.base_oid}
            </span>
          )}
          <button disabled={checking || write.pending} onClick={submit}>
            Retry dispatch
          </button>
        </div>
      ) : (
        !!choices.length && (
          <>
            <label>
              {pull ? "Pull workflow" : "Manual workflow"}
              <select
                disabled={write.pending || paused || checking}
                value={current ? selection : ""}
                onChange={(e) => {
                  setSelection(e.target.value);
                  setConfirmed("");
                  write.clearError();
                  setAccepted(undefined);
                }}
              >
                <option value="">Choose a workflow</option>
                {choices.map((w) => (
                  <option key={w.id} value={w.id}>
                    {w.name} v{w.version} · {w.definition.branch}
                  </option>
                ))}
              </select>
            </label>
            {current &&
              (tip.error ? (
                <Problem error={tip.error} retry={tip.retry} />
              ) : !oid ? (
                tip.data ? (
                  <span role="alert">The branch did not match. Refresh before dispatching.</span>
                ) : (
                  <Loading>Checking branch tip</Loading>
                )
              ) : (
                <>
                  <div>
                    <strong>
                      {pull ? "PR #" + pull.number + " · Generation " + pull.generation : branch}
                    </strong>{" "}
                    · {pull ? "Head" : "Commit"} <CopyValue label="dispatch commit" value={oid} />
                  </div>
                  {pull && (
                    <div>
                      Base <CopyValue label="dispatch base" value={pull.base_oid} />
                    </div>
                  )}
                  <label className="row check">
                    <input
                      type="checkbox"
                      checked={confirmed === key}
                      disabled={!ready || write.pending}
                      onChange={(e) => setConfirmed(e.target.checked ? key : "")}
                    />
                    Confirm {current.name} v{current.version} on this commit
                  </label>
                  <button
                    className="primary"
                    disabled={!ready || confirmed !== key || write.pending}
                    onClick={submit}
                  >
                    Run workflow
                  </button>
                </>
              ))}
          </>
        )
      )}
      {write.pending && <Loading>Submitting run</Loading>}
      <WriteProblem {...write} />
      {accepted && (
        <span role="status">
          Run admitted.{" "}
          <Link to={root + "/runs/" + accepted + returnQuery}>View run #{accepted}</Link>
        </span>
      )}
    </div>
  );
}
