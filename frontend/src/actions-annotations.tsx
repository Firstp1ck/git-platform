import { useState } from "react";
import type { Annotation } from "./action-runs";

const pageSize = 5;
const partSize = 512;

export function StepAnnotations({ items }: { items: Annotation[] | null }) {
  const [page, setPage] = useState(0);
  if (!items) return <span className="subtle">Could not read annotations for this step.</span>;
  const last = Math.ceil(items.length / pageSize) - 1;
  const current = Math.min(page, last);
  const start = current * pageSize;
  return (
    <div className="step-annotations stack tight">
      <div className="row">
        <strong aria-live="polite">
          Annotations · {last > 0 && `${start + 1}–${Math.min(start + pageSize, items.length)} of `}
          {items.length}
        </strong>
        {last > 0 && (
          <>
            <button aria-label="First annotations" disabled={!current} onClick={() => setPage(0)}>
              First
            </button>
            <button
              aria-label="Previous annotations"
              disabled={!current}
              onClick={() => setPage(current - 1)}
            >
              Previous
            </button>
            <button
              aria-label="Next annotations"
              disabled={current === last}
              onClick={() => setPage(current + 1)}
            >
              Next
            </button>
            <button
              aria-label="Last annotations"
              disabled={current === last}
              onClick={() => setPage(last)}
            >
              Last
            </button>
          </>
        )}
      </div>
      <ol aria-label="Annotations" start={start + 1}>
        {items.slice(start, start + pageSize).map((item, index) => (
          <li key={start + index} className={"annotation annotation-" + item.level}>
            <strong>{item.level}</strong>
            {item.title && (
              <>
                {" "}
                · <Field label="title" value={item.title} />
              </>
            )}
            <div>
              {item.message ? <Field label="message" value={item.message} /> : <em>No message</em>}
            </div>
            {(item.file || item.line || item.col) && (
              <div className="row subtle">
                {item.file && (
                  <code>
                    <Field label="file" value={item.file} />
                  </code>
                )}
                {item.line && (
                  <span>
                    Line <Field label="line" value={item.line} />
                  </span>
                )}
                {item.col && (
                  <span>
                    Column <Field label="column" value={item.col} />
                  </span>
                )}
              </div>
            )}
          </li>
        ))}
      </ol>
    </div>
  );
}

// Move both adjacent boundaries back one unit when they split a surrogate pair.
function boundary(value: string, offset: number) {
  return /[\udc00-\udfff]/.test(value.charAt(offset)) ? offset - 1 : offset;
}

function Field({ label, value }: { label: string; value: string }) {
  const [part, setPart] = useState(0);
  const total = Math.ceil(value.length / partSize);
  const current = Math.min(part, total - 1);
  const start = boundary(value, current * partSize);
  const end = boundary(value, (current + 1) * partSize);
  const text = value.slice(start, end).replace(/[\p{Cc}\p{Cf}\p{Zl}\p{Zp}]/gu, (c) => {
    if (c === "\n") return "\\n";
    if (c === "\r") return "\\r";
    if (c === "\t") return "\\t";
    return "\\u" + c.codePointAt(0)!.toString(16).padStart(4, "0");
  });
  return (
    <>
      <bdi>{text}</bdi>
      {total > 1 && (
        <span className="row">
          <span aria-live="polite">
            {label} · part {current + 1} of {total}
          </span>
          <button
            aria-label={`Previous ${label} part`}
            disabled={!current}
            onClick={() => setPart(current - 1)}
          >
            Previous
          </button>
          <button
            aria-label={`Next ${label} part`}
            disabled={current + 1 === total}
            onClick={() => setPart(current + 1)}
          >
            Next
          </button>
        </span>
      )}
    </>
  );
}
