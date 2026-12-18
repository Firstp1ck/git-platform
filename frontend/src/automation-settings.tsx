import { useContext, useEffect, useState } from "react";
import { Link, useSearchParams } from "react-router";
import { Access, ack, useRead, useWrite } from "./api";
import {
  definition,
  requirements,
  unsupported,
  validated,
  workflows,
  type Workflow,
} from "./automation";
import { receipt } from "./distribution";
import { checkPattern, policies } from "./landing";
import { LeaveGuard, Loading, Problem, WriteProblem } from "./ui";
import { Commands, Versions } from "./workflows";

const example = JSON.stringify(
  {
    branch: "main",
    triggers: ["manual"],
    interval: 0,
    steps: [{ name: "test", argv: ["/usr/bin/python3", "-B", "-m", "unittest"], seconds: 30 }],
  },
  null,
  2,
);

export function AutomationSettings({ root }: { root: string }) {
  const { generation, checking, checkPermissions, automationDenied } = useContext(Access);
  const path = root + "/automation/workflows";
  const definitions = useRead(automationDenied ? null : path, workflows, true, null, {
    version: generation,
  });
  const [editing, setEditing] = useState(false);
  const [changing, setChanging] = useState(false);
  const unavailable = !!checking || definitions.refreshing || !!definitions.error;
  useEffect(() => {
    if (automationDenied) {
      setEditing(false);
      setChanging(false);
    }
  }, [automationDenied]);
  if (automationDenied)
    return <p role="alert">Access to automation was denied. Refresh access to try again.</p>;
  return (
    <div className="automation stack">
      <LeaveGuard
        active={editing || changing}
        message="Leaving discards unsaved edits and request IDs. A pending change may still finish."
      />
      <div className="row">
        <h1>Automation</h1>
        <Link className="push" to={root + "/actions"}>
          View Actions policies
        </Link>
        <Link to={root + "/runs"}>View runs</Link>
        <button disabled={checking} onClick={checkPermissions}>
          Refresh automation
        </button>
      </div>
      {definitions.error && (
        <Problem error={definitions.error} retry={definitions.retry}>
          {unsupported(definitions.error) &&
            "Automation is unavailable on this server. General settings remain available."}
        </Problem>
      )}
      {!definitions.data && !definitions.error && <Loading>Loading workflows</Loading>}
      {definitions.data && (
        <div className="security">
          <Editor
            path={path}
            items={definitions.data.items}
            paused={unavailable}
            dirty={setEditing}
            refresh={definitions.retry}
          />
          <div className="stack">
            <Requirements
              root={root}
              items={definitions.data.items}
              paused={unavailable}
              dirty={setChanging}
            />
            <section className="panel pad stack">
              <h2>Published workflows</h2>
              <span>
                Scans observe current tips and can miss intermediate changes. Scheduled runs use
                UTC.
              </span>
              {!definitions.data.items.length && <span>No workflows published yet.</span>}
              {definitions.data.items.map((item) => (
                <Versions key={item.id} path={path} item={item} />
              ))}
              <Link to="/account?tokens=dispatch">Manage dispatch tokens</Link>
            </section>
          </div>
        </div>
      )}
    </div>
  );
}

