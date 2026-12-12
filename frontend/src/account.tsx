import { useEffect, useRef, useState, type FormEvent } from "react";
import { Link, useSearchParams } from "react-router";
import {
  ack,
  issued,
  positiveId,
  recovery,
  repos,
  tokens,
  useRead,
  useWrite,
  packageTokens,
  issuedPackage,
  type CreatedToken,
} from "./api";
import { CopyValue, LeaveGuard, Loading, Problem } from "./ui";

import { Biography, PendingForks } from "./account-discovery";
import { pageLink } from "./routes";

function password(event: FormEvent<HTMLFormElement>) {
  event.preventDefault();
  const field = event.currentTarget.elements.namedItem("password") as HTMLInputElement;
  const value = field.value;
  field.value = "";
  return { password: value };
}

function Confirmation({
  action,
  pending,
  cancel,
}: {
  action: string;
  pending: boolean;
  cancel?: () => void;
}) {
  return (
    <div className="row confirm">
      <label>
        Current password
        <input
          name="password"
          type="password"
          autoComplete="current-password"
          required
          disabled={pending}
        />
      </label>
      {cancel && (
        <button type="button" onClick={cancel} disabled={pending}>
          Cancel
        </button>
      )}
      <button className={cancel ? "danger" : "primary"} disabled={pending}>
        {pending ? "Working…" : action}
      </button>
    </div>
  );
}

function OneTime({ label, value, done }: { label: string; value: string; done: () => void }) {
  const panel = useRef<HTMLDivElement>(null);
  useEffect(() => panel.current?.focus(), []);
  return (
    <div className="stack notice" tabIndex={-1} ref={panel}>
      <strong role="status">Save your {label} now. It won’t be shown again.</strong>
      <CopyValue value={value} label={label} />
      <button onClick={done}>I’ve saved it</button>
    </div>
  );
}

