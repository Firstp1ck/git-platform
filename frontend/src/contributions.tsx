import { useContext, useState } from "react";
import { Link, useParams, useSearchParams } from "react-router";
import { Access, ack, positiveId, type Repo, useRead, useWrite } from "./api";
import { unsupported } from "./automation";
import { contribution, contributions, states } from "./integrations";
import { cursor, pageLink } from "./routes";
import {
  CopyValue,
  LeaveGuard,
  Loading,
  Missing,
  Pages,
  Person,
  Problem,
  Timestamp,
  useConfirmation,
  WriteProblem,
} from "./ui";

function useList(repo: Repo) {
  const [query] = useSearchParams();
  const root = "/repos/" + repo.id;
  const path = root + "/contributions";
  const api = root + "/integrations/contributions";
  const state = states.find((v) => v === query.get("state"));
  const before = cursor(query);
  const filters = new URLSearchParams(state ? { state } : {});
  const suffix = pageLink("", filters, before);
  return { root, path, api, state, before, filters, suffix };
}

export function Contributions({ repo }: { repo: Repo }) {
  const { generation, checking } = useContext(Access);
  const { root, path, api, state, before, filters, suffix } = useList(repo);
  const { data, error, retry } = useRead(api + suffix, contributions, false, null, {
    version: generation,
  });
  return (
    <div className="integrations stack" hidden={checking}>
      <div className="row">
        <h1>Declared contributions</h1>
        <Link className="push" to={root + "/issues"}>
          Issues
        </Link>
        <Link to={root + "/pulls"}>Pull requests</Link>
      </div>
      <span>
        {repo.can_administer
          ? "Review submissions from all sponsors."
          : "Only your own submissions are shown."}{" "}
        Pending work stays out of public discussion.
      </span>
      <section className="panel">
        <div className="toolbar row">
          <nav className="choices" aria-label="Contribution state">
            {["all", ...states].map((value) => (
              <Link
                key={value}
                aria-current={value === (state ?? "all") ? "page" : undefined}
                to={path + (value === "all" ? "" : "?state=" + value)}
              >
                {value[0]!.toUpperCase() + value.slice(1)}
              </Link>
            ))}
          </nav>
          <button className="push" onClick={retry}>
            Refresh contributions
          </button>
        </div>
        {error ? (
          <Problem error={error} retry={retry}>
            {unsupported(error) && "Declared contributions are unavailable on this server."}
          </Problem>
        ) : !data ? (
          <Loading>Loading contributions</Loading>
        ) : !data.items.length ? (
          <div className="empty">
            {state || before ? "No contributions on this page." : "No declared contributions yet."}
          </div>
        ) : (
          data.items.map((item) => (
            <article key={item.id} className="entry row">
              <div>
                <Link to={path + "/" + item.id + suffix}>
                  <strong>
                    #{item.id} {item.title}
                  </strong>
                </Link>
                <div className="row subtle">
                  {item.kind === "pull" ? "Pull request" : "Issue"} · <Person user={item.sponsor} />{" "}
                  · <code>{item.tool}</code> · <Timestamp date={item.created_at} />
                </div>
              </div>
              <strong className="push">{item.state}</strong>
            </article>
          ))
        )}
      </section>
      <Pages
        path={pageLink(path, filters, null)}
        before={before}
        next={data?.next}
        label="Contribution pages"
      />
    </div>
  );
}

export function ContributionPage({ repo }: { repo: Repo }) {
  const { proposal } = useParams();
  if (!proposal || !positiveId.test(proposal)) return <Missing />;
  return (
    <Detail key={proposal + "/" + repo.role + "/" + repo.can_push} repo={repo} id={proposal} />
  );
}

