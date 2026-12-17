import { useContext, useLayoutEffect, useRef, useState } from "react";
import { Link, useNavigate, useParams } from "react-router";
import { Access, Failure, request, useRead, type Repo } from "./api";
import { keepsAttempt } from "./action-approval";
import { expired, runArtifacts } from "./action-artifacts";
import {
  assetReceipt,
  eligible,
  matching,
  promotionBody,
  refusal,
  type Target,
} from "./action-promote";
import { runDetail } from "./action-runs";
import { Refresh } from "./actions";
import { releases } from "./distribution";
import { validLogId } from "./routes";
import { CopyValue, LeaveGuard, Loading, Missing } from "./ui";

type Attempt = { target: Target; body: ReturnType<typeof promotionBody> };
type Outcome =
  | { phase: "pending" | "unknown"; attempt: Attempt }
  | { phase: "refused"; message: string }
  | { phase: "recorded"; asset: number; release: number };

export function ActionPromotePage({ repo }: { repo: Repo }) {
  const { id, runId, artifactId } = useParams();
  const { user } = useContext(Access);
  if (
    !id ||
    !runId ||
    !artifactId ||
    ![id, runId, artifactId].every(validLogId) ||
    String(repo.id) !== id
  )
    return <Missing />;
  if (!user || repo.role === "visitor" || !repo.can_push)
    return <p role="alert">Write access is required to add a release asset.</p>;
  return (
    <Promotion
      key={[user, id, runId, artifactId].join(":")}
      repo={repo}
      runId={runId}
      artifactId={Number(artifactId)}
    />
  );
}

type Source = { repo: Repo; runId: string; artifactId: number };

function Promotion({ repo, runId, artifactId }: Source) {
  const { checking, generation, csrf, fail, checkPermissions } = useContext(Access);
  const root = "/repos/" + repo.id;
  const runPath = root + "/actions/runs/" + runId;
  const [outcome, setOutcome] = useState<Outcome>();
  const active = useRef<AbortController | null>(null);
  useLayoutEffect(
    () => () => {
      active.current?.abort();
    },
    [],
  );
  async function send(attempt: Attempt, retry: boolean) {
    if (active.current || checking) return;
    const controller = new AbortController();
    active.current = controller;
    setOutcome({ phase: "pending", attempt });
    try {
      const result = await request(
        runPath + "/artifacts/" + artifactId + "/promote",
        assetReceipt,
        { post: attempt.body, csrf, signal: controller.signal },
      );
      if (!controller.signal.aborted)
        setOutcome({ phase: "recorded", asset: result.id, release: attempt.target.release.id });
    } catch (error) {
      if (controller.signal.aborted) return;
      if (!(error instanceof Failure)) throw error;
      fail(error);
      if (keepsAttempt(error, retry)) setOutcome({ phase: "unknown", attempt });
      else {
        setOutcome({ phase: "refused", message: refusal(error) });
        checkPermissions?.();
      }
    } finally {
      active.current = null;
    }
  }
  const attempt = outcome && "attempt" in outcome ? outcome.attempt : undefined;
  return (
    <div className="automation action-policies distribution stack policy-path">
      <LeaveGuard
        active={!!attempt}
        message="Leaving discards the request ID. The copy may already exist. Check the release before submitting again."
      />
      {!checking && (
        <>
          <div className="row">
            <Link to={runPath}>Back to run ID {runId}</Link>
            <Refresh className="push" label="Refresh review" />
          </div>
          <h1>Add to release</h1>
          {outcome?.phase === "recorded" ? (
            <p className="notice" role="status">
              The server recorded asset #{outcome.asset} on{" "}
              <Link to={root + "/releases/" + outcome.release}>release #{outcome.release}</Link>.
              Check the release for current availability.
            </p>
          ) : attempt ? (
            <section className="panel pad stack">
              <Details target={attempt.target} runId={runId} />
              <div className="row">
                Request ID <CopyValue label="request ID" value={attempt.body.request_id} />
              </div>
              {outcome?.phase === "pending" ? (
                <Loading>Adding release asset</Loading>
              ) : (
                <>
                  <p role="alert">
                    Publication outcome unknown. The server may already have recorded this copy.
                    Retry sends the same request ID and reviewed details. If the first request
                    failed, retry can publish the copy.
                  </p>
                  {repo.visibility !== attempt.target.visibility && (
                    <p className="notice">
                      The repository is now {repo.visibility}. Retry keeps the original visibility.
                    </p>
                  )}
                  <button className="primary" onClick={() => void send(attempt, true)}>
                    Retry original request
                  </button>
                </>
              )}
            </section>
          ) : (
            <>
              {outcome?.phase === "refused" && (
                <p role="alert">Publication refused. {outcome.message}</p>
              )}
              <Review
                key={generation}
                repo={repo}
                runId={runId}
                artifactId={artifactId}
                runPath={runPath}
                publish={(attempt) => void send(attempt, false)}
              />
            </>
          )}
        </>
      )}
    </div>
  );
}

