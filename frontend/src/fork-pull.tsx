import { useContext, useEffect, useRef, useState } from "react";
import { Link, useLocation, useNavigate } from "react-router";
import {
  Access,
  branches,
  type Fork,
  type Failure,
  type Repo,
  useRead,
  useWrite,
  validLength,
} from "./api";
import { unsupported, visible } from "./automation";
import {
  type Community,
  type Preview,
  type Publication,
  pins,
  preview,
  publication,
  sources,
  useCommunity,
} from "./community";
import { signIn } from "./routes";
import { CopyValue, LeaveGuard, Loading, Problem, WriteProblem } from "./ui";

export function ForkEntry({ repo, base }: { repo: Repo; base: string | null }) {
  const root = "/repos/" + repo.id;
  const { data, paused, error, retry } = useCommunity(root);
  const { user } = useContext(Access);
  const path = root + "/pulls/new?fork=1";
  if (error && !unsupported(error))
    return (
      <Problem error={error} retry={retry}>
        Could not check fork participation.
      </Problem>
    );
  if (paused || !data?.outside || data.visibility !== "public") return null;
  return !user ? (
    <Link to={signIn({ pathname: root + "/pulls/new", search: "?fork=1" })}>
      Sign in to propose a change
    </Link>
  ) : data.can_propose ? (
    <Link to={path} state={{ base, user }} className={repo.can_push ? "button" : "button primary"}>
      Open from a fork
    </Link>
  ) : null;
}

export function NewForkPull({ repo }: { repo: Repo }) {
  const root = "/repos/" + repo.id;
  const { data, error, retry, paused } = useCommunity(root);
  const { user } = useContext(Access);
  const location = useLocation();
  return (
    <section className="form-page">
      <Link to={root + "/pulls"}>Pull requests</Link>
      <h1>Open from a fork</h1>
      {unsupported(error) ? (
        <p className="notice">Fork proposals are unavailable on this older server.</p>
      ) : (
        <>
          {error && <Problem error={error} retry={retry} />}
          {!data ? (
            !error && <Loading>Checking participation</Loading>
          ) : !user && data.outside && data.visibility === "public" ? (
            <Link to={signIn(location)}>Sign in to propose a change</Link>
          ) : !user || !data.can_propose ? (
            <p role="status" className="notice">
              This repository is not accepting fork submissions from this account.
            </p>
          ) : (
            <Publisher repo={repo} access={data} paused={paused} refresh={retry} />
          )}
        </>
      )}
    </section>
  );
}

type Update = { fork: Fork; number: number; base: string; open: boolean };
type UpdateProps = {
  repo: Repo;
  update: Update;
  paused: boolean;
  refresh: () => void;
  published: (receipt: Publication) => void;
  dirty: (active: boolean) => void;
};
export function ForkUpdate(props: UpdateProps) {
  const { update, paused } = props;
  const [open, setOpen] = useState(false);
  const trigger = useRef<HTMLButtonElement>(null);
  function close() {
    setOpen(false);
    requestAnimationFrame(() => trigger.current?.focus());
  }
  if (!open)
    return update.fork.can_update ? (
      <button ref={trigger} disabled={paused} onClick={() => setOpen(true)}>
        Update from fork
      </button>
    ) : null;
  return <UpdateForm {...props} close={close} />;
}

function UpdateForm(props: UpdateProps & { close: () => void }) {
  const { data, error, retry, paused } = useCommunity("/repos/" + props.repo.id);
  const { fork } = props.update;
  const unavailable = !fork.can_update || !data?.can_propose;
  // Pending or closed proposals can still replay a lost receipt. Losing
  // participation or source access must discard the private preview.
  const denied =
    !data?.can_propose ||
    !fork.can_comment ||
    (props.update.open && fork.ready && !fork.can_update);
  return (
    <div className="stack">
      {error && <Problem error={error} retry={retry} />}
      {!data && !error && <Loading>Checking update access</Loading>}
      {unavailable && data && (
        <span role="alert">
          Updates are unavailable. Check access, the original fork and the pull request state.
        </span>
      )}
      {data && !denied && (
        <Publisher
          {...props}
          access={data}
          paused={props.paused || paused}
          unavailable={unavailable}
        />
      )}
      {denied && <button onClick={props.close}>Cancel update</button>}
    </div>
  );
}