function Detail({ repo, id }: { repo: Repo; id: string }) {
  const { generation, checking, user } = useContext(Access);
  const { root, path, api, suffix } = useList(repo);
  const detail = api + "/" + id;
  const { data, error, retry } = useRead(detail, contribution, false, null, {
    version: generation,
  });
  const decide = useWrite(detail + "/decide", ack, true);
  const decision = useConfirmation<"accept" | "reject">();
  const choice = decision.choice;
  const [message, notify] = useState("");
  const [stale, setStale] = useState(false);
  const owner = repo.can_administer;
  const mayReject =
    data &&
    (owner ||
      (data.sponsor === user && (data.kind === "pull" ? repo.can_push : repo.can_collaborate)));
  const kind = data?.kind === "pull" ? "pull request" : "issue";
  const reject = owner ? "Reject" : "Withdraw";
  function submit() {
    if (
      !decide.attempt &&
      (!choice ||
        data?.state !== "pending" ||
        !mayReject ||
        (choice === "accept" && (!owner || stale)))
    )
      return;
    decide.send(
      decide.attempt?.payload ?? { decision: choice! },
      () => {
        decision.dismiss();
        notify("Decision recorded.");
        retry();
      },
      (e) => {
        if (e.code === "contribution_stale") {
          setStale(true);
          decision.dismiss();
        }
        if (["not_found", "contribution_decided"].includes(e.code)) {
          decision.dismiss();
          retry();
        }
      },
    );
  }
  return (
    <section className="integrations form-page stack" hidden={checking}>
      <Link to={path + suffix}>Back to contributions</Link>
      <h1>Contribution #{id}</h1>
      <LeaveGuard active={decide.locked} />
      {message && <span role="status">{message}</span>}
      {error ? (
        <Problem error={error} retry={retry}>
          This contribution may be unavailable or outside your current permissions.
        </Problem>
      ) : !data ? (
        <Loading>Loading contribution</Loading>
      ) : (
        <article className="panel pad stack">
          <div className="row">
            <h2>{data.title}</h2>
            <strong className="push">{data.state}</strong>
          </div>
          <div className="row">
            Sponsored by <Person user={data.sponsor} /> · <code>{data.tool}</code> ·{" "}
            <Timestamp date={data.created_at} />
          </div>
          <span>
            Proposed {kind} · {data.visibility} repository
          </span>
          {data.head && data.head_oid && data.base && data.base_oid && (
            <>
              <div>
                From <bdi>{data.head}</bdi>{" "}
                <CopyValue label="source commit ID" value={data.head_oid} />
              </div>
              <div>
                Into <bdi>{data.base}</bdi>{" "}
                <CopyValue label="target commit ID" value={data.base_oid} />
              </div>
            </>
          )}
          <p className="body">{data.body || "No description provided."}</p>
          {data.state === "accepted" && data.number && (
            <Link to={root + "/" + data.kind + "s/" + data.number}>
              View {kind} #{data.number}
            </Link>
          )}
          {data.state === "pending" && mayReject && !decide.locked && (
            <>
              {stale && (
                <span className="notice">
                  Publication is blocked. You can still reject this submission or refresh to recheck
                  it.
                </span>
              )}
              <div hidden={!!choice} className="row">
                {owner && (
                  <button
                    className="primary"
                    disabled={stale}
                    onClick={(e) => decision.open("accept", e.currentTarget)}
                  >
                    Publish {kind}
                  </button>
                )}
                <button onClick={(e) => decision.open("reject", e.currentTarget)}>
                  {reject} contribution
                </button>
              </div>
              {choice && (
                <div
                  className="stack notice"
                  onKeyDown={(e) => {
                    if (e.key === "Escape") decision.dismiss();
                  }}
                >
                  <span>
                    {choice === "accept"
                      ? "Publish this " +
                        kind +
                        " as " +
                        data.sponsor +
                        " in the " +
                        data.visibility +
                        " repository with the " +
                        data.tool +
                        " label?"
                      : reject +
                        " contribution #" +
                        id +
                        " permanently? It cannot be published later."}
                  </span>
                  <div className="row">
                    <button ref={decision.cancel} onClick={decision.dismiss}>
                      Cancel
                    </button>
                    <button className="primary" onClick={submit}>
                      {choice === "accept"
                        ? "Confirm publication"
                        : owner
                          ? "Confirm rejection"
                          : "Confirm withdrawal"}
                    </button>
                  </div>
                </div>
              )}
            </>
          )}
        </article>
      )}
      {decide.pending && <Loading>Recording decision</Loading>}
      <WriteProblem {...decide} />
      {decide.attempt && (
        <button onClick={submit}>
          Retry original decision ({decide.attempt.payload.decision})
        </button>
      )}
      <button
        disabled={decide.pending}
        onClick={() => {
          decision.dismiss();
          setStale(false);
          if (!decide.attempt) decide.clearError();
          retry();
        }}
      >
        Refresh contribution
      </button>
    </section>
  );
}
