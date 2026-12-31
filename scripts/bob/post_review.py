"""Bob: review a pull request and post the findings on it.

Usage: python3 post_review.py --pull <number> [--repo-dir <dir>] [--config <json>] [--dry-run]
           [--session-dir <dir>]

Each finding becomes a comment: on its line when the change has that line, on the pull request
otherwise. A summary comment is rewritten on every run and names the commit it reviewed: the next
run reviews what the author changed since that commit, and does nothing when that is nothing (a
merge of the base branch, a re-run on the same commit). Findings from earlier runs
are read back from the pull request and given to the reviewer, so a defect is reported once
however often the branch is pushed. The review of a later push continues the session of the
review before it, the conversation in which the reviewer read the whole pull request: each run
leaves it in `--session-dir` (or BOB_SESSION_DIR) for the workflow to upload, and the next run
fetches it (session_store.py).

The reviewer's comments carry no hidden marker. It finds them again by what they visibly open or end
with and by their author being its own account (BOB_LOGIN), so nobody else's comment that copies
those words, a person's or another bot's, changes what it reviews. Whoever may edit its comments
can still change them (docs/design.md, Dragons).
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from repo_view import Repo  # noqa: E402  pylint: disable=wrong-import-position
from review import DEFAULT_CONFIG, SEVERITIES, review, review_push  # noqa: E402  pylint: disable=wrong-import-position
import session_store  # noqa: E402  pylint: disable=wrong-import-position
from session_store import READ_RETRY_WAITS, SERVER_ERROR  # noqa: E402  pylint: disable=wrong-import-position

# The account the run posts as: the GitHub App's (`<slug>[bot]`), or the run's own token's.
OWN_LOGIN = os.environ.get("BOB_LOGIN") or "github-actions[bot]"
SUMMARY_HEADING = "## Bob's review"
FINDING_SIGN = "<sub>Bob · "
# The most comments one review carries. GitHub can answer a server error to a review of several
# dozen comments, while storing it.
REVIEW_COMMENTS = 20
# GitHub's answers to a token it does not accept for the call: unknown, not allowed, shown
# nothing, or over its rate limit.
REFUSED = re.compile(r"HTTP (?:40[134]|429)")
# GitHub is given this long, this many times, to show a review it answered a server error to.
SETTLE_SECONDS = 10
SETTLE_READS = 2
REVIEWED_HEAD = re.compile(r"^Reviewed commit: `([0-9a-f]{40})`", re.M)
UNPLACED_AT = re.compile(r"`([^`\n]+:\d+)`, outside the changed lines")
# What GitHub may act on when a comment is posted or shown, or hide from the person who reads it
# while an agent that reads its source sees it: an @ (a mention), the character references that
# write one, Markdown's "![", every HTML tag and comment, and the "]:" of a link definition. Every
# @ is taken, whatever stands before it: GitHub's Markdown preview reads one as a mention behind a
# slash, inside emphasis or after a character reference, and no list of such places is complete.
LIVE = re.compile(r"@|&(?=#|commat)|!(?=\[)|<(?=[a-z/!?])|\](?=:)", re.I)
# GitHub refuses a comment over 65,536 characters; the summary stays well under it.
CHECKED_CHAR_LIMIT = 20_000
CHECKED_OPEN = "<details><summary>What was checked</summary>"


def gh_api(path, method="GET", payload=None):
    arguments = ["gh", "api", "-X", method, path]
    if payload is not None:
        arguments += ["--input", "-"]
    # The reviewer's own account posts what it writes, when the run was given that account's token
    # (BOB_POST_TOKEN). The token may only write to pull requests, so everything the run reads
    # stays on the run's own token, which also posts when there is no other and when GitHub
    # refuses the account's: a review that was paid for is posted under either account.
    post_token = os.environ.get("BOB_POST_TOKEN") if method != "GET" else None
    tokens = [post_token, None] if post_token else [None]
    # A read is sent again after a server error, which GitHub gets over within seconds. A write
    # is not: GitHub may have stored what it answered a server error to, and it would appear twice.
    waits = list(READ_RETRY_WAITS) if method == "GET" else []
    while True:
        for token in tokens:
            result = subprocess.run(
                arguments, input=json.dumps(payload) if payload is not None else None,
                capture_output=True, text=True, check=False,
                env={**os.environ, "GH_TOKEN": token} if token else None)
            if not (token and result.returncode != 0 and REFUSED.search(result.stderr)):
                break
            # A warning on the run when a new comment may appear under the other account, and
            # when GitHub does not know the token at all (401). The rewrite of a summary the other
            # account wrote is none: GitHub can refuse it (403) on every push of a pull request,
            # and the summary stays that account's either way.
            warning = "::warning::" if method == "POST" or "HTTP 401" in result.stderr else ""
            refusal = " ".join(result.stderr.split())[:200]
            print(f"{warning}The reviewer's own account was refused for {method} {path}; the "
                  f"run's token is tried: {refusal}", file=sys.stderr, flush=True)
        if result.returncode == 0 or not waits or not SERVER_ERROR.search(result.stderr):
            break
        wait = waits.pop(0)
        print(f"GitHub answered a server error to {method} {path}; it is sent again in {wait} "
              f"seconds: {' '.join(result.stderr.split())[:200]}", file=sys.stderr, flush=True)
        time.sleep(wait)
    if result.returncode != 0:
        raise RuntimeError(f"gh api {method} {path}: {result.stderr.strip()[:500]}")
    return json.loads(result.stdout) if result.stdout.strip() else None


def gh_pages(path):
    """Every item of a paginated list, requested page by page until a short one."""
    items, page = [], 1
    while True:
        batch = gh_api(f"{path}{'&' if '?' in path else '?'}per_page=100&page={page}")
        items += batch
        if len(batch) < 100:
            return items
        page += 1


def finding_footer(body):
    """Return the footer line of one of this reviewer's findings, None for any other text."""
    last_line = body.rstrip().rsplit("\n", 1)[-1]
    return last_line if last_line.startswith(FINDING_SIGN) else None


