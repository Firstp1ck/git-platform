import { useRef, useState } from "react";
import { Link } from "react-router";
import { visible } from "./automation";
import { intervals, mirrorURL, validSelection, type Mirror, type Mirrors } from "./mirrors";

type Fields = Record<string, string>;
type Scope = Pick<
  Mirror,
  "direction" | "url" | "policy" | "branches" | "tags" | "interval" | "on_push"
>;

export function ScopeSummary({ data, scope }: { data: Mirrors; scope: Scope }) {
  const local =
    data.repository + (data.mode === "hybrid" ? " (Hybrid public store)" : " (" + data.mode + ")");
  const push = scope.direction === "push";
  const interval = intervals[scope.interval as keyof typeof intervals];
  return (
    <div className="mirror-scope">
      <div>
        <strong>Source</strong>
        <code>{push ? local : scope.url}</code>
      </div>
      <div>
        <strong>Destination</strong>
        <code>{push ? scope.url : local}</code>
      </div>
      <div>
        <strong>Branches</strong>
        <code>
          {scope.branches.length ? scope.branches.map(visible).join(", ") : "All branches"}
        </code>
      </div>
      <div>
        <strong>{scope.policy === "exact" ? "Exact" : "Preserve existing"}</strong>
        <span>
          {scope.tags ? "All tags" : "No tags"} ·{" "}
          {scope.on_push && !scope.interval ? "On push" : interval}
          {scope.on_push && !!scope.interval && " and on push"}
        </span>
      </div>
    </div>
  );
}

export function History({ data, scope }: { data: Mirrors; scope: Scope }) {
  return (
    <div>
      Anyone with destination access can read the full history reachable from each selected tip.{" "}
      {scope.tags && "All tags include history outside selected branches. "}
      {scope.direction === "pull" &&
        data.mode === "public" &&
        "This makes incoming history public. "}
      {scope.direction === "push" &&
        data.mode === "private" &&
        "This shares private history with the remote. "}
      {data.mode === "hybrid" &&
        !scope.branches.length &&
        "All branches include published review branches before merge. "}
      {scope.policy === "exact"
        ? "Exact can rewrite or delete previously synced refs. Independent changes stop the batch."
        : "Preserve existing stops the whole batch on conflicts, rewrites or deletions."}
    </div>
  );
}

// Credentials live only in these inputs. Remount for a different URL, account or review.
export function Preview({
  custom,
  exact,
  submit,
  label,
  revision,
}: {
  custom: boolean;
  exact?: boolean;
  submit: (fields: Fields) => void;
  label: string;
  revision?: string;
}) {
  const [auth, setAuth] = useState(false);
  const [consent, confirm] = useState(false);
  const [dedicated, attest] = useState(false);
  const username = useRef<HTMLInputElement>(null);
  const token = useRef<HTMLInputElement>(null);
  const ready = consent && (!exact || dedicated);
  return (
    <form
      className="stack"
      method="post"
      autoComplete="off"
      onSubmit={(event) => {
        event.preventDefault();
        if (!ready) return;
        const fields = {
          username: username.current?.value ?? "",
          token: token.current?.value ?? "",
        };
        if (token.current) token.current.value = "";
        if (username.current) username.current.value = "";
        confirm(false);
        attest(false);
        submit(fields);
      }}
    >
      {revision && (
        <div className="subtle">
          Operator revision <code>{revision}</code>
        </div>
      )}
      {custom && (
        <>
          <label className="check">
            <input
              type="checkbox"
              checked={auth}
              onChange={(e) => {
                setAuth(e.target.checked);
                confirm(false);
              }}
            />
            Use a dedicated username and access token
          </label>
          {auth && (
            <>
              <div className="mirror-fields">
                <label>
                  Remote username
                  <input
                    ref={username}
                    required
                    pattern="[A-Za-z0-9_.+@\-]{1,128}"
                    maxLength={128}
                    autoComplete="off"
                    autoCapitalize="none"
                    spellCheck={false}
                    onChange={() => {
                      if (token.current) token.current.value = "";
                      confirm(false);
                    }}
                  />
                </label>
                <label>
                  Access token
                  <input
                    ref={token}
                    type="password"
                    autoComplete="new-password"
                    required
                    pattern="[!-~]{1,4096}"
                    maxLength={4096}
                    onChange={() => confirm(false)}
                  />
                </label>
              </div>
              <span className="hint">
                Use a dedicated token without spaces. The operator stores credentials in a private
                plaintext file.
              </span>
            </>
          )}
        </>
      )}
      {exact && (
        <label className="check">
          <input type="checkbox" checked={dedicated} onChange={(e) => attest(e.target.checked)} />I
          created a new, dedicated empty destination with no branches or tags.
        </label>
      )}
      <label className="check">
        <input type="checkbox" checked={consent} onChange={(e) => confirm(e.target.checked)} />
        Allow a read-only preview to contact this remote and send any configured credentials.
        Transfers need separate approval.
      </label>
      <button className="primary" disabled={!ready}>
        {label}
      </button>
    </form>
  );
}

