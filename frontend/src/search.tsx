import { useCallback, useEffect, useRef, useState } from "react";
import { Link, useLocation, useNavigate, useSearchParams } from "react-router";
import { ArrowRight, Search } from "lucide-react";
import { branches, results, useRead, validLength } from "./api";
import { CopyValue, Loading, Problem } from "./ui";

type Revision = { ref: string; query: string; oid: string };
type Selection = Revision & { path: string; line: number; text: string };

type Visit = Revision & { key: string };

// Keep source out of URLs and browser history. A selected line may consume
// the entire 512 KiB search budget, so bound excerpts separately from tips.
export function useSearchHistory(scope: string) {
  const [previousScope, setPreviousScope] = useState(scope);
  const [recent, setRecent] = useState<Visit[]>([]);
  const [excerpts, setExcerpts] = useState<Selection[]>([]);
  if (scope !== previousScope) {
    setPreviousScope(scope);
    setRecent([]);
    setExcerpts([]);
  }
  const remember = useCallback((result: Visit) => {
    setRecent((previous) =>
      [result, ...previous.filter((r) => r.key !== result.key)].slice(0, 100),
    );
  }, []);
  function select(item: Selection) {
    setExcerpts((previous) =>
      [
        item,
        ...previous.filter(
          (r) =>
            r.oid !== item.oid ||
            r.ref !== item.ref ||
            r.query !== item.query ||
            r.path !== item.path ||
            r.line !== item.line,
        ),
      ].slice(0, 16),
    );
  }
  return { recent, remember, excerpts, select };
}

type SearchProps = { canPush: boolean; root: string; history: ReturnType<typeof useSearchHistory> };
export function SearchPage({ root, history, canPush }: SearchProps) {
  const list = useRead(root + "/branches", branches, true);
  const location = useLocation();
  return (
    <>
      <div className="heading">
        <h1>Search code</h1>
        <Link to={"/search/code?repo=" + root.split("/").at(-1)}>Regex and symbol search</Link>
        <button onClick={list.retry} disabled={list.refreshing}>
          Refresh branches
        </button>
      </div>
      {list.error && <Problem error={list.error} retry={list.retry} />}
      {list.data ? (
        <SearchForm
          key={location.key}
          root={root}
          history={history}
          canPush={canPush}
          names={list.data.items.map((b) => b.name)}
        />
      ) : (
        !list.error && <Loading>Loading branches</Loading>
      )}
    </>
  );
}

function SearchForm({ root, names, history, canPush }: SearchProps & { names: string[] }) {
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
  const { recent, remember, excerpts, select } = history;
  const { key } = useLocation();
  const selected = excerpts.find(
    (r) =>
      r.ref === branch &&
      r.query === original &&
      r.oid === params.get("oid") &&
      r.path === params.get("path") &&
      String(r.line) === params.get("line"),
  );
  const previous = useRef(
    params.get("oid") ??
      recent.find((r) => r.key === key)?.oid ??
      recent.find((r) => r.ref === branch && r.query === query)?.oid,
  );
  const target = useRef<HTMLAnchorElement>(null);
  useEffect(() => {
    if (search.data) {
      remember({ key, ref: branch, query, oid: search.data.oid });
      target.current?.focus();
    }
  }, [key, branch, query, search.data, remember]);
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
          ) : canPush ? (
            "Push a branch to search this repository."
          ) : (
            "Search is available once this repository has a branch."
          )}
        </p>
      )}
      {!dirty &&
        selected &&
        (missing || search.error || (search.data && search.data.oid !== selected.oid)) && (
          <section aria-label="Original match" className="panel pad stack">
            <strong>Original match</strong>
            <div>
              <bdi>{selected.path}</bdi> · Line {selected.line}
            </div>
            <code className="excerpt">{selected.text}</code>
            <CopyValue label="original commit ID" value={selected.oid} />
          </section>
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
                  onClick={() =>
                    select({ ref: branch, query, oid: search.data!.oid, path, line, text })
                  }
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
