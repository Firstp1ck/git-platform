import { useContext, useEffect, useMemo, useRef, useState } from "react";
import { Link, useParams } from "react-router";
import { Access, Failure, request, useRead, type Repo } from "./api";
import { keepsAttempt } from "./action-approval";
import {
  bytes,
  decode,
  problem,
  receipt,
  validEnvironment,
  variableDetail,
  variableList,
  writableRevision,
  type Change,
  type Draft,
  type Listing,
  type Variable,
} from "./action-variables";
import { Refresh } from "./actions";
import { visible } from "./automation";
import { signIn } from "./routes";
import { LeaveGuard, Loading, Missing } from "./ui";
import "./actions-variables.css";

export function ActionVariables({ repo, allowed }: { repo: Repo; allowed: boolean }) {
  const { user } = useContext(Access);
  const { id } = useParams();
  if (id !== String(repo.id)) return <Missing />;
  const actions = "/repos/" + id + "/actions";
  if (!allowed)
    return (
      <p role="alert">
        {user ? (
          "Only repository members can view variables. Refresh access to try again."
        ) : (
          <>
            Sign in as a repository member to view variables.{" "}
            <Link to={signIn({ pathname: actions + "/variables", search: "" })}>Sign in</Link>
          </>
        )}
      </p>
    );
  return (
    <Variables
      key={JSON.stringify([id, user, repo.can_administer])}
      actions={actions}
      admin={repo.can_administer}
    />
  );
}

type Attempt = { change: Change; path: string; requestId: string };
type Outcome =
  | { phase: "pending" | "uncertain"; attempt: Attempt }
  | { phase: "failed" | "done"; message: string };

