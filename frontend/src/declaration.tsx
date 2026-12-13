import { useContext, useEffect, useState } from "react";
import { useNavigate } from "react-router";
import { Access, useRead, useWrite } from "./api";
import { unsupported } from "./automation";
import { branchTip, receipt } from "./distribution";
import { attribution, modes, policy } from "./integrations";
import { checkPattern } from "./landing";
import { CopyValue, Loading, Person, Problem, WriteProblem } from "./ui";

export function Attribution({ path, author }: { path: string; author?: string }) {
  const { data, error, retry } = useRead(path + "/automation", attribution);
  if (unsupported(error)) return <span className="subtle">Automation unknown</span>;
  if (error)
    return (
      <Problem error={error} retry={retry}>
        Could not check automation.
      </Problem>
    );
  if (!data?.tool) return null;
  return (
    <span className="row attribution">
      {author && <Person user={author} />} Automated by <code>{data.tool}</code>
    </span>
  );
}

type Draft = { title: string; body: string; base?: string; head?: string };
function lookup(root: string, branch?: string) {
  return branch ? root + "/branch?" + new URLSearchParams({ name: branch }) : null;
}

export function useDeclaration(
  root: string,
  draft: Draft,
  ordinaryLocked: boolean,
  permitted = true,
) {
  const { user, generation, checking, automationDenied } = useContext(Access);
  const [enabled, enable] = useState(false);
  const [tool, setTool] = useState("");
  const [confirmed, confirm] = useState("");
  const [created, setCreated] = useState<number>();
  const navigate = useNavigate();
  useEffect(() => {
    if (created) navigate(root + "/contributions/" + created, { replace: true });
  }, [root, navigate, created]);
  const pull = draft.base !== undefined;
  const pair = pull && draft.base && draft.head && draft.base !== draft.head;
  const active = permitted && !automationDenied;
  const preview = enabled && active;
  const current = useRead(
    preview ? root + "/integrations/contribution-policy" : null,
    policy,
    false,
    null,
    { version: generation },
  );
  const base = useRead(preview && pair ? lookup(root, draft.base) : null, branchTip, false, null, {
    version: generation,
  });
  const head = useRead(preview && pair ? lookup(root, draft.head) : null, branchTip, false, null, {
    version: generation,
  });
  const write = useWrite(root + "/integrations/contributions", receipt, true, active);
  const locked = ordinaryLocked || write.locked;
  const pins =
    base.data && head.data && base.data.name === draft.base && head.data.name === draft.head
      ? {
          base: base.data.name,
          head: head.data.name,
          base_oid: base.data.oid,
          head_oid: head.data.oid,
        }
      : undefined;
  const data = current.data;
  const fields =
    data &&
    data.mode !== "decline" &&
    (!pull || pins) &&
    new RegExp("^" + checkPattern + "$").test(tool)
      ? {
          kind: pull ? "pull" : "issue",
          tool,
          title: draft.title,
          body: draft.body,
          version: String(data.version),
          visibility: data.visibility,
          visibility_version: String(data.visibility_version),
          ...pins,
        }
      : undefined;
  const key = fields ? JSON.stringify(fields) : "";
  function refresh() {
    confirm("");
    current.retry();
  }
  function submit() {
    if (!active || !enabled || checking) return;
    const payload = write.attempt?.payload ?? (confirmed === key ? fields : undefined);
    if (!payload) return;
    write.send(
      payload,
      (result) => setCreated(result.id),
      (error) => {
        if (!error.uncertain && !write.attempt) confirm("");
        if (
          [
            "visibility_changed",
            "policy_changed",
            "automation_declined",
            "ref_not_found",
            "revision_changed",
          ].includes(error.code)
        )
          refresh();
      },
    );
  }
  const failure = current.error ?? base.error ?? head.error;
  const panel = (
    <div className="integrations automation stack">
      <label className="check row">
        <input
          type="checkbox"
          checked={enabled}
          disabled={locked || !active}
          onChange={(e) => {
            enable(e.target.checked);
            confirm("");
            write.clearError();
          }}
        />
        Declare an automated contribution
      </label>
      {enabled && !active && (
        <span role="alert">Submission access was denied. Refresh access to try again.</span>
      )}
      {preview && (
        <>
          <label>
            Tool name
            <input
              required
              value={tool}
              pattern={checkPattern}
              readOnly={write.locked}
              autoCapitalize="none"
              spellCheck={false}
              onChange={(e) => {
                setTool(e.target.value);
                confirm("");
                write.clearError();
              }}
            />
          </label>
          <span className="hint">
            Use 1–32 lowercase letters, digits, underscores or hyphens. Start with a letter or
            digit.
          </span>
          {write.attempt ? (
            <div className="notice">
              Original submission · {write.attempt.payload.visibility} · Policy version{" "}
              {write.attempt.payload.version}
              {pull && (
                <div>
                  From <code>{write.attempt.payload.head_oid}</code> into{" "}
                  <code>{write.attempt.payload.base_oid}</code>
                </div>
              )}
            </div>
          ) : (
            <>
              {failure ? (
                <Problem error={failure} retry={refresh}>
                  {unsupported(current.error) &&
                    "Declarations are unavailable on this server. Clear the declaration to return to ordinary creation."}
                </Problem>
              ) : pull && !pair ? (
                <span className="notice">
                  Select two different branches to preview this contribution.
                </span>
              ) : !data || (pull && (!base.data || !head.data)) ? (
                <Loading>Checking contribution policy and revisions</Loading>
              ) : (
                <div className="notice stack">
                  <strong>
                    {modes[data.mode]} · {data.visibility} repository
                  </strong>
                  {data.mode === "decline" ? (
                    <span>
                      This repository declines automated contributions. Your draft stays here.
                    </span>
                  ) : (
                    <>
                      {tool && (
                        <span>
                          Published label · {user} · Automated by <code>{tool}</code>
                        </span>
                      )}
                      {pull &&
                        (pins ? (
                          <>
                            <div>
                              From <bdi>{pins.head}</bdi>{" "}
                              <CopyValue label="source commit ID" value={pins.head_oid} />
                            </div>
                            <div>
                              Into <bdi>{pins.base}</bdi>{" "}
                              <CopyValue label="target commit ID" value={pins.base_oid} />
                            </div>
                          </>
                        ) : (
                          <span role="alert">Branch names did not match. Refresh the preview.</span>
                        ))}
                      <span>
                        {data.visibility === "public"
                          ? "Anyone can read published work."
                          : "Members can read published work. Making the repository public later shares it with everyone."}{" "}
                        You remain the author.
                      </span>
                      <span>
                        Withdraw pending work in Declared contributions. Signing out or session
                        expiry leaves it pending. Changing or recovering your password prevents
                        approval.
                      </span>
                      <label className="check row">
                        <input
                          type="checkbox"
                          required
                          disabled={!fields || locked}
                          checked={!!key && confirmed === key}
                          onChange={(e) => confirm(e.target.checked ? key : "")}
                        />
                        Confirm {data.visibility} submission
                      </label>
                    </>
                  )}
                </div>
              )}
              <button type="button" disabled={locked} onClick={refresh}>
                Refresh preview
              </button>
            </>
          )}
          <WriteProblem {...write} />
        </>
      )}
    </div>
  );
  const button = (
    <button
      className="primary"
      disabled={
        checking || !active || write.pending || (!write.attempt && (!key || key !== confirmed))
      }
    >
      {write.pending
        ? "Submitting…"
        : write.attempt
          ? "Retry original submission"
          : "Submit contribution"}
    </button>
  );
  return { panel, button, enabled, locked, submit, created };
}
