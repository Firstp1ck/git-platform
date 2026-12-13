import { useContext, useLayoutEffect, useRef, useState } from "react";
import { Link, useLocation, useNavigate, useSearchParams } from "react-router";
import { BookMarked, Plus, Search, Star, X } from "lucide-react";
import { Access, explore, repos, useRead } from "./api";
import {
  changes,
  feed,
  filters,
  labels,
  languages,
  type LibraryRow,
  orders,
  queryProblem,
  searchHint,
  unsupported,
  useLibrary,
} from "./library";
import { pageLink } from "./routes";
import { RepoList, role } from "./repo-list";
import { Loading, Pages, Privacy, Problem, Timestamp } from "./ui";

function Destinations() {
  const { pathname } = useLocation();
  const { user } = useContext(Access);
  return (
    <nav className="tabs library-tabs" aria-label="Personal">
      {Object.entries({ "/": "Repositories", "/starred": "Stars", "/feed": "Feed" }).map(
        ([url, title]) => (
          <Link key={url} to={url} aria-current={pathname === url ? "page" : undefined}>
            {title}
          </Link>
        ),
      )}
      <Link className="push" to={"/people/" + user}>
        Profile
      </Link>
    </nav>
  );
}

function activeFilters(params: URLSearchParams) {
  return Array.from(params).filter(
    ([key, value]) =>
      Object.hasOwn(labels, key) && (value !== "all" || key === "q" || key === "owner"),
  );
}

function SearchForm({
  params,
  stars,
  path,
  expanded,
  setExpanded,
}: {
  params: URLSearchParams;
  stars: boolean;
  path: string;
  expanded: boolean;
  setExpanded: (open: boolean) => void;
}) {
  const navigate = useNavigate();
  const [problem, setProblem] = useState<string>();
  const [changed, setChanged] = useState(false);
  const defaultOrder = stars ? "starred" : "changed";
  const order = params.get("sort") ?? defaultOrder;
  const active = activeFilters(params);
  return (
    <div className="panel library-search">
      <form
        role="search"
        autoComplete="off"
        onChange={() => {
          setProblem(undefined);
          setChanged(true);
        }}
        onSubmit={(event) => {
          event.preventDefault();
          const next = new URLSearchParams();
          for (const [field, value] of new FormData(event.currentTarget)) {
            if (value && !(field === "sort" && value === defaultOrder))
              next.set(field, String(value));
          }
          const error = queryProblem(next, stars);
          if (error) {
            setProblem(error);
            if (error !== searchHint) setExpanded(true);
            return;
          }
          navigate(pageLink(path, next, null, "page"));
        }}
      >
        <div className="row">
          <label className="name-query">
            {labels.q}
            <input type="search" name="q" defaultValue={params.get("q") ?? ""} />
          </label>
          <label>
            Sort by
            <select name="sort" defaultValue={order}>
              {Object.entries(orders).map(
                ([value, title]) =>
                  (stars || value !== "starred") && (
                    <option key={value} value={value}>
                      {title}
                    </option>
                  ),
              )}
            </select>
          </label>
          <button
            type="button"
            aria-expanded={expanded}
            aria-controls="advanced"
            onClick={() => setExpanded(!expanded)}
          >
            Filters
          </button>
          {!expanded && (
            <button className="primary">
              <Search />
              Search
            </button>
          )}
        </div>
        <div id="advanced" hidden={!expanded}>
          <div className="filter-fields">
            <label>
              {labels.owner}
              <input
                name="owner"
                autoCapitalize="none"
                spellCheck={false}
                defaultValue={params.get("owner") ?? ""}
              />
            </label>
            {Object.entries(filters).map(([key, options]) => (
              <label key={key}>
                {labels[key as keyof typeof filters]}
                <select name={key} defaultValue={params.get(key) || ""}>
                  <option value="">All</option>
                  {Object.entries(options).map(([value, label]) => (
                    <option value={value} key={value}>
                      {label}
                    </option>
                  ))}
                </select>
              </label>
            ))}
            <label>
              {labels.min_stars}
              <input
                name="min_stars"
                inputMode="numeric"
                defaultValue={params.get("min_stars") ?? ""}
              />
            </label>
          </div>
          <button className="primary">
            <Search />
            Search
          </button>
        </div>
        {problem && (
          <p className="problem" role="alert">
            {problem}
          </p>
        )}
        {changed && !problem && (
          <p className="pending-search subtle" role="status">
            Select Search to apply changes. Current order · {orders[order as keyof typeof orders]}
          </p>
        )}
      </form>
      {!!(active.length || params.has("sort")) && (
        <div className="row chips">
          {active.map(([field, value]) => {
            const next = new URLSearchParams(params);
            next.delete(field);
            const choices: Record<string, string> | undefined = Object.hasOwn(filters, field)
              ? filters[field as keyof typeof filters]
              : undefined;
            const label = field === "q" ? "Name" : labels[field as keyof typeof labels];
            const title = label + " · " + (choices?.[value] ?? value);
            return (
              <Link
                className="button"
                key={field}
                aria-label={"Remove " + title}
                to={pageLink(path, next, null, "page")}
              >
                <span>{choices?.[value] ?? title}</span>
                <X />
              </Link>
            );
          })}
          <Link to={path}>Clear filters</Link>
        </div>
      )}
    </div>
  );
}

