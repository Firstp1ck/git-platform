import { useContext } from "react";
import { Link, Navigate, useParams, useSearchParams } from "react-router";
import { Access, type Contribution, activity, explore, repo, useRead } from "./api";
import { profile, stargazers } from "./discovery";
import { cursor, slug } from "./routes";
import { ContributionLinks } from "./notifications";
import { Loading, Missing, Pages, Person, Problem } from "./ui";
import { RepoList } from "./repo-list";

export function Alias() {
  const { owner = "", name = "" } = useParams();
  const path = slug.test(owner) && slug.test(name) ? "/resolve/" + owner + "/" + name : null;
  const { data, error, retry } = useRead(path, repo);
  if (!path) return <Missing />;
  if (error) return <Problem error={error} retry={retry} />;
  return data ? (
    <Navigate replace to={"/repos/" + data.id} />
  ) : (
    <Loading>Resolving repository</Loading>
  );
}

export function Profile() {
  const { user = "" } = useParams();
  const [params] = useSearchParams();
  const root = "/people/" + user;
  const tab = params.get("tab") === "activity" ? "activity" : "repos";
  const before = cursor(params);
  const page = root + "/" + tab + (before ? "?before=" + before : "");
  const person = useRead(slug.test(user) ? root : null, profile, false, page);
  const repositories = useRead(person.data && tab === "repos" ? page : null, explore);
  const contributions = useRead(person.data && tab === "activity" ? page : null, activity);
  const error = person.error || repositories.error || contributions.error;
  if (!slug.test(user)) return <Missing />;
  if (error)
    return (
      <Problem error={error} retry={person.retry}>
        <Link to="/explore">Explore repositories</Link>
      </Problem>
    );
  if (!person.data) return <Loading>Loading profile</Loading>;
  const data = person.data;
  function link(destination: string, first = false) {
    const query = new URLSearchParams({ tab: destination });
    const other = destination === "repos" ? "activity" : "repos";
    const saved = destination === tab ? cursor(params, other + "Before") : before;
    const current = destination === tab ? before : cursor(params, destination + "Before");
    if (saved) query.set(other + "Before", saved);
    if (!first && current) query.set("before", current);
    return root + "?" + query;
  }
  return (
    <>
      <div className="heading">
        <h1>{data.user}</h1>
      </div>
      {data.bio && <p className="bio">{data.bio}</p>}
      <nav className="tabs" aria-label="Profile">
        <Link aria-current={tab === "repos" ? "page" : undefined} to={link("repos")}>
          Repositories ({data.repositories})
        </Link>
        <Link aria-current={tab === "activity" ? "page" : undefined} to={link("activity")}>
          Activity ({data.contributions})
        </Link>
      </nav>
      {tab === "repos" ? (
        <RepoList items={repositories.data?.items} empty="No visible repositories on this page" />
      ) : (
        <Events items={contributions.data?.items} />
      )}
      <Pages
        path={link(tab, true)}
        before={before}
        next={repositories.data?.next ?? contributions.data?.next}
        label="Profile pages"
      />
    </>
  );
}

function Events({ items }: { items?: Contribution[] }) {
  return (
    <section className="panel">
      {!items ? (
        <Loading>Loading activity</Loading>
      ) : !items.length ? (
        <p className="notice">No visible activity on this page.</p>
      ) : (
        items.map((item) => (
          <div className="entry row notification" key={item.id}>
            <ContributionLinks item={item} />
          </div>
        ))
      )}
    </section>
  );
}

export function Activity() {
  const [params] = useSearchParams();
  const before = cursor(params);
  const { data, error, retry } = useRead(
    "/activity" + (before ? "?before=" + before : ""),
    activity,
  );
  return (
    <>
      <div className="heading">
        <h1>Activity</h1>
        <span>Your memberships and starred repositories</span>
      </div>
      {error ? <Problem error={error} retry={retry} /> : <Events items={data?.items} />}
      <Pages path="/activity" before={before} next={data?.next} label="Activity pages" />
    </>
  );
}

export function Stargazers({ root }: { root: string }) {
  const [params] = useSearchParams();
  const before = cursor(params);
  const path = root + "/stargazers";
  const { generation, checking } = useContext(Access);
  const { data, error, retry } = useRead(
    checking ? null : path + (before ? "?before=" + before : ""),
    stargazers,
    false,
    String(generation),
  );
  return (
    <>
      <div className="heading">
        <h1>Stargazers</h1>
      </div>
      <section className="panel">
        {error ? (
          <Problem error={error} retry={retry} />
        ) : !data ? (
          <Loading>Loading stargazers</Loading>
        ) : !data.items.length ? (
          <p className="notice">No stars on this page.</p>
        ) : (
          data.items.map((item) => (
            <div className="entry" key={item.id}>
              <Person user={item.user} />
            </div>
          ))
        )}
      </section>
      <Pages path={path} before={before} next={data?.next} label="Stargazer pages" />
    </>
  );
}
