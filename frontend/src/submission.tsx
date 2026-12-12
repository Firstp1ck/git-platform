import { useContext, useEffect, useRef, useState, type ClipboardEvent } from "react";
import { Access, Failure, request, type Repo } from "./api";
import { filename, maxSize, receipt } from "./distribution";
import { canVerify, prepare, sendFile, transferLimit, unavailable, type Upload } from "./transfer";
import { CopyValue, Problem } from "./ui";

type Attempt = {
  path: string;
  fields: Record<string, string> & { request_id: string };
  upload?: Upload;
};
type Visibility = Repo["visibility"];
export function useSubmission(
  path: string,
  success: (id: number) => void,
  rejected?: (problem: Failure) => void,
) {
  const { checking, fail, csrf, checkPermissions } = useContext(Access);
  const [progress, setProgress] = useState("");
  const [problem, setProblem] = useState<Failure>();
  const [attempt, setAttempt] = useState<Attempt>();
  const [confirmed, confirm] = useState<Visibility>();
  const active = useRef<AbortController | null>(null);
  const paused = useRef(checking);
  paused.current = checking;
  const feedback = useRef<HTMLDivElement>(null);
  useEffect(
    () => () => {
      active.current?.abort();
      active.current = null;
    },
    [],
  );
  useEffect(() => {
    if (problem) feedback.current?.focus();
  }, [problem]);
  function invalid(message: string) {
    setProblem(new Failure("invalid_input", message));
  }
  function edit() {
    if (!attempt) {
      setProblem(undefined);
      confirm(undefined);
    }
  }
  async function submit(fields: Record<string, string>, file?: File) {
    if (active.current || checking || (!attempt && fields.visibility !== confirmed)) return;
    const controller = new AbortController();
    active.current = controller;
    const timeout = AbortSignal.timeout(transferLimit);
    const signal = AbortSignal.any([controller.signal, timeout]);
    let sent: Attempt | undefined;
    setProblem(undefined);
    try {
      const payload: Attempt = attempt ?? {
        path,
        fields: { ...fields, request_id: crypto.randomUUID() },
      };
      if (file && !attempt) {
        setProgress("Hashing file…");
        payload.upload = await prepare(file, payload.fields, signal);
      }
      signal.throwIfAborted();
      if (paused.current && !attempt)
        throw new Failure(
          "checking",
          "Access is being checked. Confirm your submission again after the check finishes.",
        );
      setProgress(payload.upload ? "Sending file…" : "Publishing release…");
      sent = payload;
      const result = payload.upload
        ? await sendFile(payload.path, payload.upload, csrf, signal)
        : await request(payload.path, receipt, {
            post: payload.fields,
            csrf,
            signal: controller.signal,
          });
      if (active.current !== controller) return;
      setAttempt(undefined);
      confirm(undefined);
      success(result.id);
    } catch (error) {
      if (active.current !== controller) return;
      const failure = controller.signal.aborted
        ? new Failure(
            "cancelled",
            sent ? "Stopped waiting for the server." : "Cancelled before sending.",
            !!sent,
          )
        : timeout.aborted
          ? new Failure("timeout", "The transfer timed out after 60 seconds.", !!sent)
          : error instanceof Failure
            ? error
            : new Failure(
                "network",
                sent
                  ? "Could not confirm the upload."
                  : "Could not read the file. Choose it again.",
                !!sent,
              );
      // A CSRF rejection or an access check may precede the server's receipt lookup.
      const beforeReceipt =
        ["csrf_failed", "forbidden"].includes(failure.code) || failure.status === 429;
      const uncertain = sent && (failure.uncertain || (attempt && beforeReceipt));
      setAttempt(uncertain ? sent : undefined);
      confirm(undefined);
      setProblem(failure);
      fail(failure);
      if (failure.code === "visibility_changed") checkPermissions?.();
      if (!uncertain) rejected?.(failure);
    } finally {
      if (active.current === controller) {
        active.current = null;
        setProgress("");
      }
    }
  }
  const locked = !!progress || !!attempt;
  const status = (
    <>
      {progress && (
        <div className="row">
          <span role="status">{progress}</span>
          <button type="button" onClick={() => active.current?.abort()}>
            Stop waiting
          </button>
        </div>
      )}
      {problem && (
        <div tabIndex={-1} ref={feedback}>
          <Problem error={problem} />
          {attempt && (
            <p className="notice">
              This may already have succeeded. Retry sends the original{" "}
              {attempt.upload ? "file, " : ""}fields and request ID{" "}
              <CopyValue label="request ID" value={attempt.fields.request_id} />.
              {attempt.fields.visibility && (
                <> You confirmed {attempt.fields.visibility} publication.</>
              )}
            </p>
          )}
        </div>
      )}
    </>
  );
  function audience(visibility: Visibility) {
    return (
      <div className="notice stack">
        <span>
          {visibility === "public"
            ? "Anyone can read and download this publication."
            : "Only members can read it now. Making this repository public later shares releases, assets and packages with everyone."}{" "}
          Publication is permanent. Operators can withdraw files, but names stay reserved. Metadata
          and downloaded copies remain.
        </span>
        {!attempt && (
          <label className="check row">
            <input
              type="checkbox"
              required
              disabled={!!progress || checking}
              checked={confirmed === visibility}
              onChange={(e) => confirm(e.target.checked ? visibility : undefined)}
            />
            Confirm {visibility} publication
          </label>
        )}
      </div>
    );
  }
  function button(label: string, visibility?: Visibility, disabled = false) {
    return (
      <button
        className="primary"
        disabled={!!checking || !!progress || (!attempt && (disabled || confirmed !== visibility))}
      >
        {attempt ? "Retry original submission" : label}
      </button>
    );
  }
  return { locked, submit, status, audience, button, invalid, edit, attempt };
}

