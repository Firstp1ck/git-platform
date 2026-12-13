import { useState } from "react";
import { Link, useSearchParams } from "react-router";
import { GitPullRequest, MessagesSquare } from "lucide-react";
import { ack, useRead, useWrite } from "./api";
import { unsupported } from "./automation";
import { events, timeline, useCommunity } from "./community";
import { cursor } from "./routes";
import { LeaveGuard, Loading, Pages, Person, Problem, Timestamp, WriteProblem } from "./ui";

export function CommunitySettings({ root }: { root: string }) {
  const { data, error, retry, paused } = useCommunity(root);
  const save = useWrite(root + "/community", ack, true, !!data?.can_administer);
  const [outside, setOutside] = useState<boolean>();
  const [saved, setSaved] = useState(false);
  if (unsupported(error))
    return <p className="notice">Community settings are unavailable on this older server.</p>;
  if (!data)
    return error ? (
      <Problem error={error} retry={retry} />
    ) : (
      <Loading>Loading community settings</Loading>
    );
  if (!data.can_administer) return <p role="alert">Only the owner can change participation.</p>;
  const dirty = outside !== undefined && outside !== data.outside;
  return (
    <section className="form-page">
      <h1>Community</h1>
      <form
        className="panel pad stack community-frame"
        onSubmit={(e) => {
          e.preventDefault();
          if (paused || (!dirty && !save.attempt)) return;
          setSaved(false);
          save.send(
            save.attempt?.payload ?? { outside: String(outside), version: String(data.version) },
            () => {
              setSaved(true);
              setOutside(undefined);
              retry();
            },
            (problem) => {
              if (problem.code === "community_changed") {
                setOutside(undefined);
                retry();
              }
            },
          );
        }}
      >
        <LeaveGuard active={dirty || save.locked} />
        <label className="row check">
          <input
            type="checkbox"
            checked={outside ?? data.outside}
            disabled={paused || save.locked}
            onChange={(e) => {
              setOutside(e.target.checked === data.outside ? undefined : e.target.checked);
              setSaved(false);
              save.clearError();
            }}
          />
          Allow outside contributions
        </label>
        <p>
          When this repository is public, signed-in visitors can start and reply to discussions,
          propose revisions from their own direct forks and comment on their own proposals. They get
          no push access.
        </p>
        <p>
          Turning this off stops outside participation and all new fork submissions and updates.
          Existing discussions and published history stay available to repository readers.
        </p>
        {data.visibility === "private" && (
          <p className="notice">
            Only members can participate now. This setting takes effect if you make the repository
            public.
          </p>
        )}
        {error && <Problem error={error} retry={retry} />}
        <WriteProblem {...save} />
        {saved && <span role="status">Community settings saved.</span>}
        <button className="primary" disabled={paused || save.pending || (!dirty && !save.attempt)}>
          {save.pending
            ? "Saving…"
            : save.attempt
              ? "Retry original change"
              : "Save community settings"}
        </button>
      </form>
    </section>
  );
}

export function CommunityInbox() {
  const [query] = useSearchParams();
  const before = cursor(query);
  const { data, error, retry } = useRead(
    "/community-inbox" + (before ? "?before=" + before : ""),
    timeline,
  );
  if (unsupported(error))
    return <p className="notice">The community timeline is unavailable on this older server.</p>;
  if (error) return <Problem error={error} retry={retry} />;
  if (!data) return <Loading>Loading community activity</Loading>;
  return (
    <>
      <section aria-label="Community activity" className="panel community-frame">
        {!data.items.length && (
          <div className="empty">
            <MessagesSquare />
            <h2>{before ? "No older activity" : "No community activity yet"}</h2>
            <p>Discussion replies, accepted answers and fork contributions will appear here.</p>
          </div>
        )}
        {data.items.map((item) => {
          const pull = item.kind.startsWith("fork_");
          const root = "/repos/" + item.repo_id;
          return (
            <div className="entry row notification" key={item.id}>
              {pull ? <GitPullRequest /> : <MessagesSquare />}
              <div>
                <div className="row">
                  <Person user={item.actor} /> {events[item.kind]}{" "}
                  <Timestamp date={item.created_at} />
                </div>
                <Link
                  to={
                    root +
                    (pull ? "/pulls/" : "/discussions/") +
                    item.number +
                    (item.kind === "fork_comment" ? "?tab=discussion" : "")
                  }
                >
                  Repository #{item.repo_id} · {pull ? "Pull request" : "Discussion"} #{item.number}
                </Link>
              </div>
            </div>
          );
        })}
      </section>
      <Pages
        path="/notifications?state=community"
        before={before}
        next={data.next}
        label="Community pages"
      />
    </>
  );
}
