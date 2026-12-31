"""Review a pull request with Azure AI Foundry models: parallel review passes, then one merge;
and review a later push by continuing the session of one of those passes.

Usage: python3 review.py --repo <dir> --base <commit> --head <commit> --title <text>
           [--description-file <path>] [--config <json>] [--out <json>]

`--base` is the merge base of the head and the branch it targets. A configuration names the passes
(each a model at a reasoning effort), how a large change is dealt out among them, and the model that
merges their findings; DEFAULT_CONFIG is what the workflow runs,
and docs/design.md says why.
"""
import argparse
import concurrent.futures
import json
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from foundry import PRICES, ModelError, NotAnswered, Usage  # noqa: E402  pylint: disable=wrong-import-position
import repo_view  # noqa: E402  pylint: disable=wrong-import-position
from repo_view import Repo  # noqa: E402  pylint: disable=wrong-import-position
from tool_loop import CHARS_PER_TOKEN, run_agent  # noqa: E402  pylint: disable=wrong-import-position

PROMPTS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "prompts")
# TODO: the models below are examples: name your own deployments, and measure which ones find most
# on your own pull requests before you trust the choice (docs/design.md, "Measure a change before
# shipping it").
PASS = {"model": "gpt-6.1-terra", "effort": "medium"}
# The second model: a different one sees what the first misses (D2). Azure's Flex tier serves some
# models at half the price (D15).
SECOND_MODEL_PASS = {"model": "gpt-6.2-sol", "effort": "medium", "service_tier": "flex"}
DEFAULT_CONFIG = {
    "passes": [PASS, PASS, SECOND_MODEL_PASS],
    # The pass whose conversation is kept, and which every later push continues.
    "session": PASS,
    "group_lines": 80,
    "merge": {"model": "gpt-6.1-terra", "effort": "low"},
}
SEVERITIES = ["low", "medium", "high", "critical"]
# Room for a long root rule file and a long one of a service together.
RULES_CHAR_LIMIT = 120_000
# Passes running at once on one model: a pass re-sends its whole prompt on every turn and Azure
# counts cached tokens against the deployment's tokens-per-minute cap, which whatever else uses
# the deployment shares.
PARALLEL_PASSES = 12
CACHE_WARM_WAIT_SECONDS = 90
# The workflow kills the job at 25 minutes, and a job killed posts nothing. A pass still running
# this many seconds into the review fails, a throttled one included, which leaves time for the
# merge and the posting. A review usually takes a few minutes.
REVIEW_SECONDS = 15 * 60
MERGE_SECONDS = 180
# A kept session that would open a push above the first of these is dropped for a new one, and one
# that has read up to the second is told to answer. Between them is the room a push needs to read;
# above them, room for the last tools asked for before the input tokens from which Azure bills a
# call at twice the price (LONG_CONTEXT_TOKENS in foundry.py).
SESSION_RESTART_TOKENS = 200_000
SESSION_CONTEXT_BUDGET = 245_000

FINDINGS_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["findings", "checked"],
    "properties": {
        "findings": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["title", "severity", "category", "path", "line", "body", "confidence"],
            "properties": {
                "title": {"type": "string"},
                "severity": {"type": "string", "enum": SEVERITIES},
                "category": {"type": "string", "enum": [
                    "correctness", "security", "data", "performance", "tests", "rules", "docs",
                    "maintainability"]},
                "path": {"type": "string"},
                "line": {"type": "integer"},
                "body": {"type": "string"},
                "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
            }}},
        "checked": {"type": "string"},
    },
}
MERGE_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["findings"],
    "properties": {"findings": {"type": "array", "items": {
        "type": "object", "additionalProperties": False, "required": ["sources"],
        "properties": {"sources": {"type": "array", "items": {"type": "integer"}}}}}},
}


KNOWN_HEADING = ("# Findings already reported on this pull request\n\nReport none of these "
                 "again; a defect listed here and still present needs no new finding")
LATER_KNOWN = (", unless the changes since the last review tried to fix it and the fix is wrong or "
               "incomplete: then report what the fix misses")