export function usePicker(edit: () => void) {
  const [file, setFile] = useState<File>();
  const [name, setName] = useState("");
  const [error, setError] = useState("");
  const input = useRef<HTMLInputElement>(null);
  function reset() {
    setFile(undefined);
    setName("");
    setError("");
    if (input.current) input.current.value = "";
  }
  function choose(files: FileList) {
    if (!files.length || !canVerify()) return;
    edit();
    if (files.length !== 1) {
      setError("Choose one file at a time.");
      return;
    }
    const next = files[0]!;
    setFile(next);
    setName(next.name);
    setError("");
    if (input.current) input.current.value = "";
  }
  const valid =
    canVerify() && !!file && file.size > 0 && file.size <= maxSize && filename.test(name) && !error;
  function paste(event: ClipboardEvent) {
    if (!event.clipboardData.files.length) return;
    event.preventDefault();
    choose(event.clipboardData.files);
  }
  function picker(locked: boolean) {
    return (
      <div className="stack picker-file">
        {!canVerify() && <span className="notice">{unavailable}</span>}
        <label className="file-input">
          <span>{file ? "Replace file" : "Choose a file"}</span>
          <input
            aria-label="Choose a file"
            ref={input}
            type="file"
            disabled={locked || !canVerify()}
            onChange={(e) => {
              if (e.target.files) choose(e.target.files);
            }}
          />
        </label>
        <span className="hint">Select or paste one file here, up to 16 MiB.</span>
        {error && <span role="alert">{error}</span>}
        {file && (
          <>
            <div className="row">
              <strong>{file.name}</strong> {file.size.toLocaleString()} bytes
              <button
                type="button"
                disabled={locked}
                onClick={() => {
                  reset();
                  edit();
                  input.current?.focus();
                }}
              >
                Remove selection
              </button>
            </div>
            {(!file.size || file.size > maxSize) && (
              <span role="alert">Choose a file from 1 byte to 16 MiB.</span>
            )}
            <label>
              Filename
              <input
                value={name}
                required
                disabled={locked}
                spellCheck={false}
                aria-invalid={!filename.test(name)}
                onChange={(e) => {
                  setName(e.target.value);
                  edit();
                }}
              />
            </label>
            {!filename.test(name) && (
              <span role="alert">
                Use 1–120 English letters, digits, spaces, dots, underscores or hyphens. Start with
                a letter or digit. Do not end with a dot or space.
              </span>
            )}
          </>
        )}
      </div>
    );
  }
  return { file, name, valid, picker, reset, paste };
}
