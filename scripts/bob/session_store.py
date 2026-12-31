"""Where the reviewer's session is kept between two pushes of a pull request.

A session is the conversation of the pass that reviewed the whole pull request, which the review
of the next push continues. It is too large for a comment, so each run leaves it in a file that
the workflow uploads as an artifact of the run, and the next run downloads the artifact of the run
that reviewed the commit it continues from.

An artifact is replayed to the model as its own earlier words, so one is taken only from a run of
the reviewer's own workflow on `pull_request_target`, for which GitHub runs the default branch's
copy of that file: a pull request can upload an artifact of any name from a workflow of its own,
and can change its copy of this one, but neither runs on that event (docs/design.md, "What keeps
it safe"). Whatever is missing, old or malformed is left alone and the review starts a new
session, which costs one longer prompt.
"""
import io
import itertools
import json
import os
import re
import subprocess
import sys
import time
import zipfile

VERSION = 1
FILE_NAME = "session.json"
WORKFLOW_PATH = ".github/workflows/bob-review.yml"
NEWEST_TRIED = 3
# What a session holds for the review that continues it (review.py), checked here, where it comes
# in from outside.
KEPT = {"conversation": list, "tokens": int, "model": str, "title": str, "description": str}
# A download that stalls must not hold the review: past this it counts as a session not found.
DOWNLOAD_SECONDS = 120
SERVER_ERROR = re.compile(r"HTTP 5\d\d")
# The seconds waited before each further try of a read GitHub answered a server error to, which
# it gets over within seconds. Every read of the reviewer's follows them (post_review.py too).
READ_RETRY_WAITS = (5, 15, 30)


def download(path):
    """Return the bytes GitHub serves at an API path, asked again after a server error."""
    waits = list(READ_RETRY_WAITS)
    while True:
        result = subprocess.run(["gh", "api", path], capture_output=True, check=False,
                                timeout=DOWNLOAD_SECONDS)
        error = result.stderr.decode(errors="replace").strip()
        if result.returncode == 0 or not waits or not SERVER_ERROR.search(error):
            break
        wait = waits.pop(0)
        print(f"GitHub answered a server error to GET {path}; it is sent again in {wait} "
              f"seconds: {' '.join(error.split())[:200]}", file=sys.stderr, flush=True)
        time.sleep(wait)
    if result.returncode != 0:
        raise RuntimeError(f"gh api {path}: {error[:300]}")
    return result.stdout


def api(path):
    """Return a GitHub API answer, parsed."""
    return json.loads(download(path))


def _from_the_reviewers_workflow(repository, run_id):
    run = api(f"repos/{repository}/actions/runs/{run_id}")
    return (run.get("path") == WORKFLOW_PATH and run.get("event") == "pull_request_target"
            and (run.get("repository") or {}).get("full_name") == repository)


def load(repository, pull, since):
    """Return the session kept by the run that reviewed commit `since` of the pull request, or
    None when there is none to trust. A failure to read it is reported and never raised: the
    review then starts a new session."""
    try:
        # The name the workflow uploads it under.
        listing = api(f"repos/{repository}/actions/artifacts?name=bob-session-{pull}&per_page=100")
        candidates = [artifact for artifact in listing["artifacts"] if not artifact["expired"]]
        candidates.sort(key=lambda item: item["created_at"], reverse=True)
        # The newest of the reviewer's own is the one, unless the run that wrote it never named
        # its commit as reviewed.
        own = (artifact for artifact in candidates
               if _from_the_reviewers_workflow(repository, artifact["workflow_run"]["id"]))
        for artifact in itertools.islice(own, NEWEST_TRIED):
            archive = download(f"repos/{repository}/actions/artifacts/{artifact['id']}/zip")
            with zipfile.ZipFile(io.BytesIO(archive)) as packed:
                session = json.loads(packed.read(FILE_NAME))
            if (session.get("version") == VERSION and session.get("pull") == pull
                    and session.get("head") == since
                    and all(isinstance(session.get(key), kind) for key, kind in KEPT.items())):
                return session
    except Exception as error:  # pylint: disable=broad-exception-caught
        print(f"the kept session could not be read: {type(error).__name__}: {error}"[:300],
              file=sys.stderr, flush=True)
    return None


def save(directory, pull, head, session):
    """Write the session of the review of commit `head` where the workflow uploads it from."""
    os.makedirs(directory, exist_ok=True)
    with open(os.path.join(directory, FILE_NAME), "w", encoding="utf-8") as handle:
        json.dump({"version": VERSION, "pull": pull, "head": head, **session}, handle)