# What a later push is reviewed for, whether the review continues a kept session or starts anew.
LATER_SCOPE = (
    "Review those changes and what they affect in the whole: a fix that is wrong or incomplete, a "
    "new defect it introduces, a second place that needed the same fix, something elsewhere in "
    "the change that no longer fits. Report a defect in lines that did not change since your last "
    "review only when its severity is high or critical.")


def _prompt(name):
    with open(os.path.join(PROMPTS, name + ".md"), encoding="utf-8") as handle:
        return handle.read()


def repository_rules(repo):
    """Return the root AGENTS.md and those of the directories the change touches, as one text.

    The rules are read at the base commit: a pull request must not be able to rewrite the rules its
    own review applies. Its edits to a rule file reach the reviewer as part of the change, like any
    other file.
    """
    wanted = ["AGENTS.md"]
    for _, path in repo.changed_files():
        parts = path.split("/")[:-1]
        for depth in range(1, len(parts) + 1):
            candidate = "/".join(parts[:depth]) + "/AGENTS.md"
            if candidate not in wanted:
                wanted.append(candidate)
    present = set(repo.list_files("*AGENTS.md", ref="base").split("\n"))
    texts, listed, used = [], [], 0
    for path in wanted:
        if path not in present:
            continue
        text = repo.show(path, ref="base")
        if used + len(text) > RULES_CHAR_LIMIT:
            listed.append(path)
            continue
        used += len(text)
        texts.append(f'<rules path="{path}">\n{text}\n</rules>')
    if listed:
        texts.append("Rule files that also apply, not shown for size (read them with read_file at "
                     "ref base): " + ", ".join(listed))
    return "\n\n".join(texts)


def build_task(repo, title, description, known_findings="", since=None):
    """Return the review task: the rules first, which are the same from one review to the next,
    then the change.

    With `since`, the pull request as this reviewer last reviewed it, the task still shows the
    whole change, then what changed from there, and asks for a review of that: what a later
    push gets when no kept session can be continued.
    """
    # What changed since the last review is what a later review is for, so it takes its share of
    # the size the prompt has for the change first, and the whole change gets what is left.
    delta, delta_omitted = repo.numbered_diff(since) if since else ("", [])
    diff, omitted = repo.numbered_diff(room=repo_view.DIFF_CHAR_LIMIT - len(delta))
    files = "\n".join(f"{status} {path}" for status, path in repo.changed_files())
    parts = [
        "# Repository rules\n\n" + repository_rules(repo),
        f"# Pull request\n\n<title>{title}</title>\n\n"
        f"<description>\n{description or '(none)'}\n</description>",
        "# Changed files\n\n" + files,
    ]
    if omitted:
        parts.append("# Changes not shown below\n\n" + "\n".join(omitted))
    if known_findings:
        parts.append(KNOWN_HEADING + (LATER_KNOWN if since else "") + ".\n\n" + known_findings)
    numbering = "each kept or added line carries its line number in the new file"
    parts.append(f"# The change (base to head; {numbering})\n\n" + diff)
    if since:
        parts.append(
            "# Scope of this review\n\nYou reviewed this pull request before, at an earlier "
            "commit. Above is the whole change as it stands now; below is what changed in it "
            "since your last review, usually the author's fixes for earlier findings. "
            + LATER_SCOPE)
        if delta_omitted:
            delta += "\n\nChanged since the last review and not shown:\n" + "\n".join(delta_omitted)
        parts.append(f"# What changed since the last review ({numbering})\n\n" + delta)
    return "\n\n".join(parts)


