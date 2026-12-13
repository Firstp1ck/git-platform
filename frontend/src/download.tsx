import { useContext, useEffect, useRef, useState } from "react";
import { useLocation } from "react-router";
import { Download } from "lucide-react";
import { Access, Failure, request } from "./api";
import { fileMetadata, type FileInfo } from "./distribution";
import { canVerify, receive, transferLimit, unavailable } from "./transfer";
import { CopyValue, Person, Problem, Timestamp } from "./ui";

const media = {
  png: "image/png",
  jpeg: "image/jpeg",
  webm: "video/webm",
  mp4: "video/mp4",
  other: "application/octet-stream",
};
export function DownloadFile({
  file,
  path,
  privateFile,
  onExpire,
  suspended,
}: {
  file: FileInfo;
  path: string;
  privateFile?: string;
  onExpire?: () => void;
  suspended?: boolean;
}) {
  const { key } = useLocation();
  const { generation, checking } = useContext(Access);
  const [withdrawn, setWithdrawn] = useState(false);
  const removed = withdrawn || !!file.removed_at;
  return (
    <div
      role="group"
      aria-label={"File #" + file.id + " · " + file.filename}
      className="stack download"
    >
      <div className="row">
        <strong>
          <bdi>{file.filename}</bdi>
        </strong>
        <span className="subtle">
          {file.size.toLocaleString()} bytes · File #{file.id}
        </span>
        <div className="row subtle push">
          {onExpire ? "Workflow by" : "Uploaded by"} <Person user={file.author} />
          <Timestamp date={file.created_at} />
        </div>
      </div>
      <div className="row subtle">
        SHA-256 <CopyValue label="SHA-256" value={file.sha256} />
      </div>
      {removed && onExpire ? (
        <span role="status">
          This artifact has expired. Ask the workflow owner for a new build.
        </span>
      ) : removed ? (
        <div className="notice" role="status">
          <strong>Withdrawn</strong> {file.removed_at && <Timestamp date={file.removed_at} />} ·{" "}
          {!privateFile && "An operator withdrew this file."} Metadata and previous downloads
          remain.
          {privateFile || "target" in file ? null : " The published name stays reserved."}
        </div>
      ) : suspended || (privateFile && checking) ? null : (
        <Transfer
          key={[key, generation, path, file.sha256].join(":")}
          path={path}
          file={file}
          metadata={privateFile}
          onExpire={onExpire}
          removed={() => setWithdrawn(true)}
        />
      )}
    </div>
  );
}

function Transfer({
  file,
  path,
  removed,
  onExpire,
  metadata,
}: {
  file: FileInfo;
  path: string;
  metadata?: string;
  removed: () => void;
  onExpire?: () => void;
}) {
  const { checking, fail } = useContext(Access);
  const [url, setUrl] = useState("");
  const owned = useRef("");
  function release() {
    if (owned.current) URL.revokeObjectURL(owned.current);
    owned.current = "";
  }
  const [progress, setProgress] = useState("");
  const [problem, setProblem] = useState<Failure>();
  const [decode, setDecode] = useState(false);
  const active = useRef<AbortController | null>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const ready = useRef<HTMLAnchorElement>(null);
  const preview = file.media !== "other";
  useEffect(
    () => () => {
      active.current?.abort();
      active.current = null;
      release();
    },
    [],
  );
  useEffect(() => {
    if (!url) return;
    ready.current?.focus();
  }, [url]);
  function cancel() {
    active.current?.abort();
    active.current = null;
    setProgress("");
    release();
    setUrl("");
    requestAnimationFrame(() => trigger.current?.focus());
  }
  async function start() {
    if (active.current || checking) return;
    const controller = new AbortController();
    active.current = controller;
    const timeout = AbortSignal.timeout(transferLimit);
    const signal = AbortSignal.any([controller.signal, timeout]);
    setProgress("Receiving file…");
    setProblem(undefined);
    setDecode(false);
    try {
      const bytes = await receive(path, file, signal, () => {
        if (!signal.aborted) setProgress("Verifying size and SHA-256…");
      });
      // Withdrawal can finish while the browser verifies a buffered response.
      if (metadata) {
        const current = await request(metadata, fileMetadata, { signal });
        if (current.removed_at)
          throw new Failure("file_removed", "This file has been withdrawn.", false, 410);
        if (
          current.id !== file.id ||
          current.sha256 !== file.sha256 ||
          current.size !== file.size ||
          current.filename !== file.filename
        )
          throw new Failure("digest_mismatch", "File details changed. Refresh before downloading.");
      }
      signal.throwIfAborted();
      owned.current = URL.createObjectURL(new Blob([bytes], { type: media[file.media] }));
      setUrl(owned.current);
    } catch (error) {
      if (controller.signal.aborted) return;
      const failure =
        error instanceof Failure
          ? error
          : new Failure(
              "network",
              timeout.aborted
                ? "The transfer timed out after 60 seconds."
                : "Could not receive the file. No file was saved.",
            );
      if (failure.status === 410) {
        if (onExpire) return onExpire();
        if (metadata) fail(failure);
        return removed();
      }
      fail(failure);
      setProblem(failure);
    } finally {
      if (active.current === controller) {
        active.current = null;
        setProgress("");
      }
    }
  }
  if (!canVerify()) return <p className="notice">{unavailable}</p>;
  if (!url)
    return (
      <div className="row">
        {progress ? (
          <>
            <span role="status">{progress}</span>
            <button onClick={cancel}>Cancel transfer</button>
          </>
        ) : (
          <button ref={trigger} disabled={checking} onClick={start}>
            <Download />
            {problem ? "Retry download" : preview ? "Preview and verify" : "Verify download"}
          </button>
        )}
        {problem && <Problem error={problem} />}
      </div>
    );
  return (
    <>
      <div className="row">
        <span role="status">Size and SHA-256 verified.</span>
        <a ref={ready} className="button primary" download={file.filename} href={url}>
          <Download />
          Download {file.filename}
        </a>
        <button onClick={cancel}>Dismiss</button>
      </div>
      {decode ? (
        <p role="status">Preview unavailable. You can still download the verified file.</p>
      ) : (
        preview &&
        (media[file.media].startsWith("image/") ? (
          <img alt={file.filename} src={url} onError={() => setDecode(true)} />
        ) : (
          <video aria-label={file.filename} controls src={url} onError={() => setDecode(true)} />
        ))
      )}
    </>
  );
}
