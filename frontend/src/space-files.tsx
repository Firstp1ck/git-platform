import { useContext, useState } from "react";
import type { z } from "zod";
import { Link } from "react-router";
import { Access, ack, useRead, useWrite } from "./api";
import { type spaceFile, spaceFiles, spaces, manages, writes, type Space } from "./spaces";
import { useAudience, usePreview, useSpaceDraft } from "./space-decision";
import { usePicker, useSubmission } from "./submission";
import { Artifacts } from "./artifacts";
import { DownloadFile } from "./download";
import { CopyValue, Loading, Problem, WriteProblem } from "./ui";

export function SpaceFiles({
  path,
  data,
  canCreate,
}: {
  path: string;
  data: Space;
  canCreate: boolean;
}) {
  const [artifacts, showArtifacts] = useState(false);
  const files = path + "/files";
  const { generation } = useContext(Access);
  const list = useRead(files, spaceFiles, true, null, { version: generation });
  const [saved, setSaved] = useState("");
  const root = path.slice(0, path.lastIndexOf("/"));
  function done(message: string) {
    setSaved(message);
    list.retry();
  }
  return (
    <div className="space-columns">
      <section className="space-panel panel pad stack distribution file-list">
        <h2>Shared files</h2>
        <details onToggle={(e) => showArtifacts(e.currentTarget.open)}>
          <summary>Private workflow artifacts</summary>
          {artifacts && (
            <div className="stack">
              {data.role === "owner" && (
                <div className="row">
                  Audience v{data.version}
                  <CopyValue
                    label="artifact declaration"
                    value={JSON.stringify({
                      artifact: { filename: "build.zip", space: data.id, version: data.version },
                    }).slice(1, -1)}
                  />
                </div>
              )}
              <Artifacts key={path} path={path + "/artifacts"} />
            </div>
          )}
        </details>
        {saved && <span role="status">{saved}</span>}
        {list.error && <Problem error={list.error} retry={list.retry} />}
        {!list.error && (!list.data || list.refreshing) && <Loading>Loading private files</Loading>}
        {list.data && !list.data.items.length && !list.error && !list.refreshing && (
          <span>
            No uploads yet. Find committed files in <Link to={path + "/code"}>Code</Link>.
          </span>
        )}
        {list.data?.items.map((file) => (
          <PrivateFile
            key={file.id}
            file={file}
            root={root}
            data={data}
            done={done}
            checking={!!list.error || list.refreshing}
          />
        ))}
      </section>
      {writes(data.role) && (
        <section className="space-panel panel pad stack distribution">
          <h2>Upload to {data.name}</h2>
          <span>
            This file stays outside Git and publication rules. Everyone in this space can download
            it.
          </span>
          <Upload path={files} data={data} done={done} />
          {canCreate && <Link to={root}>Start a separate space for different readers</Link>}
        </section>
      )}
    </div>
  );
}

function Upload({
  path,
  data,
  done,
}: {
  path: string;
  data: Space;
  done: (message: string) => void;
}) {
  const write = useSubmission(path, (id) => {
    picker.reset();
    done("Saved private file #" + id + ".");
  });
  const picker = usePicker(write.edit);
  useSpaceDraft(!!picker.file || write.locked);
  const audience = useAudience(data, !!picker.file, !!write.attempt);
  return (
    <form
      className="stack"
      autoComplete="off"
      onPaste={write.locked ? undefined : picker.paste}
      onSubmit={(e) => {
        e.preventDefault();
        if (write.attempt) return void write.submit(write.attempt.fields);
        if (picker.valid && !audience.blocked)
          write.submit({ filename: picker.name, version: String(data.version) }, picker.file);
      }}
    >
      {picker.picker(write.locked)}
      {picker.file && (
        <span>
          Share with {Array.from(new Set(data.members.map((m) => m.user))).join(", ")} · audience
          version {data.version}
        </span>
      )}
      {audience.warning}
      {write.status}
      {write.button("Upload privately", undefined, !picker.valid || audience.blocked)}
    </form>
  );
}

function PrivateFile({
  root,
  data,
  file,
  done,
  checking,
}: {
  root: string;
  data: Space;
  file: z.infer<typeof spaceFile>;
  done: (message: string) => void;
  checking: boolean;
}) {
  const { id } = file;
  const path = root + "/" + data.id + "/files/" + id;
  const [choice, set] = useState("");
  const [destination, select] = useState("");
  const preview = usePreview();
  const { generation } = useContext(Access);
  const list = useRead(choice === "copy" ? root : null, spaces, false, null, {
    version: generation,
  });
  const eligible = list.data?.items.filter((s) => s.id !== data.id && !s.sealed && manages(s.role));
  const withdraw = useWrite(path + "/withdraw", ack, true);
  useSpaceDraft(withdraw.locked);
  return (
    <article hidden={checking} className="stack space-record">
      <DownloadFile
        suspended={checking || choice === "withdraw"}
        file={{ ...file, media: "other" }}
        path={path + "/content"}
        privateFile={path}
      />
      {manages(data.role) && !file.removed_at && (
        <div
          className="stack"
          onKeyDown={(e) => {
            if (e.key === "Escape" && !withdraw.locked) set("");
          }}
        >
          {!choice ? (
            <div className="row">
              <button onClick={() => set("copy")}>Copy to another space</button>
              <button onClick={() => set("withdraw")}>Withdraw</button>
            </div>
          ) : (
            <>
              {choice === "copy" ? (
                list.error ? (
                  <Problem error={list.error} retry={list.retry} />
                ) : !eligible ? (
                  <Loading>Checking destinations</Loading>
                ) : !eligible.length ? (
                  <span>
                    You need another space you manage. <Link to={root}>View spaces</Link>
                  </span>
                ) : (
                  <>
                    <label>
                      Destination space
                      <select value={destination} onChange={(e) => select(e.target.value)}>
                        <option value="">Select a space</option>
                        {eligible.map((item) => (
                          <option value={item.id} key={item.id}>
                            {item.name}
                          </option>
                        ))}
                      </select>
                    </label>
                    <span>
                      Only this upload is copied. Withdrawing the original will leave the new copy
                      in place.
                    </span>
                    <button
                      disabled={!eligible.some((item) => item.id === destination)}
                      onClick={() => preview("copy", { file_id: String(id), destination }, data.id)}
                    >
                      Preview copy
                    </button>
                  </>
                )
              ) : (
                <>
                  <span>
                    Stop future downloads of file #{id}? Metadata, existing downloads and copies
                    remain.
                  </span>
                  <WriteProblem {...withdraw} />
                  <button
                    className="danger"
                    disabled={withdraw.pending}
                    onClick={() =>
                      withdraw.send(
                        withdraw.attempt?.payload ?? { version: String(data.version) },
                        () => {
                          set("");
                          done("File withdrawn.");
                        },
                      )
                    }
                  >
                    {withdraw.pending
                      ? "Withdrawing…"
                      : withdraw.attempt
                        ? "Retry withdrawal"
                        : "Confirm withdrawal"}
                  </button>
                </>
              )}
              <button disabled={withdraw.locked} onClick={() => set("")}>
                Cancel
              </button>
            </>
          )}
        </div>
      )}
    </article>
  );
}