function Variables({ actions, admin }: { actions: string; admin: boolean }) {
  const { checking, generation, csrf, fail, checkPermissions } = useContext(Access);
  const [input, setInput] = useState("");
  const [environment, setEnvironment] = useState<string | null>(null);
  const path = actions + (environment ? "/environments/" + environment : "") + "/variables";
  const schema = useMemo(() => variableList(environment), [environment]);
  const { data: list, error } = useRead(checking ? null : path, schema, false, null, {
    version: generation,
  });
  const [selected, select] = useState<Variable>();
  const [draft, edit] = useState<Draft>();
  const [review, setReview] = useState<{ list: Listing; change: Change }>();
  const [outcome, setOutcome] = useState<Outcome>();
  const pending = useRef<Attempt | null>(null);
  const opener = useRef<HTMLButtonElement | null>(null);
  useEffect(
    () => () => {
      pending.current = null;
    },
    [],
  );
  const attempt =
    outcome?.phase === "pending" || outcome?.phase === "uncertain" ? outcome.attempt : null;
  // A new list invalidates confirmation without changing the draft’s original revision.
  const confirming = review && review.list === list ? review.change : null;
  const busy = !!(draft || confirming || attempt);

  useEffect(() => {
    if (!busy && opener.current) {
      if (document.activeElement === document.body) opener.current.focus();
      opener.current = null;
    }
  }, [busy]);

  function switchScope(next: string | null) {
    if (busy || checking || (next !== null && !validEnvironment(next))) return;
    select(undefined);
    setReview(undefined);
    setOutcome(undefined);
    setEnvironment(next);
  }
  function cancel() {
    setReview(undefined);
    if (!confirming || !draft) {
      edit(undefined);
    }
    setOutcome(undefined);
  }
  function start(item: Variable | null, value: string, button: HTMLButtonElement) {
    if (!list || busy || !admin) return;
    opener.current = button;
    // Textareas normalize carriage returns before the first edit.
    const escaped = value.includes("\r");
    edit({
      original: item,
      version: list.version ?? item?.version ?? 0,
      name: item?.name ?? "",
      text: escaped ? JSON.stringify(value) : value,
      escaped,
    });
    setOutcome(undefined);
  }
  async function send(change: Change) {
    if (!admin || checking || pending.current || change !== (attempt?.change ?? confirming)) return;
    if (!attempt && !crypto.randomUUID) {
      setOutcome({
        phase: "failed",
        message: "Open this site over HTTPS or on loopback to change variables.",
      });
      return;
    }
    const original = attempt ?? {
      change,
      path: path + "/" + change.name + (change.value === null ? "/delete" : ""),
      requestId: crypto.randomUUID(),
    };
    pending.current = original;
    setOutcome({ phase: "pending", attempt: original });
    setReview(undefined);
    select(undefined);
    try {
      const result = await request(original.path, receipt(change), {
        csrf,
        post: {
          version: String(change.version),
          ...(change.value === null ? {} : { value: change.value }),
          request_id: original.requestId,
        },
      });
      if (pending.current !== original) return;
      edit(undefined);
      setOutcome({
        phase: "done",
        message:
          "The server recorded " +
          (change.value === null ? "deletion of " : "a change to ") +
          change.name +
          ("version" in result ? " at version " + result.version : "") +
          ". Check the refreshed list for later changes.",
      });
      checkPermissions?.();
    } catch (error) {
      if (pending.current !== original) return;
      if (!(error instanceof Failure)) throw error;
      if (keepsAttempt(error, !!attempt)) setOutcome({ phase: "uncertain", attempt: original });
      else {
        setOutcome({ phase: "failed", message: explain(error) });
        if (error.status === 409 || error.status === 404) checkPermissions?.();
      }
      fail(error);
    } finally {
      if (pending.current === original) pending.current = null;
    }
  }

  return (
    <div className="automation action-policies action-variables stack">
      <LeaveGuard
        active={busy}
        within={actions + "/variables"}
        message={
          attempt
            ? "Leaving discards the original request ID. The server may still record this change."
            : "Leaving discards this variable change."
        }
      />
      <div className="heading">
        <h1>Actions variables</h1>
        <div className="row">
          <Link to={actions}>Back to Actions</Link>
          <Refresh label="Refresh variables" />
        </div>
      </div>
      <p className="notice">
        Repository members can read variables and jobs may log their values. Never store secrets
        here.
      </p>
      {!checking && (
        <>
          <div className="row variable-scope">
            <button disabled={busy || !environment} onClick={() => switchScope(null)}>
              Repository
            </button>
            <label>
              Environment name
              <input
                autoComplete="off"
                disabled={busy}
                value={input}
                onChange={(e) => setInput(e.target.value)}
              />
            </label>
            <button disabled={busy || !validEnvironment(input)} onClick={() => switchScope(input)}>
              Open environment
            </button>
          </div>
          {input && !validEnvironment(input) && (
            <p role="alert">
              Use 1–255 letters, digits, dots, hyphens or underscores. A name cannot contain only
              dots.
            </p>
          )}
          <div className="row">
            <h2>
              {environment ? "Environment " + (list?.environment ?? environment) : "Repository"}{" "}
              variables{list?.version ? " · version " + list.version : ""}
            </h2>
            {admin && list && (
              <button
                className="push"
                disabled={busy}
                onClick={(e) => start(null, "", e.currentTarget)}
              >
                Create variable
              </button>
            )}
          </div>
          {outcome &&
            ("message" in outcome ? (
              <p role={outcome.phase === "done" ? "status" : "alert"}>{outcome.message}</p>
            ) : (
              <section className="approval-status stack">
                <Summary change={outcome.attempt.change} />
                {outcome.phase === "pending" ? (
                  <Loading>Saving change</Loading>
                ) : (
                  <>
                    <p role="alert">
                      Change unconfirmed. Retrying sends the same request and may apply it if the
                      first request failed.
                    </p>
                    <code>{outcome.attempt.requestId}</code>
                    <div>
                      <button onClick={() => void send(outcome.attempt.change)}>
                        Retry original request
                      </button>
                    </div>
                  </>
                )}
              </section>
            ))}
          {!attempt &&
            (confirming ? (
              <section
                className="approval-confirm stack"
                onKeyDown={(e) => {
                  if (e.key === "Escape") cancel();
                }}
              >
                <Summary change={confirming} />
                {confirming.value !== null && <Value value={confirming.value} />}
                <div className="row">
                  <button autoFocus onClick={cancel}>
                    Cancel
                  </button>
                  <button
                    className={confirming.value === null ? "danger" : "primary"}
                    onClick={() => void send(confirming)}
                  >
                    {confirming.value === null ? "Confirm deletion" : "Confirm save"}
                  </button>
                </div>
              </section>
            ) : (
              draft && (
                <Editor
                  draft={draft}
                  list={list}
                  edit={edit}
                  cancel={cancel}
                  review={(list, change) => {
                    setReview({ list, change });
                    setOutcome(undefined);
                  }}
                />
              )
            ))}
          {error ? (
            <p role="alert">Could not load variables. Check the scope and refresh variables.</p>
          ) : !list ? (
            <Loading>Loading variables</Loading>
          ) : !list.items.length ? (
            <p>No variables in this scope.</p>
          ) : (
            <section className="panel pad" aria-label="Current variables">
              <ul className="policy-list">
                {list.items.map((item) => (
                  <li className="stack" key={item.name}>
                    <div className="row">
                      <div>
                        <strong>{item.name}</strong>
                        <div className="hint">
                          {item.size} {item.size === 1 ? "byte" : "bytes"} · {item.updated_by} ·
                          version {item.version}
                        </div>
                      </div>
                      <div className="row push">
                        <button
                          aria-expanded={selected === item}
                          aria-label={(selected === item ? "Hide " : "Show ") + item.name}
                          disabled={!!attempt || !!confirming}
                          onClick={() => select(selected === item ? undefined : item)}
                        >
                          {selected === item ? "Hide value" : "Show value"}
                        </button>
                        {admin && writableRevision(list.environment, item.version) && (
                          <button
                            disabled={busy}
                            aria-label={"Delete " + item.name}
                            onClick={(e) => {
                              opener.current = e.currentTarget;
                              setOutcome(undefined);
                              setReview({
                                list,
                                change: {
                                  name: item.name,
                                  environment: list.environment,
                                  version: item.version,
                                  size: item.size,
                                  value: null,
                                },
                              });
                            }}
                          >
                            Delete
                          </button>
                        )}
                      </div>
                    </div>
                    {admin && !writableRevision(list.environment, item.version) && (
                      <p className="notice">
                        This version is read-only. The server accepts at most ten digits for
                        repository variable edits and deletions.
                      </p>
                    )}
                    {selected === item && (
                      <Detail
                        path={path}
                        item={item}
                        environment={list.environment}
                        disabled={busy}
                        replace={
                          admin && writableRevision(list.environment, item.version)
                            ? (value, button) => start(item, value, button)
                            : undefined
                        }
                      />
                    )}
                  </li>
                ))}
              </ul>
            </section>
          )}
        </>
      )}
    </div>
  );
}

