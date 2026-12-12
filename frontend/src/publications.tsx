import { useContext, useState } from "react";
import { Link, useParams, useSearchParams } from "react-router";
import { Plus } from "lucide-react";
import { Access, positiveId, useRead } from "./api";
import { packageDetail, packages, release, releases, tagLink, type Source } from "./distribution";
import { DownloadFile } from "./download";
import { FileList } from "./files";
import { type PublicationProps } from "./publish";
import { cursor } from "./routes";
import { CopyValue, Loading, Missing, Pages, Person, Problem, Timestamp } from "./ui";

function Author({ item }: { item: { author: string; created_at: string } }) {
  return (
    <div className="row subtle">
      Published by <Person user={item.author} /> <Timestamp date={item.created_at} />
    </div>
  );
}

export function Publications({ kind, repo }: PublicationProps) {
  const path = "/repos/" + repo.id + "/" + kind;
  const isPackage = kind === "packages";
  const [params] = useSearchParams();
  const before = cursor(params);
  const api = path + (before ? "?before=" + before : "");
  const packageList = useRead(isPackage ? api : null, packages);
  const releaseList = useRead(isPackage ? null : api, releases);
  const { data, error, retry } = isPackage ? packageList : releaseList;
  const { checking } = useContext(Access);
  return (
    <>
      <div className="heading">
        <h1>{isPackage ? "Packages" : "Releases"}</h1>
        {repo.can_push && !checking && (
          <Link className="button primary" to={path + "/new"}>
            <Plus />
            {isPackage ? "New package" : "New release"}
          </Link>
        )}
      </div>
      <section className="panel distribution">
        {isPackage && <Resolve root={"/repos/" + repo.id} />}
        {error ? (
          <Problem error={error} retry={retry} />
        ) : !data ? (
          <Loading>Loading {kind}</Loading>
        ) : !data.items.length ? (
          <p className="pad">
            {before ? "No older " + kind + "." : "No " + kind + " published yet."}
          </p>
        ) : (
          data.items.map((item) => (
            <div className="pad row tag-info" key={item.id}>
              <div className="stack">
                <Link to={path + "/" + item.id}>
                  <strong>{"title" in item ? item.title : item.name + " @ " + item.version}</strong>
                </Link>
                <Author item={item} />
              </div>
              <div className="row push">
                {"file" in item && item.file.removed_at && <strong>File withdrawn</strong>}
                {item.source.kind} <code>{item.source.name}</code>
                <CopyValue label="recorded commit" value={item.source.commit} short />
              </div>
            </div>
          ))
        )}
      </section>
      <Pages path={path} label={kind + " pages"} before={before} next={data?.next} />
    </>
  );
}

function Resolve({ root }: { root: string }) {
  const [name, setName] = useState("");
  const [version, setVersion] = useState("");
  const [query, lookup] = useState("");
  const { data, error, retry } = useRead(query ? root + "/package?" + query : null, packageDetail);
  return (
    <>
      <form
        className="row toolbar lookup"
        onSubmit={(e) => {
          e.preventDefault();
          const next = String(new URLSearchParams({ name, version }));
          if (next === query) retry();
          else lookup(next);
        }}
      >
        <label>
          Package name
          <input
            value={name}
            onChange={(e) => {
              setName(e.target.value);
              lookup("");
            }}
            required
          />
        </label>
        <label>
          Version
          <input
            value={version}
            onChange={(e) => {
              setVersion(e.target.value);
              lookup("");
            }}
            required
          />
        </label>
        <button>Find package</button>
      </form>
      {query &&
        (error ? (
          <Problem error={error} retry={retry} />
        ) : !data ? (
          <Loading>Looking up package</Loading>
        ) : (
          <div role="status" className="notice">
            Exact match ·{" "}
            <Link to={root + "/packages/" + data.id}>
              {data.name} @ {data.version}
            </Link>
            {data.file.removed_at && " · File withdrawn"}
          </div>
        ))}
    </>
  );
}

function Provenance({ root, source, state }: { root: string; source: Source; state: string }) {
  return (
    <div className="provenance">
      <strong>
        Recorded {source.kind} <bdi>{source.name}</bdi>
      </strong>
      <div>
        Source ID <CopyValue label="source ID" value={source.oid} />
      </div>
      <div>
        Commit <CopyValue label="recorded commit" value={source.commit} />
      </div>
      <span className="subtle">
        The publisher selected this source. Build provenance is unverified.
      </span>
      {state !== "current" && (
        <p role="status" className="notice">
          This {source.kind} {state === "missing" ? "is missing" : "moved"}. The original commit may
          no longer be available.
        </p>
      )}
      {source.kind === "tag" ? (
        <div className="row">
          {state === "current" && (
            <Link to={tagLink(root, source.name, source.oid)}>Browse recorded source</Link>
          )}
          <Link to={tagLink(root, source.name)}>Look up current tag</Link>
        </div>
      ) : (
        <Link to={root + "?" + new URLSearchParams({ ref: source.name })}>
          Look up current branch
        </Link>
      )}
    </div>
  );
}

export function Publication({ kind, repo }: PublicationProps) {
  const { item } = useParams();
  if (!item || !positiveId.test(item)) return <Missing />;
  return <Detail key={item} kind={kind} repo={repo} id={item} />;
}
function Detail({ kind, repo, id }: PublicationProps & { id: string }) {
  const root = "/repos/" + repo.id;
  const path = root + "/" + kind;
  const api = path + "/" + id;
  const isPackage = kind === "packages";
  const pkg = useRead(isPackage ? api : null, packageDetail);
  const notes = useRead(!isPackage ? api : null, release);
  const { data, error, retry } = isPackage ? pkg : notes;
  return (
    <section className="stack distribution">
      <div>
        <Link to={path}>All {kind}</Link>
      </div>
      {error ? (
        <Problem error={error} retry={retry} />
      ) : !data ? (
        <Loading>Loading publication</Loading>
      ) : (
        <>
          <div className="panel pad stack">
            <h1>{"title" in data ? data.title : data.name + " @ " + data.version}</h1>
            <Author item={data} />
            {"notes" in data && <div className="notes">{data.notes || "No release notes."}</div>}
            <Provenance root={root} source={data.source} state={data.source_state} />
          </div>
          {"file" in data ? (
            <div className="panel pad stack">
              <DownloadFile key={data.file.id} file={data.file} path={api + "/content"} />
            </div>
          ) : (
            <FileList path={api + "/assets"} repo={repo} />
          )}
        </>
      )}
    </section>
  );
}
