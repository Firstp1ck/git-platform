import { useContext, useState } from "react";
import { Link } from "react-router";
import { Access, branches, tree, useRead, type Repo } from "./api";
import { manages, spaceAudit, writes, type ModeView, type Space, type Rule } from "./spaces";
import { usePreview } from "./space-decision";
import { Paths, lines } from "./space-settings";
import { Loading, Problem, Timestamp } from "./ui";

export function RuleSummary({ rule }: { rule: Rule }) {
  return (
    <span className="space-rule">
      <code>{rule.branch}</code> → public <code>{rule.base}</code> · {rule.paths.join(", ")} · edits
      {rule.additions && ", additions"}
      {rule.deletions && ", deletions"} by {rule.pushers.join(", ")}
    </span>
  );
}
export function SpaceAccess({
  repo,
  data,
  path,
  mode,
}: {
  repo: Repo;
  data: Space;
  path: string;
  mode: ModeView;
}) {
  const preview = usePreview();
  const { user } = useContext(Access);
  const manager = manages(data.role);
  const owner = data.role === "owner";
  const root = "/repos/" + repo.id;
  const people = Array.from(new Set(data.members.map((m) => m.user)));
  return (
    <div className="space-columns">
      <div className="stack">
        <section className="space-panel panel pad stack">
          <h2>Who has access</h2>
          <span>
            Everyone here can read all retained history, including deleted Git files, uploads and
            conversations.
          </span>
          {people.map((user) => {
            const seats = data.members.filter((m) => m.user === user);
            return (
              <div key={user} className="row space-record">
                <div>
                  <strong>{user}</strong>
                  {seats.map((seat, i) => (
                    <div className="subtle" key={i}>
                      {seat.role}
                      {seat.source !== "owner" && " · " + seat.source} {seat.team}
                    </div>
                  ))}
                </div>
                {manager &&
                  !seats.some((m) => m.role === "owner" || (!owner && m.role === "manager")) && (
                    <button
                      className="push"
                      aria-label={"Remove all access for " + user}
                      onClick={() => preview("remove", { user }, data.id)}
                    >
                      Remove all access
                    </button>
                  )}
              </div>
            );
          })}
          {manager && <Invite data={data} mode={mode} />}
          {mode.can_create && <Link to={root + "/spaces"}>Start a separate space</Link>}
        </section>
        {manager && <Audit path={path} />}
      </div>
      <div className="stack">
        <section className="space-panel panel pad stack">
          <h2>Automatic publication</h2>
          {!data.rules.length && <span>No rules. Private pushes stay in this space.</span>}
          {data.rules.map((rule) => (
            <article key={rule.id} className="space-record stack">
              <strong>
                {rule.active ? "Active" : "Paused"} · Rule #{rule.id}
              </strong>
              <RuleSummary rule={rule} />
              <span>Approved by {rule.publisher}</span>
              {rule.active && (manager || user === rule.publisher) && (
                <button onClick={() => preview("pause", { rule_id: String(rule.id) }, data.id)}>
                  Preview pause
                </button>
              )}
            </article>
          ))}
          <span>
            Pausing stops future exports. It cannot recall files already released.{" "}
            <Link to={path + "/code"}>Check push status</Link>
          </span>
        </section>
        {manager && <Publication data={data} path={path} root={root} />}
      </div>
    </div>
  );
}

function Invite({ data, mode }: { data: Space; mode: ModeView }) {
  const preview = usePreview();
  const [team, toggle] = useState(false);
  const [name, setName] = useState("");
  const [role, setRole] = useState("viewer");
  return (
    <form
      autoComplete="off"
      className="stack space-record"
      onSubmit={(e) => {
        e.preventDefault();
        preview("invite", { user: team ? "" : name, team: team ? name : "", role }, data.id);
      }}
    >
      <h2>Invite people</h2>
      <div className="pair">
        <label>
          Invite by
          <select
            value={team ? "team" : "account"}
            onChange={(e) => {
              toggle(e.target.value === "team");
              setName("");
              setRole("viewer");
            }}
          >
            <option value="account">Account</option>
            <option value="team">Team</option>
          </select>
        </label>
        <label>
          Space role
          <select
            value={role}
            onChange={(e) => {
              if (role === "manager" || e.target.value === "manager") setName("");
              setRole(e.target.value);
            }}
          >
            <option value="viewer">Viewer</option>
            <option value="reviewer">Reviewer</option>
            <option value="contributor">Contributor</option>
            {!team && data.role === "owner" && <option value="manager">Manager</option>}
          </select>
        </label>
      </div>
      {role === "manager" ? (
        mode.delegates.length ? (
          <label>
            Co-maintainer
            <select required value={name} onChange={(e) => setName(e.target.value)}>
              <option value="">Select a co-maintainer</option>
              {mode.delegates.map((u) => (
                <option key={u}>{u}</option>
              ))}
            </select>
          </label>
        ) : (
          <span>Delegate a writer in Settings → Access first.</span>
        )
      ) : (
        <label>
          {team ? "Team name" : "Username"}
          <input
            required
            spellCheck={false}
            autoCapitalize="none"
            value={name}
            onChange={(e) => setName(e.target.value)}
          />
        </label>
      )}
      {team && (
        <span>
          Review the current people. Team removals revoke that seat. New or returning members need
          another invitation.
        </span>
      )}
      <button className="primary" disabled={!name.trim()}>
        Preview invitation
      </button>
    </form>
  );
}

