import { useContext, useState } from "react";
import { Link, Navigate, Route, Routes, useLocation, useParams } from "react-router";
import { LockKeyhole, ArrowRight, Users, Globe, RefreshCw } from "lucide-react";
import { Access, branches, type Repo, useRead } from "./api";
import { signIn } from "./routes";
import { space, spaces, type ModeView } from "./spaces";
import { DecisionPanel, PrivateBoundary, usePreview } from "./space-decision";
import { PublicScope, type ModeRead } from "./space-settings";
import { Loading, Missing, Problem } from "./ui";
import { SpaceFiles } from "./space-files";
import { SpaceCode } from "./space-code";
import { SpaceAccess, RuleSummary } from "./space-access";
import { SpacePulls, NewSpacePull, PrivateReview } from "./space-pulls";

export function SpaceRoutes({ repo, mode }: { repo: Repo; mode: ModeRead }) {
  const location = useLocation();
  const { user } = useContext(Access);
  if (!user) return <Navigate to={signIn({ ...location, search: "" })} replace />;
  if (mode.error && (!mode.error.uncertain || !mode.data))
    return (
      <Problem error={mode.error} retry={mode.retry}>
        Spaces are unavailable on this host or project.
      </Problem>
    );
  if (!mode.data) return <Loading>Checking Hybrid access</Loading>;
  if (mode.data.mode !== "hybrid")
    return (
      <p className="notice" role="alert">
        Private spaces require Hybrid mode.{" "}
        <Link to={"/repos/" + repo.id}>Return to the project</Link>
      </p>
    );
  return (
    <>
      {mode.error && <Problem error={mode.error} retry={mode.retry} />}
      <PrivateBoundary checking={mode.refreshing || !!mode.error}>
        <Routes>
          <Route
            index
            element={
              <DecisionPanel repo={repo} version={mode.data.version}>
                <SpaceList repo={repo} mode={mode.data} />
              </DecisionPanel>
            }
          />
          <Route path=":spaceId/*" element={<Detail repo={repo} mode={mode.data} />} />
          <Route path="*" element={<Missing />} />
        </Routes>
      </PrivateBoundary>
    </>
  );
}

function SpaceList({ repo, mode }: { repo: Repo; mode: ModeView }) {
  const root = "/repos/" + repo.id;
  const { generation } = useContext(Access);
  const list = useRead(root + "/spaces", spaces, false, null, { version: generation });
  const preview = usePreview();
  return (
    <div className="stack">
      <div className="row">
        <h1>
          <LockKeyhole /> Private spaces
        </h1>
        <button onClick={list.retry} className="push">
          <RefreshCw /> Refresh spaces
        </button>
      </div>
      <div className="space-columns">
        <div className="stack">
          <section className="space-panel panel pad stack">
            <h2>Your spaces</h2>
            {list.error ? (
              <Problem error={list.error} retry={list.retry} />
            ) : !list.data ? (
              <Loading>Checking access</Loading>
            ) : !list.data.items.length ? (
              <p>
                You have no spaces here yet.{" "}
                {mode.can_create
                  ? "Create one for the people who should share the same work."
                  : "Ask an owner or manager to invite you."}
              </p>
            ) : (
              list.data.items.map((item) =>
                item.sealed ? (
                  <div key={item.id} className="stack space-record">
                    <strong>{item.name} · Sealed</strong>
                    <span>
                      Restore only for the owner. Previous access, tokens and rules stay inactive.
                    </span>
                    {repo.role === "owner" && (
                      <button onClick={() => preview("restore", {}, item.id)}>
                        Preview restore
                      </button>
                    )}
                  </div>
                ) : (
                  <Link className="row space-record" key={item.id} to={root + "/spaces/" + item.id}>
                    <LockKeyhole />
                    <strong>{item.name}</strong>
                    <span className="subtle push">{item.role}</span>
                    <ArrowRight />
                  </Link>
                ),
              )
            )}
          </section>
          {(repo.role === "writer" || repo.role === "owner") && <PublicScope mode={mode} />}
          {repo.can_administer && (
            <Link to={root + "/settings?tab=access"}>Manage public scope and co-maintainers</Link>
          )}
        </div>
        {mode.can_create && <NewSpace root={root} />}
      </div>
    </div>
  );
}

