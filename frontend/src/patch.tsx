import { useEffect, useMemo, useRef, type CSSProperties } from "react";
import { Link } from "react-router";
import { ChevronLeft, ChevronRight, FileDiff } from "lucide-react";
import { type Failure, type Revision, preview, useRead } from "./api";
import { parsePatch } from "./diff";
import { CopyValue, Loading, Problem } from "./ui";
import { Unavailable } from "./code";

type FilesProps = { files: string[]; path: string; link: (path: string) => string };
function Index({ files, path, link }: FilesProps) {
  const ref = useRef<HTMLDetailsElement>(null);
  useEffect(() => {
    const wide = matchMedia("(min-width: 760px)");
    function update() {
      if (ref.current) ref.current.open = wide.matches;
    }
    update();
    wide.addEventListener("change", update);
    return () => wide.removeEventListener("change", update);
  }, [path]);
  return (
    <details className="index panel" ref={ref}>
      <summary>Files ({files.length})</summary>
      <nav aria-label="Changed file index">
        {files.map((name) => (
          <Link key={name} aria-current={path === name ? "page" : undefined} to={link(name)}>
            <FileDiff />
            <bdi>{name}</bdi>
          </Link>
        ))}
      </nav>
    </details>
  );
}

export function Files({
  root,
  revision,
  files,
  path,
  link,
  conflict,
}: FilesProps & { root: string; revision: Revision; conflict: (error: Failure) => void }) {
  const index = files.indexOf(path);
  const prev = files[index - 1],
    next = files[index + 1];
  if (!files.length) return <p className="panel pad">There are no differences at this revision.</p>;
  return (
    <div className="files">
      <Index files={files} path={path} link={link} />
      {index === -1 ? (
        <p className="notice">
          This path is outside the current comparison.{" "}
          <Link to={link(files[0]!)}>Show first file</Link>
        </p>
      ) : (
        <article className="panel patch">
          <div className="file-title row">
            <h2>
              <bdi>{path}</bdi>
            </h2>
            <nav className="row push" aria-label="File navigation">
              {prev ? (
                <Link className="button" to={link(prev)}>
                  <ChevronLeft />
                  Previous
                </Link>
              ) : (
                <button disabled>
                  <ChevronLeft />
                  Previous
                </button>
              )}
              {next ? (
                <Link className="button" to={link(next)}>
                  Next
                  <ChevronRight />
                </Link>
              ) : (
                <button disabled>
                  Next
                  <ChevronRight />
                </button>
              )}
            </nav>
          </div>
          <Patch path={path} root={root} revision={revision} conflict={conflict} />
        </article>
      )}
    </div>
  );
}

function Patch({
  root,
  path,
  revision,
  conflict,
}: {
  root: string;
  path: string;
  revision: Revision;
  conflict: (error: Failure) => void;
}) {
  const { base_oid, head_oid, merge_base_oid } = revision;
  const { data, error, retry } = useRead(
    root + "/patch?" + new URLSearchParams({ path, base_oid, head_oid }),
    preview,
  );
  const parsed = useMemo(() => (data?.kind === "text" ? parsePatch(data.text) : null), [data]);
  useEffect(() => {
    if (error) conflict(error);
  }, [error, conflict]);
  if (error) return <Problem error={error} retry={retry} />;
  if (!data) return <Loading>Loading patch</Loading>;
  if (data.kind !== "text") return <Unavailable kind={data.kind} />;
  if (!parsed) return null;
  return (
    <div
      className="diff"
      style={{ "--gutter": `calc(${parsed.digits}ch + 1.4rem)` } as CSSProperties}
    >
      <div className="tracks">
        <div className="old">
          Old <CopyValue key={merge_base_oid} label="old commit ID" value={merge_base_oid} short />
        </div>
        <div className="new">
          New <CopyValue key={head_oid} label="new commit ID" value={head_oid} short />
        </div>
      </div>
      <div
        role="region"
        aria-label={"Patch for " + path}
        className="scroll reveal"
        tabIndex={0}
        key={path}
      >
        <pre>
          {parsed.blocks.map((block, i) => (
            <span key={i} className={"block " + block.tone}>
              <span aria-hidden="true" className="numbers">
                {block.old.join("\n")}
              </span>
              <span aria-hidden="true" className="numbers">
                {block.next.join("\n")}
              </span>
              <code>{block.lines.join("\n")}</code>
            </span>
          ))}
        </pre>
      </div>
    </div>
  );
}