type Props = {
  repo: Repo;
  access: Community;
  paused: boolean;
  refresh: () => void;
  unavailable?: boolean;
  update?: Update;
  dirty?: (active: boolean) => void;
  close?: () => void;
  published?: (receipt: Publication) => void;
};
function Publisher({
  repo,
  access,
  paused,
  refresh,
  update,
  dirty,
  close,
  published,
  unavailable,
}: Props) {
  const root = "/repos/" + repo.id;
  const { user, generation } = useContext(Access);
  const navigate = useNavigate();
  const [title, setTitle] = useState("");
  const [body, setBody] = useState("");
  const [validation, setValidation] = useState("");
  const [created, setCreated] = useState<Publication>();
  const [confirmed, confirm] = useState(false);
  const [comparison, compare] = useState(0);
  const [previewRequested, requestPreview] = useState(!!update);
  const header = useRef<HTMLHeadingElement>(null);
  const upstream = repo.owner + "/" + repo.name;
  const selection = useForkSelection(root, update);
  const { id, head, base, ready } = selection;
  const expected = update?.fork.generation ?? 0;
  const path =
    ready && previewRequested && !paused && !unavailable
      ? root +
        "/fork-preview?" +
        new URLSearchParams({
          source_id: String(id),
          base,
          head,
          ...(update && { number: String(update.number) }),
        })
      : null;

  const submitted = useRef<Preview | null>(null);
  const sourceDenied = !update && !!selection.source && !!selection.options && !selection.selected;
  const sourceChecked = !!update || !!selection.selected;
  useEffect(() => {
    if (sourceDenied) {
      submitted.current = null;
      selection.setFrom(undefined);
      requestPreview(false);
      confirm(false);
    }
  }, [sourceDenied, selection.setFrom]);
  const write = useWrite(
    update ? root + "/pulls/" + update.number + "/fork-revisions" : root + "/fork-pulls",
    publication.refine(
      (receipt) =>
        !!submitted.current &&
        receipt.generation === submitted.current.generation + 1 &&
        receipt.head_oid === submitted.current.head_oid &&
        (!update || receipt.number === update.number),
    ),
    true,
    !sourceDenied,
  );
  const result = useRead(write.attempt ? null : path, preview, false, String(comparison), {
    version: generation,
  });
  const value = result.data;
  const matches =
    value &&
    value.source_id === id &&
    value.upstream_name === repo.name &&
    value.head === head &&
    value.base === base &&
    value.generation === expected &&
    value.visibility_version === access.visibility_version &&
    value.head_oid !== update?.fork.head_oid &&
    access.can_propose &&
    repo.visibility === "public";
  const pin = matches ? value : undefined;
  const locked = write.locked || paused;
  const unsaved = !created && (!!title || !!body || confirmed || write.locked);
  useEffect(() => {
    dirty?.(unsaved);
    return () => dirty?.(false);
  }, [dirty, unsaved]);
  useEffect(() => {
    if (created)
      navigate(root + "/pulls/" + created.number, {
        replace: true,
        state: { publication: created, user },
      });
  }, [created, navigate, root, user]);
  useEffect(() => {
    if (update) header.current?.focus();
  }, []);
  useEffect(() => {
    confirm(false);
  }, [
    value,
    access.version,
    access.visibility_version,
    upstream,
    expected,
    generation,
    paused,
    user,
  ]);
  function edit() {
    confirm(false);
    setValidation("");
    write.clearError();
  }
  function reset() {
    edit();
    requestPreview(false);
  }
  function load() {
    edit();
    if (!update) selection.pin();
    compare((n) => n + 1);
    requestPreview(true);
  }
  function rejected(error: Failure) {
    confirm(false);
    if (error.uncertain) return;
    if (error.status === 409 || error.status === 403 || error.status === 404) {
      requestPreview(false);
      refresh();
    }
    if (error.code === "fork_not_found") selection.setFrom(undefined);
  }
  const attempt = sourceDenied ? undefined : write.attempt;
  const available = !!pin && confirmed && !paused;
  const canRetry =
    !!attempt && sourceChecked && !paused && !write.pending && access.can_propose && !!user;
  const shown = attempt ? submitted.current : pin;
  const previewError = result.error;
  return (
    <form
      className={"stack proposal" + (update ? "" : " community-frame panel pad")}
      onSubmit={(e) => {
        e.preventDefault();
        if (write.pending || (!attempt && (!pin || !available)) || (attempt && !canRetry)) return;
        if (!update && !attempt) {
          if (!title.trim() || !validLength(title, 200))
            return setValidation("Enter a title of up to 200 characters.");
          if (!validLength(body, 16000))
            return setValidation("Shorten the description to 16,000 characters or fewer.");
        }
        if (!attempt) submitted.current = pin!;
        write.send(
          attempt?.payload ?? {
            ...pins(pin!),
            ...(!update && { title, body }),
          },
          (receipt) => {
            if (update) {
              close?.();
              published?.(receipt);
              refresh();
            } else setCreated(receipt);
          },
          rejected,
        );
      }}
    >
      {!update && <LeaveGuard active={unsaved} />}
      <h2 ref={header} tabIndex={-1}>
        {update ? "Update from fork" : "Propose changes"} · {upstream}{" "}
        <span className="subtle">
          #{repo.id} · {access.visibility}
        </span>
      </h2>
      {!update && !attempt && (
        <ForkPicker
          root={root}
          upstream={upstream}
          selection={selection}
          locked={locked}
          busy={!!(path && !value && !previewError)}
          reset={reset}
          load={load}
        />
      )}
      {attempt && selection.sourceList.error && (
        <Problem error={selection.sourceList.error} retry={selection.sourceList.retry}>
          Check fork access before retrying publication.
        </Problem>
      )}
      {!attempt && path && !value && !previewError && <Loading>Comparing branches</Loading>}
      {!attempt && previewError && (
        <Problem error={previewError}>
          {previewError.code === "proposal_unavailable"
            ? "Check for a new fork commit and an open pull request."
            : previewError.code === "invalid_input"
              ? "Choose branches with common history and at least one changed file."
              : "Check the branch names and fork access."}
        </Problem>
      )}
      {value && !matches && (
        <p role="alert">
          The preview does not match this repository, audience or revision. Refresh access and
          compare again.
        </p>
      )}
      {update && !attempt && !paused && !unavailable && (
        <button
          type="button"
          disabled={locked || !!(path && !value && !previewError)}
          onClick={load}
        >
          Refresh preview
        </button>
      )}
      {shown && <Comparison data={shown} />}
      {!update && (!!selection.options?.length || !!title || !!body || !!attempt) && (
        <>
          <label>
            Title
            <input
              required
              value={title}
              readOnly={locked}
              onChange={(e) => {
                edit();
                setTitle(e.target.value);
              }}
            />
          </label>
          <label>
            Description
            <textarea
              rows={4}
              value={body}
              readOnly={locked}
              onChange={(e) => {
                edit();
                setBody(e.target.value);
              }}
            />
          </label>
        </>
      )}
      {validation && <span role="alert">{validation}</span>}
      {(pin || attempt) && (
        <div className="notice stack disclosure">
          <strong>Anyone can fetch the full history you publish to {upstream}.</strong>
          <span>
            Your username, branch name, full commit and all reachable history become public,
            including deleted files, merged ancestors and commit metadata. The changed files above
            do not limit what you share.
          </span>
          <span>
            History remains available after closure, squash, updates or later private pushes. Your
            fork can stay private. Pushing to it does not update this pull request.
          </span>
          {!update && (
            <span>
              Workflows cannot run on fork pull requests. Required runner checks will block merging.
            </span>
          )}
          {!attempt && (
            <label className="row check">
              <input
                type="checkbox"
                required
                disabled={locked}
                checked={confirmed}
                onChange={(e) => confirm(e.target.checked)}
              />
              Publish this commit and all reachable history
            </label>
          )}
        </div>
      )}
      <WriteProblem {...write} />
      <div className="actions">
        {update ? (
          <button type="button" disabled={write.locked} onClick={close}>
            Cancel update
          </button>
        ) : (
          <Link to={root + "/pulls"}>Cancel</Link>
        )}
        {(pin || attempt) && (
          <button className="primary" disabled={write.pending || !(attempt ? canRetry : available)}>
            {write.pending
              ? "Publishing…"
              : attempt
                ? "Retry original publication"
                : update
                  ? "Publish revision"
                  : "Publish revision and open pull request"}
          </button>
        )}
      </div>
    </form>
  );
}