def by_bot(comments):
    """The comments a bot wrote."""
    return [comment for comment in comments
            if (comment.get("user") or {}).get("type") == "Bot" and comment.get("body")]


def by_itself(comments):
    """The comments this reviewer's own account wrote. What it reads back decides what it reviews
    and what it does not report again, so another account's words must not count."""
    return [comment for comment in by_bot(comments) if comment["user"].get("login") == OWN_LOGIN]


def own_comments(repository, pull):
    """Return this reviewer's summary comment (or None) and the lines naming its earlier findings.

    Its comments are its own account's: the summary is the conversation comment that opens with the
    summary heading, a finding any inline or conversation comment that ends with the finding
    footer.
    """
    inline = by_itself(gh_pages(f"repos/{repository}/pulls/{pull}/comments"))
    conversation = by_itself(gh_pages(f"repos/{repository}/issues/{pull}/comments"))
    summaries = [comment for comment in conversation
                 if comment["body"].startswith(SUMMARY_HEADING)]
    findings = []
    for comment in inline + conversation:
        last_line = finding_footer(comment["body"])
        if not last_line:
            continue
        unplaced = UNPLACED_AT.search(last_line)
        if comment.get("path"):
            line = comment.get("original_line") or comment.get("line") or "?"
            where = f"{comment['path']}:{line} "
        else:
            where = f"{unplaced.group(1)} " if unplaced else ""
        title = comment["body"].splitlines()[0].strip("* ")
        findings.append(f"- {where}{title}".replace("\u200b", ""))  # as it read before inert()
    return (summaries[-1] if summaries else None), findings


