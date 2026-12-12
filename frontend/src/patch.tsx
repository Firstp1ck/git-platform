import { Fragment, useState, useEffect, useMemo, useRef, type CSSProperties } from "react";
import { Link } from "react-router";
import { ChevronLeft, ChevronRight, FileDiff } from "lucide-react";
import { type Failure, type Thread, type Revision, preview, useRead } from "./api";
import { threadLink } from "./threads";
import { annotated, findLine, parsePatch, selection, type Selection, type Side } from "./diff";
import { CopyValue, Person, Loading, Problem } from "./ui";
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

type LineReview = {
  threads: Thread[];
  locked: boolean;
  select?: (anchor: Selection & Revision & { path: string }) => void;
};

export function Files({
  root,
  revision,
  files,
  path,
  link,
  conflict,
  ...review
}: FilesProps &
  LineReview & { root: string; revision: Revision; conflict: (error: Failure) => void }) {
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
          <Patch
            key={path}
            {...review}
            path={path}
            root={root}
            revision={revision}
            conflict={conflict}
          />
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
  threads,
  locked,
  select,
}: LineReview & {
  root: string;
  path: string;
  revision: Revision;
  conflict: (error: Failure) => void;
}) {
  const [side, setSide] = useState<Side>("new");
  const [line, setLine] = useState("");
  const [invalid, setInvalid] = useState(false);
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
  const available = parsed.blocks.some((block) => block.old[0] || block.next[0]);
  function pick(value?: Selection) {
    setInvalid(!value);
    if (!select || !value || locked) return;
    setSide(value.side);
    setLine(String(value.line));
    select({ ...revision, path, ...value });
  }
  const rows = annotated(parsed.blocks, threads);
  return (
    <div
      className="diff"
      style={{ "--gutter": `calc(${parsed.digits}ch + 1.4rem)` } as CSSProperties}
    >
      {available && select && (
        <form
          className="row line-picker"
          onSubmit={(e) => {
            e.preventDefault();
            pick(findLine(parsed.blocks, side, line));
          }}
        >
          <div className="row">
            <label htmlFor="side">Side</label>
            <select
              id="side"
              disabled={locked}
              value={side}
              onChange={(e) => {
                setSide(e.target.value as Side);
                setInvalid(false);
              }}
            >
              <option value="old">Old</option>
              <option value="new">New</option>
            </select>
          </div>
          <label>
            Line
            <input
              inputMode="numeric"
              required
              value={line}
              disabled={locked}
              onChange={(e) => {
                setLine(e.target.value);
                setInvalid(false);
              }}
            />
          </label>
          <button disabled={locked}>Discuss line</button>
          <span className="subtle">
            {locked ? "Finish the pending thread first." : "Or select a line number in the patch."}
          </span>
          {invalid && (
            <span className="old" role="alert">
              Choose a numbered line on this side of the patch.
            </span>
          )}
        </form>
      )}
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
          {rows.map(({ block, notes }, i) => (
            <Fragment key={i}>
              <span className={"block " + block.tone}>
                {(["old", "new"] as const).map((side) => {
                  const values = side === "old" ? block.old : block.next;
                  const enabled = !!select && !!values[0] && !locked;
                  return (
                    <span
                      key={side}
                      aria-hidden="true"
                      className={"numbers" + (enabled ? " selectable" : "")}
                      onClick={
                        !enabled
                          ? undefined
                          : (event) => {
                              const { top, height } = event.currentTarget.getBoundingClientRect();
                              const index = Math.floor(
                                ((event.clientY - top) * values.length) / height,
                              );
                              pick(selection(block, side, index));
                            }
                      }
                    >
                      {values.join("\n")}
                    </span>
                  );
                })}
                <code>{block.lines.join("\n")}</code>
              </span>
              {notes.map((note) => (
                <span key={note.id} className="anchor-note">
                  <Link to={threadLink(root, note.id) + "&" + new URLSearchParams({ path })}>
                    <strong>
                      {note.side === "new" ? "New" : "Old"} line {note.line} · {note.state}
                    </strong>
                  </Link>
                  <span>
                    <Person user={note.author} /> · {note.body}
                  </span>
                </span>
              ))}
            </Fragment>
          ))}
        </pre>
      </div>
    </div>
  );
}
