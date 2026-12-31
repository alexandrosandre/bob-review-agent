"""Read-only view of a repository at two commits, served from git objects.

The reviewer reads pull request content it must not trust, so its tools never run code from the
change and never touch the working tree: every read is `git show`, `git grep`, `git ls-tree` or
`git diff` against a commit.
"""
import fnmatch
import re
import subprocess

READ_LINE_LIMIT = 400
OUTPUT_CHAR_LIMIT = 24_000
SEARCH_LINE_LIMIT = 80
LIST_LIMIT = 300
DIFF_CHAR_LIMIT = 260_000
FILE_DIFF_CHAR_LIMIT = 48_000
# Files whose diffs say little line by line: lockfiles, snapshots, minified or generated output.
# TODO: add the folders of your repository that hold fixtures or generated files.
SKIPPED_DIFF_PATTERNS = (
    "*.lock", "*-lock.json", "*-lock.yaml", "*.min.js", "*.min.css", "*.snap", "*.map", "*.svg",
    "*.png", "*.jpg", "*.gif", "*.ico", "*.pdf", "*.woff", "*.woff2", "*/__snapshots__/*",
)


class ToolError(ValueError):
    """A tool call the model can correct, reported back to it as the tool's output."""


class Repo:
    """A repository seen at a pull request's head commit, with the commit the change starts from.

    `base` is the merge base of the pull request's head and its target branch, so that the
    difference between the two is the pull request's own change. Both commits must be present
    locally; nothing else of the history is needed.
    """

    def __init__(self, directory, base, head):
        self.directory = directory
        self.head = self._git("rev-parse", "--verify", f"{head}^{{commit}}").strip()
        self.base = self._git("rev-parse", "--verify", f"{base}^{{commit}}").strip()

    def _git(self, *args, accepted=(0,)):
        # quotePath off: a file name with a non-ASCII character comes back as it is, not escaped.
        # Literal pathspecs: a name that starts with ":" or holds a "*" is that file, no pattern.
        command = ["git", "--literal-pathspecs", "-C", self.directory, "-c", "core.quotePath=false",
                   *args]
        result = subprocess.run(command, capture_output=True, timeout=120, check=False)
        if result.returncode not in accepted:
            raise ToolError(result.stderr.decode("utf-8", "replace").strip()[:300] or "git failed")
        return result.stdout.decode("utf-8", "replace")

    def _commit(self, ref):
        if ref not in ("head", "base"):
            raise ToolError("ref must be 'head' or 'base'")
        return self.head if ref == "head" else self.base

    @staticmethod
    def _checked_path(path):
        outside = path.startswith(("/", "-")) or ".." in path.split("/") or "\x00" in path
        if not path or outside:
            raise ToolError(f"not a repository-relative path: {path!r}")
        return path.rstrip("/")

    def changed_files(self):
        """Return (status, path) for every file the change touches."""
        return self._changed_between(self.base, self.head)

    def _changed_between(self, start, end):
        # -z: a name is data the author chose. In git's line output a quote, a tab or a line
        # separator in it would hide the file from the review.
        fields = self._git("diff", "--name-status", "--no-renames", "-z", start, end).split("\0")
        return list(zip(fields[::2], fields[1::2]))

    def show(self, path, ref="head"):
        """Return a file's whole text at the head or base commit."""
        return self._git("show", f"{self._commit(ref)}:{self._checked_path(path)}")

    def read_file(self, path, start_line=1, end_line=None, ref="head"):
        """Return the numbered lines of a file at the head or base commit, and which lines they
        are when they are not the whole file."""
        lines = self.show(path, ref).split("\n")
        start = max(1, int(start_line or 1))
        last = start + READ_LINE_LIMIT - 1
        end = min(len(lines), int(end_line) if end_line else last, last)
        numbered = [f"{number:>5} | {lines[number - 1]}" for number in range(start, end + 1)]
        shown = _fit(numbered, OUTPUT_CHAR_LIMIT)
        end = start + len(shown) - 1
        partial = start > 1 or end < len(lines)
        note = f"\n[lines {start}-{end} of {len(lines)}]" if partial else ""
        return "\n".join(shown) + note

    def search(self, pattern, path=None, ref="head", context_lines=0):
        """Return the lines matching an extended regular expression, as path:line:text."""
        commit = self._commit(ref)
        context = min(int(context_lines or 0), 5)
        args = ["grep", "-n", "-I", "-E", f"-C{context}", "-e", pattern, commit]
        if path:
            args += ["--", self._checked_path(path)]
        found = self._git(*args, accepted=(0, 1))  # git grep exits 1 when nothing matches
        lines = [line.removeprefix(commit + ":")[:300] for line in found.splitlines()]
        if not lines:
            return "no matches"
        shown = _fit(lines[:SEARCH_LINE_LIMIT], OUTPUT_CHAR_LIMIT)
        if len(lines) > len(shown):
            more = len(lines) - len(shown)
            shown.append(f"[{more} more lines: narrow the pattern or the path]")
        return "\n".join(shown)

    def list_files(self, pattern, ref="head"):
        """Return the tracked files whose path matches a glob such as 'services/**/*.py'."""
        names = self._git("ls-tree", "-r", "-z", "--name-only", self._commit(ref)).split("\0")
        expression = re.compile(fnmatch.translate(pattern.replace("**/", "*").replace("**", "*")))
        matches = [name for name in names if expression.match(name)]
        if not matches:
            return "no files match"
        extra = len(matches) - LIST_LIMIT
        more = f"\n[{extra} more: narrow the glob]" if extra > 0 else ""
        return "\n".join(matches[:LIST_LIMIT]) + more

    def file_diff(self, path, skip_lines=None, limit=OUTPUT_CHAR_LIMIT * 2):
        """Return one file's change, each line carrying its line number in the new file. A change
        too long for one call ends with the `skip_lines` value that continues it."""
        path = self._checked_path(path)
        raw = self._git("diff", "--no-renames", "-U12", self.base, self.head, "--", path)
        if not raw.strip():
            return "the change does not touch this file"
        skipped = int(skip_lines or 0)
        lines = number_diff(raw).split("\n")[skipped:]
        if not lines:
            return "no more lines in this file's change"
        shown = _fit(lines, limit)
        if len(shown) < len(lines):
            shown.append("[this file's change is cut here: call file_diff with skip_lines "
                         f"{skipped + len(shown)} for the rest]")
        return "\n".join(shown)

    def file_groups(self, group_lines, most=8):
        """Split the changed files into at most `most` groups of about `group_lines` changed lines,
        neighbors together.

        Each group is one reviewer's part of a large change. A change that would need more than
        `most` groups gets larger ones, a file bigger than a group is a group of its own, and the
        smallest neighboring groups are joined while there are still more than `most`.
        """
        sizes = []
        numstat = self._git("diff", "--numstat", "--no-renames", "-z", self.base, self.head)
        for line in filter(None, numstat.split("\0")):
            added, removed, path = line.split("\t", 2)
            if added != "-" and not _skipped(path):
                sizes.append((path, int(added) + int(removed)))
        group_lines = max(group_lines, -(-sum(size for _, size in sizes) // most))
        groups, current, used = [], [], 0
        for path, size in sorted(sizes):
            if current and used + size > group_lines:
                groups.append((current, used))
                current, used = [], 0
            current.append(path)
            used += size
        if current:
            groups.append((current, used))
        while len(groups) > most:
            index = min(range(len(groups) - 1), key=lambda i: groups[i][1] + groups[i + 1][1])
            (paths, size), (next_paths, next_size) = groups[index], groups[index + 1]
            groups[index:index + 2] = [(paths + next_paths, size + next_size)]
        return [paths for paths, _ in groups]

    def changed_since(self, earlier):
        """Return (status, path) for every file the author changed since `earlier`, the same pull
        request at an earlier head, seen from the merge base it had then."""
        return self._changed_between(self._seen_from(earlier), self.head)

    def _seen_from(self, earlier):
        """Return what to compare the head with to see the author's own changes since `earlier`.

        That is the earlier head while the target branch has not moved under the pull request.
        After a merge of the target branch it is the earlier head with the same movement merged
        in, a tree git writes from the three commits without checking anything out: what the
        target branch brought is then on both sides and drops out. Where that merge conflicts the
        tree holds the conflict markers, and the difference shows how the author settled them.
        """
        if earlier.base == self.base:
            return earlier.head
        written = self._git("merge-tree", "--write-tree", f"--merge-base={earlier.base}",
                            earlier.head, self.base, accepted=(0, 1))  # 1: it conflicts
        return written.split("\n", 1)[0].strip()

    def numbered_diff(self, since=None, room=None):
        """Return the change for the prompt, and the files left out of it.

        With `since`, the same pull request at an earlier head, the change is what the author
        changed from that head to this one. Files that say little line by line
        are named without their content, and the rest is cut at a size the model's context can
        hold, or at `room` characters when another part of the prompt has taken some of that
        size; the model reads what was cut with the file tools.
        """
        room = DIFF_CHAR_LIMIT if room is None else room
        parts, omitted, used = [], [], 0
        start = self._seen_from(since) if since else self.base
        for status, path in self.changed_since(since) if since else self.changed_files():
            if _skipped(path):
                omitted.append(f"{status} {path} (not shown: generated, binary or fixture)")
                continue
            raw = self._git("diff", "--no-renames", "-U6", start, self.head, "--", path)
            lines = number_diff(raw).split("\n")
            shown = _fit(lines, FILE_DIFF_CHAR_LIMIT)
            if len(shown) < len(lines):
                shown.append("[this file's change is cut here: file_diff shows all of it, in "
                             "pieces]")
            body = "\n".join(shown)
            if used + len(body) > room:
                omitted.append(f"{status} {path} (not shown for size: read it with file_diff)")
                continue
            used += len(body)
            parts.append(body)
        return "\n".join(parts), omitted

    def changed_lines(self):
        """Return, per changed file, the new-file line numbers a review comment can anchor to."""
        anchors = {}
        # One diff per file: the name in a diff's header is written the way git quotes it.
        for _, path in self.changed_files():
            raw = self._git("diff", "--no-renames", "-U3", self.base, self.head, "--", path)
            new_line, in_hunk = 0, False
            for line in raw.split("\n"):
                if line.startswith("@@"):
                    new_line = int(re.match(r"@@ -\S+ \+(\d+)", line).group(1))
                    in_hunk = True
                elif in_hunk and line[:1] in ("+", " "):
                    anchors.setdefault(path, set()).add(new_line)
                    new_line += 1
        return anchors


def _skipped(path):
    return any(fnmatch.fnmatch(path, pattern) for pattern in SKIPPED_DIFF_PATTERNS)


def _fit(lines, limit):
    """Return the leading lines that fit in `limit` characters. A first line longer than the limit
    is cut to it and says so: nothing reads the rest of a line."""
    shown, used = [], 0
    for line in lines:
        if shown and used + len(line) + 1 > limit:
            break
        if len(line) > limit:
            line = f"{line[:limit]} [this line is longer and is cut here]"
        shown.append(line)
        used += len(line) + 1
    return shown


def number_diff(raw):
    """Rewrite a unified diff so that kept and added lines carry their new-file line number."""
    out, new_line, in_hunk = [], 0, False
    for line in raw.split("\n"):
        if line.startswith("diff --git"):
            in_hunk = False
            out.append(line)
        elif line.startswith("@@"):
            new_line = int(re.match(r"@@ -\S+ \+(\d+)", line).group(1))
            in_hunk = True
            out.append(line)
        elif not in_hunk:
            if line.startswith(("--- ", "+++ ", "new file", "deleted file", "Binary", "old mode",
                                "new mode")):
                out.append(line)
        elif line.startswith("+"):
            out.append(f"+{new_line:>5} | {line[1:]}")
            new_line += 1
        elif line.startswith("-"):
            out.append(f"-      | {line[1:]}")
        elif line.startswith(" "):
            out.append(f" {new_line:>5} | {line[1:]}")
            new_line += 1
    return "\n".join(out)