def inert(text):
    """Return text the model wrote so that posting it notifies nobody, loads nothing and
    carries no HTML and no link definition.

    A zero-width space breaks every @, which could notify an account, every HTML tag, comment and
    link definition, which could hide words from a person that an agent reads, and every image,
    whose address GitHub fetches when the comment is shown and which would carry whatever the model
    put in that address to another host. They are broken wherever they stand, code spans
    included: where a code span ends is GitHub's to decide, and a backtick placed to fool a
    simpler reading of it would let either through. The price is an invisible character in
    quoted code and a dead link where an address holds an @.
    """
    return LIVE.sub(lambda found: found.group() + "\u200b", text)


def reviewed_commit(summary):
    """Return the commit a summary comment names as reviewed, or None. What the passes wrote,
    which the summary folds away after that line, is not read."""
    found = REVIEWED_HEAD.search(summary.split("<details>", 1)[0])
    return found.group(1) if found else None


def comment_body(finding, line=None):
    """Return a finding as a comment; `line` is where it is posted when that is not its own line."""
    notes = [finding["category"]]
    if finding.get("reported_by", 1) > 1:
        notes.append("found by more than one pass")
    if line is None:
        # The path is model text as well: without a backtick or a line break it stays in its span.
        path = inert(re.sub(r"[`\r\n]", "", finding["path"]))
        notes.append(f"`{path}:{finding['line']}`, outside the changed lines")
    elif line != finding["line"]:
        notes.append(f"about line {finding['line']}, the nearest changed line is this one")
    title, body = inert(finding["title"]), inert(finding["body"])
    return (f"**{finding['severity'].capitalize()}: {title}**\n\n{body}\n\n"
            f"{FINDING_SIGN}{' · '.join(notes)}</sub>")


def anchor(finding, anchors):
    """Return the line an inline comment can sit on: the finding's line, or the nearest line of the
    change in its file; None when the change does not touch the file."""
    lines = anchors.get(finding["path"])
    if not lines:
        return None
    return min(lines, key=lambda line: (abs(line - finding["line"]), line))


def summary_body(result, head, *, earlier_count, since):
    """Return the summary comment: what this run found, which commit counts as reviewed, and
    what its passes wrote down about what they checked, for a person to read.

    A run in which a pass failed leaves the earlier reviewed commit in place, so that the next
    run, a re-run on the same commit included, covers again what the failed passes did not.
    """
    findings = result["findings"]
    counts = [(severity, sum(1 for finding in findings if finding["severity"] == severity))
              for severity in reversed(SEVERITIES)]
    listed = ", ".join(f"{count} {severity}" for severity, count in counts if count)
    scope = f"the changes since `{since[:7]}`" if since else "the whole pull request"
    lines = [SUMMARY_HEADING, ""]
    if findings:
        plural = "s" if len(findings) != 1 else ""
        lines.append(f"{len(findings)} new finding{plural} ({listed}), each in a comment of its "
                     f"own, from a review of {scope}.")
    else:
        lines.append(f"No new findings from a review of {scope}.")
    if earlier_count:
        lines.append(f"Earlier runs reported {earlier_count} on this pull request; they are not "
                     "repeated.")
    if result["failed_passes"]:
        lines.append(f"{result['failed_passes']} of {len(result['passes'])} review passes failed "
                     "and found nothing; the others' findings are posted.")
    checked = inert("\n\n".join(result["checked"]))
    if len(checked) > CHECKED_CHAR_LIMIT:
        checked = checked[:CHECKED_CHAR_LIMIT] + "\n\n[cut for length]"
    usage = result["usage"]
    reviewed = since if result["failed_passes"] else head
    footer = [f"{len(result['passes'])} passes", f"{result['seconds']:.0f}s",
              f"${usage['cost_usd']:.2f}", ", ".join(usage["cost_by_model"])]
    if since:
        # These lines show how often a session is kept, and why not.
        footer.append(f"new session: {result['restarted']}" if result["restarted"]
                      else "session kept")
    lines += ([""] + ([f"Reviewed commit: `{reviewed}`", ""] if reviewed else []) +
              [CHECKED_OPEN, "", checked, "", "</details>", "",
              "---", f"<sub>{' · '.join(footer)}</sub>"])
    return "\n".join(lines)


