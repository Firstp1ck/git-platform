import { useEffect, useRef, useState } from "react";
import { Link, useLocation, useNavigate, useSearchParams } from "react-router";
import { ArrowRight, Search } from "lucide-react";
import { branches, results, useRead, validLength } from "./api";
import { CopyValue, Loading, Problem } from "./ui";

export type LastSearch = { ref: string; query: string; oid: string };
type SearchProps = { root: string; last?: LastSearch; remember: (search: LastSearch) => void };
export function SearchPage({ root, last, remember }: SearchProps) {
  const list = useRead(root + "/branches", branches, true);
  const location = useLocation();
  return (
    <>
      <div className="heading">
        <h1>Search code</h1>
        <button onClick={list.retry} disabled={list.refreshing}>
          Refresh branches
        </button>
      </div>
      {list.error && <Problem error={list.error} retry={list.retry} />}
      {list.data ? (
        <SearchForm
          key={location.key}
          root={root}
          last={last}
          remember={remember}
          names={list.data.items.map((b) => b.name)}
        />
      ) : (
        !list.error && <Loading>Loading branches</Loading>
      )}
    </>
  );
}

function SearchForm({ root, names, last, remember }: SearchProps & { names: string[] }) {
  const [params] = useSearchParams();
  const navigate = useNavigate();
  const original = params.get("q");
  const initialRef = params.get("ref") || (names.includes("main") ? "main" : (names[0] ?? ""));
  const [picked, setBranch] = useState<string>();
  const branch = picked ?? initialRef;
  const [query, setQuery] = useState(original ?? "");
  const [dirty, setDirty] = useState(false);
  const [error, setError] = useState("");
  const missing = !names.includes(branch);
  const invalid = !query.trim() || !validLength(query, 200) || /[\r\n]/.test(query);
  const prompt = "Enter a single line of up to 200 characters.";
  const searching = !dirty && original !== null && !invalid && !missing;
  const search = useRead(
    searching ? root + "/search?" + new URLSearchParams({ ref: branch, q: query }) : null,
    results,
  );
  const previous = useRef(
    params.get("oid") ??
      (last && last.ref === branch && last.query === query ? last.oid : undefined),
  );
  const target = useRef<HTMLAnchorElement>(null);
  useEffect(() => {
    if (search.data) {
      remember({ ref: branch, query, oid: search.data.oid });
      target.current?.focus();
    }
  }, [branch, query, search.data, remember]);
  function edit() {
    setDirty(true);
    setError("");
  }
  return (
    <div className="stack">
      <form
        className="panel pad search-form"
        role="search"
        onSubmit={(event) => {
          event.preventDefault();
          if (invalid) return setError(prompt);
          if (missing) return;
          if (original === query && branch === initialRef) {
            if (search.data) previous.current = search.data.oid;
            setDirty(false);
            search.retry();
          } else {
            navigate(root + "/search?" + new URLSearchParams({ ref: branch, q: query }));
          }
        }}
      >
        <div>
          <label htmlFor="search-branch">Branch</label>
          <select
            id="search-branch"
            value={branch}
            disabled={!names.length}
            onChange={(e) => {
              setBranch(e.target.value);
              edit();
            }}
          >
            {missing && (
              <option value={branch} disabled>
                {branch ? branch + " (missing)" : "No branches"}
              </option>
            )}
            {names.map((name) => (
              <option key={name}>{name}</option>
            ))}
          </select>
        </div>
        <label>
          Query
          <input
            type="search"
            value={query}
            spellCheck={false}
            autoCapitalize="none"
            aria-describedby="literal"
            onChange={(e) => {
              setQuery(e.target.value);
              edit();
            }}
          />
        </label>
        <button
          className="primary"
          disabled={missing || (searching && !search.data && !search.error)}
        >
          <Search />
          Search
        </button>
        <span className="subtle" id="literal">
          Exact text, case sensitive. Search one branch at a time.
        </span>
        {(error || (!dirty && original !== null && invalid)) && <span role="alert">{prompt}</span>}
      </form>
      {branch.length > 24 && <code>{branch}</code>}
      {missing && (
        <p className="notice" role="status">
          {branch ? (
            <>
              Branch <code>{branch}</code> no longer exists.
            </>
          ) : (
            "Push a branch to search this repository."
          )}
        </p>
      )}
      {search.error ? (
        <Problem
          error={search.error}
          retry={search.error.code === "limit_exceeded" ? undefined : search.retry}
        >
          {search.error.code === "limit_exceeded" && "Narrow the query to return fewer matches."}
        </Problem>
      ) : searching && !search.data ? (
        <Loading>Searching {branch}</Loading>
      ) : (
        search.data && (
          <section className="panel">
            {previous.current && previous.current !== search.data.oid && (
              <p className="notice" role="status">
                The branch moved. Results now reflect a different revision.
              </p>
            )}
            <div className="tip row">
              <strong role="status">
                {search.data.items.length === 1
                  ? "1 matching line"
                  : search.data.items.length + " matching lines"}
              </strong>
              <code>{branch}</code>
              <CopyValue value={search.data.oid} short label="search commit ID" />
            </div>
            {!search.data.items.length && (
              <div className="empty">
                <h2>No matches</h2>
                <p>Check the case or try a different branch.</p>
              </div>
            )}
            {search.data.items.map(({ path, line, text }) => {
              const match =
                path === params.get("path") &&
                String(line) === params.get("line") &&
                previous.current === search.data!.oid;
              const index = text.indexOf(query);
              return (
                <Link
                  key={path + ":" + line}
                  className="entry result reveal"
                  ref={match ? target : undefined}
                  to={
                    root +
                    "?" +
                    new URLSearchParams({
                      ref: branch,
                      path,
                      view: "blob",
                      line: String(line),
                      oid: search.data!.oid,
                      q: query,
                    })
                  }
                >
                  <span className="row">
                    <strong>
                      <bdi>{path}</bdi> · Line {line}
                    </strong>
                    <ArrowRight />
                  </span>
                  <code>
                    {index < 0 ? (
                      text
                    ) : (
                      <>
                        {text.slice(0, index)}
                        <mark>{query}</mark>
                        {text.slice(index + query.length)}
                      </>
                    )}
                  </code>
                </Link>
              );
            })}
          </section>
        )
      )}
    </div>
  );
}
