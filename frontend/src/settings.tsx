import {
  createContext,
  type Dispatch,
  type SetStateAction,
  useContext,
  useEffect,
  useRef,
  useState,
} from "react";
import { Link, useSearchParams } from "react-router";
import {
  Access,
  ack,
  audit,
  grants,
  positiveId,
  type Grants,
  type Repo,
  useRead,
  useWrite,
} from "./api";
import { ModeSettings } from "./space-settings";
import { MirrorSettings } from "./mirror-settings";
import { PrivateBoundary, DecisionPanel } from "./space-decision";
import type { ModeRead } from "./space-settings";
import { CommunitySettings } from "./community-settings";
import { IntegrationSettings } from "./integration-settings";
import { AutomationSettings } from "./automation-settings";
import { MergePolicy } from "./merge-policy";
import { CopyValue, LeaveGuard, Loading, Problem, Timestamp, WriteProblem } from "./ui";

type Change = (
  path: string,
  fields: Record<string, string>,
  action: string,
  saved?: () => void,
) => void;
const DraftCount = createContext<Dispatch<SetStateAction<number>> | null>(null);
function useGuardEdit(active: boolean) {
  const count = useContext(DraftCount);
  useEffect(() => {
    if (!active || !count) return;
    count((n) => n + 1);
    return () => count((n) => n - 1);
  }, [active, count]);
}
const slug = "[a-z0-9][a-z0-9_\\-]{0,63}";

function Visibility({ repo, change }: { repo: Repo; change: Change }) {
  const target = repo.owner + "/" + repo.name;
  const next = repo.visibility === "private" ? "public" : "private";
  const [confirm, setConfirm] = useState("");
  useGuardEdit(!!confirm);
  return (
    <section className="panel pad stack">
      <h2>Visibility</h2>
      <span>
        <strong>{target}</strong> is {repo.visibility}. Changing to <strong>{next}</strong> affects
        everyone with the link.
      </span>
      <span>
        {next === "public"
          ? "Anyone will be able to clone all reachable branches and Git history, and read issues, reviews and comments. Releases, assets and packages will be public. Everyone can read existing visible discussions and fetch published fork revisions and their history, including earlier submissions."
          : "Only members will be able to read and clone this repository. All profile pins for it will be removed. Making it public again won’t restore them."}{" "}
        Discussion files stay member-only. Making a repository private cannot recall existing clones
        or downloaded copies. Independent forks also survive unpublishing.
      </span>
      <form
        className="stack"
        onSubmit={(e) => {
          e.preventDefault();
          if (confirm === target)
            change("/visibility", { visibility: next, confirm }, "Make " + target + " " + next);
        }}
      >
        <div>
          Type <CopyValue label="repository name" value={target} /> to confirm.
        </div>
        <label>
          Confirm repository name
          <input
            required
            value={confirm}
            spellCheck={false}
            autoCapitalize="none"
            autoComplete="off"
            onChange={(e) => setConfirm(e.target.value)}
          />
        </label>
        <button className={next === "public" ? "danger" : ""} disabled={confirm !== target}>
          Make {next}
        </button>
      </form>
    </section>
  );
}

function AddGrant({ team = false, change }: { team?: boolean; change: Change }) {
  const [name, setName] = useState("");
  const [role, setRole] = useState("reader");
  useGuardEdit(!!name || role !== "reader");
  return (
    <form
      className="row grant"
      onSubmit={(e) => {
        e.preventDefault();
        change(
          team ? "/teams" : "/access",
          team ? { name, role } : { user: name, role },
          "Set " + name + " to " + role,
          () => {
            setName("");
            setRole("reader");
          },
        );
      }}
    >
      <label>
        {team ? "Team name" : "Username"}
        <input
          required
          pattern={slug}
          autoCapitalize="none"
          spellCheck={false}
          value={name}
          onChange={(e) => setName(e.target.value)}
        />
      </label>
      <div>
        <label htmlFor={team ? "team-role" : "direct-role"}>
          {team ? "Team role" : "Direct role"}
        </label>
        <select
          id={team ? "team-role" : "direct-role"}
          value={role}
          onChange={(e) => setRole(e.target.value)}
        >
          <option value="reader">Reader</option>
          <option value="writer">Writer</option>
        </select>
      </div>
      <button>{team ? "Save team" : "Set access"}</button>
    </form>
  );
}