def unchanged_body(head, since):
    """Return the summary for a push the author changed nothing in."""
    return "\n".join([
        SUMMARY_HEADING, "",
        f"`{head[:7]}` brings no change by the author since the commit last reviewed: that "
        "review stands.", "", f"Reviewed commit: `{since}`"])


def write_summary(repository, pull, existing, body):
    """Rewrite the summary comment, or post one. A summary that neither the reviewer's account
    nor the run's wrote (a run by hand under another bot) is not this run's to edit: a new one is
    posted, which later runs find as the latest."""
    if existing:
        try:
            gh_api(f"repos/{repository}/issues/comments/{existing['id']}", "PATCH",
                   {"body": body})
            return
        except RuntimeError as error:
            if "HTTP 403" not in str(error) and "HTTP 404" not in str(error):
                raise
            print(f"the summary comment could not be rewritten, posting a new one: {error}",
                  file=sys.stderr, flush=True)
    gh_api(f"repos/{repository}/issues/{pull}/comments", "POST", {"body": body})


def not_stored(repository, pull, head, batch):
    """Return the comments of a review that the pull request does not hold on the commit, looking
    again after a wait while some are missing: GitHub may still be storing the review. Any bot's
    comment counts here, since GitHub may have refused the own account's token during this run."""
    def key(path, line, body):
        # Its file, its line, its title and its footer, which GitHub stores as they were sent;
        # the footer names the finding's own line when the comment sits on another.
        text = body.strip()
        return path, line, text.split("\n", 1)[0], text.rsplit("\n", 1)[-1]

    missing = batch
    for _ in range(SETTLE_READS):
        time.sleep(SETTLE_SECONDS)
        stored = {key(comment["path"], comment["original_line"] or comment["line"],
                      comment["body"])
                  for comment in by_bot(gh_pages(f"repos/{repository}/pulls/{pull}/comments"))
                  if comment["original_commit_id"] == head}
        missing = [(finding, comment) for finding, comment in batch
                   if key(comment["path"], comment["line"], comment["body"]) not in stored]
        if not missing:
            break
    return missing


def post_findings(repository, pull, head, findings, anchors):
    """Post each finding: on its line where GitHub takes it, else as a comment on the pull request,
    so that every finding has a comment of its own that later runs read back."""
    placed, unplaced = [], []
    for finding in findings:
        line = anchor(finding, anchors)
        if line is None:
            unplaced.append(finding)
        else:
            placed.append((finding, {"path": finding["path"], "line": line, "side": "RIGHT",
                                     "body": comment_body(finding, line)}))
    for start in range(0, len(placed), REVIEW_COMMENTS):
        batch = placed[start:start + REVIEW_COMMENTS]
        try:
            gh_api(f"repos/{repository}/pulls/{pull}/reviews", "POST",
                   {"commit_id": head, "event": "COMMENT", "body": "",
                    "comments": [comment for _, comment in batch]})
            continue
        except RuntimeError as error:
            # GitHub refuses the whole review (422) when one line is outside its own diff of the
            # pull request (a renamed file's unchanged lines, for one), and can answer a server
            # error to a review it goes on to store. Either way each comment of the review that is
            # not on the pull request is posted on its own; any other failure ends the run.
            if SERVER_ERROR.search(str(error)):
                batch = not_stored(repository, pull, head, batch)
            elif "HTTP 422" not in str(error):
                raise
        for finding, comment in batch:
            try:
                gh_api(f"repos/{repository}/pulls/{pull}/comments", "POST",
                       {"commit_id": head, **comment})
            except RuntimeError as refused:
                if "HTTP 422" not in str(refused):
                    raise
                unplaced.append(finding)
    for finding in unplaced:
        gh_api(f"repos/{repository}/issues/{pull}/comments", "POST",
               {"body": comment_body(finding)})


