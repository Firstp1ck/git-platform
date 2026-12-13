import { useCallback, useContext, useEffect, useLayoutEffect, useRef, useState } from "react";
import { Link, useLocation, useParams, useSearchParams } from "react-router";
import { publication, type Publication } from "./community";
import { ForkUpdate } from "./fork-pull";
import { Checkout } from "./checkout";
import { Attribution } from "./declaration";
import { ArrowRight, Files as FilesIcon, GitMerge, MessagesSquare, RefreshCw } from "lucide-react";
import {
  Access,
  type Comment,
  type Failure,
  type Repo,
  type Revision,
  comment,
  positiveId,
  threads,
  comparison,
  detail,
  useRead,
  useWrite,
  validLength,
} from "./api";
import { DiscussionFiles, messageTarget } from "./files";
import { Conversation, LinkedIssues, sameTips, useLineDraft } from "./threads";
import { review } from "./landing";
import { MergeTab, reviewStatus } from "./merge-tab";
import { Files } from "./patch";
import {
  CopyValue,
  LeaveGuard,
  Person,
  Loading,
  Missing,
  Problem,
  Timestamp,
  WriteProblem,
} from "./ui";

export function Review({ repo }: { repo: Repo }) {
  const { number } = useParams();
  if (!number || !positiveId.test(number)) return <Missing />;
  return <PullPage repo={repo} key={number} root={"/repos/" + repo.id + "/pulls/" + number} />;
}