def continuation(repo, earlier, session, title, description, known_findings=""):
    """Return the message that continues a kept session at a later push: what changed since the
    commit the session last reviewed, `earlier`, and what to review in it. The whole pull request
    is not shown again, since the session read it; its title and description are, when the author
    rewrote them since. The rules are not: a session keeps the ones it read when it opened, also
    when the base branch has changed them meanwhile."""
    delta, omitted = repo.numbered_diff(earlier)
    if omitted:
        delta += "\n\nChanged since the last review and not shown:\n" + "\n".join(omitted)
    parts = [
        "# The pull request changed since your review above\n\nThe author pushed new commits. "
        "The repository tools now read the new commit as `head` and its merge base as `base`: a "
        "file you read earlier may have changed, so read it again before relying on what you saw, "
        "and use the tools as freely as in your first review."]
    if (title, description) != (session["title"], session["description"]):
        parts.append(
            "# The pull request's title and description now\n\nThe author rewrote them since "
            f"your last review; these replace the ones above.\n\n<title>{title}</title>\n\n"
            f"<description>\n{description or '(none)'}\n</description>")
    if known_findings:
        parts.append(KNOWN_HEADING + LATER_KNOWN + ".\n\n" + known_findings)
    parts.append(
        "# Scope of this review\n\nBelow is what changed in the pull request since your last "
        "review, usually the author's fixes for earlier findings. " + LATER_SCOPE)
    parts.append("# What changed since the last review (each kept or added line carries its line "
                 "number in the new file)\n\n" + delta)
    return "\n\n".join(parts)


def _turn(repo, usage, settings, task, deadline, **loop_settings):
    """Run one reviewer's tool loop on a task and return its answer and how many tools it called."""
    return run_agent(
        repo, usage, model=settings["model"], effort=settings["effort"],
        instructions=_prompt("reviewer"), task=task, schema_name="review", schema=FINDINGS_SCHEMA,
        cache_key=f"review-{settings['model']}", deadline=deadline,
        service_tier=settings.get("service_tier"), **loop_settings)


def _review_pass(repo, task, review_pass, index, lane, deadline):
    """Run one pass. A pass that fails returns its error instead of raising, so that the review
    keeps what the other passes found.

    `lane` is what the passes of one model share: whether this pass leads, the event that says
    the model's prompt cache is warm, and the gate that bounds how many of them run at once. The
    leading pass runs its first model call alone and the others wait for it: they all open with
    the same long prompt, which that call writes to Azure's prompt cache, kept per model, and the
    others then read at a small fraction of the price.
    """
    leads, cache_warm, gate = lane
    usage = Usage()
    if not leads:
        cache_warm.wait(CACHE_WARM_WAIT_SECONDS)
    if review_pass.get("files"):
        # Last in the task, so that every reviewer of the same change shares the prompt up to here
        # and Azure's prompt cache serves it to all of them.
        task += ("\n\n# Your part of this review\n\nThis change is large, and other reviewers take "
                 "its other files. Review the changes to the files below in depth, every changed "
                 "function, condition and instruction in them, and use the rest of the change as "
                 "context for them.\n\n" + "\n".join(review_pass["files"]))
    result = {"findings": [], "checked": "", "tool_calls": 0, "error": None, "session": None}
    session = {"conversation": [], "tokens": 0} if review_pass.get("keeps_session") else None
    with gate:
        started = time.monotonic()
        try:
            answer, result["tool_calls"] = _turn(
                repo, usage, review_pass, task, deadline, session=session,
                after_first_call=cache_warm.set if leads else None)
            for finding in answer["findings"]:
                finding["pass"] = index
            result.update(findings=answer["findings"], checked=answer["checked"], session=session)
        except Exception as error:  # pylint: disable=broad-exception-caught
            # Whatever one pass dies of, the others' findings are worth more than a clean failure.
            result["error"] = f"{type(error).__name__}: {error}"[:300]
            print(f"review pass {index} failed: {result['error']}", file=sys.stderr, flush=True)
        finally:
            # A leading pass that failed before its first answer must not hold the rest.
            cache_warm.set()
    return {**result, "usage": usage, "seconds": time.monotonic() - started}


def _merge(repo, findings, settings, usage):
    """Return the findings with the same defect reported by several passes folded into one."""
    listing = "\n\n".join(
        f"[{index}] ({finding['severity']}) {finding['path']}:{finding['line']}\n"
        f"{finding['title']}\n{finding['body']}" for index, finding in enumerate(findings))
    answer, _ = run_agent(
        repo, usage, model=settings["model"], effort=settings["effort"],
        instructions=_prompt("merger"), task=listing, schema_name="merged", schema=MERGE_SCHEMA,
        cache_key="review-merge", use_tools=False, deadline=time.monotonic() + MERGE_SECONDS)
    merged, seen = [], set()
    for group in answer["findings"]:
        sources = [index for index in group["sources"]
                   if 0 <= index < len(findings) and index not in seen]
        if not sources:
            continue
        seen.update(sources)
        members = [findings[index] for index in sources]
        best = max(members, key=lambda f: (SEVERITIES.index(f["severity"]), len(f["body"])))
        merged.append({**best, "reported_by": len({member["pass"] for member in members})})
    # A finding the merge left out is kept: losing one silently is worse than a duplicate.
    merged += [{**finding, "reported_by": 1}
               for index, finding in enumerate(findings) if index not in seen]
    return merged