def git(repo_dir, *args):
    return subprocess.run(["git", "-C", repo_dir, *args], capture_output=True, text=True,
                          check=False)


def fetch(repo_dir, *commits):
    """Make the commits available locally and say whether they all are.

    The reviewer reads trees, never history, so the workflow's one-commit-deep checkout fetches
    each commit one deep too. A full clone fetches without a depth: a depth would cut its history.
    """
    missing = [commit for commit in commits
               if git(repo_dir, "cat-file", "-e", commit + "^{commit}").returncode != 0]
    if not missing:
        return True
    shallow = git(repo_dir, "rev-parse", "--is-shallow-repository").stdout.strip() == "true"
    depth = ["--depth=1"] if shallow else []
    return git(repo_dir, "fetch", "--no-tags", *depth, "origin", *missing).returncode == 0


def merge_base(repository, pull, commit):
    """Return where a commit of the pull request left its target branch."""
    compare = gh_api(f"repos/{repository}/compare/{pull['base']['sha']}...{commit}")
    return compare["merge_base_commit"]["sha"]


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo-dir", default=".")
    parser.add_argument("--pull", required=True, type=int)
    parser.add_argument("--config")
    parser.add_argument("--dry-run", action="store_true",
                        help="Review and print the comments without posting them.")
    parser.add_argument("--session-dir", default=os.environ.get("BOB_SESSION_DIR"),
                        help="Where to leave the session for the workflow to upload.")
    args = parser.parse_args()
    repository = os.environ["GITHUB_REPOSITORY"]
    pull = gh_api(f"repos/{repository}/pulls/{args.pull}")
    config = DEFAULT_CONFIG
    if args.config:
        with open(args.config, encoding="utf-8") as handle:
            config = json.load(handle)
    head = pull["head"]["sha"]
    existing, known = own_comments(repository, args.pull)
    since = reviewed_commit(existing["body"]) if existing else None
    if args.dry_run:
        # A hand run to try a prompt or a configuration reviews the whole change afresh.
        since, known = None, []
    if since == head:
        print(f"{head[:7]} is the commit already reviewed: nothing to do.")
        return
    # The change is the head against its merge base with the target branch, never checked out.
    base = merge_base(repository, pull, head)
    if not fetch(args.repo_dir, base, head):
        raise RuntimeError("could not fetch the pull request's commits")
    repo = Repo(args.repo_dir, base, head)
    # A head that was force-pushed away can no longer be fetched: the review then covers
    # everything.
    earlier = None
    if since and fetch(args.repo_dir, since):
        base_then = merge_base(repository, pull, since)
        if fetch(args.repo_dir, base_then):
            earlier = Repo(args.repo_dir, base_then, since)
    if not earlier:
        since = None
    elif not repo.changed_since(earlier):
        # The session of the commit last reviewed stays where it is, for the next push.
        body = unchanged_body(head, since)
        write_summary(repository, args.pull, existing, body)
        print(body)
        return
    if earlier:
        session = session_store.load(repository, args.pull, since)
        result = review_push(repo, pull["title"], pull["body"] or "", earlier, "\n".join(known),
                             session, config)
    else:
        result = review(repo, pull["title"], pull["body"] or "", config, "\n".join(known))
    body = summary_body(result, head, earlier_count=len(known), since=since)
    anchors = repo.changed_lines()
    if args.dry_run:
        for finding in result["findings"]:
            line = anchor(finding, anchors)
            place = f"{finding['path']}:{line}" if line else "on the pull request"
            print(f"{place}\n{comment_body(finding, line)}\n")
    else:
        post_findings(repository, args.pull, head, result["findings"], anchors)
        write_summary(repository, args.pull, existing, body)
        # Kept only for the commit the summary now names as reviewed: the next run continues
        # from that commit, and a session of any other would not fit it.
        if args.session_dir and result["session"] and not result["failed_passes"]:
            session_store.save(args.session_dir, args.pull, head, result["session"])
    print(body)


if __name__ == "__main__":
    main()