function Review({
  repo,
  runId,
  artifactId,
  runPath,
  publish,
}: Source & { runPath: string; publish: (attempt: Attempt) => void }) {
  const navigate = useNavigate();
  const [before, page] = useState<number | null>(null);
  const [selection, select] = useState<number>();
  const [confirmed, confirm] = useState(false);
  const [elapsed, expire] = useState(false);
  const run = useRead(runPath, runDetail);
  const passed = run.data?.id === Number(runId) && run.data.status === "succeeded";
  const listing = useRead(passed ? runPath + "/artifacts" : null, runArtifacts);
  const row = listing.data?.items.find((item) => item.id === artifactId);
  const available =
    run.data &&
    row &&
    !elapsed &&
    eligible(run.data, row) &&
    !listing.data?.items.some((item) => item.attempt_number > run.data!.attempt_count);
  const list = useRead(
    available ? "/repos/" + repo.id + "/releases" + (before ? "?before=" + before : "") : null,
    releases,
  );
  useLayoutEffect(() => {
    if (!row) return;
    let timer: number;
    const date = Date.parse(row.expires_at);
    function check() {
      const remaining = date - Date.now();
      if (remaining <= 0) expire(true);
      else timer = window.setTimeout(check, Math.min(remaining, 2147483647));
    }
    check();
    return () => window.clearTimeout(timer);
  }, [row]);
  useLayoutEffect(() => {
    function cancel(event: KeyboardEvent) {
      if (event.key === "Escape" && !event.defaultPrevented) navigate(runPath);
    }
    window.addEventListener("keydown", cancel);
    return () => window.removeEventListener("keydown", cancel);
  }, [navigate, runPath]);
  if (run.error || listing.error || list.error)
    return (
      <p role="alert">
        Could not load {run.error ? "the run" : listing.error ? "artifacts" : "releases"}. Check
        server support or refresh the review.
      </p>
    );
  if (!run.data || (passed && !listing.data)) return <Loading>Checking run and artifact</Loading>;
  if (!passed || !row || !available)
    return (
      <p role="alert">
        Artifact #{artifactId} is missing, expired or ineligible. Check the exact output on a
        passing run.
      </p>
    );
  if (!list.data) return <Loading>Finding releases</Loading>;
  const choices = matching(list.data, before, run.data.source_commit);
  if (!choices) return <p role="alert">Invalid release page. Refresh the review.</p>;
  const release = choices.find((item) => item.id === selection);
  const target = release && { artifact: row, release, visibility: repo.visibility };
  function choose(id?: number) {
    select(id);
    confirm(false);
  }
  function change(cursor: number | null) {
    choose();
    page(cursor);
  }
  function submit() {
    if (!target || !confirmed) return;
    if (expired(target.artifact)) return expire(true);
    publish({ target, body: promotionBody(target, crypto.randomUUID()) });
  }
  return (
    <>
      <section className="panel pad stack">
        <h2>Releases at the tested commit</h2>
        <code>{run.data.source_commit}</code>
        {!choices.length && <p role="status">No matching releases on this page.</p>}
        {choices.map((item) => (
          <label className="check row" key={item.id}>
            <input
              type="radio"
              name="release"
              checked={selection === item.id}
              onChange={() => choose(item.id)}
            />
            <span>
              #{item.id} · <bdi>{item.title}</bdi> · <bdi>{item.source.name}</bdi>
            </span>
          </label>
        ))}
        <div className="row">
          {before && <button onClick={() => change(null)}>Newest releases</button>}
          {list.data.next && (
            <button onClick={() => change(list.data!.next)}>Older releases</button>
          )}
        </div>
      </section>
      {target && (
        <section className="panel pad stack">
          <h2>Review release asset</h2>
          <Details target={target} runId={runId} />
          <p className="notice">
            {repo.visibility === "public"
              ? "Anyone can download this public copy. Making the repository private later cannot recall downloads."
              : "Only members can download this private copy now. Making the repository public later shares it with everyone."}{" "}
            This separate copy survives artifact expiry. After withdrawal, the filename stays
            reserved and metadata and downloaded copies remain.
          </p>
          <label className="check row">
            <input
              type="checkbox"
              checked={confirmed}
              onChange={(event) => confirm(event.target.checked)}
            />
            Confirm {repo.visibility} publication
          </label>
          {!crypto.randomUUID && (
            <p role="alert">Open this site over HTTPS or on loopback to generate a request ID.</p>
          )}
        </section>
      )}
      <div className="row">
        <button onClick={() => navigate(runPath)}>Cancel</button>
        {target && (
          <button className="primary" disabled={!confirmed || !crypto.randomUUID} onClick={submit}>
            Publish release asset
          </button>
        )}
      </div>
    </>
  );
}

function Details({
  target: { artifact, release, visibility },
  runId,
}: {
  target: Target;
  runId: string;
}) {
  return (
    <div className="stack tight">
      <strong>
        Release #{release.id} · <bdi>{release.title}</bdi> · Tag <bdi>{release.source.name}</bdi>
      </strong>
      <span>
        Commit <code>{release.source.commit}</code>
      </span>
      <span>
        Run ID {runId} · Artifact #{artifact.id} · {visibility} repository at review
      </span>
      <span>
        <bdi>{artifact.name}</bdi> · {artifact.size.toLocaleString()} bytes
      </span>
      <span>
        SHA-256 <code>{artifact.sha256}</code>
      </span>
    </div>
  );
}
