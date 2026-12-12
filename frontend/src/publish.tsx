import { useContext, useEffect, useRef, useState } from "react";
import { Link, useNavigate } from "react-router";
import { Access, branches, Failure, request, tree, type Repo, useRead, validLength } from "./api";
import { type Source, packagePart, tag, tags } from "./distribution";
import { CopyValue, LeaveGuard, Loading, Problem } from "./ui";
import { useSubmission, usePicker } from "./submission";

export type PublicationProps = { kind: "releases" | "packages"; repo: Repo };

export function Publish({ kind, repo }: PublicationProps) {
  if (!repo.can_push)
    return (
      <p className="notice" role="alert">
        Writer access is required to publish.{" "}
        <Link to={"/repos/" + repo.id + "/" + kind}>Back to {kind}</Link>
      </p>
    );
  return <Editor kind={kind} repo={repo} />;
}

function Editor({ kind, repo }: PublicationProps) {
  const root = "/repos/" + repo.id;
  const path = root + "/" + kind;
  const isPackage = kind === "packages";
  const { checking, fail } = useContext(Access);
  const [refKind, setKind] = useState<Source["kind"]>(isPackage ? "branch" : "tag");
  const [ref, setRef] = useState("");
  const [source, pin] = useState<Source>();
  const [pinning, setPinning] = useState(false);
  const [issue, setIssue] = useState<Failure>();
  const sourceError = useRef<HTMLDivElement>(null);
  const controller = useRef<AbortController | null>(null);
  const tagList = useRead(refKind === "tag" ? root + "/tags" : null, tags);
  const branchList = useRead(refKind === "branch" ? root + "/branches" : null, branches);
  const options = refKind === "tag" ? tagList : branchList;
  const [name, setName] = useState("");
  const [version, setVersion] = useState("");
  const [title, setTitle] = useState("");
  const [notes, setNotes] = useState("");
  const [created, setCreated] = useState<number>();
  const navigate = useNavigate();
  const write = useSubmission(path, setCreated, (problem) => {
    if (["revision_changed", "ref_not_found", "source_unavailable"].includes(problem.code))
      pin(undefined);
  });
  const picker = usePicker(write.edit);
  useEffect(() => () => controller.current?.abort(), []);
  useEffect(() => {
    if (issue) sourceError.current?.focus();
  }, [issue]);
  useEffect(() => {
    if (created) navigate(path + "/" + created, { replace: true });
  }, [created, navigate, path]);
  function clear() {
    controller.current?.abort();
    pin(undefined);
    setPinning(false);
    setIssue(undefined);
    write.edit();
  }
  async function lookup() {
    clear();
    if (!ref || new TextEncoder().encode(ref).length > 1024) {
      setIssue(
        new Failure("invalid_input", "Enter an exact source name of up to 1,024 UTF-8 bytes."),
      );
      return;
    }
    const next = new AbortController();
    controller.current = next;
    const { signal } = next;
    setPinning(true);
    try {
      if (refKind === "tag") {
        const item = await request(root + "/tag?" + new URLSearchParams({ name: ref }), tag, {
          signal,
        });
        if (signal.aborted) return;
        if (!item.commit || item.name !== ref)
          throw new Failure("source_unavailable", "Choose an exact tag that points to a commit.");
        pin({ kind: refKind, name: ref, commit: item.commit, oid: item.oid });
      } else {
        // Tag and branch names may coincide. The branch browser resolves heads only.
        const branch = await request(
          root + "/tree?" + new URLSearchParams({ ref, path: "" }),
          tree,
          { signal },
        ).catch(async (error) => {
          if (signal.aborted || !(error instanceof Failure) || error.status !== 413) throw error;
          // A large root directory can exceed the listing limit independently of refs.
          const refs = await request(root + "/branches", branches, { signal });
          const match = refs.items.find((item) => item.name === ref);
          if (!match) throw new Failure("ref_not_found", "This branch is missing.");
          return match;
        });
        if (!signal.aborted) pin({ kind: refKind, name: ref, commit: branch.oid, oid: branch.oid });
      }
    } catch (error) {
      if (signal.aborted) return;
      if (!(error instanceof Failure)) throw error;
      fail(error);
      setIssue(error);
    } finally {
      if (!signal.aborted) setPinning(false);
    }
  }
  const locked = write.locked || !!created;
  return (
    <section className="form-page distribution">
      <Link to={path}>Back to {kind}</Link>
      <h1>{isPackage ? "New package" : "New release"}</h1>
      <LeaveGuard
        active={
          !created &&
          (!!ref || !!name || !!version || !!title || !!notes || !!picker.file || write.locked)
        }
      />
      <form
        className="panel pad stack"
        onPaste={isPackage && !locked ? picker.paste : undefined}
        onSubmit={(e) => {
          e.preventDefault();
          if (!source || created) return;
          if (write.attempt) return void write.submit(write.attempt.fields);
          const visibility = repo.visibility;
          if (isPackage) {
            if (!packagePart.test(name) || !packagePart.test(version))
              return write.invalid("Check the package name and version.");
            if (!picker.valid) return;
            write.submit(
              {
                name,
                version,
                kind: refKind,
                ref,
                oid: source.oid,
                filename: picker.name,
                visibility,
              },
              picker.file,
            );
          } else {
            if (!title.trim() || !validLength(title, 200) || !validLength(notes, 16000))
              return write.invalid(
                "Enter a title of 1–200 characters and notes of up to 16,000 characters.",
              );
            write.submit({ title, notes, tag: ref, oid: source.oid, visibility });
          }
        }}
      >
        {isPackage ? (
          <div>
            <div className="pair">
              <label>
                Package name
                <input
                  required
                  autoCapitalize="none"
                  spellCheck={false}
                  value={name}
                  disabled={locked}
                  onChange={(e) => {
                    setName(e.target.value);
                    write.edit();
                  }}
                />
              </label>
              <label>
                Version
                <input
                  required
                  autoCapitalize="none"
                  spellCheck={false}
                  value={version}
                  disabled={locked}
                  onChange={(e) => {
                    setVersion(e.target.value);
                    write.edit();
                  }}
                />
              </label>
            </div>
            <p className="subtle">
              Use 1–64 lowercase letters, digits, dots, underscores or hyphens for each. Start with
              a letter or digit.
            </p>
          </div>
        ) : (
          <>
            <label>
              Title
              <input
                required
                value={title}
                disabled={locked}
                onChange={(e) => {
                  setTitle(e.target.value);
                  write.edit();
                }}
              />
            </label>
            <label>
              Release notes
              <textarea
                rows={5}
                value={notes}
                disabled={locked}
                onChange={(e) => {
                  setNotes(e.target.value);
                  write.edit();
                }}
              />
            </label>
            <span className="hint">
              Add assets after publishing these notes. Each tag name can have one release.
            </span>
          </>
        )}
        <div className="row lookup">
          {isPackage && (
            <label>
              Source type
              <select
                value={refKind}
                disabled={locked}
                onChange={(e) => {
                  clear();
                  setKind(e.target.value === "tag" ? "tag" : "branch");
                  setRef("");
                }}
              >
                <option value="branch">Branch</option>
                <option value="tag">Tag</option>
              </select>
            </label>
          )}
          <label>
            {refKind === "tag" ? "Tag name" : "Branch name"}
            <input
              list="sources"
              required
              value={ref}
              disabled={locked}
              autoCapitalize="none"
              spellCheck={false}
              onChange={(e) => {
                clear();
                setRef(e.target.value);
              }}
            />
          </label>
          <datalist id="sources">
            {options.data?.items.map((item) => (
              <option key={item.name} value={item.name} />
            ))}
          </datalist>
          <button type="button" onClick={lookup} disabled={locked || pinning || checking}>
            {source ? "Refresh source" : "Pin source"}
          </button>
        </div>
        {options.error && (
          <Problem error={options.error} retry={options.retry}>
            Enter an exact {refKind} name to pin it without suggestions.
          </Problem>
        )}
        {issue && (
          <div tabIndex={-1} ref={sourceError}>
            <Problem error={issue} retry={lookup} />
          </div>
        )}
        {pinning && <Loading>Checking source</Loading>}
        {source && (
          <div className="provenance reveal" role="status">
            <strong>
              Pinned {source.kind} <bdi>{source.name}</bdi>
            </strong>
            <div>
              Source ID <CopyValue label="source ID" value={source.oid} />
            </div>
            <div>
              Commit <CopyValue label="commit ID" value={source.commit} />
            </div>
          </div>
        )}
        {isPackage && picker.picker(locked)}
        {source && write.audience(repo.visibility)}
        {write.status}
        <div className="actions">
          <Link to={path}>Cancel</Link>
          {write.button(
            isPackage ? "Publish package" : "Publish release",
            repo.visibility,
            !source || !!created || (isPackage && !picker.valid),
          )}
        </div>
      </form>
    </section>
  );
}
