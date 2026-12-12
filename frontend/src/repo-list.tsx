import { useState } from "react";
import { Link, useNavigate, useSearchParams } from "react-router";
import { ArrowRight, BookMarked, Plus, Search } from "lucide-react";
import { explore, type Repo, repos, useRead } from "./api";
import { cursor, pageLink } from "./routes";
import { Loading, Pages, Privacy, Problem } from "./ui";

export function role(repo: Repo) {
  return repo.role === "reader" && !repo.can_collaborate ? "reader · read only" : repo.role;
}

export function RepoList({
  items,
  empty,
  create,
}: {
  items?: Repo[];
  empty: string;
  create?: boolean;
}) {
  return (
    <section className="panel">
      {!items ? (
        <Loading>Loading repositories</Loading>
      ) : !items.length ? (
        <div className="empty">
          <BookMarked />
          <h2>{empty}</h2>
          {create && <p>Create a private repository or ask an owner for access.</p>}
        </div>
      ) : (
        items.map((item) => (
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
  );
}

function Filter({ q, kind }: { q: string; kind: string }) {
  const navigate = useNavigate();
  const [error, setError] = useState(false);
  const [name, setName] = useState(q);
  const [type, setType] = useState(kind);
  return (
    <form
      autoComplete="off"
      className="panel toolbar row filters"
      role="search"
      onSubmit={(e) => {
        e.preventDefault();
        if (name && (!name.trim() || !/^[ -~]{1,129}$/.test(name))) return setError(true);
        const next = new URLSearchParams();
        if (name) next.set("q", name);
        if (type !== "all") next.set("kind", type);
        navigate(pageLink("/explore", next, null));
      }}
    >
      <label>
        Owner or repository name
        <input
          type="search"
          name="q"
          value={name}
          onChange={(e) => {
            setError(false);
            setName(e.target.value);
          }}
          aria-invalid={error}
        />
      </label>
      <label>
        Kind
        <select name="kind" value={type} onChange={(e) => setType(e.target.value)}>
          <option value="all">All repositories</option>
          <option value="original">Originals</option>
          <option value="fork">Forks</option>
        </select>
      </label>
      <button className="primary">Filter</button>
      <Link to="/explore">Clear filters</Link>
      {error && (
        <span role="alert">Use up to 129 printable ASCII characters, including a non-space.</span>
      )}
    </form>
  );
}

export function Repositories({
  view = "Repositories",
}: {
  view?: "Repositories" | "Explore" | "Starred";
}) {
  const [params] = useSearchParams();
  const discover = view === "Explore";
  const mine = view === "Repositories";
  const q = discover ? (params.get("q") ?? "") : "";
  const kind = discover ? (params.get("kind") ?? "all") : "all";
  const filters = new URLSearchParams();
  if (q) filters.set("q", q);
  if (kind !== "all") filters.set("kind", kind);
  const first = pageLink(discover ? "/explore" : "/starred", filters, null);
  const before = cursor(params);
  const list = useRead(mine ? "/repos" : null, repos);
  const paged = useRead(
    mine ? null : pageLink(discover ? "/explore" : "/starred", filters, before),
    explore,
  );
  const { data, error, retry } = mine ? list : paged;
  const empty = mine
    ? "No repositories yet"
    : before
      ? "No older " + (discover ? "public" : "starred") + " repositories"
      : !discover
        ? "No starred repositories yet"
        : filters.size
          ? "No matching repositories"
          : "No public repositories yet";
  return (
    <>
      <div className="heading">
        <h1>{view}</h1>
        {mine ? (
          <Link className="button primary" to="/new">
            <Plus />
            New repository
          </Link>
        ) : (
          <Link className="button" to="/search/code">
            <Search />
            Search code
          </Link>
        )}
      </div>
      {discover && <Filter key={params.toString()} q={q} kind={kind} />}
      {error ? (
        <Problem error={error} retry={retry} />
      ) : (
        <RepoList items={data?.items} empty={empty} create={mine} />
      )}
      {!mine && (
        <Pages path={first} before={before} next={paged.data?.next} label={view + " pages"} />
      )}
    </>
  );
}
