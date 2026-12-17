import { useContext, useState } from "react";
import { Link, useParams, useSearchParams } from "react-router";
import { RefreshCw } from "lucide-react";
import { Access, ack, positiveId, useRead, useWrite, type Repo } from "./api";
import {
  log,
  run,
  runs,
  statuses,
  terminal,
  triggers,
  unsupported,
  workflow,
  workflows,
  type Run,
} from "./automation";
import { receipt } from "./distribution";
import { cursor } from "./routes";
import {
  CopyValue,
  LeaveGuard,
  Loading,
  Missing,
  Pages,
  Person,
  Problem,
  Timestamp,
  WriteProblem,
} from "./ui";
import { Commands, Dispatch, Versions } from "./workflows";
import { Artifacts } from "./artifacts";
import { RunLog } from "./run-log";

function Status({ value }: { value: string }) {
  return <strong className={"outcome " + value}>{value.replaceAll("_", " ")}</strong>;
}
const filters = ["name", "ref", "trigger", "status"];
function listQuery(params: URLSearchParams) {
  const result = new URLSearchParams();
  for (const key of filters) {
    const value = params.get(key);
    if (value) result.set(key, value);
  }
  return result;
}
function suffix(params: URLSearchParams) {
  return params.size ? "?" + params : "";
}

export function Runs({ repo }: { repo: Repo }) {
  const root = "/repos/" + repo.id;
  const path = root + "/runs";
  const api = root + "/automation";
  const { generation, checking, checkPermissions } = useContext(Access);
  const [params, setParams] = useSearchParams();
  const query = listQuery(params);
  const before = cursor(params);
  const link = path + suffix(query);
  const active = query.size > 0;
  if (before) query.set("before", before);
  const list = useRead(api + "/runs" + suffix(query), runs, true, null, { version: generation });
  const definitions = useRead(api + "/workflows", workflows, true, null, { version: generation });
  const [dirty, setDirty] = useState(false);
  const refresh = () => checkPermissions?.();
  const items = definitions.data?.items ?? [];
  const legacy = unsupported(list.error) || unsupported(definitions.error);
  return (
    <div className="automation">
      <div className="heading">
        <h1>Runs</h1>
        <div className="row">
          <Link to={root + "/actions"}>Actions policies</Link>
          <Link to={root + "/actions/runs"}>Actions runs</Link>
          {repo.can_administer && (
            <Link to={root + "/settings?tab=automation"}>Manage workflows</Link>
          )}
          <button onClick={refresh} disabled={checking || dirty}>
            <RefreshCw />
            Refresh runs
          </button>
        </div>
      </div>
      <LeaveGuard active={dirty} within={path} />
      {legacy && <p className="notice">Automation is unavailable on this server.</p>}
      <div className="run-layout">
        <section className="panel stack">
          <form
            key={query.toString()}
            className="row lookup run-filters"
            onSubmit={(e) => {
              e.preventDefault();
              const values = new FormData(e.currentTarget);
              const next = new URLSearchParams();
              for (const key of filters) {
                const value = String(values.get(key) ?? "");
                if (value) next.set(key, value);
              }
              setParams(next);
            }}
          >
            <label>
              Workflow
              <input
                name="name"
                defaultValue={query.get("name") ?? ""}
                list="workflow-names"
                spellCheck={false}
              />
            </label>
            <datalist id="workflow-names">
              {items.map((w) => (
                <option key={w.id} value={w.name} />
              ))}
            </datalist>
            <label>
              Branch ref
              <input name="ref" defaultValue={query.get("ref") ?? ""} spellCheck={false} />
            </label>
            <label>
              Status
              <select name="status" defaultValue={query.get("status") ?? ""}>
                <option value="">All statuses</option>
                {statuses.map((s) => (
                  <option key={s} value={s}>
                    {s.replaceAll("_", " ")}
                  </option>
                ))}
              </select>
            </label>
            <label>
              Trigger
              <select name="trigger" defaultValue={query.get("trigger") ?? ""}>
                <option value="">All triggers</option>
                {triggers.map((s) => (
                  <option key={s}>{s}</option>
                ))}
              </select>
            </label>
            <div className="row">
              <button>Apply filters</button>
              <Link
                to={path}
                onClick={(e) => {
                  if (!active && !before) e.currentTarget.closest("form")?.reset();
                }}
              >
                Clear
              </Link>
            </div>
          </form>
          {list.error && !unsupported(list.error) && (
            <Problem error={list.error} retry={list.retry} />
          )}
          {((!list.data && !list.error) || list.refreshing) && <Loading>Loading runs</Loading>}
          {list.data && (
            <div>
              {!list.data.items.length ? (
                <p className="pad">
                  {before
                    ? "No older runs."
                    : active
                      ? "No runs match these filters."
                      : "No runs yet."}
                </p>
              ) : (
                list.data.items.map((item) => (
                  <article className="run-item" key={item.id}>
                    <Status value={item.status} />
                    <div>
                      <Link to={path + "/" + item.id + suffix(query)}>
                        <strong>
                          {item.name} #{item.id}
                        </strong>
                      </Link>{" "}
                      · v{item.version} · {item.trigger}
                      <div>
                        <bdi>{item.ref}</bdi> · <code>{item.oid.slice(0, 8)}</code>
                        {item.number && " · PR #" + item.number}
                      </div>
                    </div>
                    <div>
                      {item.actor}
                      <div>
                        <Timestamp date={item.created_at} />
                      </div>
                    </div>
                  </article>
                ))
              )}
              <Pages path={link} label="Run pages" before={before} next={list.data.next} />
            </div>
          )}
        </section>
        <aside className="stack">
          {definitions.error && !unsupported(definitions.error) && (
            <Problem error={definitions.error} retry={definitions.retry} />
          )}
          {!definitions.data && !definitions.error && <Loading>Loading workflows</Loading>}
          {repo.can_push && ((!!definitions.data && !legacy) || dirty) && (
            <section className="panel pad">
              <Dispatch
                root={root}
                items={items}
                returnQuery={suffix(query)}
                paused={!definitions.data || !!definitions.error || definitions.refreshing}
                dirty={setDirty}
                refresh={refresh}
              />
            </section>
          )}
          {definitions.data && (
            <section className="panel pad stack">
              <h2>Workflows</h2>
              {!items.length && <span>No workflows published.</span>}
              {items.map((item) => (
                <Versions key={item.id} path={api + "/workflows"} item={item} />
              ))}
              <span className="subtle">
                A scan observes current branch and pull request tips. It can miss intermediate
                changes.
              </span>
            </section>
          )}
        </aside>
      </div>
    </div>
  );
}

