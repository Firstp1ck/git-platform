import { useContext, useState } from "react";
import { Link } from "react-router";
import { File, Folder } from "lucide-react";
import { Access, ack, blob, branches, tree, useRead, useWrite, type Repo } from "./api";
import { spaceRemote, spaceStatus, spaceToken, writes, type Space } from "./spaces";
import { usePreview, useSpaceDraft } from "./space-decision";
import { CopyValue, Loading, OneTime, Problem, Timestamp, WriteProblem } from "./ui";

type Props = { path: string; data: Space; repo: Repo; refresh: () => void };
export function SpaceCode(props: Props) {
  const { path, repo, data } = props;
  const remote = spaceRemote(location.origin, repo.id, data);
  const { user, generation } = useContext(Access);
  const list = useRead(path + "/branches", branches, false, null, { version: generation });
  const [branch, setBranch] = useState("");
  const selected = branch || list.data?.items[0]?.name;
  const tip = list.data?.items.find((b) => b.name === selected);
  return (
    <div className="space-columns">
      <div className="stack">
        <section className="space-panel panel pad stack">
          <h2>Private branches</h2>
          {list.error ? (
            <Problem error={list.error} retry={list.retry} />
          ) : !list.data ? (
            <Loading>Checking branches</Loading>
          ) : !list.data.items.length ? (
            <span>
              No private branches.{" "}
              {writes(data.role) && "Push your first commit from a fresh private clone."}
            </span>
          ) : (
            <>
              <label>
                Branch
                <select value={selected} onChange={(e) => setBranch(e.target.value)}>
                  {!tip && (
                    <option value={selected} disabled>
                      {selected} (unavailable)
                    </option>
                  )}
                  {list.data.items.map((item) => (
                    <option key={item.name}>{item.name}</option>
                  ))}
                </select>
              </label>
              {tip ? (
                <Browse
                  key={tip.name + ":" + tip.oid}
                  path={path}
                  branch={tip.name}
                  oid={tip.oid}
                />
              ) : (
                <span role="alert">Choose an available branch.</span>
              )}
            </>
          )}
          {writes(data.role) && <Link to={path + "/pulls/new"}>New private pull request</Link>}
        </section>
        <Status path={path} repo={repo} />
      </div>
      <div className="stack">
        <section className="space-panel panel pad stack">
          <h2>Private checkout</h2>
          {remote ? (
            <>
              <span>
                Use a fresh directory. Enter <strong>{user}</strong> and a dedicated space token
                when Git prompts. Keep the public remote out of this checkout.
              </span>
              <CopyValue
                label="private clone command"
                value={
                  "git clone -c credential.useHttpPath=true " +
                  remote +
                  " private-" +
                  data.id.slice(0, 8)
                }
              />
              {writes(data.role) && (
                <details>
                  <summary>Push a private branch</summary>
                  <div className="stack">
                    <span>
                      In the new directory, choose an unused branch name. For an empty store, create
                      the first commit before pushing.
                    </span>
                    <CopyValue label="new branch command" value="git switch -c my-work" />
                    <CopyValue label="private push command" value="git push -u origin HEAD" />
                    <span>
                      After the first push use <code>git push</code>. Check automatic publication
                      rules first. Matching files can become public immediately.
                    </span>
                  </div>
                </details>
              )}
            </>
          ) : (
            <span role="alert">
              The private Git address could not be verified. Open the canonical HTTPS or loopback
              address before cloning or issuing a token.
            </span>
          )}
        </section>
        <Credentials key={data.version} {...props} verified={!!remote} />
      </div>
    </div>
  );
}

