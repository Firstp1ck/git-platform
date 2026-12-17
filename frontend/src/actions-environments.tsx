import { useContext, useLayoutEffect, useMemo, useRef, useState } from "react";
import { Link, useParams } from "react-router";
import { Access, Failure, request, useRead, type Repo } from "./api";
import { keepsAttempt } from "./action-approval";
import {
  draftFor,
  environmentDetail,
  environmentList,
  problem,
  receipt,
  save,
  type Change,
  type Draft,
  type Environment,
} from "./action-environments";
import { validEnvironment } from "./action-variables";
import { Refresh } from "./actions";
import { unsupported, visible } from "./automation";
import { signIn } from "./routes";
import { LeaveGuard, Loading, Missing } from "./ui";
import "./actions-environments.css";

export function ActionEnvironments({ repo, allowed }: { repo: Repo; allowed: boolean }) {
  const { user } = useContext(Access);
  const { id } = useParams();
  if (id !== String(repo.id)) return <Missing />;
  const path = "/repos/" + id + "/actions/environments";
  if (!allowed || !user)
    return (
      <p role="alert">
        {user ? (
          "Only repository members can view environments. Refresh access to try again."
        ) : (
          <>
            Sign in as a repository member to view environments.{" "}
            <Link to={signIn({ pathname: path, search: "" })}>Sign in</Link>
          </>
        )}
      </p>
    );
  return (
    <Environments
      key={JSON.stringify([id, user, repo.owner, repo.name, repo.role, repo.can_administer])}
      path={path}
      admin={repo.can_administer}
    />
  );
}

type Attempt = { change: Change; path: string; body: Record<string, string> };
type Outcome =
  | { phase: "pending" | "uncertain"; attempt: Attempt }
  | { phase: "done" | "failed"; message: string };