export function NewMirror({
  full,
  data,
  epoch,
  create,
  cancel,
}: {
  data: Mirrors;
  epoch: string;
  full: boolean;
  create: (fields: Fields) => void;
  cancel: () => void;
}) {
  const [direction, setDirection] = useState<Mirror["direction"]>("push");
  const [connection, select] = useState("");
  const [url, setUrl] = useState("");
  const [rejected, reject] = useState(false);
  const [policy, setPolicy] = useState<Mirror["policy"]>("preserve");
  const [interval, schedule] = useState(0);
  const [onPush, trigger] = useState(false);
  const [all, setAll] = useState(true);
  const [names, setNames] = useState("");
  const [tags, setTags] = useState(false);
  const push = direction === "push";
  const pullAllowed = data.mode !== "hybrid" && !data.items.length;
  const remotes =
    data.configuration === "ready" ? data.remotes.filter((r) => r.direction === direction) : [];
  const custom = connection === "owner" && data.custom;
  const remote = remotes.find((r) => "operator:" + r.name === connection);
  const target = custom ? url : (remote?.url ?? "");
  const valid = mirrorURL(target, custom);
  const duplicate =
    valid &&
    data.items.some((item) => item.url.replace(/\.git$/, "") === target.replace(/\.git$/, ""));
  const branches = all ? [] : names.split(",").map((name) => name.trim());
  const scope = {
    direction,
    policy,
    url: target,
    branches,
    tags,
    interval,
    on_push: push && onPush,
  };
  const exact = policy === "exact";
  const ready = !full && valid && !duplicate && validSelection(branches) && (push || pullAllowed);
  return (
    <section className="panel pad stack">
      <div className="row">
        <h2>New mirror</h2>
        <button className="push" onClick={cancel}>
          Cancel
        </button>
      </div>
      <div className="mirror-fields">
        <label>
          Direction
          <select
            autoFocus
            value={direction}
            onChange={(e) => {
              setDirection(e.target.value === "push" ? "push" : "pull");
              select("");
              trigger(false);
            }}
          >
            <option value="push">Push to another server</option>
            <option value="pull" disabled={!pullAllowed}>
              Pull into this repository
            </option>
          </select>
        </label>
        <label>
          Connection
          <select
            value={remote || custom ? connection : ""}
            onChange={(e) => select(e.target.value)}
          >
            <option value="">Choose a connection</option>
            {remotes.map((r) => (
              <option key={r.name} value={"operator:" + r.name}>
                Operator · {r.name}
              </option>
            ))}
            {data.custom && <option value="owner">Enter HTTPS URL</option>}
          </select>
        </label>
      </div>
      {!remotes.length && !data.custom && (
        <span>No {direction} connections available. Ask the operator to configure a remote.</span>
      )}
      {!push && !pullAllowed && (
        <span role="alert">Pull is no longer available. Choose push or cancel.</span>
      )}
      {custom && (
        <>
          <label>
            HTTPS repository URL
            <input
              autoComplete="off"
              spellCheck={false}
              autoCapitalize="none"
              placeholder="https://git.example.org/org/repo.git"
              value={url}
              onChange={(e) => {
                const input = e.target.value;
                const unsafe = /[@?#]/.test(input);
                reject(unsafe);
                setUrl(unsafe ? "" : input);
              }}
            />
          </label>
          <span className="hint" role={rejected || (url && !valid) ? "alert" : undefined}>
            Use a trusted HTTPS host and repository path without credentials, ports, query strings
            or private space routes.
          </span>
        </>
      )}
      {duplicate && (
        <span role="alert">This URL already has a mirror. Check the existing link below.</span>
      )}
      <div className="mirror-fields">
        <label>
          Conflict policy
          <select
            value={policy}
            onChange={(e) => setPolicy(e.target.value === "exact" ? "exact" : "preserve")}
          >
            <option value="preserve">Preserve existing</option>
            <option value="exact">Exact · new empty destination</option>
          </select>
        </label>
        <label>
          Schedule
          <select value={interval} onChange={(e) => schedule(Number(e.target.value))}>
            {Object.entries(intervals).map(([key, value]) => (
              <option key={key} value={key}>
                {value}
              </option>
            ))}
          </select>
        </label>
      </div>
      {exact && (
        <div className="notice">
          {push ? (
            "Create a separate empty repository on the remote server."
          ) : (
            <>
              Use this repository only if it is new and empty. Otherwise,{" "}
              <Link to="/new">create a new repository</Link> and open Mirrors there.
            </>
          )}{" "}
          Leave out the README, license, branches and tags. Keep earlier copies intact.
        </div>
      )}
      <div className="mirror-fields">
        <label>
          Branches
          <select
            value={all ? "all" : "selected"}
            onChange={(e) => setAll(e.target.value === "all")}
          >
            <option value="all">All branches</option>
            <option value="selected">Selected branches</option>
          </select>
        </label>
        {!all && (
          <label>
            Branch names
            <input
              value={names}
              placeholder="main,release"
              autoCapitalize="none"
              spellCheck={false}
              onChange={(e) => setNames(e.target.value)}
            />
          </label>
        )}
      </div>
      {!all && (
        <span className="hint" role={names && !validSelection(branches) ? "alert" : undefined}>
          Enter up to 32 unique branch names separated by commas. No patterns or spaces in names.
        </span>
      )}
      <div className="row">
        <label className="check">
          <input type="checkbox" checked={tags} onChange={(e) => setTags(e.target.checked)} />
          Include all tags
        </label>
        {push && (
          <label className="check">
            <input type="checkbox" checked={onPush} onChange={(e) => trigger(e.target.checked)} />
            Sync on push
          </label>
        )}
      </div>
      {ready && (
        <div className="stack mirror-review">
          <ScopeSummary data={data} scope={scope} />
          <History data={data} scope={scope} />
          <Preview
            key={JSON.stringify([epoch, scope, connection, remote?.revision])}
            custom={custom}
            exact={exact}
            revision={remote?.revision}
            label="Queue preview"
            submit={(credentials) =>
              create({
                ...credentials,
                repository: data.repository,
                mode: data.mode,
                mode_version: String(data.mode_version),
                visibility_version: String(data.visibility_version),
                direction,
                remote: remote?.name ?? "",
                revision: remote?.revision ?? "",
                url: target,
                branches: all ? "*" : branches.join(","),
                tags: tags ? "yes" : "no",
                policy,
                interval: String(interval),
                on_push: scope.on_push ? "yes" : "no",
                confirm: exact ? "new" : "preview",
              })
            }
          />
        </div>
      )}
    </section>
  );
}
