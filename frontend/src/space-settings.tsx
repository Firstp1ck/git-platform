import { useContext, useState } from "react";
import { Link } from "react-router";
import { Globe, LockKeyhole, GitBranch } from "lucide-react";
import { Access, useRead, type Repo } from "./api";
import { modes, spaces, type Mode, type ModeView } from "./spaces";
import { CopyValue, Loading, Problem } from "./ui";
import { usePreview } from "./space-decision";

const choices = {
  private: [LockKeyhole, "Only project members can read and clone."],
  hybrid: [
    GitBranch,
    "Public project with separate private spaces. The gateway checks every push.",
  ],
  public: [Globe, "Anyone can read and clone the project."],
} as const;
export function ModePicker({
  mode,
  set,
  enabled = true,
}: {
  mode: Mode;
  set: (next: Mode) => void;
  enabled?: boolean;
}) {
  return (
    <fieldset className="mode-picker">
      <legend>Repository mode</legend>
      {modes.map((value) => {
        const [Icon, description] = choices[value];
        const label = value[0]!.toUpperCase() + value.slice(1);
        return (
          <label key={value}>
            <input
              type="radio"
              name="mode"
              aria-label={label}
              value={value}
              checked={value === mode}
              disabled={value === "hybrid" && !enabled}
              onChange={() => set(value)}
            />
            <Icon />
            <span>
              {label}
              <span className="subtle">{description}</span>
            </span>
          </label>
        );
      })}
      {!enabled && <p className="hint">Ask the operator to enable Hybrid storage on this host.</p>}
    </fieldset>
  );
}

function ChangeMode({ repo, mode }: { repo: Repo; mode: ModeView }) {
  const [next, setNext] = useState(mode.mode);
  const [name, setName] = useState("");
  const [accepted, accept] = useState(false);
  const full = repo.owner + "/" + repo.name;
  const exit = next !== mode.mode && mode.mode === "hybrid";
  const { generation } = useContext(Access);
  const list = useRead(exit ? "/repos/" + repo.id + "/spaces" : null, spaces, false, null, {
    version: generation,
  });
  const active = list.data?.items.filter((item) => !item.sealed);
  const preview = usePreview();
  const publish = mode.mode === "private" && next !== "private";
  const ready =
    next !== mode.mode && name === full && (!exit || !!active) && (!(publish || exit) || accepted);
  return (
    <form
      className="space-panel panel pad stack"
      autoComplete="off"
      onSubmit={(e) => {
        e.preventDefault();
        if (ready)
          preview("mode", {
            mode: next,
            name,
            seal:
              active
                ?.map((item) => item.id)
                .sort()
                .join(",") ?? "",
          });
      }}
    >
      <h2>Change repository mode</h2>
      <ModePicker
        mode={next}
        enabled={mode.enabled}
        set={(value) => {
          setName("");
          accept(false);
          setNext(value);
        }}
      />
      {next !== mode.mode && (
        <>
          {publish && (
            <>
              <Link className="button" to="/new">
                Keep this private and create a new repository
              </Link>
              <label className="problem check row">
                <input
                  type="checkbox"
                  required
                  checked={accepted}
                  onChange={(e) => accept(e.target.checked)}
                />
                I understand that all ordinary branches, Git history, issues, reviews, comments,
                visible discussions, published fork revisions, releases, assets and packages will be
                public. Member-only attachments stay restricted.
              </label>
            </>
          )}
          {exit &&
            (list.error ? (
              <Problem error={list.error} retry={list.retry} />
            ) : !active ? (
              <Loading>Checking every private space</Loading>
            ) : (
              <>
                <strong>Seal all active spaces</strong>
                {active.length ? (
                  <ul>
                    {active.map((s) => (
                      <li key={s.id}>
                        {s.name} · <code>{s.id}</code>
                      </li>
                    ))}
                  </ul>
                ) : (
                  <span>No active spaces.</span>
                )}
                <label className="row check">
                  <input
                    type="checkbox"
                    checked={accepted}
                    required
                    onChange={(e) => accept(e.target.checked)}
                  />
                  Seal all listed spaces. Suspend access, Git credentials and rules. Private work
                  remains separate. Returning to Hybrid requires a fresh review.
                </label>
              </>
            ))}
          {next === "hybrid" && (
            <span>
              Existing public copies stay public. Direct pushes start blocked until you approve a
              scope. Writers must accept that destination.
            </span>
          )}
          {next === "private" && (
            <span>
              Existing clones, downloads and independent forks remain. Profile pins are removed.
            </span>
          )}
          <div>
            Type <CopyValue label="repository name" value={full} /> to continue.
          </div>
          <label>
            Confirm repository name
            <input
              required
              value={name}
              onChange={(e) => setName(e.target.value)}
              spellCheck={false}
              autoCapitalize="none"
            />
          </label>
          <button disabled={!ready}>Preview mode change</button>
        </>
      )}
    </form>
  );
}