function Environments({ path, admin }: { path: string; admin: boolean }) {
  const { generation, checking, csrf, fail, checkPermissions } = useContext(Access);
  const { data: list, error } = useRead(checking ? null : path, environmentList, false, null, {
    version: generation,
  });
  const [input, setInput] = useState("");
  const [selected, select] = useState<Environment>();
  const [draft, edit] = useState<Draft>();
  const [review, setReview] = useState<{ list: typeof list; change: Change }>();
  const [outcome, setOutcome] = useState<Outcome>();
  const pending = useRef<Attempt | null>(null);
  const opener = useRef<HTMLButtonElement | null>(null);
  const attempt = outcome && "attempt" in outcome ? outcome.attempt : null;
  const confirming = review && review.list === list ? review.change : null;
  const busy = !!(draft || confirming || attempt);
  const match = validEnvironment(input)
    ? list?.items.find((row) => row.name.toLowerCase() === input.toLowerCase())
    : undefined;
  const current = selected && list?.items.includes(selected) ? selected : null;

  useLayoutEffect(
    () => () => {
      pending.current = null;
    },
    [],
  );
  useLayoutEffect(() => {
    if (!busy && opener.current) {
      if (document.activeElement === document.body) opener.current.focus();
      opener.current = null;
    }
  }, [busy]);

  function start(button: HTMLButtonElement, item: Environment | null, remove = false) {
    if (!list || busy || !admin) return;
    opener.current = button;
    setOutcome(undefined);
    if (remove && item)
      setReview({ list, change: { name: item.name, version: item.version, rules: null } });
    else edit(draftFor(item));
  }

  async function send(change: Change) {
    if (!admin || checking || pending.current || change !== (attempt?.change ?? confirming)) return;
    if (!attempt && !crypto.randomUUID) {
      setOutcome({
        phase: "failed",
        message: "Open this site over HTTPS or on loopback to change environments.",
      });
      return;
    }
    const original = attempt ?? {
      change,
      path: path + "/" + change.name + (change.rules ? "" : "/delete"),
      body: { version: String(change.version), ...change.rules, request_id: crypto.randomUUID() },
    };
    pending.current = original;
    setOutcome({ phase: "pending", attempt: original });
    setReview(undefined);
    try {
      const result = await request(original.path, receipt(change), { csrf, post: original.body });
      if (pending.current !== original) return;
      edit(undefined);
      select(undefined);
      setOutcome({
        phase: "done",
        message:
          "The server recorded " +
          (result.deleted
            ? "deletion of " + result.name
            : "a change to " + result.name + " at version " + result.version) +
          ". Check the refreshed list for later changes.",
      });
      checkPermissions?.();
    } catch (e) {
      if (pending.current !== original) return;
      if (!(e instanceof Failure)) throw e;
      if (keepsAttempt(e, !!attempt)) setOutcome({ phase: "uncertain", attempt: original });
      else {
        setOutcome({ phase: "failed", message: explain(e) });
        if (e.status === 409 || e.status === 404) checkPermissions?.();
      }
      fail(e);
    } finally {
      if (pending.current === original) pending.current = null;
    }
  }

  return (
    <div className="automation action-policies action-environments stack">
      <LeaveGuard
        active={busy}
        within={path}
        message={
          attempt
            ? "Leaving discards the original request ID. The server may still record this change."
            : "Leaving discards this environment change."
        }
      />
      <div className="heading">
        <h1>Actions environments</h1>
        <div className="row">
          <Link to={path.slice(0, path.lastIndexOf("/"))}>Back to Actions</Link>
          <Refresh label="Refresh environments" />
        </div>
      </div>
      {!checking && (
        <>
          {outcome &&
            ("message" in outcome ? (
              <p role={outcome.phase === "done" ? "status" : "alert"}>{outcome.message}</p>
            ) : (
              <section className="approval-status stack">
                <Summary change={outcome.attempt.change} original={draft?.original} />
                {outcome.phase === "pending" ? (
                  <Loading>Submitting change</Loading>
                ) : (
                  <>
                    <p role="alert">
                      Change unconfirmed. Retrying sends the original request and may apply it if
                      the first request failed.
                    </p>
                    <code>{outcome.attempt.body.request_id}</code>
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
                  if (e.key === "Escape") setReview(undefined);
                }}
              >
                <Summary change={confirming} original={draft?.original} />
                <div className="row">
                  <button autoFocus onClick={() => setReview(undefined)}>
                    Cancel
                  </button>
                  <button
                    className={confirming.rules ? "primary" : "danger"}
                    onClick={() => void send(confirming)}
                  >
                    {confirming.rules ? "Confirm save" : "Confirm deletion"}
                  </button>
                </div>
              </section>
            ) : (
              draft && (
                <Editor
                  draft={draft}
                  items={list?.items}
                  edit={edit}
                  review={() => {
                    if (list) {
                      setOutcome(undefined);
                      setReview({ list, change: save(draft) });
                    }
                  }}
                />
              )
            ))}
          {error ? (
            <p role="alert">
              {unsupported(error)
                ? "This server does not support Actions environments."
                : "Could not verify the environment list. Refresh environments to try again."}
            </p>
          ) : !list ? (
            <Loading>Loading environments</Loading>
          ) : (
            <>
              <div className="row environment-tools">
                {!!list.items.length && (
                  <>
                    <label>
                      Environment name
                      <input
                        disabled={busy}
                        autoComplete="off"
                        value={input}
                        onChange={(e) => {
                          setInput(e.target.value);
                          select(undefined);
                        }}
                      />
                    </label>
                    <button disabled={!match || busy} onClick={() => select(match)}>
                      Inspect environment
                    </button>
                  </>
                )}
                {admin && (
                  <button
                    className="push"
                    disabled={busy}
                    onClick={(e) => start(e.currentTarget, null)}
                  >
                    Create environment
                  </button>
                )}
              </div>
              {input && !match && !!list.items.length && (
                <p className="hint">No environment matches that name.</p>
              )}
              {current && (
                <Detail
                  key={current.name}
                  item={current}
                  path={path}
                  admin={admin}
                  busy={busy}
                  start={start}
                />
              )}
              {!list.items.length ? (
                <p>No environments configured.</p>
              ) : (
                <section className="panel pad stack" aria-label="Current environments">
                  <h2>Current environments</h2>
                  <ul className="policy-list">
                    {list.items.map((item) => (
                      <li className="row" key={item.name}>
                        <div>
                          <strong>{item.name}</strong>
                          <div className="hint">
                            Version {item.version} · {item.updated_by} ·{" "}
                            {item.updated_at.slice(0, 10)}
                          </div>
                        </div>
                        <button
                          className="push"
                          aria-label={"Inspect " + item.name}
                          disabled={busy}
                          onClick={() => {
                            setInput(item.name);
                            select(item);
                          }}
                        >
                          Inspect
                        </button>
                      </li>
                    ))}
                  </ul>
                </section>
              )}
            </>
          )}
        </>
      )}
    </div>
  );
}

