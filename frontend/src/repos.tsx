import { useCallback, useContext, useState } from "react";
import {
  Link,
  Route,
  Routes,
  useLocation,
  useNavigate,
  useParams,
  useSearchParams,
} from "react-router";
import {
  ArrowRight,
  BookMarked,
  CircleDot,
  CodeXml,
  GitPullRequest,
  Plus,
  Search,
  RefreshCw,
  Settings as Gear,
} from "lucide-react";
import {
  Access,
  ack,
  explore,
  type Repo,
  type Failure,
  positiveId,
  repo,
  repos,
  useRead,
  useWrite,
} from "./api";
import { Loading, Missing, Privacy, Problem, Pages, WriteProblem } from "./ui";
import { Settings } from "./settings";
import { Code } from "./code";
import { NewPull, Pulls } from "./pulls";
import { Issues, IssuePage, NewIssue } from "./issues";
import { SearchPage, useSearchHistory } from "./search";
import { Review } from "./review";

function role(repo: Repo) {
  return repo.role === "reader" && !repo.can_collaborate ? "reader · read only" : repo.role;
}
export function Repositories({ discover = false }: { discover?: boolean }) {
  const [query] = useSearchParams();
  const cursor = query.get("before");
  const before = cursor && positiveId.test(cursor) ? cursor : null;
  const list = useRead(discover ? null : "/repos", repos);
  const publicList = useRead(
    discover ? "/explore" + (before ? "?before=" + before : "") : null,
    explore,
  );
  const { data, error, retry } = discover ? publicList : list;
  return (
    <>
      <div className="heading">
        <h1>{discover ? "Explore" : "Repositories"}</h1>
        {!discover && (
          <Link className="button primary" to="/new">
            <Plus />
            New repository
          </Link>
        )}
      </div>
      <section className="panel">
        {error ? (
          <Problem error={error} retry={retry} />
        ) : !data ? (
          <Loading>Loading repositories</Loading>
        ) : !data.items.length ? (
          <div className="empty">
            <BookMarked />
            <h2>
              {discover
                ? before
                  ? "No older public repositories"
                  : "No public repositories yet"
                : "No repositories yet"}
            </h2>
            {!discover && <p>Create a private repository or ask an owner for access.</p>}
          </div>
        ) : (
          data.items.map((item) => (
            <Link key={item.id} className="entry row" to={"/repos/" + item.id}>
              <BookMarked />
              <span>
                {item.owner} / <strong>{item.name}</strong>
              </span>
              <span className="push subtle">{role(item)}</span>
              <Privacy visibility={item.visibility} />
              <ArrowRight />
            </Link>
          ))
        )}
      </section>
      {discover && (
        <Pages path="/explore" before={before} next={publicList.data?.next} label="Explore pages" />
      )}
    </>
  );
}

export function NewRepo({ user }: { user: string }) {
  const create = useWrite("/repos", repo);
  const navigate = useNavigate();
  const [name, setName] = useState("");
  return (
    <section className="form-page">
      <Link to="/">Repositories</Link>
      <h1>New repository</h1>
      <form
        className="stack panel pad"
        onSubmit={(event) => {
          event.preventDefault();
          create.send({ name }, (data) => navigate("/repos/" + data.id, { replace: true }));
        }}
      >
        <div className="row">
          Owner <strong>{user}</strong>
          <span className="push">
            <Privacy />
          </span>
        </div>
        <label>
          Repository name
          <input
            required
            autoCapitalize="none"
            spellCheck={false}
            readOnly={create.pending}
            aria-describedby="rules"
            pattern="[a-z0-9][a-z0-9_\-]{0,63}"
            value={name}
            onChange={(e) => {
              setName(e.target.value);
              create.clearError();
            }}
          />
        </label>
        <p className="hint" id="rules">
          Use 1–64 lowercase letters, digits, underscores or hyphens. Start with a letter or digit.
        </p>
        {create.error && (
          <Problem error={create.error}>
            {create.error.uncertain && <>Check your repositories or try the same name again.</>}
          </Problem>
        )}
        <div className="actions">
          <Link to="/">Cancel</Link>
          <button disabled={create.pending} className="primary">
            {create.pending ? "Creating…" : "Create repository"}
          </button>
        </div>
      </form>
    </section>
  );
}