export const lines = (value: string) => value.split("\n").filter(Boolean);
export function Paths({
  value,
  set,
  required = false,
}: {
  value: string;
  set: (text: string) => void;
  required?: boolean;
}) {
  return (
    <>
      <label>
        File paths
        <textarea
          required={required}
          spellCheck={false}
          placeholder={"README.md\ndocs/"}
          value={value}
          onChange={(e) => set(e.target.value)}
        />
      </label>
      <span className="hint">
        One literal path per line. End a directory with / to include everything below it. No
        wildcards.
      </span>
    </>
  );
}

export function PublicScope({ mode }: { mode: ModeView }) {
  const preview = usePreview();
  return (
    <section className="space-panel panel pad stack">
      <h2>Direct public pushes</h2>
      {mode.branches.length && mode.paths.length ? (
        <div>
          Branches · <code>{mode.branches.join(", ")}</code>
          <br />
          Paths · <code>{mode.paths.join(", ")}</code>
        </div>
      ) : (
        <span>No direct public pushes allowed.</span>
      )}
      {mode.acknowledged ? (
        <span>You accepted this public destination.</span>
      ) : (
        <button onClick={() => preview("acknowledge", {})}>Review public destination</button>
      )}
    </section>
  );
}

export function ModeSettings({ mode, repo }: { mode: ModeView; repo: Repo }) {
  const preview = usePreview();
  const [branches, setBranches] = useState(mode.branches.join("\n"));
  const [paths, setPaths] = useState(mode.paths.join("\n"));
  const [user, setUser] = useState("");
  return (
    <div className="stack">
      <h1>Access</h1>
      <div className="space-columns">
        <div className="stack">
          <ChangeMode repo={repo} mode={mode} />
          {mode.mode === "hybrid" && (
            <section className="space-panel panel pad stack">
              <h2>Co-maintainers</h2>
              <span>
                Choose a project writer. They can create spaces and manage assigned ones. Publishing
                requires a separate grant for each public branch.
              </span>
              {mode.delegates.map((user) => (
                <div className="row" key={user}>
                  {user}
                  <button
                    className="push"
                    aria-label={"Remove co-maintainer " + user}
                    onClick={() => preview("delegate", { user, enabled: false })}
                  >
                    Remove
                  </button>
                </div>
              ))}
              <form
                className="stack"
                autoComplete="off"
                onSubmit={(e) => {
                  e.preventDefault();
                  preview("delegate", { user, enabled: true });
                }}
              >
                <label>
                  Writer username
                  <input required value={user} onChange={(e) => setUser(e.target.value)} />
                </label>
                <button>Preview delegation</button>
              </form>
            </section>
          )}
        </div>
        {mode.mode === "hybrid" && (
          <div className="stack">
            <PublicScope mode={mode} />
            <form
              className="space-panel panel pad stack"
              autoComplete="off"
              onSubmit={(e) => {
                e.preventDefault();
                preview("scope", { branches: lines(branches), paths: lines(paths) });
              }}
            >
              <h2>Replace public write scope</h2>
              <label>
                Public branches
                <textarea
                  spellCheck={false}
                  placeholder="main"
                  value={branches}
                  onChange={(e) => setBranches(e.target.value)}
                />
              </label>
              <span className="hint">
                One exact branch per line. You can include a new branch for the first push.
              </span>
              <Paths value={paths} set={setPaths} />
              <span>
                Either list left empty blocks direct pushes. Saving resets other writers’
                acknowledgments. Automatic publication rules are separate.
              </span>
              <button disabled={branches.includes("*") || paths.includes("*")}>
                Preview public scope
              </button>
            </form>
          </div>
        )}
      </div>
    </div>
  );
}
export type ModeRead = ReturnType<typeof useRead<ModeView>>;
