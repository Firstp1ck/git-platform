import { useContext } from "react";
import { shellOrigin } from "./advice";
import { Access, id, type Repo } from "./api";
import { slug } from "./routes";
import { CopyValue } from "./ui";

export function gitRemote(origin: string, repo: Repo) {
  if (!slug.test(repo.owner) || !slug.test(repo.name) || !/^https?:\/\/[a-z0-9.:-]+$/.test(origin))
    return;
  const path = "/git/" + repo.owner + "/" + repo.name + ".git";
  const url = repo.clone_url;
  if (url === origin + path) return url;
  // The browser drops an explicit default port when serializing location.origin.
  const host = new URL(origin);
  if (!host.port && url === origin + (host.protocol === "https:" ? ":443" : ":80") + path)
    return url;
}

export function checkoutCommand(origin: string, repo: number, anonymous: boolean, pull?: number) {
  const prefix = shellOrigin(origin);
  if (!prefix || !id.safeParse(repo).success || (pull !== undefined && !id.safeParse(pull).success))
    return;
  const client = prefix + " python3.13 cli/gp.py" + (anonymous ? " --anonymous" : "");
  return pull === undefined
    ? `${client} repo clone '${repo}' './repo-${repo}'`
    : `${client} pr checkout '${repo}' '${pull}' './repo-${repo}-pr-${pull}'`;
}

export function Checkout({ repo, pull, fork }: { repo: Repo; pull?: number; fork?: boolean }) {
  const { user, checking } = useContext(Access);
  if (checking || (!user && repo.visibility !== "public")) return null;
  const command = checkoutCommand(window.location.origin, repo.id, !user, pull);
  return (
    <details className="checkout">
      <summary>{pull ? "Check out with gp" : "Clone with gp"}</summary>
      {command ? (
        <div className="notice">
          <p>
            Run this Linux command from your trusted Git Platform installation. The destination
            directory must be new.
            {fork
              ? " This checks out the latest published revision with a detached HEAD. Later pushes to the fork are excluded."
              : pull && " This checks out the latest source commit with a detached HEAD."}
          </p>
          <CopyValue label={pull ? "PR checkout command" : "gp clone command"} value={command} />
          <p className="subtle">
            Your terminal and browser may use different accounts.{" "}
            {user ? (
              <>
                For private repositories, check <code>gp auth status</code> first.
              </>
            ) : (
              "This command reads the public repository anonymously."
            )}
          </p>
        </div>
      ) : (
        <p className="notice">
          To use gp, open the repository at the host’s trusted HTTPS domain or its canonical
          http://127.0.0.1 address with the correct port.
        </p>
      )}
    </details>
  );
}
