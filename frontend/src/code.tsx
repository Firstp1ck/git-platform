import { useEffect, useRef } from "react";
import { Link, useNavigate, useSearchParams } from "react-router";
import { File, Folder, GitBranch, GitPullRequest, RefreshCw } from "lucide-react";
import {
  blob,
  branches,
  positiveId,
  tree,
  useRead,
  type Repo,
  type Preview,
  type Failure,
} from "./api";
import { Readme, overview } from "./readme";
import { unsupported } from "./library";
import { Checkout, gitRemote } from "./checkout";
import { CopyValue, Loading, Problem } from "./ui";
import { readQuery, searchLink } from "./code-query";
import { tagLink } from "./distribution";
import { newPullLink } from "./pulls";

function codeLink(id: number, ref: string, path = "", view = "tree") {
  return "/repos/" + id + "?" + new URLSearchParams({ ref, path, view });
}
export function Code({ repo, hybrid }: { repo: Repo; hybrid?: boolean }) {
  const [query] = useSearchParams();
  const { data, error, retry } = useRead("/repos/" + repo.id + "/branches", branches);
  const navigate = useNavigate();
  const path = query.get("path") ?? "";
  const file = query.get("view") === "blob";
  const names = data?.items.map((branch) => branch.name) ?? [];
  const main = names.includes("main");
  const remote = gitRemote(window.location.origin, repo);
  const ref = query.get("ref") || (main ? "main" : names[0]);
  const parts = path ? path.split("/") : [];
  return (
    <>
      <div className="heading">
        <h1>Code</h1>
        {remote ? (
          <span className="row clone">
            Clone <CopyValue label="clone URL" value={remote} />
          </span>
        ) : (
          <span role="alert">
            The Git URL does not match this repository. Check the host address.
          </span>
        )}
      </div>
      {data && remote && (
        <div className="row clone-command">
          <CopyValue
            label="clone command"
            value={
              "git clone " +
              (!main && names.length
                ? "--branch '" + names[0]!.replaceAll("'", "'\\''") + "' "
                : "") +
              remote
            }
          />
        </div>
      )}
      <Checkout repo={repo} />
      {error ? (
        <Problem error={error} retry={retry}>
          {query.has("q") && <SearchReturn id={repo.id} />}
        </Problem>
      ) : !data ? (
        <Loading>Loading branches</Loading>
      ) : ref && !names.includes(ref) ? (
        <div className="panel pad stack">
          <p role="alert">
            Branch <code>{ref}</code> no longer exists.
          </p>
          {query.has("q") && <SearchReturn id={repo.id} />}
          <Link to={"/repos/" + repo.id}>Return to Code</Link>
          <button onClick={retry}>Refresh branches</button>
        </div>
      ) : !names.length || !ref ? (
        <section className="panel pad stack">
          <h2>This repository is empty</h2>
          {hybrid && repo.can_push ? (
            <p>
              Set the exact branch and paths in the public write scope before pushing a first
              commit. <Link to={"/repos/" + repo.id + "/spaces"}>Check public access</Link>
            </p>
          ) : !repo.can_push || !remote ? (
            <p>Files will appear after the first push.</p>
          ) : (
            <>
              <p>
                From a local repository with a commit, push your current branch to main. Use your
                username and a write or account token as the Git password.
              </p>
              <CopyValue label="push command" value={`git push ${remote} HEAD:main`} />
            </>
          )}
          <button onClick={retry}>
            <RefreshCw />
            Refresh
          </button>
        </section>
      ) : (
        <>
          {!main && (
            <p className="notice">
              There’s no main branch. When cloning, use{" "}
              <code>git clone --branch &lt;branch&gt; &lt;URL&gt;</code> with an available branch.
            </p>
          )}
          <section className="panel">
            <div className="row toolbar">
              <div className="row branch">
                <GitBranch />
                <label htmlFor="branch" className="sr">
                  Branch
                </label>
                <select
                  id="branch"
                  title={ref}
                  value={ref}
                  onChange={(e) =>
                    navigate(codeLink(repo.id, e.target.value, path, file ? "blob" : "tree"))
                  }
                >
                  {!names.includes(ref) && (
                    <option disabled value={ref}>
                      {ref} (missing)
                    </option>
                  )}
                  {names.map((name) => (
                    <option key={name}>{name}</option>
                  ))}
                </select>
              </div>
              {ref.length > 24 && <code>{ref}</code>}
              <nav aria-label="Path" className="row crumbs">
                <Link to={codeLink(repo.id, ref)}>{repo.name}</Link>
                {parts.map((part, i) => (
                  <span className="row" key={i}>
                    /
                    {i === parts.length - 1 ? (
                      <bdi>{part}</bdi>
                    ) : (
                      <Link to={codeLink(repo.id, ref, parts.slice(0, i + 1).join("/"))}>
                        {part}
                      </Link>
                    )}
                  </span>
                ))}
              </nav>
              {repo.can_push && (
                <Link className="button push" to={newPullLink(repo, ref)}>
                  <GitPullRequest />
                  New pull request
                </Link>
              )}
            </div>
            {file ? (
              <Source key={query.toString()} id={repo.id} branch={ref} path={path} />
            ) : (
              <Directory id={repo.id} branch={ref} path={path} />
            )}
          </section>
        </>
      )}
    </>
  );
}
type Location = { id: number; branch: string; path: string; tagOid?: string };
function sourcePath({ id, branch, path, tagOid }: Location, view: string) {
  const root = "/repos/" + id;
  return tagOid
    ? root + "/tag/" + view + "?" + new URLSearchParams({ name: branch, oid: tagOid, path })
    : root + "/" + view + "?" + new URLSearchParams({ ref: branch, path });
}
function SourceError({
  location,
  error,
  retry,
}: {
  location: Location;
  error: Failure;
  retry: () => void;
}) {
  const { id, branch, tagOid } = location;
  const [query] = useSearchParams();
  const oid = tagOid ? null : query.get("oid");
  const check = useRead(
    oid && error.code === "path_not_found" ? "/repos/" + id + "/branches" : null,
    branches,
  );
  const tip = check.data?.items.find((item) => item.name === branch)?.oid;
  const moved = !!oid && !!tip && oid !== tip;
  const missing = error.code === "ref_not_found" || (check.data && !tip);
  if (tagOid) return <Problem error={error} retry={retry} />;
  if (check.error)
    return (
      <Problem error={check.error} retry={check.retry}>
        Could not check the branch tip. {query.has("q") && <SearchReturn id={id} />}
      </Problem>
    );
  if (oid && error.code === "path_not_found" && !check.data)
    return <Loading>Checking branch</Loading>;
  return (
    <Problem error={error} retry={retry}>
      {missing
        ? "The branch no longer exists."
        : moved && "The branch moved and this path is missing."}
      {query.has("q") && <SearchReturn id={id} moved={moved} />}
      <Link to={missing ? "/repos/" + id : codeLink(id, branch)}>
        {missing ? "Return to Code" : "Branch root"}
      </Link>
    </Problem>
  );
}
const movedMessage = "The branch moved. You’re viewing the latest revision.";
export function Directory(location: Location) {
  const { id, branch, path, tagOid } = location;
  const root = !path && !tagOid;
  const summary = useRead(
    root ? "/repos/" + id + "/overview?" + new URLSearchParams({ ref: branch }) : null,
    overview,
  );
  const legacy = !root || unsupported(summary.error);
  const listing = useRead(legacy ? sourcePath(location, "tree") : null, tree);
  const { data, error, retry } = legacy ? listing : summary;
  const [query] = useSearchParams();
  const oid = tagOid ? null : query.get("oid");
  if (error) return <SourceError location={location} error={error} retry={retry} />;
  if (!data) return <Loading>Loading directory</Loading>;
  return (
    <>
      <Tip oid={data.oid} retry={retry} jump={root} />
      {oid && oid !== data.oid && (
        <p role="status" className="notice">
          {movedMessage}
        </p>
      )}
      {summary.data?.readme && <Readme file={summary.data.readme} items={summary.data.items} />}
      <div id={root ? "files" : undefined} tabIndex={root ? -1 : undefined} className="directory">
        {!data.items.length && <p className="notice">This directory is empty.</p>}
        {data.items.map((item) =>
          item.kind === "unsupported" ? (
            <div className="entry row" key={item.name}>
              <File />
              {item.name} · Unsupported entry
            </div>
          ) : (
            <Link
              key={item.name}
              className="entry row"
              to={
                tagOid
                  ? tagLink(
                      "/repos/" + id,
                      branch,
                      tagOid,
                      [path, item.name].filter(Boolean).join("/"),
                      item.kind,
                    )
                  : codeLink(id, branch, [path, item.name].filter(Boolean).join("/"), item.kind)
              }
            >
              {item.kind === "tree" ? <Folder /> : <File />}
              <bdi>{item.name}</bdi>
            </Link>
          ),
        )}
      </div>
    </>
  );
}
function Tip({ oid, retry, jump = false }: { oid: string; retry: () => void; jump?: boolean }) {
  return (
    <div className="row tip">
      Commit <CopyValue label="commit ID" value={oid} />
      {jump && <a href="#files">Jump to files</a>}
      <button className="push" onClick={retry}>
        <RefreshCw />
        Refresh
      </button>
    </div>
  );
}
function SearchReturn({ id, moved = false }: { id: number; moved?: boolean }) {
  const [query] = useSearchParams();
  const params = new URLSearchParams(query);
  params.delete("view");
  return (
    <Link
      to={
        query.get("origin") === "code"
          ? searchLink(readQuery(query, true))
          : "/repos/" + id + "/search?" + params
      }
    >
      {moved ? "Repeat search" : "Back to search results"}
    </Link>
  );
}

