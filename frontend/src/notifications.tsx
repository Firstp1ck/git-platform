import { Link, useSearchParams } from "react-router";
import { Bell, CircleDot, GitPullRequest, MessageSquare } from "lucide-react";
import { notifications, type Contribution, positiveId, useRead } from "./api";
import { CommunityInbox } from "./community-settings";
import { useChange } from "./collaboration";
import { LeaveGuard, Loading, Problem, Timestamp, Person } from "./ui";

const event = {
  issue: "opened an issue",
  issue_comment: "commented on an issue",
  pull: "opened a pull request",
  comment: "commented on a pull request",
  thread: "started a review thread",
  reply: "replied to a review thread",
};
function destination(item: Contribution) {
  const repo = "/repos/" + item.repo_id;
  if (item.kind === "issue" || item.kind === "issue_comment")
    return repo + "/issues/" + item.number;
  return (
    repo +
    "/pulls/" +
    item.number +
    "?tab=discussion" +
    (item.thread_id ? "&thread=" + item.thread_id : "")
  );
}

export function Notifications() {
  const [params] = useSearchParams();
  const community = params.get("state") === "community";
  const done = params.get("state") === "done";
  const state = done ? "done" : "inbox";
  const before = params.get("before");
  const first = "/notifications?state=" + state;
  const page = first + (before && positiveId.test(before) ? "&before=" + before : "");
  return (
    <>
      <div className="heading">
        <h1>Notifications</h1>
      </div>
      <nav className="tabs" aria-label="Notifications">
        <Link aria-current={!done && !community ? "page" : undefined} to="/notifications">
          Inbox
        </Link>
        <Link aria-current={done ? "page" : undefined} to="/notifications?state=done">
          Done
        </Link>
        <Link aria-current={community ? "page" : undefined} to="/notifications?state=community">
          Community
        </Link>
      </nav>
      {community ? <CommunityInbox /> : <Page key={page} path={page} first={first} done={done} />}
    </>
  );
}

function Page({ path, first, done }: { path: string; first: string; done: boolean }) {
  const { data, error, retry } = useRead(path, notifications);
  const { change, feedback, locked } = useChange(retry, (problem) => {
    if (problem.code === "not_found" || problem.code === "forbidden") retry();
  });
  const action = done ? "Restore" : "Done";
  return (
    <div className="stack">
      <LeaveGuard active={locked} />
      {feedback}
      <section className="panel">
        {error ? (
          <Problem error={error} retry={retry} />
        ) : !data ? (
          <Loading>Loading notifications</Loading>
        ) : !data.items.length ? (
          <div className="empty">
            <Bell />
            <h2>
              {path !== first
                ? "No older notifications"
                : done
                  ? "Nothing marked done"
                  : "Your inbox is empty"}
            </h2>
            <p>
              {done
                ? "Items you mark done will appear here."
                : "New activity on your issues and reviews will appear here."}
            </p>
          </div>
        ) : (
          data.items.map((item) => (
            <div className="entry row notification" key={item.id}>
              <ContributionLinks item={item} />
              <button
                className="push"
                disabled={locked}
                onClick={() =>
                  change(
                    "/notifications/" + item.id + "/state",
                    { state: done ? "inbox" : "done" },
                    action + " for notification #" + item.id,
                  )
                }
              >
                {action}
              </button>
            </div>
          ))
        )}
      </section>
      <nav className="row" aria-label="Notification pages">
        {path !== first && <Link to={first}>Newest</Link>}
        {data?.next && (
          <Link className="button push" to={first + "&before=" + data.next}>
            Older
          </Link>
        )}
      </nav>
    </div>
  );
}

export function ContributionLinks({ item }: { item: Contribution }) {
  return (
    <>
      {item.kind === "issue" ? (
        <CircleDot />
      ) : item.kind === "pull" ? (
        <GitPullRequest />
      ) : (
        <MessageSquare />
      )}
      <div>
        <div className="subtle">
          {item.owner} / {item.repo}
        </div>
        <Link to={destination(item)}>
          <strong>
            #{item.number} {item.title}
          </strong>
        </Link>
        <div className="row subtle">
          <Person user={item.actor} /> {event[item.kind]} · <Timestamp date={item.created_at} />
        </div>
      </div>
    </>
  );
}