function Remove({ label, detail, remove }: { label: string; detail: string; remove: () => void }) {
  const [confirm, setConfirm] = useState(false);
  const focus = useRef<HTMLButtonElement>(null);
  const opened = useRef(false);
  useEffect(() => {
    if (confirm || opened.current) focus.current?.focus();
    opened.current = confirm;
  }, [confirm]);
  return confirm ? (
    <div
      className="row notice"
      onKeyDown={(e) => {
        if (e.key === "Escape") setConfirm(false);
      }}
    >
      <span>
        {label}? {detail}
      </span>
      <button ref={focus} onClick={() => setConfirm(false)}>
        Cancel
      </button>
      <button
        className="danger"
        onClick={() => {
          setConfirm(false);
          remove();
        }}
      >
        Confirm removal
      </button>
    </div>
  ) : (
    <button ref={focus} className="danger" aria-label={label} onClick={() => setConfirm(true)}>
      Remove
    </button>
  );
}

function Team({ team, change }: { team: Grants["teams"][number]; change: Change }) {
  const [user, setUser] = useState("");
  useGuardEdit(!!user);
  const { name, role, members } = team;
  const next = role === "reader" ? "writer" : "reader";
  return (
    <article className="record stack">
      <div className="row">
        <strong>
          {name} · {role}
        </strong>
        <button
          className="push"
          aria-label={"Make team " + name + " " + next}
          onClick={() => change("/teams", { name, role: next }, "Make team " + name + " " + next)}
        >
          Make {next}
        </button>
        <Remove
          label={"Remove team " + name}
          detail="Members will lose this team’s grant."
          remove={() => change("/teams", { name, role: "none" }, "Remove team " + name)}
        />
      </div>
      {members.map((member) => (
        <div key={member} className="row">
          <span>{member}</span>
          <div className="push">
            <Remove
              label={"Remove " + member + " from " + name}
              detail="Other grants still apply."
              remove={() =>
                change(
                  "/teams/members",
                  { name, user: member, action: "remove" },
                  "Remove " + member + " from " + name,
                )
              }
            />
          </div>
        </div>
      ))}
      {!members.length && <span className="subtle">No members yet.</span>}
      <form
        className="row grant"
        onSubmit={(e) => {
          e.preventDefault();
          change(
            "/teams/members",
            { name, user, action: "add" },
            "Add " + user + " to " + name,
            () => setUser(""),
          );
        }}
      >
        <label>
          Username for {name}
          <input
            required
            pattern={slug}
            value={user}
            autoCapitalize="none"
            spellCheck={false}
            onChange={(e) => setUser(e.target.value)}
          />
        </label>
        <button>Add member</button>
      </form>
    </article>
  );
}

function Direct({ data, change }: { data: Grants; change: Change }) {
  const inherited = new Map<string, string[]>();
  for (const team of data.teams) {
    for (const user of team.members) {
      const roles = inherited.get(user) ?? [];
      roles.push(team.name + " (" + team.role + ")");
      inherited.set(user, roles);
    }
  }
  return (
    <>
      <h2>Direct access</h2>
      <span>
        The strongest grant applies. Removing direct access leaves grants from teams in place. The
        owner always retains access.
      </span>
      <AddGrant change={change} />
      {!data.members.length && <span>No direct grants on this page.</span>}
      {data.members.map(({ user, role }) => {
        const next = role === "writer" ? "reader" : "writer";
        const teams = inherited.get(user);
        return (
          <div key={user} className="row record">
            <div>
              <strong>
                {user} · {role}
              </strong>
              {teams && <div className="subtle">Also via {teams.join(", ")}</div>}
            </div>
            <button
              className="push"
              aria-label={"Make " + user + " " + next}
              onClick={() => change("/access", { user, role: next }, "Make " + user + " " + next)}
            >
              Make {next}
            </button>
            <Remove
              label={"Remove direct access for " + user}
              detail={
                teams
                  ? "Team grants will remain."
                  : "This ends membership unless another grant applies."
              }
              remove={() =>
                change("/access", { user, role: "none" }, "Remove direct access for " + user)
              }
            />
          </div>
        );
      })}
    </>
  );
}