function Publication({ data, path, root }: { data: Space; path: string; root: string }) {
  const preview = usePreview();
  const { user, generation } = useContext(Access);
  const owner = data.role === "owner";
  const [publisher, setPublisher] = useState("");
  const [base, setBase] = useState("");
  const managers = Array.from(
    new Set(data.members.filter((m) => m.role === "manager").map((m) => m.user)),
  );
  const options = useRead(root + "/branches", branches, false, null, {
    related: true,
    version: generation,
  });
  const branchesAvailable = options.data?.items.map((b) => b.name) ?? [];
  const allowed = branchesAvailable.filter(
    (b) => owner || data.publishers.some((p) => p.user === user && p.base === b),
  );
  return (
    <>
      <section className="space-panel panel pad stack">
        <h2>Publishing rights</h2>
        <span>
          Only the owner and managers explicitly approved for a public branch can authorize rules.
        </span>
        {data.publishers.map((p) => (
          <div key={p.user + ":" + p.base} className="row space-record">
            {p.user} · {p.base}
            {owner && (
              <button
                className="push"
                onClick={() => preview("publisher", { ...p, enabled: false }, data.id)}
              >
                Revoke publishing
              </button>
            )}
          </div>
        ))}
        {options.error ? (
          <Problem error={options.error} retry={options.retry} />
        ) : !options.data ? (
          <Loading>Checking public branches</Loading>
        ) : !branchesAvailable.length ? (
          <span>Push a public branch before setting up publication.</span>
        ) : (
          owner &&
          managers.length > 0 && (
            <form
              className="stack"
              onSubmit={(e) => {
                e.preventDefault();
                preview("publisher", { user: publisher, base, enabled: true }, data.id);
              }}
            >
              <div className="pair">
                <label>
                  Manager
                  <select required value={publisher} onChange={(e) => setPublisher(e.target.value)}>
                    <option value="">Select manager</option>
                    {managers.map((u) => (
                      <option key={u}>{u}</option>
                    ))}
                  </select>
                </label>
                <label>
                  Public target
                  <select required value={base} onChange={(e) => setBase(e.target.value)}>
                    <option value="">Select branch</option>
                    {branchesAvailable.map((b) => (
                      <option key={b}>{b}</option>
                    ))}
                  </select>
                </label>
              </div>
              <button disabled={!managers.includes(publisher) || !branchesAvailable.includes(base)}>
                Preview publisher
              </button>
            </form>
          )
        )}
      </section>
      {!!allowed.length && <RuleForm path={path} data={data} targets={allowed} />}
    </>
  );
}