function Detail({
  path,
  item,
  environment,
  replace,
  disabled,
}: {
  disabled: boolean;
  path: string;
  item: Variable;
  environment: string | null;
  replace?: (value: string, button: HTMLButtonElement) => void;
}) {
  const schema = useMemo(() => variableDetail(environment, item), [environment, item]);
  const { data, error } = useRead(path + "/" + item.name, schema);
  if (error)
    return <p role="alert">Could not verify this value. Refresh variables and select it again.</p>;
  if (!data) return <Loading>Loading value</Loading>;
  return (
    <>
      <Value value={data.value} />
      {replace && (
        <div>
          <button disabled={disabled} onClick={(e) => replace(data.value, e.currentTarget)}>
            Replace value
          </button>
        </div>
      )}
    </>
  );
}

function Value({ value }: { value: string }) {
  return <code className="variable-value">{visible(JSON.stringify(value))}</code>;
}
function Summary({ change }: { change: Change }) {
  return (
    <>
      <h3>
        {change.value === null ? "Delete" : change.version === 0 ? "Create" : "Save"} {change.name}?
      </h3>
      <p>
        {change.environment ? "Environment " + change.environment : "Repository"} · version{" "}
        {change.version} · {change.size} {change.size === 1 ? "byte" : "bytes"}
      </p>
      {change.environment && (
        <p className="notice">
          Changing this environment invalidates jobs waiting for its approval.
        </p>
      )}
    </>
  );
}

function Editor({
  draft,
  list,
  edit,
  cancel,
  review,
}: {
  draft: Draft;
  list?: Listing;
  edit: (draft: Draft) => void;
  cancel: () => void;
  review: (list: Listing, change: Change) => void;
}) {
  const value = decode(draft);
  const issue = list
    ? problem(draft, list, value)
    : "Wait for a current list before reviewing this draft.";
  return (
    <section
      className="panel pad stack"
      onKeyDown={(e) => {
        if (e.key === "Escape") cancel();
      }}
    >
      <h3>
        {draft.original ? "Replace " + draft.name : "New variable"} · draft at version{" "}
        {draft.version}
      </h3>
      {!draft.original && (
        <label>
          Variable name
          <input
            autoFocus
            autoComplete="off"
            value={draft.name}
            onChange={(e) => edit({ ...draft, name: e.target.value })}
          />
        </label>
      )}
      {draft.escaped && (
        <p>
          Edit the quoted JSON string. Use <code>\r</code> for carriage returns and <code>\n</code>{" "}
          for newlines.
        </p>
      )}
      <label>
        {draft.escaped ? "Value as JSON string" : "Value"}
        <textarea
          autoFocus={!!draft.original}
          rows={4}
          autoComplete="off"
          spellCheck={false}
          value={draft.text}
          onChange={(e) => edit({ ...draft, text: e.target.value })}
        />
      </label>
      <p className="hint">
        {value !== null && bytes(value) + " bytes. "}
        {issue}
      </p>
      <div className="row">
        <button onClick={cancel}>Discard draft</button>
        {!draft.escaped && (
          <button
            onClick={() => edit({ ...draft, escaped: true, text: JSON.stringify(draft.text) })}
          >
            Edit as JSON string
          </button>
        )}
        <button
          disabled={!!issue}
          onClick={() => {
            if (!issue && list && value !== null)
              review(list, {
                environment: list.environment,
                name: draft.name.toUpperCase(),
                size: bytes(value),
                version: draft.version,
                value,
              });
          }}
        >
          Review change
        </button>
      </div>
    </section>
  );
}
function explain(error: Failure) {
  if (error.code === "csrf_failed")
    return "Session check failed. Review the change again after your session refreshes.";
  if (error.code === "actions_variable_limit")
    return "The variable limit was reached. Check the current count and size.";
  if (error.status === 409 || error.status === 404)
    return "The server refused this change. Review the refreshed scope and version.";
  if (error.status === 429) return "Too many requests. Wait before reviewing the change again.";
  return "The server refused this change. Check your access and review the fields.";
}