export function LastChange({ change }: { change: LibraryRow["change"] }) {
  return (
    <span className="subtle">
      {change ? (
        <>
          {changes[change.kind]} · <Timestamp date={change.at} />
        </>
      ) : (
        "Last change unknown"
      )}
    </span>
  );
}

function Entry({ item, reason }: { item: LibraryRow; reason?: string }) {
  const { repo, starred, stars, change } = item;
  return (
    <Link className="entry row library-entry" to={"/repos/" + repo.id}>
      <BookMarked />
      <div className="entry-info">
        <div className="row">
          <span>
            {repo.owner} / <strong>{repo.name}</strong>
          </span>
          <Privacy visibility={repo.visibility} />
          <span className="subtle">
            {role(repo)}
            {item.fork && " · Fork"}
          </span>
        </div>
        {reason && <p>{reason}</p>}
        <span className="subtle">
          {item.languages === null
            ? "Language estimate unavailable"
            : item.languages
                .map(({ language, files }) => languages[language] + " (" + files + ")")
                .join(" · ") || "No recognized languages"}
        </span>
      </div>
      <span className="row subtle">
        <Star fill={starred ? "currentColor" : "none"} />
        {stars} {stars === 1 ? "star" : "stars"}
        {starred && <span className="sr">Starred</span>}
      </span>
      <LastChange change={change} />
    </Link>
  );
}

function Legacy({ stars, before }: { stars: boolean; before: string | null }) {
  const owned = useRead(stars ? null : "/repos", repos);
  const starred = useRead(
    stars ? pageLink("/starred", new URLSearchParams(), before) : null,
    explore,
  );
  const { data, error, retry } = stars ? starred : owned;
  return (
    <>
      <p className="notice">
        {before
          ? "This link uses the previous Stars order. Start a search or return to the first page."
          : "This host supports the original list only. Search, filters and sorting are unavailable."}
      </p>
      {error ? (
        <Problem error={error} retry={retry} />
      ) : (
        <RepoList
          items={data?.items}
          create={!stars}
          empty={
            before
              ? "No older starred repositories"
              : stars
                ? "No starred repositories yet"
                : "No repositories yet"
          }
        />
      )}
      {stars && (
        <Pages path="/starred" before={before} next={starred.data?.next} label="Stars pages" />
      )}
    </>
  );
}