export function Source(location: Location) {
  const { id, path, tagOid } = location;
  const [query] = useSearchParams();
  const oid = tagOid ? null : query.get("oid");
  const line = tagOid ? null : query.get("line");
  const { data, error, retry } = useRead(sourcePath(location, "blob"), blob);
  const target = useRef<HTMLElement>(null);
  useEffect(() => {
    target.current?.scrollIntoView({ block: "center", inline: "nearest" });
  }, [data]);
  if (error) return <SourceError location={location} error={error} retry={retry} />;
  if (!data) return <Loading>Loading file</Loading>;
  const moved = !!oid && oid !== data.oid;
  const lines = data.text ? data.text.replace(/\n$/, "").split("\n") : [];
  const index = oid && !moved && line && positiveId.test(line) ? Number(line) - 1 : -1;
  const highlight = index >= 0 && index < lines.length;
  return (
    <>
      <Tip oid={data.oid} retry={retry} />
      {!tagOid && (moved || line || query.has("q")) && (
        <div className="row notice">
          <span role="status">
            {moved
              ? movedMessage
              : highlight
                ? "Line " + line
                : data.kind === "text" && "This line is unavailable."}
          </span>
          {query.has("q") && <SearchReturn id={id} moved={moved} />}
        </div>
      )}
      {data.kind !== "text" ? (
        <Unavailable kind={data.kind} />
      ) : !lines.length ? (
        <p className="notice">This file is empty.</p>
      ) : (
        <div className="scroll" tabIndex={0} role="region" aria-label={"Source for " + path}>
          <pre className="source">
            <span aria-hidden="true" className="numbers">
              {lines.map((_, i) => i + 1).join("\n")}
            </span>
            <code>
              {highlight ? (
                <>
                  {lines.slice(0, index).join("\n")}
                  {index > 0 && "\n"}
                  <mark ref={target} id={"L" + line}>
                    {lines[index]}
                  </mark>
                  {index < lines.length - 1 && "\n"}
                  {lines.slice(index + 1).join("\n")}
                </>
              ) : (
                lines.join("\n")
              )}
            </code>
          </pre>
        </div>
      )}
    </>
  );
}
export function Unavailable({ kind }: { kind: Exclude<Preview["kind"], "text"> }) {
  return (
    <p className="notice">
      {
        {
          binary: "Binary content has no text preview.",
          unsupported: "This entry cannot be previewed.",
          too_large: "This preview exceeds the 512 KiB limit.",
        }[kind]
      }
    </p>
  );
}
