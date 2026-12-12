import { useState } from "react";
import {
  Link,
  Route,
  Routes,
  useLocation,
  useNavigate,
  useParams,
  useSearchParams,
} from "react-router";
import { ArrowRight, BookMarked, CodeXml, GitPullRequest, Plus } from "lucide-react";
import { repo, repos, useRead, useWrite } from "./api";
import { Loading, Missing, Privacy, Problem } from "./ui";
import { Code } from "./code";
import { NewPull, Pulls } from "./pulls";
import { Review } from "./review";

export function Repositories() {
  const { data, error, retry } = useRead("/repos", repos);
  return (
    <>
      <div className="heading">
        <h1>Repositories</h1>
        <Link className="button primary" to="/new">
          <Plus />
          New repository
        </Link>
      </div>
      <section className="panel">
        {error ? (
          <Problem error={error} retry={retry} />
        ) : !data ? (
          <Loading>Loading repositories</Loading>
        ) : !data.items.length ? (
          <div className="empty">
            <BookMarked />
            <h2>No repositories yet</h2>
            <p>Create a private repository or ask your operator for access.</p>
          </div>
        ) : (
          data.items.map((item) => (
            <Link key={item.id} className="entry row" to={"/repos/" + item.id}>
              <BookMarked />
              <span>
                {item.owner} / <strong>{item.name}</strong>
              </span>
              <span className="push subtle">{item.role}</span>
              <Privacy />
              <ArrowRight />
            </Link>
          ))
        )}
      </section>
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
  if (!id || !/^[1-9]\d*$/.test(id)) return <Missing />;
  return <RepoRoutes key={id} root={"/repos/" + id} />;
}
function RepoRoutes({ root }: { root: string }) {
  const { data, error, retry } = useRead(root, repo);
  const { pathname } = useLocation();
  const [query] = useSearchParams();
  const branch = query.get("ref");
  const suffix = branch ? "?" + new URLSearchParams({ ref: branch }) : "";
  const code = pathname === root;
  return error ? (
    <Problem error={error} retry={retry} />
  ) : !data ? (
    <Loading>Loading repository</Loading>
  ) : (
    <>
      <nav aria-label="Repository" className="trail row">
        <Link to="/">Repositories</Link>
        <span>/</span>
        {data.owner}
        <span>/</span>
        <Link to={root}>{data.name}</Link>
        <Privacy />
      </nav>
      <nav className="tabs" aria-label="Workspace">
        <Link to={root + suffix} aria-current={code ? "page" : undefined}>
          <CodeXml />
          Code
        </Link>
        <Link to={root + "/pulls" + suffix} aria-current={!code ? "page" : undefined}>
          <GitPullRequest />
          Pull requests
        </Link>
      </nav>
      <Routes>
        <Route index element={<Code repo={data} />} />
        <Route path="pulls" element={<Pulls repo={data} />} />
        <Route path="pulls/new" element={<NewPull repo={data} />} />
        <Route path="pulls/:number" element={<Review repo={data} />} />
        <Route path="*" element={<Missing />} />
      </Routes>
    </>
  );
}
