"""Read-only YAML Actions job logs: `gp actions run logs ID RUN [--job JOB] [--find TEXT]`.

The shape follows scheduler.read_run_logs and results._append_log_chunk on the server. Chunks of
one claim come in sequence order from 1, each stores sanitized text that is never empty, and
line numbers continue across chunks: a chunk counts every LF plus a final line without one, so
the next chunk starts on a new line. A reused job reads the chunks of the row that ran, under the
selected row's ID. The whole document is checked before anything is printed.

Rendering walks the text with str.find, str.rfind and str.count instead of splitting it, so a
log of many short lines or one very long line allocates only what is shown. Server line counts
are compared, never used to size anything.
"""

from gp_actions_inspect import STEP_PHASES
from gp_actions_runs import count, nullable
from gp_response import positive, safe, timestamp

LOG_FIELDS = {
    "run_id",
    "attempt_number",
    "job_id",
    "published_at",
    "expires_at",
    "truncated",
    "chunks",
}
CHUNK_FIELDS = {"seq", "phase", "step_ordinal", "line_start", "line_count", "content", "truncated"}
# Terminal display bounds; gp --json returns the complete log.
LINES_SHOWN = 2000
MATCHES_SHOWN = 200
LINE_SHOWN = 1000


def lines_in(content):
    """Lines the server counts for one chunk: every LF, plus a final line without one."""
    return content.count("\n") + (not content.endswith("\n"))


def chunk(row):
    return (
        isinstance(row, dict)
        and row.keys() == CHUNK_FIELDS
        and positive(row["seq"])
        and row["phase"] in STEP_PHASES
        and count(row["step_ordinal"])
        and positive(row["line_start"])
        and positive(row["line_count"])
        and isinstance(row["content"], str)
        and row["content"] != ""
        and type(row["truncated"]) is bool
    )


def document(args, data):
    """One read_run_logs document for the requested run and, when given, the requested job."""
    if not (
        isinstance(data, dict)
        and data.keys() == LOG_FIELDS
        and positive(data["run_id"])
        and data["run_id"] == args.run
        and positive(data["attempt_number"])
        and positive(data["job_id"])
        and (args.job is None or data["job_id"] == args.job)
        and timestamp(data["published_at"])
        and nullable(data["expires_at"], timestamp)
        and type(data["truncated"]) is bool
        and isinstance(data["chunks"], list)
        and all(map(chunk, data["chunks"]))
    ):
        return False
    line = 1
    for index, row in enumerate(data["chunks"], start=1):
        if row["seq"] != index or row["line_start"] != line:
            return False
        if row["line_count"] != lines_in(row["content"]):
            return False
        line += row["line_count"]
    return data["truncated"] == any(row["truncated"] for row in data["chunks"])


def follow(args, *, machine):
    account = f" --account {args.account}" if getattr(args, "account", None) else ""
    flag = " --json" if machine else ""
    job = f" --job {args.job}" if args.job is not None else ""
    return f"gp{account}{flag} actions run logs {args.id} {args.run}{job}"


class Display:
    """Bounded terminal lines with the client limits it had to apply."""

    def __init__(self, find):
        self.find = find
        self.lines = []
        self.matched = 0
        self.last = None
        self.long = False
        self.full = False

    def room(self):
        if len(self.lines) >= LINES_SHOWN or (self.find and self.matched >= MATCHES_SHOWN):
            self.full = True
        return not self.full

    def add(self, row, number, content, start, end, *, match=False):
        """Show one line, or report False once a display bound is reached."""
        if not self.room():
            return False
        gap = self.find and self.last is not None and number != self.last + 1
        shown = safe(content[start : min(end, start + LINE_SHOWN)])
        if end - start > LINE_SHOWN:
            shown += "…"
            self.long = True
        mark = ("> " if match else "  ") if self.find else ""
        prefix = "  --\n" if gap else ""
        self.lines.append(f"{prefix}{mark}L{number}  {row['phase']} {row['step_ordinal']}  {shown}")
        self.last = number
        self.matched += match
        return True


def line_end(content, start):
    end = content.find("\n", start)
    return len(content) if end == -1 else end


