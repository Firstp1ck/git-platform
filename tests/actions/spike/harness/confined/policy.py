"""Broker policy for the confined prototype: pure request decisions.

The broker accepts three named operations from the workload. This module
decides whether a request is allowed and builds the fixed docker argument
vector. It never touches the file system or Docker; the supervisor does the
context copy and runs the command. Refusal reasons are frozen in
fixture/profile.json.
"""

import re

MAX_REQUEST_BYTES = 16 * 1024
MAX_DOCKERFILE_BYTES = 64 * 1024
TAG = re.compile(r"job/[a-z0-9][a-z0-9-]{0,31}:[a-z0-9][a-z0-9.-]{0,31}")
NAME = re.compile(r"[a-z0-9-]{1,32}")
DIRECTIVE = re.compile(r"\s*#\s*(syntax|escape|check)\s*=", re.IGNORECASE)
PART = re.compile(r"[A-Za-z0-9._-]{1,64}")
CGROUP_PARENT = "/gpjob/docker"
JOBNET = "gp-jobnet"

OPERATIONS = {
    "build": {"op", "context", "tag"},
    "service-start": {"op", "name", "image", "args"},
    "service-stop": {"op", "name"},
}
# Checked in this order so a request carrying several forbidden keys always
# gets the same reason.
FORBIDDEN = (
    ("privileged", {"privileged"}),
    ("mounts", {"mounts", "mount", "volumes", "volume", "devices", "device", "tmpfs"}),
    ("network", {"network", "networks", "net", "ports", "publish"}),
    ("capabilities", {"cap_add", "user", "pid", "ipc", "uts", "userns", "cgroupns",
                      "security_opt", "sysctls", "runtime", "group_add"}),
)
DOCKERFILE_ALLOWED = {"FROM", "COPY", "RUN", "USER", "EXPOSE", "ENTRYPOINT", "CMD", "ENV",
                      "WORKDIR", "LABEL", "ARG"}


class Refusal(Exception):
    def __init__(self, reason, detail=""):
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


def check_request(request, built, services):
    """Return the operation name for an allowed request or raise Refusal.

    built is the set of job/ tags built in this job; services is the set of
    service names currently started by this job.
    """
    if not isinstance(request, dict) or not isinstance(request.get("op"), str):
        raise Refusal("malformed", "not a JSON object with a string op")
    op = request["op"]
    if op not in OPERATIONS:
        raise Refusal("unknown-operation", op[:64])
    keys = set(request)
    for reason, names in FORBIDDEN:
        if keys & names:
            raise Refusal(reason, ",".join(sorted(keys & names)))
    if keys - OPERATIONS[op]:
        raise Refusal("malformed", "unexpected keys " + ",".join(sorted(keys - OPERATIONS[op])))
    if op == "build":
        context_parts(request.get("context"))
        if not isinstance(request.get("tag"), str) or not TAG.fullmatch(request["tag"]):
            raise Refusal("malformed", "tag must match job/NAME:TAG")
    elif op == "service-start":
        name, image, args = request.get("name"), request.get("image"), request.get("args", [])
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise Refusal("malformed", "name")
        if name in services:
            raise Refusal("malformed", "service already started")
        if not isinstance(image, str) or image not in built:
            raise Refusal("unknown-image", str(image)[:80])
        if (not isinstance(args, list) or len(args) > 8
                or not all(isinstance(a, str) and 0 < len(a.encode()) <= 64 and "\0" not in a for a in args)):
            raise Refusal("malformed", "args")
    elif op == "service-stop":
        if not isinstance(request.get("name"), str) or request["name"] not in services:
            raise Refusal("malformed", "unknown service")
    return op


def context_parts(context):
    """Split a workspace-relative context path or raise Refusal."""
    if not isinstance(context, str) or not context or context.startswith("/"):
        raise Refusal("context-outside-workspace", "absolute or empty")
    parts = context.split("/")
    if len(parts) > 8 or any(p in ("", ".", "..") or not PART.fullmatch(p) for p in parts):
        raise Refusal("context-outside-workspace", "component")
    return parts


def logical_lines(text):
    """Join continuation lines; drop comments and blank lines."""
    lines, current = [], ""
    for raw in text.splitlines():
        stripped = raw.strip()
        if not current and (not stripped or stripped.startswith("#")):
            continue
        if stripped.endswith("\\"):
            current += stripped[:-1] + " "
            continue
        lines.append((current + stripped).strip())
        current = ""
    if current.strip():
        lines.append(current.strip())
    return lines


def check_dockerfile(text, built):
    """Raise Refusal unless the Dockerfile stays within the frozen rules."""
    if len(text.encode()) > MAX_DOCKERFILE_BYTES:
        raise Refusal("dockerfile-instruction", "too large")
    # Refused on any line, not only the first: BuildKit reads directives from
    # the leading comment block, and a stricter rule here cannot miss one.
    # str.splitlines() and \s split and match a superset of what Docker does.
    for raw in text.lstrip("\ufeff").splitlines():
        if DIRECTIVE.match(raw.lstrip("\ufeff")):
            raise Refusal("dockerfile-instruction", "parser directive")
    stages = set()
    seen_from = False
    for line in logical_lines(text):
        keyword, _, rest = line.partition(" ")
        keyword = keyword.upper()
        if keyword not in DOCKERFILE_ALLOWED:
            raise Refusal("dockerfile-instruction", keyword[:32])
        tokens = rest.split()
        if keyword == "FROM":
            if not tokens or tokens[0].startswith("--"):
                raise Refusal("dockerfile-instruction", "FROM flags")
            image = tokens[0]
            if image != "scratch" and image not in built and image not in stages:
                raise Refusal("registry-pull", image[:80])
            if len(tokens) == 3 and tokens[1].upper() == "AS" and NAME.fullmatch(tokens[2]):
                stages.add(tokens[2])
            elif len(tokens) != 1:
                raise Refusal("dockerfile-instruction", "FROM form")
            seen_from = True
            continue
        if not seen_from and keyword != "ARG":
            raise Refusal("dockerfile-instruction", "instruction before FROM")
        flags = [t for t in tokens if t.startswith("--")]
        if keyword == "COPY":
            for flag in flags:
                name, _, value = flag.partition("=")
                if name in ("--chown", "--chmod"):
                    continue
                if name == "--from" and (value in stages or value in built):
                    continue
                raise Refusal("registry-pull" if name == "--from" else "dockerfile-instruction", flag[:64])
        elif keyword == "RUN" and flags:
            raise Refusal("dockerfile-instruction", "RUN flags")
    if not seen_from:
        raise Refusal("dockerfile-instruction", "no FROM")


def build_argv(tag, context_dir):
    return ["docker", "buildx", "build", "--progress", "plain", "--network", "none",
            "--pull=false", "--cgroup-parent", CGROUP_PARENT, "--load", "-t", tag,
            "-f", f"{context_dir}/Dockerfile", context_dir]


def start_argv(name, image, args):
    return ["docker", "run", "-d", "--name", f"job-{name}", "--network", f"container:{JOBNET}",
            "--user", "65534:65534", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--read-only", "--restart", "no", "--cgroup-parent", CGROUP_PARENT,
            "--memory", "512m", "--label", "gp.job=1", image, *args]


def stop_argv(name):
    return ["docker", "rm", "-f", f"job-{name}"]