function PullPage({ root, repo }: { root: string; repo: Repo }) {
  const [query] = useSearchParams();
  const target = query.get("thread");
  const discussion = query.get("tab") === "discussion";
  const merge = query.get("tab") === "merge";
  const patch = !discussion && !merge;
  const { checking, generation, user } = useContext(Access);
  const { state } = useLocation();
  const [receipt, accepted] = useState<Publication | undefined>(() =>
    state?.user === user ? publication.safeParse(state?.publication).data : undefined,
  );
  const [forkDirty, setForkDirty] = useState(false);
  const summary = useRead(root + "/review", review, true, null, { version: generation });
  const [fileDirty, setFileDirty] = useState(false);
  const [reviewDirty, setReviewDirty] = useState(false);
  const { data, error, retry, refreshing } = useRead(root, detail, true, null, {
    version: generation,
  });
  const fork = data?.fork;
  const pending = fork?.ready === false;
  const verifying =
    receipt &&
    root.endsWith("/" + receipt.number) &&
    (!fork ||
      fork.generation < receipt.generation ||
      (fork.generation === receipt.generation && fork.head_oid !== receipt.head_oid));
  const notice = verifying && (
    <div role="status" className="notice">
      Publication accepted for PR #{receipt.number}, generation {receipt.generation}. Verify the
      current revision before continuing.{" "}
      <CopyValue label="accepted commit" value={receipt.head_oid} />
    </div>
  );
  const permitted = fork
    ? !!user && fork.can_comment && (repo.can_collaborate || user === data?.author)
    : repo.can_collaborate;
  const rechecking = !!checking || (!!fork && (refreshing || !!error || !!verifying));
  const paused = rechecking || pending;
  const canComment = permitted && !paused;
  const files = useRead(pending ? null : root + "/files", comparison, false, null, {
    version: fork ? generation : 0,
  });
  const revision = files.data?.revision;
  const path = query.get("path") ?? files.data?.files[0] ?? "";
  const [changed, setChanged] = useState<Failure>();
  const [draft, setDraft] = useState("");
  const [writtenFor, setWrittenFor] = useState<Revision & { generation?: number }>();
  const [posted, setPosted] = useState<Comment[]>([]);
  const [validation, setValidation] = useState("");
  const post = useWrite(root + "/comments", comment, true, permitted);
  useEffect(() => {
    if (!permitted) {
      setDraft("");
      setWrittenFor(undefined);
      setValidation("");
      post.clearError();
    }
  }, [permitted]);
  const conflict = useCallback((error: Failure) => {
    if (error.code === "revision_changed" || error.code === "comparison_unavailable")
      setChanged(error);
  }, []);
  const blocked = changed ?? files.error;
  const mismatch =
    !!fork &&
    ((!!revision && revision.head_oid !== fork.head_oid) ||
      (!!summary.data &&
        !summary.refreshing &&
        (summary.data.generation !== fork.generation ||
          (!!summary.data.revision && summary.data.revision.head_oid !== fork.head_oid))));
  const ready = !!revision && !blocked && !mismatch && !pending;
  const conversations = useRead(root + "/threads", threads, true, null, {
    version: fork ? generation : 0,
  });
  const line = useLineDraft(
    root,
    ready ? revision : undefined,
    conversations.retry,
    conflict,
    permitted,
    fork?.generation,
  );
  const [dirtyThreads, setDirty] = useState<number[]>([]);
  const dirty = useCallback((id: number, value: boolean) => {
    setDirty((ids) => (value ? [...ids, id] : ids.filter((n) => n !== id)));
  }, []);
  const moved =
    !!writtenFor &&
    !!revision &&
    (!sameTips(writtenFor, revision) || writtenFor.generation !== fork?.generation);
  const position = useRef({ path: "", y: 0 });
  const visited = useRef(false);
  const openedMerge = useRef(false);
  const tabs = useRef<HTMLElement>(null);
  useLayoutEffect(() => {
    if (merge) openedMerge.current = true;
    if (!patch) {
      if (!target && tabs.current && tabs.current.getBoundingClientRect().top <= 0)
        tabs.current.scrollIntoView();
    } else {
      visited.current = true;
      if (position.current.path === path) window.scrollTo(0, position.current.y);
      function remember() {
        position.current = { path, y: window.scrollY };
      }
      window.addEventListener("scroll", remember);
      return () => window.removeEventListener("scroll", remember);
    }
  }, [patch, discussion, merge, path, target]);
  function link(path: string, tab = "files") {
    return root + "?" + new URLSearchParams({ tab, ...(path ? { path } : {}) });
  }
  if (!data)
    return (
      <>
        {notice}
        {error ? <Problem error={error} retry={retry} /> : <Loading>Loading pull request</Loading>}
      </>
    );
  if (!root.endsWith("/" + data.number))
    return <p role="alert">The pull request number did not match.</p>;
  const comments = [
    ...data.comments,
    ...posted.filter((c) => !data.comments.some((item) => item.id === c.id)),
  ];
  function refresh() {
    setChanged(undefined);
    files.retry();
    if (!fork) conversations.retry();
    post.clearError();
  }
  return (
    <>
      <div className="heading">
        <h1>
          <span className="subtle">#{data.number}</span> {data.title}
        </h1>
        {!fork && !discussion && <Attribution path={root} author={data.author} />}
        <button
          onClick={refresh}
          disabled={post.pending || !!checking || (!pending && !revision && !blocked)}
        >
          <RefreshCw />
          Refresh comparison
        </button>
      </div>
      {notice}
      {error && (
        <Problem error={error} retry={retry}>
          Could not refresh the pull request.
        </Problem>
      )}
      <div className="revision row">
        <div className="row">
          From <code>{data.head}</code>
          {ready && <CopyValue label="source commit ID" value={revision.head_oid} short />}
        </div>
        <ArrowRight className="direction" />
        <div className="row">
          Into <code>{data.base}</code>
          {ready && <CopyValue label="target commit ID" value={revision.base_oid} short />}
        </div>
        {ready && revision.merge_base_oid !== revision.base_oid && (
          <div className="row">
            Comparison base{" "}
            <CopyValue label="comparison base ID" value={revision.merge_base_oid} short />
          </div>
        )}
        <span className="review-status" role="status">
          {summary.error
            ? "Review unavailable"
            : summary.refreshing
              ? "Refreshing review…"
              : summary.data
                ? reviewStatus(summary.data)
                : "Loading review…"}
        </span>
      </div>
      {fork && (
        <section className="panel fork-revision community-frame" aria-label="Fork revision">
          <div className="row">
            <strong role="status">
              {pending ? "Import pending" : verifying ? "Previous revision" : "Published revision"}{" "}
              · Generation {fork.generation}
            </strong>
            <CopyValue label="fork commit" value={fork.head_oid} />
          </div>
          {pending && (
            <p>
              Publication was accepted. Check again with Refresh comparison. If the import stays
              pending, ask the operator to reconcile repository #{repo.id}.
            </p>
          )}
          <p>Workflows cannot run on fork pull requests. Required runner checks block merging.</p>
          {user === data.author && (
            <ForkUpdate
              repo={repo}
              update={{ fork, base: data.base, number: data.number, open: data.state === "open" }}
              paused={rechecking || mismatch}
              refresh={refresh}
              published={accepted}
              dirty={setForkDirty}
            />
          )}
        </section>
      )}
      {mismatch && (
        <p role="alert" className="problem">
          The published revision or generation changed. Refresh the comparison before reviewing it.
        </p>
      )}
      {!mismatch && !paused && (!fork || !files.error) && (
        <Checkout repo={repo} pull={data.number} fork={!!fork} />
      )}
      {!merge &&
        !pending &&
        (blocked ? (
          <Problem error={blocked}>
            {fork &&
              blocked.status === 503 &&
              "The published revision is unavailable. Refresh the comparison or ask the operator to check the proposal import."}
            {permitted &&
              "Refresh the comparison before starting a thread or posting a general comment. Your draft stays here."}
          </Problem>
        ) : (
          !revision && <Loading>Loading comparison</Loading>
        ))}
      <nav ref={tabs} className="tabs review-tabs" aria-label="Review">
        <Link aria-current={patch ? "page" : undefined} to={link(path)}>
          <FilesIcon />
          Changed files{ready ? " (" + files.data!.files.length + ")" : ""}
        </Link>
        <Link aria-current={discussion ? "page" : undefined} to={link(path, "discussion")}>
          <MessagesSquare />
          Discussion ({comments.length + (conversations.data?.items.length ?? 0)})
        </Link>
        <Link aria-current={merge ? "page" : undefined} to={link(path, "merge")}>
          <GitMerge />
          Review and merge
        </Link>
      </nav>
      <LeaveGuard
        active={
          forkDirty ||
          fileDirty ||
          reviewDirty ||
          !!draft ||
          post.locked ||
          line.dirty ||
          !!dirtyThreads.length
        }
        within={root}
      />
      <div hidden={!merge}>
        {summary.error && (
          <Problem error={summary.error}>
            Could not refresh the review. Files and discussion remain available separately.
          </Problem>
        )}
        {!summary.data && !summary.error && <Loading>Loading review</Loading>}
        {!summary.data && summary.error && <button onClick={summary.retry}>Refresh review</button>}
        {summary.data && (merge || openedMerge.current) && (
          <MergeTab
            repo={repo}
            root={root}
            pull={data}
            summary={summary.data}
            stale={
              summary.refreshing ||
              !!summary.error ||
              (!!fork && (paused || mismatch || (!ready && summary.data.state === "open")))
            }
            revision={revision}
            comparison={files.generation}
            hasChanges={!!files.data?.files.length}
            changed={!!changed}
            refresh={summary.retry}
            dirty={setReviewDirty}
          />
        )}
      </div>
      {!merge && conversations.error && (
        <Problem error={conversations.error} retry={conversations.retry}>
          Could not load the latest threads.
        </Problem>
      )}
      {!merge && conversations.refreshing && <Loading>Updating threads</Loading>}
      {patch && canComment && line.composer}
      {ready && (patch || visited.current) && (
        <div hidden={!patch}>
          <Files
            root={root}
            revision={revision}
            files={files.data!.files}
            path={path}
            link={link}
            conflict={conflict}
            select={canComment ? line.select : undefined}
            locked={line.locked}
            threads={
              conversations.data?.items.filter(
                (item) => item.path === path && sameTips(item, revision),
              ) ?? []
            }
          />
        </div>
      )}
      {patch && blocked && (
        <Link className="button" to={link(path, "discussion")}>
          Read discussion
        </Link>
      )}
      <section hidden={!discussion} className="discussion">
        <article className="panel pad">
          <h2>Description</h2>
          <div className="row">
            <strong>
              <Person user={data.author} />
            </strong>
            {!fork && discussion && <Attribution path={root} />}
            <Timestamp date={data.created_at} />
          </div>
          <p>{data.body || "No description provided."}</p>
        </article>
        {discussion && <LinkedIssues root={root} repo={repo.id} />}
        {comments.map((item) => (
          <article className="panel pad" key={item.id}>
            <div className="row">
              <strong>
                <Person user={item.author} />
              </strong>
              <Timestamp date={item.created_at} />
            </div>
            <p>{item.body}</p>
            <div className="row subtle">
              From <CopyValue value={item.head_oid} label="reviewed source ID" short /> into{" "}
              <CopyValue value={item.base_oid} label="reviewed target ID" short />
            </div>
          </article>
        ))}
        {!conversations.data && !conversations.error && <Loading>Loading threads</Loading>}
        {target !== null &&
          conversations.data &&
          !conversations.data.items.some((item) => String(item.id) === target) && (
            <p className="problem" role="alert">
              This thread is unavailable. <Link to={link(path, "discussion")}>Show discussion</Link>
            </p>
          )}
        {conversations.data?.items.map((item) => (
          <Conversation
            key={item.id}
            item={item}
            root={root}
            revision={ready ? revision : undefined}
            canManage={repo.can_push}
            canComment={canComment}
            permitted={permitted}
            updating={conversations.refreshing || !!conversations.error}
            fileLink={ready && files.data!.files.includes(item.path) ? link(item.path) : undefined}
            refresh={conversations.retry}
            target={discussion && String(item.id) === target}
            dirty={dirty}
          />
        ))}
        {canComment && (
          <form
            className="panel stack pad"
            onSubmit={(e) => {
              e.preventDefault();
              const submission =
                post.attempt?.payload ??
                (ready && !moved
                  ? { body: draft, base_oid: revision.base_oid, head_oid: revision.head_oid }
                  : null);
              if (!submission) return;
              if (!draft.trim() || !validLength(draft, 16000))
                return setValidation("Enter a comment of up to 16,000 characters.");
              post.send(
                submission,
                (saved) => {
                  setPosted((current) => [...current, saved]);
                  setDraft("");
                  setWrittenFor(undefined);
                },
                conflict,
              );
            }}
          >
            <div>
              <label htmlFor="comment">Comment</label>
              <textarea
                id="comment"
                rows={5}
                readOnly={post.locked || !ready}
                value={draft}
                onChange={(event) => {
                  const value = event.target.value;
                  if (!value || !writtenFor)
                    setWrittenFor(
                      value && revision ? { ...revision, generation: fork?.generation } : undefined,
                    );
                  setDraft(value);
                  setValidation("");
                  post.clearError();
                }}
              />
            </div>
            {moved && !post.attempt && ready && (
              <div className="notice">
                The branches changed since you started writing. Review the refreshed files before
                posting.{" "}
                <button
                  type="button"
                  onClick={() => setWrittenFor({ ...revision, generation: fork?.generation })}
                >
                  Use refreshed revision
                </button>
              </div>
            )}
            {validation && (
              <div className="problem" role="alert">
                {validation}
              </div>
            )}
            <WriteProblem error={changed ? undefined : post.error} attempt={post.attempt} />
            {!ready && <div role="status">New comments require an available comparison.</div>}
            <div className="actions">
              <span role="status">{!draft && posted.length > 0 ? "Comment posted." : ""}</span>
              <button
                className="primary"
                disabled={post.pending || (!post.attempt && (!ready || moved))}
              >
                {post.pending ? "Posting…" : post.attempt ? "Retry comment" : "Post comment"}
              </button>
            </div>
          </form>
        )}
        {(discussion || fileDirty) && (
          <DiscussionFiles
            path={root}
            repo={repo}
            dirty={setFileDirty}
            targets={[
              { target: "pull", target_id: data.number, description: data.title },
              ...comments.map((item) => messageTarget("comment", item)),
              ...(conversations.data?.items.flatMap((item) => [
                messageTarget("thread", item),
                ...item.replies.map((reply) => messageTarget("reply", reply)),
              ]) ?? []),
            ]}
          />
        )}
      </section>
    </>
  );
}
