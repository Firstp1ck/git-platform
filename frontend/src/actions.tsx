import { useContext, useEffect, useRef, useState } from "react";
import { Link, useParams, useSearchParams } from "react-router";
import { RefreshCw } from "lucide-react";
import { Access, positiveId, useRead, type Repo } from "./api";
import { unsupported } from "./automation";
import {
  consistentHistory,
  historyPage,
  policies,
  policy,
  shortSha,
  type HistoryPage,
  type Policy,
  type PolicySummary,
} from "./action-policy";
import { emptyDraft, PreviewWorkflow, type PreviewDraft } from "./actions-preview";
import { useApproval } from "./actions-approve";
import { DisableOffer, DisableStatus, useDisable } from "./actions-disable";
import { disableTarget, type DisableTarget } from "./action-disable";
import { undispatchable } from "./action-dispatch";
import { cursor } from "./routes";
import { CopyValue, LeaveGuard, Loading, Missing, Pages, Person, Problem, Timestamp } from "./ui";
import "./actions.css";

const approvalNote =
  "Approval records the revision and dependencies the owner reviewed. It does not show whether a runner is available or that a run will start.";

function State({ item }: { item: PolicySummary }) {
  return (
    <strong className={"outcome " + (item.enabled ? "success" : "disabled")}>
      {item.enabled ? "Approved" : "Disabled"}
    </strong>
  );
}
function Triggers({ values }: { values: string[] }) {
  return <>{values.length ? values.join(", ") : "No triggers"}</>;
}
/** Starts a permission check, which re-reads the page once access is confirmed. */
export function Refresh({ label, className }: { label: string; className?: string }) {
  const { checking, checkPermissions } = useContext(Access);
  return (
    <button
      className={className}
      onClick={() => {
        if (!checking) checkPermissions?.();
      }}
      aria-disabled={checking}
    >
      <RefreshCw />
      {label}
    </button>
  );
}

/** The one policy confirmation open on the list, if any. */
type Confirm = { kind: "approve" } | { kind: "disable"; target: DisableTarget } | null;