function useForkSelection(root: string, update?: Update) {
  const { user, generation } = useContext(Access);
  const { state } = useLocation();
  const initial = state?.user === user ? state : undefined;
  const [source, setSource] = useState<number | undefined>(initial?.source);
  const [from, setFrom] = useState<string | undefined>(initial?.head ?? undefined);
  const [into, setInto] = useState<string | undefined>(initial?.base ?? undefined);
  const sourceList = useRead(update ? null : root + "/fork-sources", sources, false, null, {
    version: generation,
  });
  const options = sourceList.data?.items;
  const selected =
    options?.find((item) => item.id === source) ?? (!source ? options?.[0] : undefined);
  const id = update ? update.fork.source_id : selected?.id;
  const baseList = useRead(update ? null : root + "/branches", branches, false, null, {
    version: generation,
  });
  const headList = useRead(
    !update && id ? "/repos/" + id + "/branches" : null,
    branches,
    false,
    null,
    { version: generation, related: true },
  );
  const heads = headList.data?.items.map((item) => item.name) ?? [];
  const bases = baseList.data?.items.map((item) => item.name) ?? [];
  const head = update?.fork.branch ?? from ?? defaultBranch(heads);
  const base = update?.base ?? into ?? defaultBranch(bases);
  const ready = !!id && (!!update || (heads.includes(head) && bases.includes(base)));

  function pin() {
    setFrom(head);
    setInto(base);
    setSource(id ?? undefined);
  }
  return {
    source,
    setSource,
    sourceList,
    options,
    selected,
    id,
    heads,
    bases,
    headList,
    baseList,
    head,
    base,
    ready,
    setInto,
    setFrom,
    pin,
  };
}