function Detail({
  path,
  item,
  admin,
  busy,
  start,
}: {
  path: string;
  item: Environment;
  admin: boolean;
  busy: boolean;
  start: (button: HTMLButtonElement, item: Environment, remove?: boolean) => void;
}) {
  const schema = useMemo(() => environmentDetail(item), [item]);
  const { data, error } = useRead(path + "/" + item.name, schema);
  const heading = useRef<HTMLHeadingElement>(null);
  useLayoutEffect(() => {
    if (data && document.activeElement?.getAttribute("aria-label") === "Inspect " + item.name)
      heading.current?.focus();
  }, [data, item]);
  if (error)
    return (
      <p role="alert">Could not verify these rules. Refresh environments and inspect again.</p>
    );
  if (!data) return <Loading>Loading rules</Loading>;
  return (
    <section className="panel pad stack environment-detail">
      <h2 tabIndex={-1} ref={heading}>
        {data.name} · version {data.version}
      </h2>
      <Rules rules={data} />
      <p className="hint">
        Updated by {data.updated_by} · {data.updated_at}
      </p>
      {admin && (
        <div className="row">
          <button disabled={busy} onClick={(e) => start(e.currentTarget, data)}>
            Edit rules
          </button>
          <button disabled={busy} onClick={(e) => start(e.currentTarget, data, true)}>
            Delete environment
          </button>
        </div>
      )}
    </section>
  );
}

const labels = {
  all: "All branches and tags",
  protected: "Protected branches only",
  selected: "Selected branches and tags",
};

function Rules({
  rules,
}: {
  rules: Pick<Environment, "reviewers" | "wait_timer" | "branch_policy" | "patterns" | "receiver">;
}) {
  return (
    <dl className="facts">
      <dt>Reviewers</dt>
      <dd>
        {rules.reviewers.map((name) => name || "Missing reviewer").join(", ") ||
          "No approval required"}
      </dd>
      <dt>Wait timer</dt>
      <dd>
        {rules.wait_timer} {rules.wait_timer === 1 ? "minute" : "minutes"}
      </dd>
      <dt>Deployment policy</dt>
      <dd>
        {labels[rules.branch_policy]}
        {rules.patterns.map((line) => (
          <code key={line}>{visible(line)}</code>
        ))}
      </dd>
      <dt>Receiver</dt>
      <dd>{rules.receiver || "None"}</dd>
    </dl>
  );
}

function receiverEffect(binding: Draft["binding"], destination: string | null) {
  if (binding === "choose")
    return (
      "Future deployment requests use the operator’s current settings for " +
      (destination || "the selected destination") +
      ", even when the name stays the same."
    );
  if (binding === "clear") return "Remove the receiver. Future deployments send no requests.";
  return destination
    ? "Keep the saved revision of " +
        destination +
        ". Future requests stop if the operator has changed the destination."
    : "Future deployments send no requests.";
}

function Summary({ change, original }: { change: Change; original?: Environment | null }) {
  const { name, version, rules } = change;
  return (
    <>
      <h2>
        {!rules ? "Delete" : version ? "Replace all rules for" : "Create"} {name}? · version{" "}
        {version}
      </h2>
      {rules ? (
        <>
          <Rules
            rules={{
              reviewers: rules.reviewers ? rules.reviewers.split(",") : [],
              wait_timer: Number(rules.wait_timer),
              branch_policy: rules.branch_policy,
              patterns: rules.patterns ? rules.patterns.split("\n") : [],
              receiver: rules.receiver ?? original?.receiver ?? null,
            }}
          />
          <p>
            {receiverEffect(
              rules.receiver === undefined ? "keep" : rules.receiver ? "choose" : "clear",
              rules.receiver ?? original?.receiver ?? null,
            )}
          </p>
          {original && (
            <p className="notice">
              This replaces all rules.
              {!!original.reviewers.length && !rules.reviewers && " Removes required approval."}
              {!!original.wait_timer && rules.wait_timer === "0" && " Removes the wait timer."}
              {original.branch_policy !== "all" &&
                rules.branch_policy === "all" &&
                " Removes branch and tag restrictions."}
            </p>
          )}
        </>
      ) : (
        <p className="notice">
          Deleting {name} also deletes all its variables and secrets. This cannot be undone.
        </p>
      )}
      {!!version && (
        <p>Changing this environment invalidates jobs waiting for approval. Those jobs fail.</p>
      )}
    </>
  );
}