export function Library({ stars = false }: { stars?: boolean }) {
  const [params] = useSearchParams();
  const { key } = useLocation();
  const [expanded, setExpanded] = useState(false);
  const results = useRef<HTMLElement>(null);
  const visit = useRef(key);
  useLayoutEffect(() => {
    if (key !== visit.current) results.current?.focus();
    visit.current = key;
  }, [key]);
  const path = stars ? "/starred" : "/";
  const problem = queryProblem(params, stars);
  const before = params.get("before");
  const { data, error, retry } = useLibrary(stars, problem || before ? null : params, key);
  const filtered = activeFilters(params).length > 0;
  const link = (page: number) => pageLink(path, params, page === 1 ? null : page, "page");
  const legacy = unsupported(error);
  return (
    <>
      <div className="heading">
        <h1>{stars ? "Stars" : "Repositories"}</h1>
        {stars ? (
          <Link className="button" to="/search/code">
            <Search />
            Search code
          </Link>
        ) : (
          <Link className="button primary" to="/new">
            <Plus />
            New repository
          </Link>
        )}
      </div>
      <Destinations />
      {problem ? (
        <div role="alert" className="problem">
          {problem} <Link to={path}>Clear filters</Link>
        </div>
      ) : legacy && params.size ? (
        <div className="problem" role="alert">
          This host cannot apply this search or page.{" "}
          <Link to={path}>Open the unfiltered list</Link>
        </div>
      ) : (
        <>
          {!legacy && (
            <SearchForm
              key={key}
              params={params}
              stars={stars}
              path={path}
              expanded={expanded}
              setExpanded={setExpanded}
            />
          )}
          <section aria-label="Repository results" tabIndex={-1} ref={results}>
            {legacy || before ? (
              <Legacy stars={stars} before={before} />
            ) : error ? (
              <Problem error={error} retry={retry} />
            ) : !data ? (
              <Loading>Loading repositories</Loading>
            ) : (
              <>
                <div className="row result-count" role="status">
                  <strong>
                    {data.total} {data.total === 1 ? "repository" : "repositories"} · Page{" "}
                    {data.page}
                  </strong>
                  <span className="subtle">Language estimates count files by extension.</span>
                  {data.unknown > 0 && (
                    <span>
                      {data.unknown} {data.unknown === 1 ? "estimate" : "estimates"} missing
                      {params.has("language") ? " among otherwise matching repositories" : ""}.
                    </span>
                  )}
                </div>
                <section className="panel">
                  {data.items.length ? (
                    data.items.map((item) => <Entry key={item.repo.id} item={item} />)
                  ) : (
                    <div className="empty">
                      <h2>
                        {data.total
                          ? "No repositories on this page"
                          : filtered
                            ? "No matching repositories"
                            : stars
                              ? "No starred repositories yet"
                              : "No repositories yet"}
                      </h2>
                      {data.page > 1 ? (
                        <Link to={link(1)}>First page</Link>
                      ) : filtered ? (
                        <Link to={path}>Show all</Link>
                      ) : stars ? (
                        <Link to="/explore">Explore repositories</Link>
                      ) : (
                        <p>Create a private repository or ask an owner for access.</p>
                      )}
                    </div>
                  )}
                </section>
                <nav className="row pages" aria-label="Result pages">
                  {data.page > 1 && (
                    <Link className="button" to={link(data.page - 1)}>
                      Previous
                    </Link>
                  )}
                  {data.next && (
                    <Link className="button push" to={link(data.next)}>
                      Next
                    </Link>
                  )}
                </nav>
              </>
            )}
          </section>
        </>
      )}
    </>
  );
}

export function Feed() {
  const { data, error, retry } = useRead("/feed", feed);
  return (
    <>
      <div className="heading">
        <h1>Feed</h1>
        <Link className="button" to="/explore">
          Explore repositories
        </Link>
      </div>
      <Destinations />
      {error ? (
        <Problem error={error} retry={retry}>
          {unsupported(error) && "Feed isn’t available on this host."}
        </Problem>
      ) : !data ? (
        <Loading>Finding suggestions</Loading>
      ) : (
        <>
          <div className="panel feed-intro">
            <h2>Projects that share your languages</h2>
            <p>
              We compare file extensions in public repositories you own. More shared languages come
              first, then more recent changes. We skip your own projects and existing stars.
            </p>
            {(data.unknown_sources > 0 || data.unknown_candidates > 0) && (
              <p role="status">
                Incomplete language coverage. Missing estimates for {data.unknown_sources} of your
                projects and {data.unknown_candidates} potential suggestions.
              </p>
            )}
          </div>
          <section className="panel">
            {data.items.length ? (
              data.items.map((item) => (
                <Entry
                  key={item.repo.id}
                  item={item}
                  reason={
                    "You use " +
                    new Intl.ListFormat("en").format(item.overlap.map((key) => languages[key])) +
                    " in your public projects."
                  }
                />
              ))
            ) : (
              <div className="empty">
                <h2>
                  {data.signals.length
                    ? "No language matches found"
                    : "No known languages in your public projects"}
                </h2>
                <Link to="/explore">Browse public repositories</Link>
              </div>
            )}
          </section>
        </>
      )}
    </>
  );
}