export function Account({ user }: { user: string }) {
  const [dirty, setDirty] = useState(false);
  const [params, setParams] = useSearchParams();
  const family = params.get("tokens");
  const requestedPackages = family === "package" || (!family && params.has("packageBefore"));
  const [packages, setPackages] = useState(requestedPackages);
  const tokenParams = new URLSearchParams(params);
  if (packages || params.has("packageBefore"))
    tokenParams.set("tokens", packages ? "package" : "repository");
  const path = packages ? "/account/package-tokens" : "/account/tokens";
  const field = packages ? "packageBefore" : "before";
  const cursor = params.get(field);
  const minimum = packages ? "download" : "read";
  const before = cursor && positiveId.test(cursor) ? cursor : null;
  const endpoint = path + (before ? "?before=" + before : "");
  const standard = useRead(packages ? null : endpoint, tokens);
  const dedicated = useRead(packages ? endpoint : null, packageTokens);
  const list = packages ? dedicated : standard;
  const choices = useRead("/repos", repos, false, params.toString());
  const create = useWrite<CreatedToken>(path, packages ? issuedPackage : issued);
  const replace = useWrite("/account/recovery", recovery);
  const revoke = useWrite("", ack);
  const [id, setId] = useState("");
  const [requestedScope, setScope] = useState(minimum);
  const [issuer, setIssuer] = useState<string>(() => crypto.randomUUID());
  const tokenPanels = useRef<HTMLDivElement>(null);
  const [lost, setLost] = useState(false);
  const [token, setToken] = useState("");
  const [code, setCode] = useState("");
  const [target, setTarget] = useState<number>();
  const [revoked, setRevoked] = useState<number>();
  const [replacing, setReplacing] = useState(false);
  const memberships = choices.data?.items ?? [];
  const selected = memberships.find((r) => String(r.id) === id);
  const scope = selected?.can_push ? requestedScope : minimum;
  const pending = create.pending || revoke.pending || replace.pending;
  const busy = pending || !!token || !!code;
  const confirming = replacing || !!code || !!list.data?.items.some((item) => item.id === target);
  useEffect(() => {
    // Back and Forward must not relabel a one-time credential or a lost issuance.
    if (busy || lost || packages === requestedPackages) return;
    setPackages(requestedPackages);
    setId("");
    setTarget(undefined);
    setRevoked(undefined);
    setReplacing(false);
    revoke.clearError();
    another();
  }, [busy, lost, packages, requestedPackages]);
  useEffect(() => {
    setTarget(undefined);
    setScope(minimum);
  }, [before, minimum]);
  useEffect(() => {
    if (create.error || revoke.error) {
      const panel = tokenPanels.current;
      const field = panel?.querySelector<HTMLInputElement>('input[name="password"]:enabled');
      if (field) field.focus();
      else panel?.querySelector<HTMLElement>('[role="alert"]')?.focus();
    }
  }, [create.error, revoke.error]);
  function another() {
    create.clearError();
    setLost(false);
    setToken("");
    setIssuer(crypto.randomUUID());
  }
  function refreshTokens() {
    list.retry();
    choices.retry();
  }
  function uncertain() {
    setLost(true);
    refreshTokens();
  }
  return (
    <>
      <div className="heading">
        <h1>Account</h1>
      </div>
      <LeaveGuard
        active={busy || lost || dirty}
        within="/account"
        message={
          lost
            ? "Keep the issuance ID before leaving so you can identify the token."
            : dirty && !busy
              ? "Leaving discards your biography draft. Pending changes may still finish."
              : "Leaving may discard a one-time value. Pending changes may still finish."
        }
      />
      <div className="security discovery-account">
        <Biography user={user} dirty={setDirty} />
        <PendingForks user={user} refreshMemberships={choices.retry} />
      </div>
      <div className="row token-kind" role="group" aria-label="Token type">
        {[false, true].map((dedicated) => (
          <button
            key={String(dedicated)}
            type="button"
            aria-pressed={packages === dedicated}
            disabled={busy || lost}
            onClick={() => {
              if (packages === dedicated) return;
              const next = new URLSearchParams(params);
              next.set("tokens", dedicated ? "package" : "repository");
              setParams(next);
            }}
          >
            {dedicated ? "Package tokens" : "Repository tokens"}
          </button>
        ))}
      </div>
      <div ref={tokenPanels} className={"security" + (packages ? " package-credentials" : "")}>
        <div className="stack">
          <section className="panel pad stack">
            <h2>{packages ? "New package token" : "New repository token"}</h2>
            {packages && (
              <span>
                Package tokens work only with packages in the selected repository. They cannot
                access Git, discussions, releases or account settings.
              </span>
            )}
            {token ? (
              <OneTime label={packages ? "package token" : "token"} value={token} done={another} />
            ) : lost ? (
              <div className="notice stack" role="alert" tabIndex={-1}>
                <strong>Token creation is unconfirmed.</strong>
                <span>
                  Check active {packages ? "package tokens" : "tokens"}, starting with Newest.
                  Revoke the token with this exact issuance ID before creating another.
                </span>
                <CopyValue label="issuance ID" value={issuer} />
                <button onClick={another} disabled={busy || confirming}>
                  Start a new issuance
                </button>
              </div>
            ) : (
              <>
                {packages && list.error?.status === 404 ? (
                  <p>Package token creation requires a server that supports package credentials.</p>
                ) : choices.error ? (
                  <Problem error={choices.error} retry={choices.retry} />
                ) : !choices.data ? (
                  <Loading>Loading memberships</Loading>
                ) : !memberships.length ? (
                  <p>
                    You need repository membership to create a token.{" "}
                    <Link to="/explore">Explore public repositories</Link>
                  </p>
                ) : (
                  <form
                    className="stack"
                    method="post"
                    onSubmit={(e) => {
                      if (!selected || busy || confirming) return e.preventDefault();
                      const confirm = password(e);
                      create.send(
                        { repo_id: id, scope, issuance_id: issuer, ...confirm },
                        (result) => {
                          if (
                            result.issuance_id !== issuer ||
                            result.repo_id !== selected.id ||
                            result.scope !== scope
                          )
                            return uncertain();
                          setToken(result.token);
                          refreshTokens();
                        },
                        (problem) => {
                          if (problem.uncertain || problem.code === "request_id_conflict")
                            uncertain();
                          if (["repository_not_found", "forbidden"].includes(problem.code)) {
                            setId("");
                            setScope(minimum);
                            choices.retry();
                          }
                        },
                      );
                    }}
                  >
                    <div className="pair">
                      <div>
                        <label htmlFor="token-repository">Repository</label>
                        <select
                          id="token-repository"
                          required
                          disabled={busy}
                          value={selected ? id : ""}
                          onChange={(e) => {
                            setId(e.target.value);
                            setScope(minimum);
                            create.clearError();
                          }}
                        >
                          <option value="" disabled>
                            Choose a repository
                          </option>
                          {memberships.map((r) => (
                            <option key={r.id} value={r.id}>
                              {r.owner}/{r.name}
                            </option>
                          ))}
                        </select>
                      </div>
                      <div>
                        <label htmlFor="token-scope">Scope</label>
                        <select
                          id="token-scope"
                          value={scope}
                          disabled={busy}
                          onChange={(e) => setScope(e.target.value)}
                        >
                          <option value={minimum}>{packages ? "Download" : "Read"}</option>
                          {selected?.can_push &&
                            (packages ? (
                              <option value="publish">Publish</option>
                            ) : (
                              <option value="write">Write</option>
                            ))}
                        </select>
                      </div>
                    </div>
                    <p className="hint">
                      {packages
                        ? scope === "publish"
                          ? "Download and publish packages while you have write access."
                          : "List and download packages only."
                        : scope === "read"
                          ? "Read and clone only."
                          : "Read, collaborate and push within your current permissions."}
                    </p>
                    <div>
                      Issuance ID <CopyValue value={issuer} label="issuance ID" />
                    </div>
                    {!confirming && (
                      <Confirmation
                        action={packages ? "Create package token" : "Create token"}
                        pending={create.pending}
                      />
                    )}
                  </form>
                )}
                {create.error && <Problem error={create.error} />}
              </>
            )}
          </section>
          <section className="panel pad stack">
            <h2>Recovery code</h2>
            {code ? (
              <OneTime label="recovery code" value={code} done={() => setCode("")} />
            ) : (
              <>
                <span>
                  A new code replaces any previous code. Store it somewhere safe to recover your
                  account without a password.
                </span>
                {replacing ? (
                  <form
                    method="post"
                    onSubmit={(e) => {
                      const confirm = password(e);
                      if (!busy)
                        replace.send(confirm, (result) => {
                          setCode(result.code);
                          setReplacing(false);
                        });
                    }}
                  >
                    <Confirmation
                      pending={replace.pending}
                      action="Replace recovery code"
                      cancel={() => {
                        setReplacing(false);
                        replace.clearError();
                      }}
                    />
                    {replace.error && (
                      <Problem error={replace.error}>
                        {replace.error.uncertain &&
                          "The previous code may be invalid. Replace it again to get a usable code."}
                      </Problem>
                    )}
                  </form>
                ) : (
                  <button
                    disabled={busy}
                    onClick={() => {
                      setReplacing(true);
                      setTarget(undefined);
                    }}
                  >
                    New recovery code
                  </button>
                )}
              </>
            )}
          </section>
        </div>
        <section className="panel stack pad">
          <div className="row">
            <h2>{packages ? "Active package tokens" : "Active tokens"}</h2>
            <nav className="row push" aria-label={packages ? "Package token pages" : "Token pages"}>
              {before ? (
                <Link to={pageLink("/account", tokenParams, null, field)}>Newest</Link>
              ) : (
                <button
                  disabled={pending}
                  onClick={() => {
                    setTarget(undefined);
                    refreshTokens();
                    setScope(minimum);
                  }}
                >
                  Newest
                </button>
              )}
              {list.data?.next && (
                <Link
                  className="button"
                  to={pageLink("/account", tokenParams, list.data.next, field)}
                >
                  Older
                </Link>
              )}
            </nav>
          </div>
          {revoked && (
            <span role="status">
              {packages ? "Package token" : "Token"} #{revoked} revoked.
            </span>
          )}
          {list.error ? (
            <Problem error={list.error} retry={refreshTokens}>
              {packages &&
                list.error.status === 404 &&
                "Package tokens are unavailable on this server. Repository tokens are managed separately."}
            </Problem>
          ) : !list.data ? (
            <Loading>Loading tokens</Loading>
          ) : !list.data.items.length ? (
            <span>{before ? "No older tokens." : "No active tokens."}</span>
          ) : (
            list.data.items.map((item) => {
              const repo = memberships.find((r) => r.id === item.repo_id);
              return (
                <article className="record stack" key={item.id}>
                  <div className="row">
                    <strong>
                      #{item.id} · {item.scope}
                    </strong>
                    <span>
                      {item.repo_id === null
                        ? "All repositories"
                        : repo
                          ? repo.owner + "/" + repo.name
                          : "Repository #" + item.repo_id}
                    </span>
                    {target !== item.id && (
                      <button
                        className="push"
                        aria-label={
                          (packages ? "Revoke package token #" : "Revoke token #") + item.id
                        }
                        disabled={busy}
                        onClick={() => {
                          setTarget(item.id);
                          setRevoked(undefined);
                          setReplacing(false);
                          revoke.clearError();
                        }}
                      >
                        Revoke
                      </button>
                    )}
                  </div>
                  {item.issuance_id && (
                    <div>
                      {lost && item.issuance_id === issuer && (
                        <strong className="old">Matching issuance · </strong>
                      )}
                      Issuance ID{" "}
                      <CopyValue
                        label={"issuance ID for token #" + item.id}
                        value={item.issuance_id}
                      />
                    </div>
                  )}
                  {target === item.id && (
                    <form
                      method="post"
                      className="stack"
                      onSubmit={(e) => {
                        const confirm = password(e);
                        if (!busy)
                          revoke.send(
                            confirm,
                            () => {
                              setRevoked(item.id);
                              setTarget(undefined);
                              refreshTokens();
                            },
                            undefined,
                            path + "/" + item.id + "/revoke",
                          );
                      }}
                    >
                      <span>Any client using token #{item.id} will lose access immediately.</span>
                      <Confirmation
                        action="Confirm revocation"
                        pending={revoke.pending}
                        cancel={() => {
                          setTarget(undefined);
                          revoke.clearError();
                        }}
                      />
                      {revoke.error && (
                        <Problem error={revoke.error}>
                          {revoke.error.uncertain &&
                            "Refresh the active list to check whether this token remains."}
                        </Problem>
                      )}
                    </form>
                  )}
                </article>
              );
            })
          )}
        </section>
      </div>
    </>
  );
}