/** Latest Actions policy per workflow path. Callers must render it only for confirmed members. */
export function ActionsList({ repo }: { repo: Repo }) {
  const root = "/repos/" + repo.id;
  const { generation, checking, user } = useContext(Access);
  // A request made during a permission check could show data the check is about to revoke.
  const list = useRead(checking ? null : root + "/actions", policies, true, null, {
    version: generation,
  });
  const legacy = unsupported(list.error);
  // The server lets any administrator validate; the web preview stays with the owner.
  const owner = !checking && !!user && repo.role === "owner" && repo.can_administer;
  // Required jobs belong to administrators; the page confirms access again before any read.
  const admin = !checking && !!user && repo.role !== "visitor" && repo.can_administer;
  // Any confirmed writer may start a manual run; the dispatch page checks the list again.
  const pusher = !checking && !!user && repo.role !== "visitor" && repo.can_push;
  // Drafts survive a permission refresh but never pass to another account or a confirmed non-owner.
  const [saved, setSaved] = useState<{
    user: string | null;
    draft: PreviewDraft;
  }>({
    user,
    draft: emptyDraft,
  });
  const draft = saved.user === user ? saved.draft : emptyDraft;
  const setDraft = (update: (previous: PreviewDraft) => PreviewDraft) =>
    setSaved((previous) => ({
      user,
      draft: update(previous.user === user ? previous.draft : emptyDraft),
    }));
  const denied = !checking && !owner;
  useEffect(() => {
    if (denied) setSaved({ user, draft: emptyDraft });
  }, [denied, user]);
  // Approval and disablement share one writer so the page never sends both at once.
  const writer = useRef<string | null>(null);
  const [epoch, setEpoch] = useState(0);
  const approval = useApproval({ root, denied, refresh: list.retry, writer });
  const disablement = useDisable({
    root,
    denied,
    refresh: list.retry,
    writer,
    settled: () => setEpoch((n) => n + 1),
  });
  // A confirmation never outlives the permission check or account it opened under.
  const [opened, setOpened] = useState<{ stamp: string; confirm: Confirm }>({
    stamp: "",
    confirm: null,
  });
  const stamp = generation + "\0" + user;
  const confirm = opened.stamp === stamp ? opened.confirm : null;
  const setConfirm = (update: (previous: Confirm) => Confirm) =>
    setOpened((previous) => ({
      stamp,
      confirm: update(previous.stamp === stamp ? previous.confirm : null),
    }));
  // Every list refresh starts a permission check, which closes the confirmation.
  // A row ID names one immutable revision, so an open confirmation cannot
  // follow a newer row; the server refuses a replaced target with a conflict.
  const disabling = confirm?.kind === "disable" ? confirm.target : null;
  const busy = approval.locked || disablement.locked;
  function confirmDisable(target: DisableTarget) {
    if (busy || !owner) return;
    setConfirm(() => null);
    approval.clear();
    disablement.submit(target);
  }
  return (
    <div className="automation action-policies stack">
      <LeaveGuard
        active={busy}
        message={
          disablement.locked
            ? "Leaving discards this disablement and its request ID. The server may still record it, so check the policy list before disabling again."
            : "Leaving discards this approval and its request ID. The server may still record it, so check the policy list before approving again."
        }
      />
      <div className="heading">
        <h1>Actions</h1>
        <div className="row">
          <Link to={root + "/actions/runs"}>Actions runs</Link>
          <Link to={root + "/runs"}>Runs</Link>
          {!checking && user && repo.role !== "visitor" && (
            <>
              <Link to={root + "/actions/deployments"}>Deployments</Link>
              <Link to={root + "/actions/caches"}>Caches</Link>
              <Link to={root + "/actions/environments"}>Environments</Link>
              <Link to={root + "/actions/variables"}>Variables</Link>
              <Link to={root + "/actions/secrets"}>Secrets</Link>
            </>
          )}
          {admin && <Link to={root + "/actions/requirements"}>Required jobs</Link>}
          {repo.can_administer && (
            <Link to={root + "/settings?tab=automation"}>Automation settings</Link>
          )}
          <Refresh label="Refresh policies" />
        </div>
      </div>
      <p className="hint">YAML workflow policies, latest version per path. {approvalNote}</p>
      {legacy ? (
        <p className="notice" role="status">
          Actions policies are unavailable on this server. Runs and automation settings remain
          available.
        </p>
      ) : (
        list.error && <Problem error={list.error} retry={list.retry} />
      )}
      {!list.data && !list.error && <Loading>Loading Actions policies</Loading>}
      {/* A list outage must not hide a confirmed owner's retry or receipt. */}
      {owner && disablement.slot && (
        <DisableStatus disablement={{ ...disablement, slot: disablement.slot }} root={root} />
      )}
      {owner && (list.data || approval.slot) && (
        <PreviewWorkflow
          key={generation + "\0" + user}
          root={root}
          paths={list.data?.items.map((item) => item.path) ?? []}
          draft={draft}
          setDraft={setDraft}
          approval={approval}
          confirming={confirm?.kind === "approve"}
          setConfirming={(open) =>
            setConfirm((previous) =>
              open ? { kind: "approve" } : previous?.kind === "approve" ? null : previous,
            )
          }
          epoch={epoch}
          blocked={disablement.locked}
        />
      )}
      {list.data && (
        <section className="panel action-policy-rows" aria-label="Actions policies">
          {!list.data.items.length ? (
            <p className="pad">No Actions policies approved yet.</p>
          ) : (
            list.data.items.map((item) => (
              <article className="run-item" key={item.id}>
                <State item={item} />
                <div className="stack tight">
                  <Link to={root + "/actions/" + item.id}>
                    <strong>
                      <bdi className="policy-path" id={"policy-path-" + item.id}>
                        {item.path}
                      </bdi>
                    </strong>
                  </Link>
                  <span>
                    Version {item.version} · Policy #{item.id}
                  </span>
                  <span className="subtle">
                    Triggers <Triggers values={item.triggers} />
                  </span>
                  {pusher && !undispatchable(item) && (
                    <span>
                      <Link
                        to={root + "/actions/" + item.id + "/dispatch"}
                        aria-describedby={"policy-path-" + item.id}
                      >
                        Run workflow
                      </Link>
                    </span>
                  )}
                </div>
                <div className="stack tight">
                  <span>
                    Commit{" "}
                    <code title={item.source_commit} aria-label={"Commit " + item.source_commit}>
                      {shortSha(item.source_commit)}
                    </code>
                  </span>
                  <span className="subtle">
                    {item.author} · <Timestamp date={item.created_at} />
                  </span>
                </div>
                {owner && item.enabled && (
                  <DisableOffer
                    target={disabling?.id === item.id ? disabling : disableTarget(item)}
                    confirming={disabling?.id === item.id}
                    setConfirming={(open) =>
                      setConfirm((previous) =>
                        open
                          ? { kind: "disable", target: disableTarget(item) }
                          : previous?.kind === "disable" && previous.target.id === item.id
                            ? null
                            : previous,
                      )
                    }
                    blocked={busy}
                    onConfirm={() => {
                      if (disabling?.id === item.id) confirmDisable(disabling);
                    }}
                  />
                )}
              </article>
            ))
          )}
        </section>
      )}
    </div>
  );
}