def _first_review_passes(repo, config):
    """Return the passes of a first review. One of them, a pass that reviews the whole change,
    keeps its conversation, which the reviews of later pushes continue: a pass of the session's
    model when the change is small enough for every pass to see all of it, else a pass added for
    that, since each of the others then reviews its own group of files."""
    passes = [dict(review_pass) for review_pass in config["passes"]]
    groups = repo.file_groups(config["group_lines"])
    if len(groups) > 1:  # each pass once per group of files
        passes = [{**review_pass, "files": group} for group in groups for review_pass in passes]
    whole = [review_pass for review_pass in passes
             if not review_pass.get("files") and review_pass == config["session"]]
    if not whole:
        whole = [{**config["session"], "session_only": True}]
        passes += whole
    whole[0]["keeps_session"] = True
    return passes


def _check_models(config):
    """Fail before the first call on a model whose price is not known: found after it, the call
    is paid for and its answer lost."""
    models = {entry["model"] for entry in [*config["passes"], config["session"], config["merge"]]}
    unknown = sorted(models - set(PRICES))
    if unknown:
        raise ValueError(f"no price in foundry.PRICES for {', '.join(unknown)}")


def review(repo, title, description, config=None, known_findings=""):
    """Run the first review of a pull request and return its findings, what it cost and, as
    `session`, the conversation the reviews of later pushes continue (None when the pass that
    keeps it failed). The review fails only when every pass does; passes that failed are
    counted in `failed_passes`, but for a pass added only to keep the session, whose files the
    other passes reviewed.
    """
    config = config or DEFAULT_CONFIG
    _check_models(config)
    passes = _first_review_passes(repo, config)
    started = time.monotonic()
    usage = Usage()
    task = build_task(repo, title, description, known_findings)
    lanes, shared = [], {}
    for review_pass in passes:
        model = review_pass["model"]
        leads = model not in shared
        if leads:
            shared[model] = (threading.Event(), threading.BoundedSemaphore(PARALLEL_PASSES))
        lanes.append((leads, *shared[model]))
    with concurrent.futures.ThreadPoolExecutor(len(passes)) as pool:
        results = list(pool.map(
            lambda item: _review_pass(repo, task, item[1], item[0], lanes[item[0]],
                                      started + REVIEW_SECONDS), enumerate(passes)))
    errors = [result["error"] for result in results if result["error"] is not None]
    if len(errors) == len(results):
        raise ModelError(f"every review pass failed; the first: {errors[0]}")
    failed = [result["error"] for review_pass, result in zip(passes, results)
              if result["error"] is not None and not review_pass.get("session_only")]
    findings = [finding for result in results for finding in result["findings"]]
    for result in results:
        usage.merge(result["usage"])
    if usage.flex_requests:
        print(f"Flex tier: {usage.flex_fallbacks} of {usage.flex_requests} requests for it were "
              "answered at the standard tier", file=sys.stderr, flush=True)
    raw_count = len(findings)
    merged = [{**finding, "reported_by": 1} for finding in findings]
    if len(passes) > 1 and len(findings) > 1:
        try:
            merged = _merge(repo, findings, config["merge"], usage)
        except (ModelError, ValueError, KeyError) as error:
            # Duplicates are a smaller cost than losing every pass's findings to the last call.
            print(f"merge failed, posting unmerged findings: {error}", file=sys.stderr, flush=True)
    merged.sort(key=lambda f: -SEVERITIES.index(f["severity"]))
    kept = next((result["session"] for result in results if result["session"]), None)
    return {
        "session": ({**kept, "model": config["session"]["model"], "title": title,
                     "description": description} if kept else None),
        "findings": merged, "raw_findings": raw_count, "failed_passes": len(failed),
        "checked": [result["checked"] for result in results if result["checked"]],
        "passes": [{"model": review_pass["model"], "effort": review_pass["effort"],
                    "files": len(review_pass.get("files", [])), "findings": len(result["findings"]),
                    "tool_calls": result["tool_calls"], "seconds": round(result["seconds"], 1),
                    **result["usage"].as_dict()}
                   for review_pass, result in zip(passes, results)],
        "seconds": round(time.monotonic() - started, 1), "usage": usage.as_dict(),
    }


