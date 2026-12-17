import { type ReactNode, useCallback, useContext, useEffect, useRef, useState } from "react";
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
  LockKeyhole,
  MessagesSquare,
  Tag,
  Package,
  Rocket,
  Play,
  Workflow,
  CircleDot,
  CodeXml,
  GitPullRequest,
  Search,
  RefreshCw,
  Settings as Gear,
} from "lucide-react";
import { Access, ack, type Repo, type Failure, positiveId, repo, useRead, useWrite } from "./api";
import { Loading, Missing, Privacy, Problem, More, Person, WriteProblem } from "./ui";
import { role } from "./repo-list";
import { Stargazers } from "./people";
import { Switcher } from "./switcher";
import { Social } from "./social";
import { Projects, Board } from "./projects";
import { Settings } from "./settings";
import { ModePicker } from "./space-settings";
import { modeView, type Mode } from "./spaces";
import { receipt } from "./distribution";
import { SpaceRoutes } from "./space-routes";
import { Code } from "./code";
import { NewPull, Pulls } from "./pulls";
import { Issues, IssuePage, NewIssue } from "./issues";
import { SearchPage, useSearchHistory } from "./search";
import { Tags } from "./tags";
import { Publications, Publication } from "./publications";
import { Publish } from "./publish";
import { Runs, RunPage } from "./runs";
import { ActionsList, ActionPolicyPage } from "./actions";
import { ActionVariables } from "./actions-variables";
import { ActionEnvironments } from "./actions-environments";
import { ActionSecrets } from "./actions-secrets";
import { ActionDeployments } from "./actions-deployments";
import { ActionCaches } from "./actions-caches";
import { ActionPromotePage } from "./actions-promote";
import { ActionLogPage } from "./actions-logs";
import { ActionRunPage, ActionRunsList, ActionRunsUnavailable } from "./actions-runs";
import { ActionDispatchPage, DispatchUnavailable } from "./actions-dispatch";
import { ActionRequirementsPage, RequirementsUnavailable } from "./actions-requirements";
import { Contributions, ContributionPage } from "./contributions";
import { Discussions, DiscussionPage, NewDiscussion } from "./discussions";
import { Review } from "./review";
import "./spaces.css";