export function Settings({ repo, mode }: { repo: Repo; mode: ModeRead }) {
  const [query] = useSearchParams();
  const root = "/repos/" + repo.id;
  const path = root + "/settings";
  const access = query.get("tab") === "access";
  const community = query.get("tab") === "community";
  const integrations = query.get("tab") === "integrations";
  const mirrors = repo.role === "owner" && query.get("tab") === "mirrors";
  const automation = query.get("tab") === "automation";
  return (
    <>
      <nav aria-label="Repository settings" className="tabs">
        <Link
          to={path}
          aria-current={
            !access && !community && !automation && !integrations && !mirrors ? "page" : undefined
          }
        >
          General
        </Link>
        <Link to={path + "?tab=access"} aria-current={access ? "page" : undefined}>
          Access
        </Link>
        <Link to={path + "?tab=community"} aria-current={community ? "page" : undefined}>
          Community
        </Link>
        <Link to={path + "?tab=automation"} aria-current={automation ? "page" : undefined}>
          Automation
        </Link>
        <Link to={path + "?tab=integrations"} aria-current={integrations ? "page" : undefined}>
          Integrations
        </Link>
        {repo.role === "owner" && (
          <Link to={path + "?tab=mirrors"} aria-current={mirrors ? "page" : undefined}>
            Mirrors
          </Link>
        )}
      </nav>
      {access ? (
        mode.error ? (
          <Problem error={mode.error} retry={mode.retry}>
            {mode.error.status === 404 && (
              <>
                This host does not support mode previews.{" "}
                <Link to={path}>Manage visibility in General</Link>
              </>
            )}
          </Problem>
        ) : mode.data ? (
          <PrivateBoundary checking={mode.refreshing}>
            <DecisionPanel version={mode.data.version} repo={repo}>
              <ModeSettings key={mode.data.version} repo={repo} mode={mode.data} />
            </DecisionPanel>
          </PrivateBoundary>
        ) : (
          <Loading>Checking repository mode</Loading>
        )
      ) : community ? (
        <CommunitySettings root={root} />
      ) : integrations ? (
        <IntegrationSettings root={root} />
      ) : mirrors ? (
        <MirrorSettings root={root} />
      ) : automation ? (
        <AutomationSettings root={root} />
      ) : (
        <General repo={repo} root={root} path={path} mode={mode} />
      )}
    </>
  );
}
function General({
  repo,
  root,
  path,
  mode,
}: {
  repo: Repo;
  root: string;
  path: string;
  mode: ModeRead;
}) {
  const [query] = useSearchParams();
  const after = query.get("after");
  const cursor = query.get("before");
  const before = cursor && positiveId.test(cursor) ? cursor : null;
  const access = useRead(
    root + "/access" + (after ? "?" + new URLSearchParams({ after }) : ""),
    grants,
    true,
  );
  const events = useRead(root + "/audit" + (before ? "?before=" + before : ""), audit, true);
  const update = useWrite("", ack, true);
  const [drafts, count] = useState(0);
  const onSaved = useRef<(() => void) | undefined>(undefined);
  const [policyDirty, setPolicyDirty] = useState(false);
  const [action, setAction] = useState("");
  const [saved, setSaved] = useState(false);
  const { checking } = useContext(Access);
  const feedback = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!checking && (update.error || saved)) feedback.current?.focus();
  }, [update.error, saved, checking]);
  function send(target: string, fields: Record<string, string>) {
    setSaved(false);
    update.send(
      fields,
      () => {
        onSaved.current?.();
        setSaved(true);
        access.retry();
        events.retry();
      },
      (problem) => {
        if (problem.code === "not_found") access.retry();
      },
      target,
    );
  }
  const change: Change = (suffix, fields, action, saved) => {
    onSaved.current = saved;
    setAction(action);
    send(root + suffix, fields);
  };
  function page(key: string, value: string | null) {
    const params = new URLSearchParams(query);
    if (value) params.set(key, value);
    else params.delete(key);
    return path + (params.size ? "?" + params : "");
  }
  const { data } = access;
  const attempt = update.attempt;
  return (
    <>
      <div className="heading">
        <h1>Repository settings</h1>
        <button
          disabled={update.locked}
          onClick={() => {
            access.retry();
            events.retry();
          }}
        >
          Refresh settings
        </button>
      </div>
      <LeaveGuard
        active={update.locked || policyDirty || drafts > 0}
        message="Leaving discards unsaved edits and request IDs. Any change in progress may still finish."
      />
      <div ref={feedback} tabIndex={-1}>
        <WriteProblem {...update} />
        {attempt && (
          <button disabled={update.pending} onClick={() => send(attempt.path, attempt.payload)}>
            Retry {action}
          </button>
        )}
        {update.pending && <Loading>{action}</Loading>}
        {saved && (
          <p className="notice" role="status">
            Change confirmed. Check current settings below.
          </p>
        )}
      </div>
      <DraftCount.Provider value={count}>
        <fieldset className="security" disabled={update.locked}>
          <div className="stack">
            <Rename key={repo.name} repo={repo} change={change} />
            <MergePolicy
              root={root}
              version={access.generation}
              refreshAudit={events.retry}
              dirty={setPolicyDirty}
            />
            {mode.error?.status === 404 ? (
              <Visibility key={repo.visibility} repo={repo} change={change} />
            ) : (
              <section className="panel pad stack">
                <h2>Visibility</h2>
                <Link to={path + "?tab=access"}>Manage repository mode in Access</Link>
                {mode.data?.mode === "hybrid" && (
                  <span>
                    Removing a project grant may leave independent private access. Check{" "}
                    <Link to={root + "/spaces"}>your spaces</Link> before removing a member.
                  </span>
                )}
              </section>
            )}
            <section className="panel pad stack">
              <h2>Audit log</h2>
              {events.error && <Problem error={events.error} retry={events.retry} />}
              {events.refreshing && <Loading>Updating audit log</Loading>}
              {!events.data && !events.error && <Loading>Loading audit log</Loading>}
              {events.data && !events.data.items.length && <span>No events on this page.</span>}
              {events.data?.items.map((event) => (
                <article key={event.id} className="record">
                  <div className="row subtle">
                    {event.actor ?? "Operator"} · <Timestamp date={event.created_at} />
                  </div>
                  <div className="event">
                    <strong>{event.action}</strong> · {event.subject}
                  </div>
                </article>
              ))}
              <nav className="row" aria-label="Audit pages">
                {before && <Link to={page("before", null)}>Newest</Link>}
                {events.data?.next && (
                  <Link className="button push" to={page("before", String(events.data.next))}>
                    Older
                  </Link>
                )}
              </nav>
            </section>
          </div>
          <div className="stack">
            {access.error && <Problem error={access.error} retry={access.retry} />}
            {access.refreshing && <Loading>Updating access</Loading>}
            {!data && !access.error && <Loading>Loading access</Loading>}
            {data && (
              <fieldset className="stack" disabled={!!access.error || access.refreshing}>
                <section className="panel pad stack">
                  <h2>Access requests</h2>
                  {!data.requests.length && <span>No pending requests.</span>}
                  {data.requests.map(({ user, created_at }) => (
                    <div className="row record" key={user}>
                      <div>
                        <strong>{user}</strong> · Reader <br />
                        <Timestamp date={created_at} />
                      </div>
                      <div className="row push">
                        <button
                          aria-label={"Approve " + user}
                          onClick={() =>
                            change(
                              "/requests/decision",
                              { user, decision: "approve" },
                              "Approve " + user,
                            )
                          }
                        >
                          Approve
                        </button>
                        <button
                          aria-label={"Deny " + user}
                          onClick={() =>
                            change("/requests/decision", { user, decision: "deny" }, "Deny " + user)
                          }
                        >
                          Deny
                        </button>
                      </div>
                    </div>
                  ))}
                </section>
                <section className="panel pad stack">
                  <Direct data={data} change={change} />
                  <nav className="row" aria-label="Direct access pages">
                    {after && <Link to={page("after", null)}>First page</Link>}
                    {data.next && (
                      <Link className="button push" to={page("after", data.next)}>
                        Next page
                      </Link>
                    )}
                  </nav>
                </section>
                <section className="panel pad stack">
                  <h2>Teams</h2>
                  <span>
                    Each team grants its role to all members in this repository. Use an existing
                    name to update a team.
                  </span>
                  <AddGrant team change={change} />
                  {!data.teams.length && <span>No teams yet.</span>}
                  {data.teams.map((team) => (
                    <Team key={team.name} team={team} change={change} />
                  ))}
                </section>
              </fieldset>
            )}
          </div>
        </fieldset>
      </DraftCount.Provider>
    </>
  );
}