export function Repository() {
  const { id } = useParams();
  if (!id || !positiveId.test(id)) return <Missing />;
  return <RepoRoutes key={id} root={"/repos/" + id} />;
}
function RepoRoutes({ root }: { root: string }) {
  const { data: current, error, retry, refreshing } = useRead(root, repo, true);
  const access = useContext(Access);

  const fail = useCallback(
    (problem: Failure) => {
      if (problem.code === "forbidden") retry();
      access.fail(problem);
    },
    [access.fail, retry],
  );
  if (!current)
    return error ? <Problem error={error} retry={retry} /> : <Loading>Loading repository</Loading>;
  const checking = refreshing || !!error;
  return (
    <Access.Provider
      value={{
        ...access,
        fail,
        checkPermissions: retry,
        checking,
      }}
    >
      {error && (
        <Problem error={error} retry={retry}>
          Could not refresh permissions.
        </Problem>
      )}
      {refreshing && <Loading>Checking permissions</Loading>}
      {/* Keep authorized drafts through a temporary refresh failure. A confirmed
          loss remounts the whole workspace, including hidden review tabs and excerpts. */}
      <Workspace key={String(current.can_collaborate)} root={root} current={current} />
    </Access.Provider>
  );
}

function RequestAccess({ root }: { root: string }) {
  const write = useWrite(root + "/requests", ack, true);
  const [sent, setSent] = useState(false);
  const { checking, checkPermissions } = useContext(Access);
  return (
    <div className="row push" hidden={checking}>
      {sent && <span role="status">Reader access requested. An owner must approve it.</span>}
      <button
        disabled={write.pending}
        onClick={() => {
          setSent(false);
          write.send(write.attempt?.payload ?? {}, () => {
            setSent(true);
            checkPermissions?.();
          });
        }}
      >
        {write.pending
          ? "Requesting…"
          : write.attempt
            ? "Retry request"
            : sent
              ? "Request again"
              : "Request access"}
      </button>
      <WriteProblem {...write} />
    </div>
  );
}

function Workspace({ root, current }: { root: string; current: Repo }) {
  const { checking, checkPermissions, user } = useContext(Access);
  const history = useSearchHistory(current.role + "/" + current.visibility);
  const data = checking
    ? {
        ...current,
        can_push: false,
        can_collaborate: false,
        can_administer: false,
        can_request_access: false,
      }
    : current;
  const { pathname } = useLocation();
  const [query] = useSearchParams();
  const branch = query.get("ref");
  const suffix = branch ? "?" + new URLSearchParams({ ref: branch }) : "";
  return (
    <>
      <nav aria-label="Repository" className="trail row">
        <Link to={user ? "/" : "/explore"}>{user ? "Repositories" : "Explore"}</Link>
        <span>/</span>
        {data.owner}
        <span>/</span>
        <Link to={root}>{data.name}</Link>
        <Privacy visibility={data.visibility} />
        <span className="subtle">{checking ? "Access unconfirmed" : role(data)}</span>
        <button
          className="icon"
          disabled={checking}
          aria-label="Refresh access"
          title="Refresh access"
          onClick={checkPermissions}
        >
          <RefreshCw />
        </button>
        {user && current.can_request_access && <RequestAccess root={root} />}
      </nav>
      <nav className="tabs" aria-label="Workspace">
        <Link to={root + suffix} aria-current={pathname === root ? "page" : undefined}>
          <CodeXml />
          Code
        </Link>
        <Link
          to={root + "/issues"}
          aria-current={pathname.startsWith(root + "/issues") ? "page" : undefined}
        >
          <CircleDot />
          Issues
        </Link>
        <Link
          to={root + "/pulls" + suffix}
          aria-current={pathname.startsWith(root + "/pulls") ? "page" : undefined}
        >
          <GitPullRequest />
          Pull requests
        </Link>
        <Link
          to={root + "/search" + suffix}
          aria-current={pathname === root + "/search" ? "page" : undefined}
        >
          <Search />
          Search
        </Link>
        {data.can_administer && (
          <Link
            to={root + "/settings"}
            aria-current={pathname === root + "/settings" ? "page" : undefined}
          >
            <Gear />
            Settings
          </Link>
        )}
      </nav>
      <Routes>
        <Route index element={<Code repo={data} />} />
        <Route
          path="search"
          element={<SearchPage root={root} history={history} canPush={data.can_push} />}
        />
        <Route path="issues" element={<Issues root={root} canCreate={data.can_collaborate} />} />
        <Route
          path="issues/new"
          element={
            current.can_collaborate ? (
              <div hidden={checking}>
                <NewIssue root={root} />
              </div>
            ) : (
              <p className="notice">
                Repository membership is required to open an issue.{" "}
                <Link to={root + "/issues"}>Back to issues</Link>
              </p>
            )
          }
        />
        <Route path="issues/:number" element={<IssuePage repo={data} />} />
        <Route path="pulls" element={<Pulls repo={data} />} />
        <Route path="pulls/new" element={<NewPull repo={current} />} />
        <Route path="pulls/:number" element={<Review repo={data} />} />
        <Route
          path="settings"
          element={
            current.can_administer ? (
              <div hidden={checking}>
                <Settings repo={current} />
              </div>
            ) : (
              <p role="alert">Only the owner can manage this repository.</p>
            )
          }
        />
        <Route path="*" element={<Missing />} />
      </Routes>
    </>
  );
}