export function ActionPolicyPage({ repo }: { repo: Repo }) {
  const { policyId } = useParams();
  if (!policyId || !positiveId.test(policyId)) return <Missing />;
  return <Revision key={policyId} id={policyId} repo={repo} />;
}

function Revision({ id, repo }: { id: string; repo: Repo }) {
  const root = "/repos/" + repo.id;
  const api = root + "/actions/" + id;
  const page = root + "/actions/" + id;
  const { generation, checking } = useContext(Access);
  const [params] = useSearchParams();
  const before = cursor(params);
  const result = useRead(checking ? null : api, policy, true, null, {
    version: generation,
  });
  const history = useRead(
    checking ? null : api + "/history" + (before ? "?before=" + before : ""),
    historyPage,
    true,
    null,
    { version: generation },
  );
  const item = result.data && String(result.data.id) === id ? result.data : undefined;
  return (
    <div className="automation action-policies stack">
      <div className="row">
        <Link to={root + "/actions"}>Back to Actions</Link>
        <Refresh className="push" label="Refresh revision" />
      </div>
      {result.error && (
        <Problem error={result.error} retry={result.retry}>
          {unsupported(result.error) &&
            "This revision could not be found. Check the policy ID or server support."}
        </Problem>
      )}
      {!item ? (
        result.data ? (
          <p role="alert">The server returned a different revision. Nothing is shown.</p>
        ) : (
          !result.error && <Loading>Loading revision</Loading>
        )
      ) : (
        <>
          <Summary item={item} />
          <div className="policy-columns">
            <Dependencies item={item} />
            <Scope item={item} />
          </div>
          <Files item={item} />
          <History
            item={item}
            page={page}
            before={before}
            result={history}
            current={Number(id)}
            root={root}
          />
        </>
      )}
    </div>
  );
}

function Summary({ item }: { item: Policy }) {
  return (
    <section className="panel pad stack" aria-labelledby="policy-title">
      <div className="row">
        <State item={item} />
        <h1 id="policy-title">
          <bdi className="policy-path">{item.path}</bdi>
        </h1>
      </div>
      <span>
        Version {item.version} · Policy #{item.id} · {item.enabled ? "Approved by" : "Disabled by"}{" "}
        <Person user={item.author} /> · <Timestamp date={item.created_at} />
      </span>
      <p className="notice">
        {item.enabled
          ? approvalNote
          : "The owner recorded this version to disable the workflow path. It lists the revision that was disabled."}
      </p>
      <dl className="facts">
        <dt>Recorded commit</dt>
        <dd>
          <CopyValue label="recorded commit" value={item.source_commit} />
        </dd>
        <dt>Approval fingerprint</dt>
        <dd>
          <CopyValue label="approval fingerprint" value={item.approval_fingerprint} />
        </dd>
        <dt>Workflow file sha256</dt>
        <dd>
          <CopyValue label="workflow file sha256" value={item.root_sha256} />
        </dd>
        <dt>Dependency graph sha256</dt>
        <dd>
          <CopyValue label="dependency graph sha256" value={item.graph_sha256} />
        </dd>
        <dt>Engine</dt>
        <dd>
          <code>{item.engine_revision}</code>
        </dd>
        <dt>Triggers</dt>
        <dd>
          <Triggers values={item.triggers} />
        </dd>
      </dl>
    </section>
  );
}

function Dependencies({ item }: { item: Policy }) {
  return (
    <section className="panel pad stack" aria-labelledby="policy-pins">
      <h2 id="policy-pins">Action references</h2>
      {!item.pins.length && <span>No action references recorded.</span>}
      <ul className="policy-list">
        {item.pins.map((pin) => (
          <li key={pin.call_path + "\0" + pin.requested_ref} className="stack tight">
            <span>
              <strong>{pin.kind === "remote_action" ? "Reviewed pin" : "Repository file"}</strong>{" "}
              <span className="subtle">· {pin.kind.replace("_", " ")}</span>
            </span>
            <span>
              Requested <code>{pin.requested_ref}</code>
            </span>
            <span>
              Resolved{" "}
              {pin.kind === "remote_action" ? (
                <CopyValue
                  label={"resolved commit for " + pin.requested_ref}
                  value={pin.resolved_ref}
                />
              ) : (
                <code>{pin.resolved_ref}</code>
              )}
            </span>
            {pin.content_sha256 ? (
              <span>
                Content sha256{" "}
                <CopyValue
                  label={"content sha256 for " + pin.requested_ref}
                  value={pin.content_sha256}
                />
              </span>
            ) : (
              <span className="subtle">Content digest not recorded.</span>
            )}
          </li>
        ))}
      </ul>
    </section>
  );
}