export function RunPage({ repo }: { repo: Repo }) {
  const { runId } = useParams();
  if (!runId || !positiveId.test(runId)) return <Missing />;
  return <Detail key={runId} id={runId} repo={repo} />;
}
function Detail({ id, repo }: { id: string; repo: Repo }) {
  const root = "/repos/" + repo.id;
  const path = root + "/automation/runs/" + id;
  const { generation, checking, checkPermissions } = useContext(Access);
  const [params] = useSearchParams();
  const query = listQuery(params);
  const before = cursor(params);
  if (before) query.set("before", before);
  const result = useRead(path, run, true, null, { version: generation });
  const item = String(result.data?.id) === id ? result.data : undefined;
  // An empty log observed while the job was running cannot describe its terminal result.
  const output = useRead(item ? path + "/log" : null, log, true, item?.finished_at ?? null, {
    version: generation,
  });
  const version = useRead(
    item ? root + "/automation/workflows/" + item.workflow_id : null,
    workflow,
    true,
    null,
    { version: generation },
  );
  const latest = useRead(
    repo.can_push && item && terminal(item.status) ? root + "/automation/workflows" : null,
    workflows,
    true,
    null,
    { version: generation },
  );
  const current = latest.data?.items.find((w) => w.id === item?.workflow_id);
  const allowed =
    current?.enabled && current.definition.triggers.includes(item?.number ? "pull" : "manual");
  return (
    <div className="automation stack">
      <div className="row">
        <Link to={root + "/runs" + suffix(query)}>Back to runs</Link>
        <button
          className="push"
          onClick={() => {
            if (!checking) checkPermissions?.();
          }}
          aria-disabled={checking}
        >
          <RefreshCw />
          Refresh run
        </button>
      </div>
      {result.error && (
        <Problem error={result.error} retry={result.retry}>
          {unsupported(result.error) &&
            "This run could not be found. Check the ID or server support."}
        </Problem>
      )}
      {!item ? (
        result.data ? (
          <p role="alert">The server returned a different run.</p>
        ) : (
          !result.error && <Loading>Loading run</Loading>
        )
      ) : (
        <>
          <section className="panel pad stack">
            <div className="row">
              <Status value={item.status} />
              <h1>
                {item.name} #{item.id}
              </h1>
              <span>
                v{item.version} · Revision #{item.workflow_id}
              </span>
            </div>
            {item.reason && <strong>Reason · {item.reason.replaceAll("_", " ")}</strong>}
            {item.status === "recovery_required" && (
              <p role="alert">
                Ask the operator to reconcile this run. Execution is blocked until recovery
                finishes.
              </p>
            )}
            {item.status === "cancelling" && (
              <span>Cancellation pending until the worker stops.</span>
            )}
            <div className="row">
              {item.trigger} · <Person user={item.actor} /> · <bdi>{item.ref}</bdi>
              {item.number && (
                <Link to={root + "/pulls/" + item.number + "?tab=merge"}>
                  PR #{item.number} · Generation {item.generation}
                </Link>
              )}
              {item.retry_of && (
                <Link to={root + "/runs/" + item.retry_of + suffix(query)}>
                  Previous attempt #{item.retry_of}
                </Link>
              )}
            </div>
            <div className="row">
              Tested commit <CopyValue label="tested commit" value={item.oid} />
              {item.base_oid && (
                <>
                  Base <CopyValue label="base commit" value={item.base_oid} />
                </>
              )}
            </div>
            <div className="row subtle">
              <span>
                Created <Timestamp date={item.created_at} />
              </span>
              {item.started_at && (
                <span>
                  Started <Timestamp date={item.started_at} />
                </span>
              )}
              {item.finished_at && (
                <span>
                  Finished <Timestamp date={item.finished_at} />
                </span>
              )}
            </div>
            {latest.data && !allowed && !latest.refreshing && !latest.error && (
              <span className="hint">
                Reruns require the current enabled version and its {item.number ? "pull" : "manual"}{" "}
                trigger.
              </span>
            )}
            {latest.error && <Problem error={latest.error} retry={latest.retry} />}
            {repo.can_push && (
              <Actions
                item={item}
                root={root}
                path={path}
                returnQuery={suffix(query)}
                rerun={!!allowed}
                paused={
                  !!checking ||
                  !!result.error ||
                  result.refreshing ||
                  latest.refreshing ||
                  !!latest.error
                }
              />
            )}
          </section>
          <section className="panel pad stack">
            <h2>Steps</h2>
            {item.steps.map((s) => (
              <div className="row step" key={s.name}>
                <Status value={s.status} />
                <code>{s.name}</code>
                {s.duration_ms !== null && <span>{s.duration_ms} ms</span>}
                {s.exit_code !== null && <span>Exit {s.exit_code}</span>}
              </div>
            ))}
            {version.error ? (
              <Problem error={version.error} retry={version.retry} />
            ) : (
              version.data?.id === item.workflow_id && (
                <details>
                  <summary>Workflow revision #{item.workflow_id}</summary>
                  <Commands {...version.data} />
                </details>
              )
            )}
          </section>
          {item.status === "success" && version.data?.expanded.some((s) => s.artifact) && (
            <section className="panel pad stack">
              <h2>Private artifacts</h2>
              <Artifacts key={path} path={path + "/artifacts"} run={{ repo, oid: item.oid }} />
            </section>
          )}
          <section className="panel pad stack">
            <h2>Run log</h2>
            {output.error && <Problem error={output.error} retry={output.retry} />}
            {output.data ? (
              <RunLog
                data={output.data}
                pending={
                  !terminal(item.status) || (output.refreshing && !output.data.chunks.length)
                }
              />
            ) : (
              !output.error && <Loading>Loading output</Loading>
            )}
          </section>
        </>
      )}
    </div>
  );
}