function Rename({ repo, change }: { repo: Repo; change: Change }) {
  const [name, setName] = useState(repo.name);
  useGuardEdit(name !== repo.name);
  const [confirm, setConfirm] = useState(false);
  const trigger = useRef<HTMLButtonElement>(null);
  const cancel = useRef<HTMLButtonElement>(null);
  const opened = useRef(false);
  useEffect(() => {
    if (confirm) cancel.current?.focus();
    else if (opened.current) trigger.current?.focus();
    opened.current = confirm;
  }, [confirm]);
  return (
    <form
      className="panel pad stack"
      onKeyDown={(e) => {
        if (e.key === "Escape") setConfirm(false);
      }}
      onSubmit={(e) => {
        e.preventDefault();
        if (!confirm) return setConfirm(true);
        setConfirm(false);
        change("/rename", { name }, "Rename " + repo.name + " to " + name);
      }}
    >
      <h2>Rename repository</h2>
      <label>
        New repository name
        <input
          required
          pattern={slug}
          autoCapitalize="none"
          spellCheck={false}
          value={name}
          readOnly={confirm}
          onChange={(e) => setName(e.target.value)}
        />
      </label>
      <span className="hint">
        Use 1–64 lowercase letters, digits, underscores or hyphens. Start with a letter or digit.
      </span>
      {confirm ? (
        <div className="notice stack">
          <strong>
            Rename {repo.owner}/{repo.name} to {repo.owner}/{name}?
          </strong>
          Old remotes keep working. The old name is permanently reserved. Even the owner cannot
          rename back to it.
          <div className="row">
            <button type="button" ref={cancel} onClick={() => setConfirm(false)}>
              Cancel
            </button>
            <button className="danger">Confirm rename</button>
          </div>
        </div>
      ) : (
        <button ref={trigger} disabled={name === repo.name}>
          Rename
        </button>
      )}
    </form>
  );
}