function NewSpace({ root }: { root: string }) {
  const preview = usePreview();
  const [name, setName] = useState("");
  const [base, setBase] = useState("");
  const options = useRead(root + "/branches", branches, false, null, { related: true });
  return (
    <form
      autoComplete="off"
      className="space-panel panel pad stack"
      onSubmit={(e) => {
        e.preventDefault();
        preview("create", { name, base });
      }}
    >
      <h2>New private space</h2>
      <span>
        Use an empty space for a one-off upload, or start with a public branch for code and reviews.
        Invite people after creation.
      </span>
      <label>
        Space name
        <input required maxLength={80} value={name} onChange={(e) => setName(e.target.value)} />
      </label>
      <label>
        Start from
        <select value={base} onChange={(e) => setBase(e.target.value)}>
          <option value="">Empty space</option>
          {options.data?.items.map((b) => (
            <option key={b.name} value={b.name}>
              Public branch · {b.name}
            </option>
          ))}
        </select>
      </label>
      {options.error && (
        <Problem error={options.error} retry={options.retry}>
          You can still start empty.
        </Problem>
      )}
      {base && (
        <span>Copies the reviewed tip and its ancestors into a separate private store.</span>
      )}
      <button className="primary" disabled={!name.trim()}>
        Preview space
      </button>
    </form>
  );
}

const tabs = [
  ["", "Files"],
  ["/code", "Code"],
  ["/pulls", "Pull requests"],
  ["/access", "Who has access"],
] as const;
function Detail({ repo, mode }: { repo: Repo; mode: ModeView }) {
  const { spaceId = "" } = useParams();
  const { generation } = useContext(Access);
  const { pathname } = useLocation();
  const root = "/repos/" + repo.id + "/spaces";
  const path = root + "/" + spaceId;
  const valid = /^[a-f0-9]{32}$/.test(spaceId);
  const detail = useRead(valid ? path : null, space, true, null, { version: generation });
  const data = detail.data;
  if (!valid) return <Missing />;
  if (!data)
    return detail.error ? (
      <Problem error={detail.error} retry={detail.retry} />
    ) : (
      <Loading>Checking space access</Loading>
    );
  if (data.id !== spaceId) return <p role="alert">This private view is unavailable.</p>;
  const rules = data.rules.filter((rule) => rule.active);
  return (
    <>
      {detail.error && <Problem error={detail.error} retry={detail.retry} />}
      <div hidden={detail.refreshing || !!detail.error} key={data.id + data.role}>
        <section className="space-banner">
          <div className="row">
            <Link to={root}>Spaces</Link> /
            <h1 className="row">
              <LockKeyhole />
              {data.name}
            </h1>
            <strong className="space-role">Private · {data.role}</strong>
            <button
              className="push"
              aria-label="Refresh space"
              title="Refresh space"
              onClick={detail.retry}
            >
              <RefreshCw />
              <span>Refresh space</span>
            </button>
          </div>
          <div className="space-audience">
            <span>
              <Users /> {Array.from(new Set(data.members.map((m) => m.user))).join(", ")}
            </span>
            <span>
              <Globe />
              <span>
                {rules.length
                  ? rules.map((rule) => <RuleSummary key={rule.id} rule={rule} />)
                  : "No automatic publication"}
              </span>
            </span>
          </div>
        </section>
        <nav className="tabs space-tabs" aria-label="Private space">
          {tabs.map(([suffix, label]) => (
            <Link
              key={suffix}
              to={path + suffix}
              aria-current={
                pathname === path + suffix ||
                (suffix === "/pulls" && pathname.startsWith(path + "/pulls/"))
                  ? "page"
                  : undefined
              }
            >
              {label}
            </Link>
          ))}
        </nav>
        <DecisionPanel repo={repo} version={data.version}>
          <Routes>
            <Route
              index
              element={<SpaceFiles path={path} data={data} canCreate={mode.can_create} />}
            />
            <Route
              path="code"
              element={<SpaceCode path={path} repo={repo} data={data} refresh={detail.retry} />}
            />
            <Route path="pulls" element={<SpacePulls path={path} data={data} />} />
            <Route path="pulls/new" element={<NewSpacePull path={path} data={data} />} />
            <Route path="pulls/:number" element={<PrivateReview path={path} data={data} />} />
            <Route
              path="access"
              element={
                <SpaceAccess key={data.version} repo={repo} path={path} data={data} mode={mode} />
              }
            />
            <Route path="*" element={<Missing />} />
          </Routes>
        </DecisionPanel>
      </div>
    </>
  );
}