function Actions({
  item,
  root,
  path,
  rerun,
  returnQuery,
  paused,
}: {
  item: Run;
  root: string;
  path: string;
  rerun: boolean;
  returnQuery: string;
  paused: boolean;
}) {
  const { checking, checkPermissions } = useContext(Access);
  const again = useWrite(path + "/rerun", receipt, true);
  const stop = useWrite(path + "/cancel", ack, true);
  const [accepted, setAccepted] = useState<number>();
  const [cancelled, setCancelled] = useState(false);
  const [confirm, setConfirm] = useState("");
  const canCancel = item.status === "waiting" || item.status === "running";
  const locked = stop.locked || again.locked;
  const action = stop.locked
    ? "cancel"
    : again.locked
      ? "rerun"
      : canCancel
        ? "cancel"
        : rerun
          ? "rerun"
          : "";
  const write = action === "cancel" ? stop : again;
  function submit() {
    setConfirm("");
    if (action === "cancel")
      stop.send(
        stop.attempt?.payload ?? {},
        () => {
          setCancelled(true);
          checkPermissions?.();
        },
        () => checkPermissions?.(),
      );
    else
      again.send(
        again.attempt?.payload ?? {},
        (r) => {
          setAccepted(r.id);
          checkPermissions?.();
        },
        () => checkPermissions?.(),
      );
  }
  return (
    <>
      <LeaveGuard active={locked} within={root + "/runs/" + item.id} />
      {action && (
        <div className="row">
          {!locked && (
            <label className="row check">
              <input
                type="checkbox"
                checked={confirm === action}
                onChange={(e) => setConfirm(e.target.checked ? action : "")}
              />
              Confirm {action} of attempt #{item.id}
            </label>
          )}
          <button
            disabled={
              checking || write.pending || (!write.attempt && (paused || confirm !== action))
            }
            onClick={submit}
          >
            {write.pending
              ? "Submitting…"
              : write.attempt
                ? "Retry " + action
                : action === "cancel"
                  ? "Cancel run"
                  : "Rerun"}
          </button>
        </div>
      )}
      <WriteProblem {...stop} />
      <WriteProblem {...again} />
      {cancelled && (
        <span role="status">Cancellation requested. Check the status above for completion.</span>
      )}
      {accepted && (
        <span role="status">
          Run admitted.{" "}
          <Link to={root + "/runs/" + accepted + returnQuery}>View run #{accepted}</Link>
        </span>
      )}
    </>
  );
}
