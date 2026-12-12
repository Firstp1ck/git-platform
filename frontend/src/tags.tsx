import { Link, useLocation, useNavigate, useSearchParams } from "react-router";
import { Tag as TagIcon } from "lucide-react";
import { useRead } from "./api";
import { Directory, Source } from "./code";
import { tag, tags, tagLink, type Tag } from "./distribution";
import { CopyValue, Loading, Problem } from "./ui";

function TagInfo({
  root,
  item,
  detail = false,
  browsing = false,
}: {
  root: string;
  item: Tag;
  detail?: boolean;
  browsing?: boolean;
}) {
  return (
    <div className="pad row tag-info">
      <div className="stack">
        <div className="row">
          <TagIcon />
          {detail ? (
            <h2>
              <bdi>{item.name}</bdi>
            </h2>
          ) : (
            <Link to={tagLink(root, item.name)}>
              <strong>
                <bdi>{item.name}</bdi>
              </strong>
            </Link>
          )}
          <span className="subtle">
            {item.kind === "tag" ? "Annotated" : "Lightweight"} · {item.target_kind}
          </span>
        </div>
        <div className="row subtle">
          Tag ID <CopyValue value={item.oid} label="tag ID" short={!detail} />
          {item.commit && (
            <>
              Commit <CopyValue value={item.commit} label="tag commit" short={!detail} />
            </>
          )}
        </div>
      </div>
      <div className="row push">
        {item.release_id && <Link to={root + "/releases/" + item.release_id}>View release</Link>}
        {browsing ? null : item.commit ? (
          <Link className="button" to={tagLink(root, item.name, item.oid)}>
            Browse source
          </Link>
        ) : (
          <span>No commit to browse</span>
        )}
      </div>
    </div>
  );
}

export function Tags({ id }: { id: number }) {
  const root = "/repos/" + id;
  const path = root + "/tags";
  const [params] = useSearchParams();
  const name = params.get("name");
  const oid = params.get("oid");
  const navigate = useNavigate();
  const { key } = useLocation();
  const list = useRead(name === null ? path : null, tags);
  const exact = useRead(
    name !== null ? root + "/tag?" + new URLSearchParams({ name }) : null,
    tag,
    false,
    key,
  );
  const file = params.get("path") ?? "";
  const parts = file ? file.split("/") : [];
  const View = params.get("view") === "blob" ? Source : Directory;
  const pinned = oid !== null || params.has("view") || params.has("path");
  return (
    <>
      <div className="heading">
        <h1>Tags</h1>
        {name !== null && <Link to={path}>All tags</Link>}
      </div>
      <section className="panel distribution">
        <form
          className="row toolbar lookup"
          key={name}
          onSubmit={(e) => {
            e.preventDefault();
            navigate(tagLink(root, String(new FormData(e.currentTarget).get("name"))));
          }}
        >
          <label>
            Exact tag name
            <input
              name="name"
              defaultValue={name ?? ""}
              required
              autoCapitalize="none"
              spellCheck={false}
            />
          </label>
          <button className="primary">Find tag</button>
        </form>
        {name === null ? (
          list.error ? (
            <Problem error={list.error} retry={list.retry}>
              {list.error.status === 413 &&
                "There are too many tags to list. Find a tag by its exact name above."}
            </Problem>
          ) : !list.data ? (
            <Loading>Loading tags</Loading>
          ) : !list.data.items.length ? (
            <p className="pad">No tags yet. Push a Git tag to make it available here.</p>
          ) : (
            list.data.items.map((item) => <TagInfo key={item.name} item={item} root={root} />)
          )
        ) : exact.error ? (
          <Problem error={exact.error} retry={exact.retry}>
            {pinned && <Link to={tagLink(root, name)}>Refresh tag</Link>}
          </Problem>
        ) : !exact.data ? (
          <Loading>Looking up tag</Loading>
        ) : exact.data.name !== name || (pinned && oid !== exact.data.oid) ? (
          <p role="alert" className="problem">
            The tag moved or the pinned ID is invalid.{" "}
            <Link to={tagLink(root, name)}>Refresh tag</Link>
          </p>
        ) : (
          <>
            <TagInfo item={exact.data} root={root} detail browsing={!!oid && !!exact.data.commit} />
            {oid && exact.data.commit && (
              <>
                <nav className="row toolbar crumbs" aria-label="Tag path">
                  <Link to={tagLink(root, name, oid)}>{name}</Link>
                  {parts.map((part, i) => (
                    <span key={i} className="row">
                      /
                      {i === parts.length - 1 ? (
                        <bdi>{part}</bdi>
                      ) : (
                        <Link to={tagLink(root, name, oid, parts.slice(0, i + 1).join("/"))}>
                          {part}
                        </Link>
                      )}
                    </span>
                  ))}
                  <Link className="push" to={tagLink(root, name)}>
                    Refresh tag
                  </Link>
                </nav>
                <View id={id} branch={name} path={file} tagOid={oid} />
              </>
            )}
          </>
        )}
      </section>
    </>
  );
}