function RuleForm({ path, data, targets }: { path: string; data: Space; targets: string[] }) {
  const preview = usePreview();
  const { generation } = useContext(Access);
  const list = useRead(path + "/branches", branches, false, null, { version: generation });
  const [branch, setBranch] = useState("");
  const [base, setBase] = useState("");
  const [paths, setPaths] = useState("");
  const [pushers, setPushers] = useState<string[]>([]);
  const [additions, add] = useState(false);
  const [deletions, remove] = useState(false);
  const [folder, browse] = useState<string>();
  const exact = lines(paths);
  const people = Array.from(new Set(data.members.filter((m) => writes(m.role)).map((m) => m.user)));
  const source = list.data?.items.find((item) => item.name === branch);
  const files = useRead(
    source && folder !== undefined
      ? path + "/tree?" + new URLSearchParams({ ref: branch, path: folder })
      : null,
    tree,
  );
  return (
    <form
      autoComplete="off"
      className="space-panel panel pad stack"
      onSubmit={(e) => {
        e.preventDefault();
        preview("rule", { branch, base, paths: exact, pushers, additions, deletions }, data.id);
      }}
    >
      <h2>New publication rule</h2>
      {list.error ? (
        <Problem error={list.error} retry={list.retry} />
      ) : !list.data ? (
        <Loading>Checking private branches</Loading>
      ) : !list.data.items.length ? (
        <Link to={path + "/code"}>Push a private branch to get started</Link>
      ) : (
        <>
          <div className="pair">
            <label>
              Private branch
              <select
                required
                value={branch}
                onChange={(e) => {
                  setBranch(e.target.value);
                  browse(undefined);
                  setPaths("");
                }}
              >
                <option value="">Select branch</option>
                {list.data.items.map((b) => (
                  <option key={b.name}>{b.name}</option>
                ))}
              </select>
            </label>
            <label>
              Public base
              <select required value={base} onChange={(e) => setBase(e.target.value)}>
                <option value="">Select base</option>
                {targets.map((b) => (
                  <option key={b}>{b}</option>
                ))}
              </select>
            </label>
          </div>
          <Paths value={paths} set={setPaths} required />
          {source && (
            <button type="button" onClick={() => browse(folder === undefined ? "" : undefined)}>
              {folder === undefined ? "Browse private files" : "Close file picker"}
            </button>
          )}
          {folder !== undefined &&
            (files.error ? (
              <Problem error={files.error} retry={files.retry} />
            ) : !files.data ? (
              <Loading>Loading files</Loading>
            ) : files.data.oid !== source?.oid ? (
              <span role="alert">Branch changed. Refresh the space first.</span>
            ) : (
              <div className="stack notice">
                {folder && (
                  <button type="button" onClick={() => browse("")}>
                    Return to root
                  </button>
                )}
                {!files.data.items.length && <span>Empty folder.</span>}
                {files.data.items
                  .filter((f) => f.kind !== "unsupported")
                  .map((f) => {
                    const name = (folder ? folder + "/" : "") + f.name;
                    const value = name + (f.kind === "tree" ? "/" : "");
                    return (
                      <div className="row" key={value}>
                        {f.kind === "tree" ? (
                          <button type="button" onClick={() => browse(name)}>
                            {value}
                          </button>
                        ) : (
                          <code>{value}</code>
                        )}
                        <button
                          type="button"
                          className="push"
                          aria-label={"Include " + value}
                          disabled={exact.includes(value)}
                          onClick={() => setPaths([...exact, value].join("\n"))}
                        >
                          Include
                        </button>
                      </div>
                    );
                  })}
              </div>
            ))}
          <fieldset className="stack">
            <legend>Allowed pushers</legend>
            {people.map((p) => (
              <label key={p} className="row check">
                <input
                  type="checkbox"
                  checked={pushers.includes(p)}
                  onChange={(e) =>
                    setPushers(e.target.checked ? [...pushers, p] : pushers.filter((u) => u !== p))
                  }
                />
                {p}
              </label>
            ))}
          </fieldset>
          <label className="row check">
            <input type="checkbox" checked={additions} onChange={(e) => add(e.target.checked)} />
            Allow new files
          </label>
          <label className="row check">
            <input type="checkbox" checked={deletions} onChange={(e) => remove(e.target.checked)} />
            Allow deletions
          </label>
          <span>
            Start with matching bytes and modes. Only named writers can push to this source. A
            future edit shares the entire selected file in a public pull request, even before merge.
            Public jobs and integrations may run.
          </span>
          <button
            disabled={
              !source ||
              !targets.includes(base) ||
              !exact.length ||
              paths.includes("*") ||
              !pushers.length
            }
          >
            Preview publication rule
          </button>
        </>
      )}
    </form>
  );
}

function Audit({ path }: { path: string }) {
  const [show, set] = useState(false);
  const { generation } = useContext(Access);
  const list = useRead(show ? path + "/audit" : null, spaceAudit, false, null, {
    version: generation,
  });
  return (
    <section className="space-panel panel pad stack">
      <div className="row">
        <h2>Private audit log</h2>
        <button className="push" onClick={() => (show ? list.retry() : set(true))}>
          {show ? "Refresh audit" : "Show audit"}
        </button>
      </div>
      {show &&
        (list.error ? (
          <Problem error={list.error} retry={list.retry} />
        ) : !list.data ? (
          <Loading>Loading audit</Loading>
        ) : !list.data.items.length ? (
          <span>No events yet.</span>
        ) : (
          list.data.items.map((entry, i) => (
            <article key={i} className="space-record">
              <strong>
                {entry.actor ?? "Operator"} · {entry.action}
              </strong>
              <div>{entry.detail}</div>
              <Timestamp date={entry.created_at} />
            </article>
          ))
        ))}
    </section>
  );
}
