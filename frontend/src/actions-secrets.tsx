import { useContext, useLayoutEffect, useMemo, useRef, useState } from "react";
import { Link, useParams } from "react-router";
import { Access, Failure, repo, request, session, useRead, type Repo } from "./api";
import {
  problem,
  readValue,
  receipt,
  secretList,
  secureOrigin,
  type Change,
} from "./action-secrets";
import { validEnvironment } from "./action-variables";
import { signIn } from "./routes";
import { LeaveGuard, Loading, Missing, Timestamp } from "./ui";
import "./actions-secrets.css";

export function ActionSecrets({ repo: current, allowed }: { repo: Repo; allowed: boolean }) {
  const { user } = useContext(Access);
  const { id } = useParams();
  if (id !== String(current.id)) return <Missing />;
  if (!allowed || !user)
    return (
      <p role="alert">
        {user ? (
          "Only repository members can view secrets. Refresh access to try again."
        ) : (
          <>
            Sign in as a repository member to view secrets.{" "}
            <Link to={signIn({ pathname: "/repos/" + id + "/actions/secrets", search: "" })}>
              Sign in
            </Link>
          </>
        )}
      </p>
    );
  return (
    <Secrets
      key={JSON.stringify([
        id,
        user,
        current.owner,
        current.name,
        current.role,
        current.can_administer,
      ])}
      current={current}
      user={user}
    />
  );
}

type Attempt = { change: Change; path: string; requestId: string };