export function NewRepo({ user }: { user: string }) {
  const legacy = useWrite("/repos", repo);
  const explicit = useWrite("/repositories", receipt, true);
  const [mode, setMode] = useState<Mode>("private");
  const create = mode === "private" ? legacy : explicit;
  const attempt = create.attempt;
  const navigate = useNavigate();
  const done = ({ id }: { id: number }) => navigate("/repos/" + id, { replace: true });
  const [name, setName] = useState("");
  return (
    <section className="form-page">
      <Link to="/">Repositories</Link>
      <h1>New repository</h1>
      <form
        className="stack panel pad"
        onSubmit={(event) => {
          event.preventDefault();
          if (mode === "private") legacy.send({ name }, done);
          else explicit.send(attempt?.payload ?? { name, mode }, done);
        }}
      >
        <div className="row">
          Owner <strong>{user}</strong>
        </div>
        <label>
          Repository name
          <input
            required
            autoCapitalize="none"
            spellCheck={false}
            readOnly={create.locked}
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
        <fieldset disabled={create.locked}>
          <ModePicker
            mode={mode}
            set={(value) => {
              create.clearError();
              setMode(value);
            }}
          />
        </fieldset>
        {mode === "hybrid" && (
          <span>
            Direct public pushes start blocked. Set the public scope in Settings → Access.
          </span>
        )}
        {attempt ? (
          <WriteProblem {...create} />
        ) : (
          create.error && (
            <Problem error={create.error}>
              {create.error.uncertain && <>Check your repositories or try the same name again.</>}
            </Problem>
          )
        )}
        <div className="actions">
          <Link to="/">Cancel</Link>
          <button disabled={create.pending} className="primary">
            {create.pending
              ? "Creating…"
              : attempt
                ? "Retry original creation"
                : "Create repository"}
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
  const { data: current, error, retry, refreshing, generation } = useRead(root, repo, true);
  const access = useContext(Access);
  // Keep only the recovery hint when a role change clears the workspace and fork draft.
  const [forkDenied, setForkDenied] = useState(false);
  const { pathname, key } = useLocation();
  const [checkedPath, setCheckedPath] = useState(pathname);
  useEffect(() => {
    if (checkedPath !== pathname) {
      setCheckedPath(pathname);
      retry();
    }
  }, [checkedPath, pathname, retry]);

  const [automationDenied, denyAutomation] = useState(false);
  const deniedRead = useRef(false);
  const [restoreRequested, requestRestore] = useState(false);
  useEffect(() => {
    if (restoreRequested && !refreshing) {
      if (!error) {
        denyAutomation(false);
        deniedRead.current = false;
      }
      requestRestore(false);
    }
  }, [restoreRequested, refreshing, error]);
  const fail = useCallback(
    (problem: Failure) => {
      if (
        problem.code === "forbidden" ||
        (problem.status === 403 &&
          problem.code !== "csrf_failed" &&
          problem.code !== "advice_disabled" &&
          problem.code !== "automation_declined")
      ) {
        denyAutomation(true);
        // A refused mutation may leave the caller with member read access.
        requestRestore(problem.write);
        // A permission refresh can itself repeat a denied read.
        if (problem.write || !deniedRead.current) retry();
        deniedRead.current = true;
      }
      if (problem.write && problem.code === "community_closed") retry();
      access.fail(problem);
    },
    [access.fail, retry],
  );
  if (!current)
    return error ? <Problem error={error} retry={retry} /> : <Loading>Loading repository</Loading>;
  const checking = checkedPath !== pathname || refreshing || !!error;
  return (
    <Access.Provider
      value={{
        ...access,
        fail,
        checkPermissions: retry,
        generation,
        automationDenied,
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
      <Workspace
        key={String(current.can_collaborate)}
        root={root}
        restore={() => requestRestore(true)}
        current={current}
        switcher={
          // A recent-list retry checks account access independently. Refreshing
          // workspace permissions here would close the search on every retry.
          access.user &&
          !checking && (
            <Access.Provider value={access}>
              <Switcher key={key} current={current.id} />
            </Access.Provider>
          )
        }
        social={
          <Social current={current} root={root} denied={forkDenied} setDenied={setForkDenied} />
        }
      />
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

const destinations = [
  ["discussions", "Discussions", MessagesSquare],
  ["tags", "Tags", Tag],
  ["releases", "Releases", Rocket],
  ["packages", "Packages", Package],
] as const;

function Workspace({
  root,
  current,
  switcher,
  social,
  restore,
}: {
  restore: () => void;
  root: string;
  current: Repo;
  switcher: ReactNode;
  social: ReactNode;
}) {
  const { checking, checkPermissions, user, automationDenied, generation } = useContext(Access);
  const mode = useRead(root + "/mode", modeView, true, null, {
    version: generation,
    related: true,
  });
  const hybrid = mode.data?.mode === "hybrid" && !mode.error;
  const member = !!user && current.role !== "visitor";
  const privateAccess = member && !automationDenied;
  const unavailable = (
    <p role="alert">
      Only repository members can view runs. {automationDenied && "Refresh access to try again."}
    </p>
  );
  const actionsUnavailable = (
    <p role="alert">
      Only repository members can view Actions policies.{" "}
      {automationDenied && "Refresh access to try again."}
    </p>
  );
  const contributionAccess = privateAccess ? undefined : (
    <p role="alert">
      Only repository members can view declared contributions. Refresh access to try again.
    </p>
  );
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
  const section = pathname.split("/")[3]?.toLowerCase();
  const [query] = useSearchParams();
  const branch = query.get("ref");
  const suffix = branch ? "?" + new URLSearchParams({ ref: branch }) : "";
  return (
    <>
      <nav aria-label="Repository" className="trail row">
        <Link to={user ? "/" : "/explore"}>{user ? "Repositories" : "Explore"}</Link>
        <span>/</span>
        <Person user={data.owner} />
        <span>/</span>
        <Link to={root}>{data.name}</Link>
        {hybrid ? (
          <span className="subtle row">
            <LockKeyhole />
            Hybrid
          </span>
        ) : (
          <Privacy visibility={data.visibility} />
        )}
        <span className="subtle">{checking ? "Access unconfirmed" : role(data)}</span>
        <button
          className="icon"
          disabled={checking}
          aria-label="Refresh access"
          title="Refresh access"
          onClick={() => {
            restore();
            checkPermissions?.();
          }}
        >
          <RefreshCw />
        </button>
        {switcher}
        {user && current.can_request_access && <RequestAccess root={root} />}
      </nav>
      {section !== "spaces" && social}
      {section !== "spaces" && (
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
          {hybrid && user && (
            <Link to={root + "/spaces"}>
              <LockKeyhole />
              Spaces
            </Link>
          )}
          <More
            label="More"
            active={
              section === "runs" && member
                ? "Runs"
                : section === "actions" && member
                  ? "Actions"
                  : (destinations.find(([slug]) => section === slug)?.[1] ??
                    (pathname.startsWith(root + "/projects")
                      ? "Projects"
                      : pathname === root + "/search"
                        ? "Search"
                        : pathname === root + "/settings"
                          ? "Settings"
                          : undefined))
            }
          >
            <Link
              to={root + "/search" + suffix}
              aria-current={pathname === root + "/search" ? "page" : undefined}
            >
              <Search />
              Search
            </Link>
            <Link
              to={root + "/projects"}
              aria-current={pathname.startsWith(root + "/projects") ? "page" : undefined}
            >
              Projects
            </Link>
            {privateAccess && (
              <Link to={root + "/runs"} aria-current={section === "runs" ? "page" : undefined}>
                <Play />
                Runs
              </Link>
            )}
            {privateAccess && (
              <Link
                to={root + "/actions"}
                aria-current={section === "actions" ? "page" : undefined}
              >
                <Workflow />
                Actions
              </Link>
            )}
            {destinations.map(([slug, label, Icon]) => (
              <Link
                key={slug}
                to={root + "/" + slug}
                aria-current={section === slug ? "page" : undefined}
              >
                <Icon />
                {label}
              </Link>
            ))}
            {data.can_administer && (
              <Link
                to={root + "/settings"}
                aria-current={pathname === root + "/settings" ? "page" : undefined}
              >
                <Gear />
                Settings
              </Link>
            )}
          </More>
        </nav>
      )}
      {user &&
        hybrid &&
        (!section ||
          section === "pulls" ||
          section === "issues" ||
          section === "releases" ||
          section === "packages") && (
          <div className="row space-choice">
            <strong>Public project</strong>
            {!section &&
              current.can_push &&
              (!mode.data?.acknowledged ||
                !mode.data.branches.length ||
                !mode.data.paths.length) && (
                <Link to={root + "/spaces"}>Review public push scope</Link>
              )}
            <Link className="push row" to={root + "/spaces"}>
              <LockKeyhole />{" "}
              {section === "pulls"
                ? "Start a private pull request"
                : section
                  ? "Upload privately"
                  : "Work on a private branch"}
            </Link>
          </div>
        )}
      <Routes>
        <Route
          path="spaces/*"
          element={<SpaceRoutes key={pathname} repo={current} mode={mode} />}
        />
        <Route
          path="stargazers"
          element={
            user && current.role !== "visitor" ? (
              <Stargazers root={root} />
            ) : (
              <p role="alert">Only members can see stargazers.</p>
            )
          }
        />
        <Route path="projects" element={<Projects root={root} writer={current.can_push} />} />
        <Route path="projects/:project" element={<Board root={root} writer={current.can_push} />} />
        <Route
          index
          element={
            <Code key={current.visibility + "/" + current.role} repo={data} hybrid={hybrid} />
          }
        />
        <Route
          path="search"
          element={<SearchPage root={root} history={history} canPush={data.can_push} />}
        />
        <Route
          path="issues"
          element={<Issues root={root} canCreate={data.can_collaborate} member={privateAccess} />}
        />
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
        <Route path="discussions" element={<Discussions root={root} />} />
        <Route path="discussions/new" element={<NewDiscussion root={root} />} />
        <Route path="discussions/:number" element={<DiscussionPage root={root} />} />
        <Route path="issues/:number" element={<IssuePage repo={current} />} />
        <Route
          path="contributions"
          element={contributionAccess ?? <Contributions key={current.role} repo={current} />}
        />
        <Route
          path="contributions/:proposal"
          element={contributionAccess ?? <ContributionPage repo={current} />}
        />
        <Route path="runs" element={privateAccess ? <Runs repo={current} /> : unavailable} />
        <Route
          path="runs/:runId"
          element={privateAccess ? <RunPage repo={current} /> : unavailable}
        />
        <Route
          path="actions"
          element={privateAccess ? <ActionsList repo={current} /> : actionsUnavailable}
        />
        <Route
          path="actions/secrets"
          element={<ActionSecrets repo={current} allowed={privateAccess} />}
        />
        <Route
          path="actions/environments"
          element={<ActionEnvironments repo={current} allowed={privateAccess} />}
        />
        <Route
          path="actions/variables"
          element={<ActionVariables repo={current} allowed={privateAccess} />}
        />
        <Route
          path="actions/deployments/:deploymentId?"
          element={<ActionDeployments repo={current} allowed={privateAccess} />}
        />
        <Route
          path="actions/caches"
          element={<ActionCaches repo={current} allowed={privateAccess} />}
        />
        <Route
          path="actions/requirements"
          element={
            privateAccess ? (
              <ActionRequirementsPage repo={current} />
            ) : (
              <RequirementsUnavailable signedIn={!!user} denied={automationDenied} />
            )
          }
        />
        <Route
          path="actions/runs"
          element={
            privateAccess ? (
              <ActionRunsList repo={current} />
            ) : (
              <ActionRunsUnavailable signedIn={!!user} denied={automationDenied} />
            )
          }
        />
        <Route
          path="actions/runs/:runId"
          element={
            privateAccess ? (
              <ActionRunPage repo={current} />
            ) : (
              <ActionRunsUnavailable signedIn={!!user} denied={automationDenied} />
            )
          }
        />
        <Route
          path="actions/runs/:runId/artifacts/:artifactId/promote"
          element={
            privateAccess ? (
              <ActionPromotePage repo={current} />
            ) : (
              <ActionRunsUnavailable signedIn={!!user} denied={automationDenied} />
            )
          }
        />
        <Route
          path="actions/runs/:runId/jobs/:jobId/logs"
          element={
            privateAccess ? (
              <ActionLogPage repo={current} />
            ) : (
              <ActionRunsUnavailable signedIn={!!user} denied={automationDenied} />
            )
          }
        />
        <Route
          path="actions/:policyId"
          element={privateAccess ? <ActionPolicyPage repo={current} /> : actionsUnavailable}
        />
        <Route
          path="actions/:policyId/dispatch"
          element={
            privateAccess ? (
              <ActionDispatchPage repo={current} />
            ) : (
              <DispatchUnavailable signedIn={!!user} denied={automationDenied} />
            )
          }
        />
        <Route path="tags" element={<Tags id={current.id} />} />
        {(["releases", "packages"] as const).map((kind) => (
          <Route key={kind} path={kind}>
            <Route index element={<Publications key={kind} repo={current} kind={kind} />} />
            <Route path="new" element={<Publish key={kind} repo={current} kind={kind} />} />
            <Route path=":item" element={<Publication key={kind} repo={current} kind={kind} />} />
          </Route>
        ))}
        <Route path="pulls" element={<Pulls repo={data} member={privateAccess} />} />
        <Route path="pulls/new" element={<NewPull repo={current} />} />
        <Route path="pulls/:number" element={<Review repo={current} />} />
        <Route
          path="settings"
          element={
            user && current.role !== "visitor" && current.can_administer ? (
              <div hidden={checking}>
                <Settings repo={current} mode={mode} />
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
