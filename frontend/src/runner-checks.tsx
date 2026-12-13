import { useContext } from "react";
import { Link } from "react-router";
import { Access, useRead, type Fork, type Repo } from "./api";
import { runnerChecks, unsupported, workflows } from "./automation";
import { pin, type ReviewSummary } from "./landing";
import { Loading, Problem } from "./ui";
import { Dispatch } from "./workflows";

export function RunnerChecks({
  root,
  repo,
  pull,
  summary,
  stale,
  paused,
  refresh,
  dirty,
}: {
  root: string;
  repo: Repo;
  pull: { number: number; base: string; fork?: Fork };
  summary: ReviewSummary;
  stale: boolean;
  paused: boolean;
  refresh: () => void;
  dirty: (v: boolean) => void;
}) {
  const { generation, checking } = useContext(Access);
  const repository = "/repos/" + repo.id;
  const results = useRead(root + "/runner-checks", runnerChecks, false, null, {
    version: generation,
  });
  const list = useRead(
    !pull.fork && repo.can_push && results.data && summary.state === "open" && summary.revision
      ? repository + "/automation/workflows"
      : null,
    workflows,
    false,
    null,
    { version: generation },
  );
  const pair = pin(summary);
  const current = results.data;
  const matches =
    current &&
    current.generation === summary.generation &&
    current.revision?.head_oid === summary.revision?.head_oid &&
    current.revision?.base_oid === summary.revision?.base_oid &&
    current.revision?.merge_base_oid === summary.revision?.merge_base_oid;
  const ready = !!matches && !stale && !checking;

  return (
    <section className="panel pad stack runner-checks">
      <h2>Required runner checks</h2>
      {unsupported(results.error) ? (
        <span>Runner checks are unavailable on this server.</span>
      ) : results.error ? (
        <Problem error={results.error} retry={refresh} />
      ) : !current || stale || checking ? (
        <Loading>Checking runner results</Loading>
      ) : !matches ? (
        <span role="alert">
          The review and runner results describe different revisions. Refresh the review.
        </span>
      ) : !current.items.length ? (
        <span>No runner checks required.</span>
      ) : (
        current.items.map((item) => (
          <div key={item.name} className="merge-row row">
            <code>{item.name}</code> · Revision #{item.workflow_id}
            <strong className={item.enabled && item.status === "success" ? "new" : "old"}>
              {item.enabled
                ? (item.status?.replaceAll("_", " ") ?? "missing")
                : "disabled or incompatible"}
            </strong>
            {item.run_id && (
              <Link to={repository + "/runs/" + item.run_id}>Run #{item.run_id}</Link>
            )}
          </div>
        ))
      )}
      {list.error && <Problem error={list.error} retry={refresh} />}
      {pull.fork && !!current?.items.length && (
        <p className="notice">
          These checks cannot run on a fork revision. Branch protection blocks merging while they
          are required.
        </p>
      )}
      {!pull.fork && repo.can_push && (
        <Dispatch
          root={repository}
          items={ready && pair && summary.state === "open" ? (list.data?.items ?? []) : []}
          pull={
            pair
              ? { ...pair, number: pull.number, base: pull.base, path: root + "/runs" }
              : undefined
          }
          paused={paused || !ready || !pair || !list.data}
          dirty={dirty}
          refresh={refresh}
        />
      )}
    </section>
  );
}