function Secrets({ current, user }: { current: Repo; user: string }) {
  const { checking, generation, fail, checkPermissions } = useContext(Access);
  const root = "/repos/" + current.id;
  const actions = root + "/actions";
  const [scope, setScope] = useState<string | null>(null);
  const [input, setInput] = useState("");
  const path = actions + (scope ? "/environments/" + scope : "") + "/secrets";
  const schema = useMemo(() => secretList(scope), [scope]);
  const { data: list, error } = useRead(checking ? null : path, schema, false, null, {
    version: generation,
  });
  const [draft, edit] = useState<Change>();
  const [review, setReview] = useState<Change>();
  const [recovery, recover] = useState<Attempt>();
  const [pending, setPending] = useState(false);
  const [notice, setNotice] = useState("");
  const [issue, setIssue] = useState("");
  const active = useRef<AbortController | null>(null);
  const opener = useRef<HTMLButtonElement | null>(null);
  const busy = !!(draft || review || pending || recovery);
  const admin = current.can_administer && secureOrigin(location) && !!crypto.randomUUID;

  useLayoutEffect(() => {
    function stop() {
      active.current?.abort();
      active.current = null;
    }
    if (checking) {
      stop();
      setPending(false);
      setReview(undefined);
      edit(undefined);
    }
    window.addEventListener("pagehide", stop);
    return () => {
      stop();
      window.removeEventListener("pagehide", stop);
    };
  }, [checking]);
  useLayoutEffect(() => {
    if (!busy && opener.current) {
      opener.current.focus();
      opener.current = null;
    }
  }, [busy]);

  function clearMessages() {
    setNotice("");
    setIssue("");
  }
  function cancel() {
    edit(undefined);
    setReview(undefined);
    clearMessages();
  }
  function start(
    button: HTMLButtonElement,
    operation: Change["operation"],
    name = "",
    version = 0,
  ) {
    if (!admin || busy || !list) return;
    clearMessages();
    opener.current = button;
    const change = {
      operation,
      name,
      environment: list.environment,
      version: list.version ?? version,
    };
    if (operation === "Create") edit(change);
    else setReview(change);
  }

  async function send(change: Change, input: string | File) {
    if (
      !admin ||
      checking ||
      active.current ||
      change !== review ||
      !list ||
      (!recovery && problem(change, list))
    )
      return;
    const controller = new AbortController();
    active.current = controller;
    const { signal } = controller;
    setPending(true);
    setReview(undefined);
    clearMessages();
    let sent = false;
    try {
      const value = change.operation === "Delete" ? undefined : await readValue(input);
      if (signal.aborted) return;
      if (value === null) {
        setIssue("Enter 1–49,152 UTF-8 bytes without NUL. Check that the file is readable.");
        setReview(change);
        return;
      }
      // A replay must reach the original receipt even if a later change advanced the list.
      if (!recovery) {
        const latest = await request(path, schema, { signal });
        if (signal.aborted) return;
        if (problem(change, latest)) {
          setIssue("This change is out of date. Review the refreshed list.");
          checkPermissions?.();
          return;
        }
      }
      const live = await request(root, repo, { signal });
      if (signal.aborted) return;
      if (
        live.id !== current.id ||
        live.owner !== current.owner ||
        live.name !== current.name ||
        live.role !== current.role ||
        !live.can_administer
      ) {
        fail(new Failure("forbidden", "Repository access changed.", false, 403));
        return;
      }
      const account = await request("/session", session, { signal });
      if (signal.aborted) return;
      if (account.user !== user) {
        fail(new Failure("auth_required", "Account changed.", false, 401));
        return;
      }
      const attempt = recovery ?? {
        change,
        path: path + "/" + change.name + (change.operation === "Delete" ? "/delete" : ""),
        requestId: crypto.randomUUID(),
      };
      recover(attempt);
      sent = true;
      const result = await request(attempt.path, receipt(change), {
        signal,
        csrf: account.csrf,
        post: { version: String(change.version), request_id: attempt.requestId, value },
      });
      if (signal.aborted) return;
      recover(undefined);
      setNotice(
        "The server recorded " +
          (change.operation === "Delete" ? "deletion of " : "a change to ") +
          change.name +
          (result.version ? " at version " + result.version : "") +
          ". Check the refreshed list for later changes.",
      );
      checkPermissions?.();
    } catch (error) {
      if (signal.aborted) return;
      const failure = error instanceof Failure ? error : null;
      if (!sent)
        setIssue(
          "Could not verify the target and your access. Nothing was sent. Refresh before trying again.",
        );
      else if (recovery || !failure || failure.uncertain) {
        setIssue(
          failure?.code === "request_id_conflict"
            ? "The retry did not match the original request. Its outcome is still unknown."
            : "The server did not confirm the change.",
        );
      } else {
        recover(undefined);
        setIssue("The server refused this change. Check your access and the current version.");
        checkPermissions?.();
      }
      if (
        failure &&
        (failure.status === 401 ||
          failure.status === 403 ||
          failure.code === "repository_not_found")
      ) {
        const code =
          failure.status === 401
            ? "auth_required"
            : failure.code === "csrf_failed"
              ? "csrf_failed"
              : failure.status === 403
                ? "forbidden"
                : "repository_not_found";
        fail(new Failure(code, "Access check failed.", false, failure.status, sent));
      }
    } finally {
      if (active.current === controller) {
        active.current = null;
        setPending(false);
      }
    }
  }

  const validation = draft && list ? problem(draft, list) : null;
  return (
    <div className="automation action-policies action-secrets stack">
      <LeaveGuard
        active={busy}
        within={actions + "/secrets"}
        message={
          recovery
            ? "Leaving discards the original request ID. The server may still record this change."
            : "Leaving discards this secret change."
        }
      />
      <div className="heading">
        <h1>Actions secrets</h1>
        <div className="row">
          <Link to={actions}>Back to Actions</Link>
          <button disabled={pending || checking} onClick={() => checkPermissions?.()}>
            Refresh secrets
          </button>
        </div>
      </div>
      {!checking && (
        <>
          <p className="hint">
            Stored values cannot be viewed. An environment secret overrides a repository secret with
            the same name.
          </p>
          {current.can_administer && !admin && (
            <p role="alert">Use HTTPS or a local loopback address to change secrets.</p>
          )}
          <div className="row secret-scope">
            <button
              disabled={busy || !scope}
              onClick={() => {
                clearMessages();
                setScope(null);
              }}
            >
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
            <button
              disabled={busy || !validEnvironment(input)}
              onClick={() => {
                clearMessages();
                setScope(input);
              }}
            >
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
              {scope ? "Environment " + (list?.environment ?? scope) : "Repository"} secrets
              {list?.version ? " · version " + list.version : ""}
            </h2>
            {admin && list && (
              <button
                className="push"
                disabled={busy}
                onClick={(e) => start(e.currentTarget, "Create")}
              >
                Create secret
              </button>
            )}
          </div>
          {notice && <p role="status">{notice}</p>}
          {issue && <p role="alert">{issue}</p>}
          {pending ? (
            <Loading>{recovery ? "Saving secret change" : "Checking change and access"}</Loading>
          ) : review ? (
            <Confirmation
              change={review}
              account={user}
              current={current}
              retry={!!recovery}
              cancel={cancel}
              send={send}
            />
          ) : recovery ? (
            <section className="approval-status stack">
              <p role="alert">
                Change unconfirmed. Retrying may apply the original change if it failed.{" "}
                {recovery.change.operation !== "Delete" && "Supply the exact original value again."}
              </p>
              <p>
                {recovery.change.operation} {recovery.change.name} · expected version{" "}
                {recovery.change.version}
              </p>
              <code>{recovery.requestId}</code>
              <div>
                <button
                  disabled={!list}
                  onClick={() => {
                    clearMessages();
                    setReview(recovery.change);
                  }}
                >
                  Retry original request
                </button>
              </div>
            </section>
          ) : (
            draft && (
              <section
                className="panel pad stack"
                onKeyDown={(e) => {
                  if (e.key === "Escape") cancel();
                }}
              >
                <label>
                  Secret name
                  <input
                    autoFocus
                    autoComplete="off"
                    value={draft.name}
                    onChange={(e) => edit({ ...draft, name: e.target.value })}
                  />
                </label>
                {validation && <p className="hint">{validation}</p>}
                <div className="row">
                  <button onClick={cancel}>Cancel</button>
                  <button
                    disabled={!!validation || !list}
                    onClick={() => {
                      setReview({ ...draft, name: draft.name.toUpperCase() });
                      edit(undefined);
                    }}
                  >
                    Review change
                  </button>
                </div>
              </section>
            )
          )}
          {error ? (
            <p role="alert">Could not load secrets. Check the scope and refresh secrets.</p>
          ) : !list ? (
            <Loading>Loading secrets</Loading>
          ) : !list.items.length ? (
            <p>No secrets in this scope.</p>
          ) : (
            <section className="panel pad" aria-label="Current secrets">
              <ul className="policy-list">
                {list.items.map((item) => (
                  <li key={item.name} className="row">
                    <div>
                      <strong>{item.name}</strong>
                      <div className="hint">
                        Version {item.version} · updated by {item.updated_by} on{" "}
                        <Timestamp date={item.updated_at} />
                      </div>
                      <div className="hint">
                        Created <Timestamp date={item.created_at} />
                      </div>
                    </div>
                    {admin && (
                      <div className="row push">
                        {(["Replace", "Delete"] as const).map((op) => (
                          <button
                            key={op}
                            disabled={busy}
                            aria-label={op + " " + item.name}
                            onClick={(e) => start(e.currentTarget, op, item.name, item.version)}
                          >
                            {op}
                          </button>
                        ))}
                      </div>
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

function Confirmation({
  change,
  account,
  current,
  retry,
  cancel,
  send,
}: {
  change: Change;
  account: string;
  current: Repo;
  retry: boolean;
  cancel: () => void;
  send: (change: Change, input: string | File) => Promise<void>;
}) {
  const field = useRef<HTMLInputElement>(null);
  const [file, setFile] = useState(false);
  const [ready, setReady] = useState(false);
  const deleting = change.operation === "Delete";
  useLayoutEffect(() => {
    const element = field.current;
    function clear() {
      if (element) element.value = "";
    }
    window.addEventListener("pagehide", clear);
    return () => {
      clear();
      window.removeEventListener("pagehide", clear);
    };
  }, [file]);
  function submit() {
    const element = field.current;
    const input = file ? element?.files?.[0] : element?.value;
    if (!deleting && !input) return;
    if (element) element.value = "";
    setReady(false);
    void send(change, input ?? "");
  }
  return (
    <section
      className="approval-confirm stack"
      onKeyDown={(e) => {
        if (e.key === "Escape") cancel();
      }}
    >
      <h3>
        {retry ? "Retry · " : ""}
        {change.operation} {change.name}?
      </h3>
      <p>
        {current.owner}/{current.name} (#{current.id}) · Signed in as <strong>{account}</strong>
      </p>
      <p>
        {change.environment ? "Environment " + change.environment : "Repository"} · expected{" "}
        {change.environment ? "environment " : ""}version {change.version}
      </p>
      {change.environment && (
        <p className="notice">
          Changing this environment invalidates jobs waiting for its approval.
        </p>
      )}
      {!deleting && (
        <>
          <p className="hint">
            Enter 1–49,152 UTF-8 bytes without NUL. Use a local file to preserve line endings.
          </p>
          {file ? (
            <div className="row">
              <button autoFocus onClick={() => field.current?.click()}>
                Choose UTF-8 file
              </button>
              {ready && <span>File selected</span>}
              <input
                key="file"
                hidden
                aria-label="UTF-8 file"
                ref={field}
                type="file"
                autoComplete="off"
                onChange={(e) => setReady(!!e.target.files?.length)}
              />
            </div>
          ) : (
            <label>
              New secret value
              <input
                key="password"
                ref={field}
                autoFocus
                type="password"
                autoComplete="off"
                autoCapitalize="none"
                autoCorrect="off"
                spellCheck={false}
                onPaste={(e) => {
                  if (/[\r\n]/.test(e.clipboardData.getData("text"))) {
                    e.preventDefault();
                    setFile(true);
                    setReady(false);
                  }
                }}
                onInput={(e) => setReady(!!e.currentTarget.value)}
              />
            </label>
          )}
          <div>
            <button
              onClick={() => {
                setFile(!file);
                setReady(false);
              }}
            >
              {file ? "Type value" : "Use UTF-8 file"}
            </button>
          </div>
        </>
      )}
      <div className="row">
        <button autoFocus={deleting} onClick={cancel}>
          Cancel
        </button>
        <button
          disabled={!deleting && !ready}
          className={deleting ? "danger" : "primary"}
          onClick={submit}
        >
          {deleting ? "Confirm deletion" : "Confirm save"}
        </button>
      </div>
    </section>
  );
}
