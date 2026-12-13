import { useContext, useEffect, useState } from "react";
import { Link } from "react-router";
import { LockKeyhole } from "lucide-react";
import { z } from "zod";
import { Access, id, name, type Repo, useRead } from "./api";
import { file, releases } from "./distribution";
import { DownloadFile } from "./download";
import { useSubmission } from "./submission";
import { Loading, Problem, Timestamp } from "./ui";

const artifact = file.extend({
  media: z.literal("other"),
  expires_at: name,
  audience: z.enum(["members", "space"]),
  step: name,
});
const page = z.object({ items: z.array(artifact), next: id.nullable().optional() });
type Artifact = z.infer<typeof artifact>;

type Source = { path: string; run?: { repo: Repo; oid: string } };

export function Artifacts({ path, run }: Source) {
  const { generation, checking } = useContext(Access);
  const [before, setBefore] = useState<number>();
  const list = useRead(path + (before ? "?before=" + before : ""), page, true, null, {
    version: generation,
  });
  const paused = checking || list.refreshing || !!list.error;
  return (
    <section className="distribution stack" aria-label="Private workflow artifacts">
      {list.error && <Problem error={list.error} retry={list.retry} />}
      {!list.error && (!list.data || list.refreshing) && <Loading>Loading artifacts</Loading>}
      {!paused && list.data && !list.data.items.length && (
        <span>No artifacts are available to you here.</span>
      )}
      {list.data?.items.map((item) => (
        <ArtifactCard key={item.id} item={item} path={path} run={run} paused={paused} />
      ))}
      {!paused && list.data && (before || list.data.next) && (
        <div className="row">
          {before && <button onClick={() => setBefore(undefined)}>Newest artifacts</button>}
          {list.data.next && (
            <button onClick={() => setBefore(list.data!.next!)}>Older artifacts</button>
          )}
        </div>
      )}
    </section>
  );
}

function ArtifactCard({ item, path, run, paused }: Source & { item: Artifact; paused: boolean }) {
  const [elapsed, setElapsed] = useState(false);
  const expired = !!item.removed_at || elapsed;
  useEffect(() => {
    if (expired) return;
    let timer: number;
    function check() {
      const remaining = Date.parse(item.expires_at) - Date.now();
      if (!(remaining > 0)) return setElapsed(true);
      // Retention can exceed the browser's signed 32-bit timer limit.
      timer = window.setTimeout(check, Math.min(remaining, 2_147_483_647));
    }
    check();
    return () => window.clearTimeout(timer);
  }, [item.expires_at, expired]);
  return (
    <article className="file-entry stack" hidden={paused}>
      <div className="row subtle">
        <LockKeyhole aria-hidden="true" />
        {item.audience === "space" ? "Private space" : "Repository members"}
        <span>
          Step <code>{item.step}</code>
        </span>
        <span className="push">
          {expired ? "Expired" : "Expires"} <Timestamp date={item.expires_at} />
        </span>
      </div>
      <DownloadFile
        onExpire={() => setElapsed(true)}
        file={expired ? { ...item, removed_at: item.expires_at } : item}
        suspended={paused}
        path={path + "/" + item.id + "/content"}
        privateFile={path + "/" + item.id}
      />
      {run?.repo.can_push && item.audience === "members" && (
        <Promote expired={expired} item={item} path={path + "/" + item.id + "/promote"} {...run} />
      )}
    </article>
  );
}

function Promote({
  expired,
  item,
  path,
  repo,
  oid,
}: {
  expired: boolean;
  item: Artifact;
  path: string;
  repo: Repo;
  oid: string;
}) {
  const root = "/repos/" + repo.id + "/releases";
  const { generation, checking } = useContext(Access);
  const [open, setOpen] = useState(false);
  const [before, setBefore] = useState<number>();
  const [selection, select] = useState("");
  const [published, setPublished] = useState("");
  const list = useRead(
    open ? root + (before ? "?before=" + before : "") : null,
    releases,
    false,
    null,
    { version: generation },
  );
  const compatible = list.data?.items.filter((r) => r.source.commit === oid);
  const selected = compatible?.find((r) => String(r.id) === selection);
  const write = useSubmission(path, () => setPublished(selection));
  function changePage(cursor?: number) {
    write.edit();
    select("");
    setBefore(cursor);
  }
  if (published)
    return (
      <span role="status">
        Published a separate copy on <Link to={root + "/" + published}>release #{published}</Link>.
      </span>
    );
  if (expired && !write.locked) return null;
  if (!open)
    return (
      <div>
        <button onClick={() => setOpen(true)}>Add to release…</button>
      </div>
    );
  return (
    <form
      className="stack"
      onSubmit={(event) => {
        event.preventDefault();
        if (write.attempt) return void write.submit(write.attempt.fields);
        if (selected)
          void write.submit({
            release_id: selection,
            visibility: repo.visibility,
            sha256: item.sha256,
          });
      }}
    >
      <strong>Add a permanent copy to a release</strong>
      {list.error && <Problem error={list.error} retry={list.retry} />}
      {!list.data && !list.error && <Loading>Finding releases at this commit</Loading>}
      {compatible &&
        (compatible.length ? (
          <label>
            Release at {oid.slice(0, 12)}
            <select
              value={selection}
              disabled={write.locked || checking}
              required
              onChange={(e) => {
                write.edit();
                select(e.target.value);
              }}
            >
              <option value="">Choose a release</option>
              {compatible.map((row) => (
                <option key={row.id} value={row.id}>
                  {row.source.name} · {row.title}
                </option>
              ))}
            </select>
          </label>
        ) : (
          <span>
            No releases at this commit{before || list.data?.next ? " on this page" : ""}.{" "}
            <Link to={root}>View releases</Link>
          </span>
        ))}
      {(before || list.data?.next) && (
        <div className="row">
          {before && (
            <button disabled={write.locked} type="button" onClick={() => changePage()}>
              Newest releases
            </button>
          )}
          {list.data?.next && (
            <button
              disabled={write.locked}
              type="button"
              onClick={() => changePage(list.data!.next!)}
            >
              Older releases
            </button>
          )}
        </div>
      )}
      {selected && write.audience(repo.visibility)}
      {write.status}
      <div className="row">
        {(selected || write.attempt) && write.button("Publish release asset", repo.visibility)}
        <button
          type="button"
          disabled={write.locked}
          onClick={() => {
            changePage();
            setOpen(false);
          }}
        >
          Cancel
        </button>
      </div>
    </form>
  );
}