function Browse({ path, branch, oid }: { path: string; branch: string; oid: string }) {
  const [parts, set] = useState<string[]>([]);
  const [file, open] = useState("");
  const location = parts.concat(file ? [file] : []).join("/");
  const query = "?" + new URLSearchParams({ ref: branch, path: location });
  const folder = useRead(file ? null : path + "/tree" + query, tree);
  const content = useRead(file ? path + "/blob" + query : null, blob);
  const current = file ? content : folder;
  return (
    <>
      <div className="row subtle">
        Tip <CopyValue value={oid} label="private commit ID" short />
      </div>
      <nav className="row" aria-label="Private path">
        <button
          onClick={() => {
            set([]);
            open("");
          }}
        >
          Root
        </button>
        {parts.map((part, i) => (
          <button
            key={i}
            onClick={() => {
              set(parts.slice(0, i + 1));
              open("");
            }}
          >
            {part}
          </button>
        ))}
        {file && <bdi>{file}</bdi>}
      </nav>
      {current.error ? (
        <Problem error={current.error} retry={current.retry} />
      ) : !current.data ? (
        <Loading>Loading private code</Loading>
      ) : current.data.oid !== oid ? (
        <span role="alert">This branch moved. Refresh the space to browse the new tip.</span>
      ) : file ? (
        content.data?.kind === "text" ? (
          <pre className="space-code">{content.data.text}</pre>
        ) : (
          <span>Preview unavailable for this file. Use a private checkout.</span>
        )
      ) : folder.data?.items.length ? (
        <div>
          {folder.data.items.map((item) => (
            <button
              className="space-node"
              key={item.name}
              disabled={item.kind === "unsupported"}
              onClick={() => (item.kind === "tree" ? set([...parts, item.name]) : open(item.name))}
            >
              {item.kind === "tree" ? <Folder /> : <File />}
              <bdi>{item.name}</bdi>
              {item.kind === "unsupported" && " · Unsupported"}
            </button>
          ))}
        </div>
      ) : (
        <span>Empty folder.</span>
      )}
    </>
  );
}

function Credentials({ data, path, refresh, verified }: Props & { verified: boolean }) {
  const preview = usePreview();
  const [scope, setScope] = useState("read");
  const [issuer, setIssuer] = useState(() => crypto.randomUUID?.());
  const [secret, setSecret] = useState("");
  const [lost, setLost] = useState(false);
  const [target, choose] = useState<number>();
  const issue = useWrite(path + "/tokens", spaceToken);
  const revoke = useWrite("", ack, true);
  const busy = issue.pending || revoke.locked;
  useSpaceDraft(busy || !!secret || lost);
  function reset() {
    setLost(false);
    setSecret("");
    setIssuer(crypto.randomUUID?.());
    issue.clearError();
    setScope("read");
  }
  function uncertain() {
    setLost(true);
    refresh();
  }
  function withdraw(id: number) {
    revoke.send(
      revoke.attempt?.payload ?? { version: String(data.version) },
      () => {
        if (data.tokens.some((t) => t.id === id && t.issuance_id === issuer)) reset();
        choose(undefined);
        refresh();
      },
      undefined,
      path + "/tokens/" + id + "/revoke",
    );
  }
  return (
    <section className="space-panel panel pad stack">
      <h2>Your Git tokens</h2>
      {secret ? (
        <OneTime value={secret} label="space token" done={reset} />
      ) : lost ? (
        <div className="notice stack" role="alert">
          <strong>Token creation is unconfirmed.</strong>
          <span>
            Refresh the space and revoke the matching issuance before creating another. Lost secrets
            cannot be retrieved.
          </span>
          <CopyValue label="issuance ID" value={issuer} />
          <button
            disabled={busy || data.tokens.some((t) => t.issuance_id === issuer)}
            onClick={reset}
          >
            Start a new issuance
          </button>
        </div>
      ) : (
        verified && (
          <form
            method="post"
            className="stack"
            onSubmit={(e) => {
              e.preventDefault();
              const field = e.currentTarget.elements.namedItem("password") as HTMLInputElement;
              const password = field.value;
              field.value = "";
              if (busy || target) return;
              issue.send(
                { password, scope, issuance_id: issuer, version: String(data.version) },
                (result) => {
                  if (
                    result.scope !== scope ||
                    result.issuance_id !== issuer ||
                    result.version !== data.version
                  )
                    return uncertain();
                  setSecret(result.token);
                  refresh();
                },
                (problem) => {
                  if (problem.uncertain || problem.code === "request_id_conflict") uncertain();
                },
              );
            }}
          >
            <label>
              Git access
              <select
                value={scope}
                disabled={busy || !!target}
                onChange={(e) => setScope(e.target.value)}
              >
                <option value="read">Read</option>
                {writes(data.role) && <option value="write">Read and write</option>}
              </select>
            </label>
            {scope === "write" && (
              <label className="row check">
                <input type="checkbox" required />I accept the readers and active publication rules
                shown for {data.name} · version {data.version}. Future matching pushes publish whole
                files automatically.
              </label>
            )}
            <label>
              Current password
              <input
                name="password"
                type="password"
                autoComplete="current-password"
                required
                disabled={busy || !!target}
              />
            </label>
            {issue.error && <Problem error={issue.error} />}
            <button className="primary" disabled={busy || !!target}>
              {issue.pending ? "Issuing…" : "Issue space token"}
            </button>
          </form>
        )
      )}
      {data.tokens.map((t) => (
        <div className="stack space-record" key={t.id}>
          <strong>
            Token #{t.id} · {t.scope}
            {lost && issuer === t.issuance_id && " · Matching issuance"}
          </strong>
          <span className="subtle">
            Issuance <CopyValue value={t.issuance_id} label={"issuance ID for token #" + t.id} />
          </span>
          {t.scope === "write" && t.version !== data.version && (
            <>
              <span>Fetch still works. Review changes before pushing again with this token.</span>
              <button
                disabled={busy || !!target || !!secret}
                onClick={() => preview("consent", { token_id: String(t.id) }, data.id)}
              >
                Review write consent for #{t.id}
              </button>
            </>
          )}
          {target === t.id ? (
            <>
              <span>Permanently revoke token #{t.id}?</span>
              <WriteProblem {...revoke} />
              <div className="row">
                <button disabled={busy} onClick={() => choose(undefined)}>
                  Cancel
                </button>
                <button className="danger" disabled={revoke.pending} onClick={() => withdraw(t.id)}>
                  {revoke.pending
                    ? "Revoking…"
                    : revoke.attempt
                      ? "Retry revocation"
                      : "Confirm revocation"}
                </button>
              </div>
            </>
          ) : (
            <button
              disabled={busy || !!target || !!secret}
              aria-label={"Revoke token #" + t.id}
              onClick={() => {
                revoke.clearError();
                choose(t.id);
              }}
            >
              Revoke
            </button>
          )}
        </div>
      ))}
    </section>
  );
}