function Editor({
  path,
  items,
  paused,
  dirty,
  refresh,
}: {
  path: string;
  items: Workflow[];
  paused: boolean;
  dirty: (v: boolean) => void;
  refresh: () => void;
}) {
  const { checking } = useContext(Access);
  const [selected, select] = useState("");
  const current = items.find((w) => w.name === selected);
  const [draft, setDraft] = useState({ name: "", version: 0, definition: example });
  const [preview, setPreview] = useState<Workflow["expanded"]>();
  const [message, setMessage] = useState("");
  const [conflict, setConflict] = useState(false);
  const [disable, setDisable] = useState(false);
  useEffect(() => {
    setDisable(false);
  }, [current?.id, current?.enabled]);
  const [reuse, setReuse] = useState("");
  const validate = useWrite(path + "/validate", validated);
  const publish = useWrite(path, receipt, true);
  const off = useWrite("", receipt, true);
  const locked = validate.pending || publish.locked || off.locked;
  const [edited, setEdited] = useState(false);
  const pending = locked || edited || disable;
  useEffect(() => dirty(pending), [pending, dirty]);
  const latest = items.find((w) => w.name === draft.name);
  const stale = conflict || (latest?.version ?? 0) !== draft.version;
  const fields = { ...draft, version: String(draft.version) };
  const bytes = new TextEncoder().encode(draft.definition).length;
  let parsed;
  try {
    parsed = definition.safeParse(JSON.parse(draft.definition)).data;
  } catch {
    parsed = undefined;
  }
  const reusable = items.filter((w) => w.enabled && !w.definition.triggers.length);
  function clear() {
    setPreview(undefined);
    setMessage("");
    setDisable(false);
    validate.clearError();
    publish.clearError();
    off.clearError();
  }
  function load(item?: Workflow) {
    clear();
    select(item?.name ?? "");
    setReuse("");
    setEdited(false);
    setConflict(false);
    setDraft(
      item
        ? {
            name: item.name,
            version: item.version,
            definition: JSON.stringify(item.definition, null, 2),
          }
        : { name: "", version: 0, definition: example },
    );
  }
  function edit(patch: Partial<typeof draft>) {
    clear();
    setEdited(true);
    setDraft({ ...draft, ...patch });
    if (patch.name !== undefined) setConflict(false);
  }
  function failed(error: { code: string; uncertain: boolean; status?: number }) {
    if (error.uncertain || error.code === "csrf_failed" || error.status === 429) return;
    setPreview(undefined);
    setDisable(false);
    if (error.code === "workflow_changed") {
      setConflict(true);
      refresh();
    }
    if (error.code === "workflow_disabled") refresh();
  }
  function saved(id: number, disabled: boolean) {
    load();
    setMessage(
      (disabled ? "Disabled" : "Published") + " " + draft.name + " · Revision #" + id + ".",
    );
    refresh();
  }
  function send() {
    publish.send(publish.attempt?.payload ?? fields, (r) => saved(r.id, false), failed);
  }
  function deactivate() {
    off.send(
      off.attempt?.payload ?? {},
      (r) => saved(r.id, true),
      failed,
      path + "/" + current?.id + "/disable",
    );
  }
  return (
    <section className="panel pad stack">
      <h2>Workflow editor</h2>
      <label>
        Workflow to edit
        <select
          disabled={pending}
          value={selected}
          onChange={(e) => load(items.find((w) => w.name === e.target.value))}
        >
          <option value="">New workflow</option>
          {items.map((w) => (
            <option key={w.id} value={w.name}>
              {w.name} v{w.version}
              {!w.enabled && " · disabled or blocked"}
            </option>
          ))}
        </select>
      </label>
      <form
        className="stack"
        onSubmit={(e) => {
          e.preventDefault();
          if (locked || paused || stale || !parsed || bytes > 16384) return;
          clear();
          validate.send(fields, (r) => setPreview(r.expanded), failed);
        }}
      >
        <fieldset className="stack" disabled={locked || disable}>
          <label>
            Workflow name
            <input
              required
              readOnly={!!selected}
              pattern={checkPattern}
              value={draft.name}
              autoCapitalize="none"
              spellCheck={false}
              onChange={(e) => edit({ name: e.target.value })}
            />
          </label>
          <span className="hint">
            Use up to 32 lowercase letters, digits, hyphens or underscores. Start with a letter or
            digit.
          </span>
          <label>
            Definition (JSON)
            <textarea
              className="definition"
              rows={15}
              spellCheck={false}
              autoCapitalize="none"
              value={draft.definition}
              onChange={(e) => edit({ definition: e.target.value })}
            />
          </label>
          <span className="hint" role={!parsed || bytes > 16384 ? "alert" : undefined}>
            {bytes} / 16,384 bytes ·{" "}
            {bytes > 16384
              ? "Shorten the definition."
              : !parsed
                ? "Check the JSON, branch, triggers, interval and steps."
                : "Validation checks the commands and pinned dependencies."}
          </span>
          <details>
            <summary>Save a private artifact</summary>
            <p>
              Have a command write one file in <code>/tmp</code>. Add{" "}
              <code>{'"artifact": {"filename": "build.zip"}'}</code> to that step to keep{" "}
              <code>/tmp/build.zip</code> for repository members after the run succeeds.
            </p>
            <p>
              Each file must be nonempty and fit in the step’s 8 MiB temporary storage. Use
              different filenames and keep the total under 16 MiB. Commands and logs remain visible
              to repository members.
            </p>
            <p>
              For a Hybrid space, include its ID and current audience version in the artifact
              object. Find both under Spaces. For example,{" "}
              <code>{'{"filename":"build.zip","space":"…","version":3}'}</code>.
            </p>
          </details>
          <details>
            <summary>Triggers and limits</summary>
            <p>
              Choose manual, external, branch, pull or schedule. Use an empty triggers array for
              reuse only. Set interval to 5–10,080 minutes for schedules and 0 otherwise.
            </p>
            <p>
              Use 1–8 commands under /usr/bin, up to 60 seconds each and 120 seconds total. Pin
              reusable steps with {'{"uses":6}'} where 6 is the revision ID. A newer version leaves
              callers pinned.
            </p>
          </details>
          {reusable.length > 0 && (
            <div className="row grant">
              <label>
                Reusable revision
                <select value={reuse} onChange={(e) => setReuse(e.target.value)}>
                  <option value="">Choose a revision</option>
                  {reusable.map((w) => (
                    <option key={w.id} value={w.id}>
                      {w.name} v{w.version} · #{w.id}
                    </option>
                  ))}
                </select>
              </label>
              <button
                type="button"
                disabled={!parsed || !reusable.some((w) => String(w.id) === reuse)}
                onClick={() => {
                  const raw = JSON.parse(draft.definition);
                  raw.steps.push({ uses: Number(reuse) });
                  edit({ definition: JSON.stringify(raw, null, 2) });
                }}
              >
                Append step
              </button>
            </div>
          )}
          <div className="row">
            <button disabled={paused || stale || !parsed || bytes > 16384}>
              Validate workflow
            </button>
            {edited && (
              <button type="button" onClick={() => load(current)}>
                Discard edits
              </button>
            )}
          </div>
        </fieldset>
      </form>
      {stale && !locked && (
        <div className="notice stack" role="alert">
          Review the latest version before validating again.
          {latest && (
            <>
              <Commands {...latest} />
              <button
                disabled={paused}
                onClick={() => {
                  clear();
                  setConflict(false);
                  select(latest.name);
                  setDraft({ ...draft, version: latest.version });
                  setEdited(true);
                }}
              >
                Apply draft to version {latest.version}
              </button>
            </>
          )}
        </div>
      )}
      {validate.pending && <Loading>Validating workflow</Loading>}
      <WriteProblem {...validate} />
      <WriteProblem {...publish} />
      <WriteProblem {...off} />
      {preview && parsed && (
        <div className="notice stack">
          <strong>
            Review {draft.name} v{draft.version + 1}
          </strong>
          <Commands definition={parsed} expanded={preview} />
          <span>Publishing authorizes these triggers. Required checks need a new passing run.</span>
          <button
            className="primary"
            disabled={checking || publish.pending || (!publish.attempt && (paused || stale))}
            onClick={send}
          >
            {publish.pending
              ? "Publishing…"
              : publish.attempt
                ? "Retry publication"
                : "Publish workflow"}
          </button>
        </div>
      )}
      {(current?.enabled || off.locked) && !edited && !preview && (
        <div className="stack">
          <label className="check row">
            <input
              type="checkbox"
              checked={disable || off.locked}
              disabled={locked || paused || stale}
              onChange={(e) => setDisable(e.target.checked)}
            />
            Disable {draft.name} v{draft.version} and block all callers, including indirect
            dependencies. Republishing does not restore old pins.
          </label>
          <button
            className="danger"
            disabled={off.pending || checking || (!off.attempt && (paused || !disable || stale))}
            onClick={deactivate}
          >
            {off.pending ? "Disabling…" : off.attempt ? "Retry disable" : "Disable workflow"}
          </button>
        </div>
      )}
      {message && <span role="status">{message}</span>}
    </section>
  );
}