function Record({ label, values }: { label: string; values: [string, string | number][] }) {
  return (
    <>
      <dt>{label}</dt>
      <dd>
        {values.length ? (
          <ul className="pairs">
            {values.map(([key, value]) => (
              <li key={key}>
                <code>{key}</code> {String(value).replaceAll("_", " ")}
              </li>
            ))}
          </ul>
        ) : (
          "None"
        )}
      </dd>
    </>
  );
}

function Scope({ item }: { item: Policy }) {
  const sorted = <T,>(record: Record<string, T>) =>
    Object.entries(record).sort(([a], [b]) => (a < b ? -1 : 1));
  return (
    <section className="panel pad stack" aria-labelledby="policy-scope">
      <h2 id="policy-scope">Permissions and pools</h2>
      <dl className="facts">
        <Record label="Maximum permissions" values={sorted(item.max_permissions)} />
        <dt>Runner pools</dt>
        <dd>
          {item.runner_pools.length ? (
            <ul className="pairs">
              {item.runner_pools.map((pool) => (
                <li key={pool}>
                  <code>{pool}</code>
                </li>
              ))}
            </ul>
          ) : (
            "None"
          )}
        </dd>
        <Record label="Validation limits" values={sorted(item.limits)} />
      </dl>
      <span className="hint">
        Pools name where jobs may run. They are not a sign that a runner is online.
      </span>
    </section>
  );
}

function Files({ item }: { item: Policy }) {
  return (
    <section className="panel pad stack" aria-labelledby="policy-files">
      <h2 id="policy-files">Files · {item.files.length}</h2>
      <ul className="policy-list">
        {item.files.map((file) => (
          <li key={file.file} className="stack tight">
            <span>
              <code className="policy-path">{file.file}</code>{" "}
              <span className="subtle">· {file.bytes.toLocaleString()} bytes</span>
            </span>
            <span>
              sha256 <CopyValue label={"sha256 for " + file.file} value={file.sha256} />
            </span>
            {file.tree_oid && (
              <span>
                Local tree <CopyValue label={"tree ID for " + file.file} value={file.tree_oid} />
              </span>
            )}
            {file.tree_sha256 && (
              <span>
                Tree sha256{" "}
                <CopyValue label={"tree sha256 for " + file.file} value={file.tree_sha256} />
              </span>
            )}
            {file.content_tree_sha256 && (
              <span>
                Content tree sha256{" "}
                <CopyValue
                  label={"content tree sha256 for " + file.file}
                  value={file.content_tree_sha256}
                />
              </span>
            )}
          </li>
        ))}
      </ul>
    </section>
  );
}

function History({
  item,
  page,
  before,
  result,
  current,
  root,
}: {
  item: Policy;
  page: string;
  before: string | null;
  result: ReturnType<typeof useRead<HistoryPage>>;
  current: number;
  root: string;
}) {
  const data =
    result.data && consistentHistory(result.data, before ? Number(before) : null, item.path)
      ? result.data
      : undefined;
  const suffix = before ? "?before=" + before : "";
  return (
    <section className="panel pad stack" aria-labelledby="policy-history">
      <h2 id="policy-history">Version history</h2>
      {result.error && <Problem error={result.error} retry={result.retry} />}
      {result.data && !data && (
        <p role="alert">
          The server returned inconsistent history for this workflow. Nothing is shown.
        </p>
      )}
      {!result.data && !result.error && <Loading>Loading history</Loading>}
      {data && (
        <>
          {!data.items.length ? (
            <span>{before ? "No older versions." : "No versions recorded."}</span>
          ) : (
            <ol className="policy-list" aria-label="Versions">
              {data.items.map((row) => (
                <li key={row.id} className="row">
                  <State item={row} />
                  {row.id === current ? (
                    <strong aria-current="page">
                      Version {row.version} · Policy #{row.id}
                    </strong>
                  ) : (
                    <Link to={root + "/actions/" + row.id + suffix}>
                      Version {row.version} · Policy #{row.id}
                    </Link>
                  )}
                  <span className="subtle">
                    {row.author} · <Timestamp date={row.created_at} /> · Commit{" "}
                    <code title={row.source_commit}>{shortSha(row.source_commit)}</code>
                  </span>
                </li>
              ))}
            </ol>
          )}
          <Pages path={page} label="Version history pages" before={before} next={data.next} />
        </>
      )}
    </section>
  );
}