function ForkPicker({
  root,
  upstream,
  selection,
  locked,
  busy,
  reset,
  load,
}: {
  root: string;
  upstream: string;
  selection: ReturnType<typeof useForkSelection>;
  locked: boolean;
  busy: boolean;
  reset: () => void;
  load: () => void;
}) {
  const { user, checkPermissions } = useContext(Access);
  const {
    source,
    setSource,
    sourceList,
    options,
    selected,
    heads,
    bases,
    headList,
    baseList,
    head,
    base,
    ready,
    setInto,
    setFrom,
  } = selection;
  return (
    <>
      {sourceList.error ? (
        <Problem error={sourceList.error} retry={sourceList.retry} />
      ) : !options ? (
        <Loading>Loading your forks</Loading>
      ) : !options.length ? (
        <p className="notice">
          You need a direct fork of {upstream}.{" "}
          <Link to={root + "#fork"}>Fork this repository</Link> or check{" "}
          <Link to="/account">pending forks</Link>.
        </p>
      ) : (
        <>
          <label>
            Source fork
            <select
              value={selected?.id ?? ""}
              disabled={locked}
              onChange={(e) => {
                reset();
                setSource(Number(e.target.value));
                setFrom(undefined);
              }}
            >
              {!selected && (
                <option value="" disabled>
                  Choose a fork
                </option>
              )}
              {options.map((item) => (
                <option key={item.id} value={item.id}>
                  {user}/{item.name}
                </option>
              ))}
            </select>
          </label>
          {source && !selected && (
            <span role="alert">The previous fork is unavailable. Select another fork.</span>
          )}
          <div className="pair">
            <Branch
              label="From"
              value={selected ? head : ""}
              names={heads}
              disabled={locked}
              change={(v) => {
                reset();
                setFrom(v);
              }}
            />
            <Branch
              label="Into"
              value={base}
              names={bases}
              disabled={locked}
              change={(v) => {
                reset();
                setInto(v);
              }}
            />
          </div>
          {headList.error && (
            <Problem error={headList.error} retry={headList.retry}>
              Could not read the fork. Check access or choose another.
            </Problem>
          )}
          {baseList.error && (
            <Problem error={baseList.error} retry={baseList.retry}>
              Could not read upstream branches.
            </Problem>
          )}
          {((headList.data && !heads.length) || (baseList.data && !bases.length)) && (
            <span role="status">Both repositories need a branch with commits.</span>
          )}
          <div className="row">
            <button type="button" onClick={load} disabled={!ready || locked || busy}>
              Compare branches
            </button>
            <button
              type="button"
              disabled={locked}
              onClick={() => {
                reset();
                checkPermissions?.();
              }}
            >
              Refresh forks and branches
            </button>
          </div>
        </>
      )}
    </>
  );
}

function defaultBranch(names: string[]) {
  return names.includes("main") ? "main" : (names[0] ?? "");
}
function Branch({
  label,
  value,
  names,
  disabled,
  change,
}: {
  label: string;
  value: string;
  names: string[];
  disabled: boolean;
  change: (value: string) => void;
}) {
  return (
    <label>
      {label}
      <select
        value={value}
        disabled={disabled || !names.length}
        onChange={(e) => change(e.target.value)}
      >
        {!names.includes(value) && (
          <option value={value} disabled>
            {value ? value + " (missing)" : "Select branch"}
          </option>
        )}
        {names.map((name) => (
          <option key={name}>{name}</option>
        ))}
      </select>
    </label>
  );
}
function Comparison({ data }: { data: Preview }) {
  return (
    <section className="proposal-preview" aria-label="Revision preview">
      <div role="status">
        <strong>
          {data.files.length} changed {data.files.length === 1 ? "file" : "files"}
        </strong>{" "}
        · {data.generation ? "Generation " + data.generation : "New pull request"}
      </div>
      <div className="row">
        From <code>{data.head}</code> <CopyValue label="new source commit" value={data.head_oid} />
      </div>
      <div className="row">
        Into <code>{data.base}</code> <CopyValue label="upstream commit" value={data.base_oid} />
      </div>
      {data.merge_base_oid !== data.base_oid && (
        <div className="row">
          Common ancestor <CopyValue label="common ancestor" value={data.merge_base_oid} />
        </div>
      )}
      <ul>
        {data.files.map((path) => (
          <li key={path}>
            <code>
              <bdi>{visible(path)}</bdi>
            </code>
          </li>
        ))}
      </ul>
    </section>
  );
}