type Draft = { workflows: string[]; version: number };
function Requirements({
  root,
  items,
  paused,
  dirty,
}: {
  root: string;
  items: Workflow[];
  paused: boolean;
  dirty: (v: boolean) => void;
}) {
  const [params] = useSearchParams();
  const [branch, setBranch] = useState(params.get("branch") ?? "");
  const { generation, checking } = useContext(Access);
  const path = root + "/automation/requirements";
  const rules = useRead(root + "/merge-policy", policies, true, null, { version: generation });
  const read = useRead(
    branch ? path + "?" + new URLSearchParams({ branch }) : null,
    requirements,
    true,
    null,
    { version: generation },
  );
  const saved = read.data?.branch === branch ? read.data : undefined;
  const [draft, setDraft] = useState<Draft>();
  const [message, setMessage] = useState("");
  const [conflict, setConflict] = useState(false);
  const save = useWrite(path, ack, true);
  const pending = !!draft || save.locked;
  useEffect(() => dirty(pending), [pending, dirty]);
  const outdated = !!draft && (conflict || draft.version !== saved?.version);
  const names = draft?.workflows ?? saved?.workflows ?? [];
  const eligible = items
    .filter(
      (w) => w.enabled && w.definition.branch === branch && w.definition.triggers.includes("pull"),
    )
    .map((w) => w.name);
  const choices = [...new Set([...(saved?.workflows ?? []), ...eligible, ...names])];
  const branches = new Set([
    ...(rules.data?.items.map((r) => r.branch) ?? []),
    ...items.map((w) => w.definition.branch),
    branch,
  ]);
  const protectedBranch = rules.data?.items.some((r) => r.branch === branch);
  const invalid =
    names.length > 16 ||
    names.some((n) => !eligible.includes(n)) ||
    (!protectedBranch && !!names.length);
  const blocked = paused || read.refreshing || !!read.error || rules.refreshing || !!rules.error;
  function submit() {
    setMessage("");
    save.send(
      save.attempt?.payload ?? {
        branch,
        version: String(draft!.version),
        workflows: names.join(","),
      },
      () => {
        setMessage("Requirements confirmed. Check the current policy below.");
        setConflict(false);
        setDraft(undefined);
        read.retry();
      },
      (e) => {
        if (e.code === "policy_changed") {
          setConflict(true);
          read.retry();
        }
      },
    );
  }
  return (
    <section className="panel pad stack">
      <h2>Required runner checks</h2>
      <span>
        Each selected workflow must pass on the current pull request. The latest attempt counts.
      </span>
      <label>
        Protected branch
        <select
          value={branch}
          disabled={pending}
          onChange={(e) => {
            setBranch(e.target.value);
            setMessage("");
            save.clearError();
            setConflict(false);
          }}
        >
          <option value="">Choose a branch</option>
          {[...branches].filter(Boolean).map((b) => (
            <option key={b}>{b}</option>
          ))}
        </select>
      </label>
      {rules.error && <Problem error={rules.error} retry={rules.retry} />}
      {read.error && (
        <Problem error={read.error} retry={read.retry}>
          {unsupported(read.error) && "Runner requirements are unavailable on this server."}
        </Problem>
      )}
      {branch &&
        !read.error &&
        !saved &&
        (read.data ? (
          <span role="alert">The response did not match this branch.</span>
        ) : (
          <Loading>Loading requirements</Loading>
        ))}
      {saved && (
        <>
          <strong>
            Policy version {saved.version} ·{" "}
            {saved.workflows.join(", ") || "No runner checks required"}
          </strong>
          {!protectedBranch && <Link to={root + "/settings"}>Protect this branch in General</Link>}
          {outdated && !save.locked && (
            <div className="notice stack" role="alert">
              Review the current requirements before applying your edits.
              <button
                disabled={blocked}
                onClick={() => {
                  setDraft({ version: saved.version, workflows: names });
                  setConflict(false);
                  save.clearError();
                }}
              >
                Apply my draft to version {saved.version}
              </button>
            </div>
          )}
          <fieldset className="stack" disabled={blocked || save.locked}>
            {choices.map((n) => (
              <label className="row check" key={n}>
                <input
                  type="checkbox"
                  checked={names.includes(n)}
                  disabled={!names.includes(n) && (!eligible.includes(n) || !protectedBranch)}
                  onChange={(e) => {
                    setMessage("");
                    save.clearError();
                    setDraft({
                      version: draft?.version ?? saved.version,
                      workflows: e.target.checked
                        ? [...names, n]
                        : names.filter((name) => name !== n),
                    });
                  }}
                />
                {n}
                {!eligible.includes(n) && " · unavailable, remove or repair this workflow"}
              </label>
            ))}
            {!choices.length && <span>No enabled pull workflows for this branch.</span>}
            {invalid && (
              <span role="alert">
                Choose up to 16 enabled pull workflows for a protected branch, or clear the list.
              </span>
            )}
            <div className="row">
              <button className="primary" disabled={!draft || outdated || invalid} onClick={submit}>
                Save requirements
              </button>
              {draft && (
                <button
                  onClick={() => {
                    setDraft(undefined);
                    setConflict(false);
                    save.clearError();
                  }}
                >
                  Discard requirements edits
                </button>
              )}
            </div>
          </fieldset>
        </>
      )}
      <WriteProblem {...save} />
      {save.pending && <Loading>Saving requirements</Loading>}
      {save.attempt && (
        <button disabled={checking || save.pending} onClick={submit}>
          Retry requirements
        </button>
      )}
      {message && <span role="status">{message}</span>}
    </section>
  );
}
