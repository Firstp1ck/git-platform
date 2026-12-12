import { useContext, useEffect, useState } from "react";
import { Link, useLocation, useSearchParams } from "react-router";
import { Access, type Repo, useRead } from "./api";
import { assets, attachments, type Target, type FileInfo } from "./distribution";
import { DownloadFile } from "./download";
import { usePicker, useSubmission } from "./submission";
import { LeaveGuard, Loading, Problem } from "./ui";
import { cursor, pageLink } from "./routes";

export type Choice = Target & { description: string };
export function messageTarget(
  target: Target["target"],
  item: { id: number; author: string; body: string },
): Choice {
  return {
    target,
    target_id: item.id,
    description: item.author + " · " + item.body.slice(0, 72),
  };
}
function targetLabel({ target, target_id }: Target) {
  return (
    {
      issue: "Issue",
      pull: "Pull request",
      issue_comment: "Issue comment",
      comment: "Comment",
      thread: "Thread",
      reply: "Reply",
    }[target] +
    " #" +
    target_id
  );
}

type Location = { path: string; repo: Repo };
type Discussion = { targets: Choice[]; dirty: (value: boolean) => void };
export function DiscussionFiles({ path, repo, targets, dirty }: Location & Discussion) {
  const { user } = useContext(Access);
  if (!user || repo.role === "visitor") return null;
  return <FileList path={path + "/attachments"} repo={repo} discussion={{ targets, dirty }} />;
}
export function FileList({ path, repo, discussion }: { discussion?: Discussion } & Location) {
  const field = discussion ? "before" : "assetBefore";
  const { pathname } = useLocation();
  const [params] = useSearchParams();
  const before = cursor(params, field);
  const api = path + (before ? "?before=" + before : "");
  const list = useRead<{ items: Array<FileInfo | (FileInfo & Target)>; next: number | null }>(
    api,
    discussion ? attachments : assets,
  );
  const descriptions = new Map(
    discussion?.targets.map((item) => [targetLabel(item), item.description]),
  );
  const permitted = discussion ? repo.can_collaborate : repo.can_push;
  const legacy = !!discussion && list.error?.status === 404;
  const [saved, setSaved] = useState<number>();
  const newest = pageLink(pathname, params, null, field);
  return (
    <section
      className="panel pad stack distribution file-list"
      aria-label={discussion ? "Discussion attachments" : "Release assets"}
    >
      <div className="row">
        <h2>{discussion ? "Discussion attachments" : "Release assets"}</h2>
        <nav className="row push" aria-label={discussion ? "Attachment pages" : "Asset pages"}>
          {before ? (
            <Link to={newest}>Newest</Link>
          ) : (
            <button type="button" onClick={list.retry}>
              Refresh files
            </button>
          )}
          {list.data?.next && (
            <Link to={pageLink(pathname, params, list.data.next, field)}>Older</Link>
          )}
        </nav>
      </div>
      {discussion && (
        <span className="subtle">
          Only members can see these files. The surrounding discussion may become public. Save a
          message before attaching a file to it.
        </span>
      )}
      {list.error ? (
        legacy ? (
          <p className="notice">Attachments are unavailable on this server.</p>
        ) : (
          <Problem error={list.error} retry={list.retry}>
            Could not load files.
          </Problem>
        )
      ) : !list.data ? (
        <Loading>Loading files</Loading>
      ) : !list.data.items.length ? (
        <span className="subtle">
          {before
            ? "No older files."
            : discussion
              ? "No attachments yet."
              : "No release assets yet."}
        </span>
      ) : (
        list.data.items.map((item) => (
          <div key={item.id} className="stack file-entry">
            {"target" in item && (
              <div className="row">
                <strong>{targetLabel(item)}</strong>
                <span className="subtle">
                  <bdi>{descriptions.get(targetLabel(item))}</bdi>
                </span>
              </div>
            )}
            <DownloadFile file={item} path={path + "/" + item.id + "/content"} />
          </div>
        ))
      )}
      {saved && (
        <span role="status">
          File #{saved} saved. {before && <Link to={newest}>View newest files</Link>}
        </span>
      )}
      {permitted && (
        <FileForm
          legacy={legacy}
          path={path}
          repo={repo}
          discussion={discussion}
          saved={(id) => {
            setSaved(id);
            list.retry();
          }}
        />
      )}
    </section>
  );
}

function FileForm({
  path,
  repo,
  discussion,
  saved,
  legacy,
}: Location & { legacy: boolean; discussion?: Discussion; saved: (id: number) => void }) {
  const [target, setTarget] = useState("");
  const options = discussion?.targets;
  const selected = target ? options?.find((item) => targetLabel(item) === target) : options?.[0];
  const write = useSubmission(path, (id) => {
    picker.reset();
    saved(id);
  });
  const picker = usePicker(write.edit);
  const dirty = discussion?.dirty;
  const active = !!picker.file || write.locked;
  useEffect(() => {
    dirty?.(active);
    return () => dirty?.(false);
  }, [dirty, active]);
  if (legacy && !active) return null;
  return (
    <form
      className="stack file-entry"
      onPaste={write.locked ? undefined : picker.paste}
      onSubmit={(e) => {
        e.preventDefault();
        if (legacy) return;
        if (write.attempt) return void write.submit(write.attempt.fields);
        if (!picker.valid) return;
        if (discussion) {
          if (!selected) return;
          write.submit(
            {
              filename: picker.name,
              target: selected.target,
              target_id: String(selected.target_id),
            },
            picker.file,
          );
        } else write.submit({ filename: picker.name, visibility: repo.visibility }, picker.file);
      }}
    >
      {!discussion && <LeaveGuard active={active} within={path.slice(0, -"/assets".length)} />}
      {options && (
        <div>
          <label htmlFor="attachment-target">Attach to</label>
          <select
            id="attachment-target"
            value={target || targetLabel(options[0]!)}
            disabled={write.locked}
            onChange={(e) => {
              setTarget(e.target.value);
              write.edit();
            }}
          >
            {!selected && (
              <option disabled value={target}>
                {target} · unavailable
              </option>
            )}
            {options.map((item) => (
              <option
                key={targetLabel(item)}
                value={targetLabel(item)}
                label={targetLabel(item) + " · " + item.description}
              >
                {targetLabel(item)}
              </option>
            ))}
          </select>
        </div>
      )}
      {picker.picker(write.locked)}
      {!discussion && picker.file && write.audience(repo.visibility)}
      {write.status}
      {write.button(
        discussion ? "Attach file" : "Add asset",
        discussion ? undefined : repo.visibility,
        !picker.valid || legacy || (!!discussion && !selected),
      )}
    </form>
  );
}