def plain(display, rows):
    for row in rows:
        content, start, number = row["content"], 0, row["line_start"]
        while start < len(content):
            end = line_end(content, start)
            if not display.add(row, number, content, start, end):
                return
            start, number = end + 1, number + 1


def matches(content, needle):
    """(first line, last line, start of the first line) per matching line, in order.

    Indexes count LF only and start at 0 for the chunk. A needle that holds LF spans lines inside
    the chunk; after a match the scan resumes on the next line, so each line yields at most once.
    """
    extra = needle.count("\n") - needle.endswith("\n")
    position = line = 0
    while (index := content.find(needle, position)) != -1:
        line += content.count("\n", position, index)
        yield line, line + extra, content.rfind("\n", 0, index) + 1
        newline = content.find("\n", index)
        if newline == -1:
            return
        line += 1
        position = newline + 1


class Walk:
    """The next unshown line of one chunk and where it starts; context never leaves the chunk."""

    def __init__(self, display, row):
        self.display, self.row = display, row
        self.content, self.base = row["content"], row["line_start"]
        self.shown = self.cursor = 0

    def show(self, stop, first):
        """Show lines up to index stop, marking those from index first; False at a bound."""
        content = self.content
        while self.shown <= stop and self.cursor < len(content):
            end = line_end(content, self.cursor)
            number = self.base + self.shown
            if not self.display.add(
                self.row, number, content, self.cursor, end, match=self.shown >= first
            ):
                return False
            self.shown, self.cursor = self.shown + 1, end + 1
        return True


def searched(display, rows, needle, context):
    for row in rows:
        walk = Walk(display, row)
        due = -1
        for first, last, start in matches(walk.content, needle):
            # Context after the previous match, never into this match's lines.
            if not walk.show(min(due, first - 1), first):
                return
            if walk.shown <= first:
                lead = max(walk.shown, first - context)
                # At most `context` steps back from the start of the matching line.
                for _ in range(first - lead):
                    start = walk.content.rfind("\n", 0, start - 1) + 1
                walk.shown, walk.cursor = lead, start
            if not walk.show(last, first):
                return
            due = last + context
        if not walk.show(due, due + 1):
            return


def block(args, data):
    find = getattr(args, "find", None)
    rows = data["chunks"]
    expiry = f"kept until {data['expires_at']}" if data["expires_at"] else "no expiry recorded"
    lines = [
        f"Run {data['run_id']}  attempt {data['attempt_number']}  job {data['job_id']}"
        f"  published {data['published_at']}  {expiry}"
    ]
    if args.job is None:
        lines.append(
            f"Job {data['job_id']} is the first job of the latest attempt. Choose another with"
            f" --job ROW_ID from {follow_jobs(args)}."
        )
    total = sum(row["line_count"] for row in rows)
    if not rows:
        lines.append("No log output was recorded for this job.")
        return "\n".join(lines)
    display = Display(find)
    if find:
        searched(display, rows, find, args.context)
    else:
        plain(display, rows)
    lines.append(f"Lines {total}, labeled L<number> <phase> <step ordinal>.")
    if find and not display.matched and not display.full:
        lines.append(f"No matches: none of the {total} lines contains the literal text.")
    else:
        lines.extend(display.lines)
    if display.full:
        kind = (
            f"{len(display.lines)} lines including {display.matched} matching"
            if find
            else f"the first {len(display.lines)} of {total} lines"
        )
        lines.append(
            f"Display limit: gp showed {kind} and stopped. {follow(args, machine=True)}"
            " returns the complete log."
        )
    if display.long:
        lines.append(
            f"Display limit: lines over {LINE_SHOWN} characters end with …;"
            f" {follow(args, machine=True)} returns them in full."
        )
    if data["truncated"]:
        lines.append(
            "Server truncation: the job exceeded its runner pool's log byte limit, so the stored"
            " log ends early."
        )
    return "\n".join(lines)


def follow_jobs(args):
    account = f" --account {args.account}" if getattr(args, "account", None) else ""
    return f"gp{account} actions run jobs {args.id} {args.run}"