def review_push(repo, title, description, earlier, known_findings="", session=None, config=None):
    """Review a later push: what changed since `earlier`, the pull request as this reviewer last
    reviewed it (a Repo), in one pass that continues `session`, the conversation kept from that
    review, so that it has read the whole pull request before.

    When there is no session to continue, when it was kept by another model, when it has grown
    past its size limit or when it cannot be continued, a new session starts from the whole
    change as it stands and what changed, and `restarted` says why. The result has the shape of
    `review`'s; its `session` is the conversation the next push continues.
    """
    config = config or DEFAULT_CONFIG
    _check_models(config)
    settings = config["session"]
    started = time.monotonic()
    deadline = started + REVIEW_SECONDS
    usage = Usage()
    why = None
    if not session:
        why = "no session was kept"
    elif session["model"] != settings["model"]:
        why = "the session was kept by another model"
    else:
        message = continuation(repo, earlier, session, title, description, known_findings)
        if session["tokens"] + len(message) // CHARS_PER_TOKEN > SESSION_RESTART_TOKENS:
            why = "the session had grown past its size limit"
    answer, tool_calls = None, 0
    if not why:
        # A copy: a loop that fails leaves the conversation half written.
        kept = {"conversation": list(session["conversation"]), "tokens": session["tokens"]}
        try:
            answer, tool_calls = _turn(repo, usage, settings, message, deadline, session=kept,
                                       context_budget=SESSION_CONTEXT_BUDGET)
        except NotAnswered:
            # A throttled deployment or a spent deadline says nothing about the session, and a
            # new one would meet the same: the review fails and the session stays for the next.
            raise
        except Exception as error:  # pylint: disable=broad-exception-caught
            # Azure drops or refuses a conversation's reasoning after a model update or on
            # another backend, and nothing says how long it stays valid; and a session that
            # failed for no reason of its own would fail the next push the same way: start anew.
            why = "the kept session could not be continued"
            print(f"{why}: {type(error).__name__}: {error}"[:300], file=sys.stderr, flush=True)
    if answer is None:
        kept = {"conversation": [], "tokens": 0}
        task = build_task(repo, title, description, known_findings, earlier)
        answer, tool_calls = _turn(repo, usage, settings, task, deadline, session=kept)
    findings = [{**finding, "pass": 0, "reported_by": 1} for finding in answer["findings"]]
    findings.sort(key=lambda f: -SEVERITIES.index(f["severity"]))
    seconds = round(time.monotonic() - started, 1)
    return {
        "session": {**kept, "model": settings["model"], "title": title,
                    "description": description},
        "restarted": why,
        "findings": findings, "raw_findings": len(findings), "failed_passes": 0,
        "checked": [answer["checked"]] if answer["checked"] else [],
        "passes": [{"model": settings["model"], "effort": settings["effort"], "files": 0,
                    "findings": len(findings), "tool_calls": tool_calls, "seconds": seconds,
                    **usage.as_dict()}],
        "seconds": seconds, "usage": usage.as_dict(),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", default=".")
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--title", default="")
    parser.add_argument("--description-file")
    parser.add_argument("--config")
    parser.add_argument("--out")
    args = parser.parse_args()
    description = ""
    if args.description_file:
        with open(args.description_file, encoding="utf-8") as handle:
            description = handle.read()
    config = None
    if args.config:
        with open(args.config, encoding="utf-8") as handle:
            config = json.load(handle)
    result = review(Repo(args.repo, args.base, args.head), args.title, description, config)
    del result["session"]  # the workflow's to keep; hundreds of kilobytes around the findings
    text = json.dumps(result, indent=1)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            handle.write(text)
    else:
        print(text)


if __name__ == "__main__":
    main()