function Editor({
  draft,
  items,
  edit,
  review,
}: {
  draft: Draft;
  items?: Environment[];
  edit: (draft?: Draft) => void;
  review: () => void;
}) {
  const issue = items
    ? problem(draft, items)
    : "Wait for a verified list before reviewing this draft.";
  const update = (fields: Partial<Draft>) => edit({ ...draft, ...fields });
  return (
    <section
      className="panel pad stack"
      onKeyDown={(e) => {
        if (e.key === "Escape") edit();
      }}
    >
      <h2>
        {draft.original ? "Edit " + draft.name : "New environment"} · draft at version{" "}
        {draft.original?.version ?? 0}
      </h2>
      {!draft.original && (
        <label>
          New environment name
          <input
            autoFocus
            autoComplete="off"
            value={draft.name}
            onChange={(e) => update({ name: e.target.value })}
          />
        </label>
      )}
      <div className="environment-fields">
        <label>
          Reviewers
          <input
            autoFocus={!!draft.original}
            autoComplete="off"
            value={draft.reviewers}
            onChange={(e) => update({ reviewers: e.target.value })}
          />
        </label>
        <label>
          Wait timer (minutes)
          <input
            inputMode="numeric"
            value={draft.timer}
            onChange={(e) => update({ timer: e.target.value })}
          />
        </label>
      </div>
      <p className="hint">
        Separate up to six member usernames with commas. One must approve. Leave blank to skip
        approval. Set the timer to 0 for no delay.
      </p>
      <label>
        Deployment policy
        <select
          value={draft.policy}
          onChange={(e) => update({ policy: e.target.value as Draft["policy"] })}
        >
          <option value="all">{labels.all}</option>
          <option value="protected">{labels.protected}</option>
          <option value="selected">{labels.selected}</option>
        </select>
      </label>
      {draft.policy === "selected" && (
        <>
          <label>
            Branch and tag patterns
            <textarea
              rows={4}
              spellCheck={false}
              value={draft.patterns}
              onChange={(e) => update({ patterns: e.target.value })}
            />
          </label>
          <p className="hint">
            Use one pattern per line, such as <code>branch:release/*</code> or <code>tag:v*</code>.
            Only ** matches across slashes.
          </p>
        </>
      )}
      <label>
        Deployment receiver
        <select
          value={draft.binding}
          onChange={(e) => update({ binding: e.target.value as Draft["binding"] })}
        >
          <option value="keep">
            {draft.original?.receiver ? "Keep saved revision" : "No receiver"}
          </option>
          <option value="choose">Use current settings</option>
          {draft.original?.receiver && <option value="clear">Remove receiver</option>}
        </select>
      </label>
      {draft.binding === "choose" && (
        <label>
          Destination name
          <input
            autoComplete="off"
            value={draft.destination}
            onChange={(e) => update({ destination: e.target.value })}
          />
        </label>
      )}
      <p className="hint">
        {receiverEffect(
          draft.binding,
          draft.binding === "choose" ? draft.destination : (draft.original?.receiver ?? null),
        )}
      </p>
      {issue && <p role="alert">{issue}</p>}
      <div className="row">
        <button onClick={() => edit()}>Discard draft</button>
        <button disabled={!!issue} onClick={review}>
          Review change
        </button>
      </div>
    </section>
  );
}

function explain(error: Failure) {
  switch (error.code) {
    case "actions_environment_conflict":
      return "The environment changed. Inspect the latest version before trying again.";
    case "actions_environment_limit":
      return "This repository has reached its limit of 100 environments.";
    case "actions_receiver_unavailable":
      return "The server cannot load deployment destinations. Ask the operator to check the configuration.";
    case "csrf_failed":
      return "Session check failed. Review the change again after your session refreshes.";
    case "invalid_input":
      return "The server rejected these rules. Check reviewer membership, patterns and the destination name.";
    default:
      return error.status === 429
        ? "Too many requests. Wait before trying again."
        : "The server refused this change. Refresh environments and check your access.";
  }
}