function Status({ path, repo }: { path: string; repo: Repo }) {
  const { generation } = useContext(Access);
  const [visible, set] = useState(false);
  const list = useRead(visible ? path + "/status" : null, spaceStatus, false, null, {
    version: generation,
  });
  return (
    <section className="space-panel panel pad stack">
      <div className="row">
        <h2>Push status</h2>
        <button className="push" onClick={() => (visible ? list.retry() : set(true))}>
          {visible ? "Refresh status" : "Show status"}
        </button>
      </div>
      <span>Last 50 accepted private updates. Publication can finish separately.</span>
      {visible &&
        (list.error ? (
          <Problem error={list.error} retry={list.retry} />
        ) : !list.data ? (
          <Loading>Checking publication</Loading>
        ) : !list.data.items.length ? (
          <span>No accepted pushes.</span>
        ) : (
          list.data.items.map((item) => (
            <article className="space-record stack" key={item.sequence}>
              <strong>
                #{item.sequence} · {item.branch} · {item.state}
              </strong>
              <Timestamp date={item.created_at} />
              <span>{item.detail}</span>
              {["authorized", "installed", "recovery_required"].includes(item.state) && (
                <strong className="problem">
                  Files may already be public. Check with the operator before retrying.
                </strong>
              )}
              {item.state === "held" && (
                <span>
                  Private work can continue.{" "}
                  <Link to={path + "/access"}>Review a new matching baseline</Link> to resume.
                </span>
              )}
              <div>
                Private commit <CopyValue label="private commit" value={item.oid} short />
              </div>
              {item.public_oid && (
                <div>
                  Public commit <CopyValue label="public commit" value={item.public_oid} short />
                </div>
              )}
              {item.state === "published" && item.pull && (
                <Link to={"/repos/" + repo.id + "/pulls/" + item.pull}>
                  Public pull request #{item.pull}
                </Link>
              )}
            </article>
          ))
        ))}
    </section>
  );
}
