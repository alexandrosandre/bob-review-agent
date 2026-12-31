# Scripts

The reviewer. It is plain Python with no dependency outside the standard library, plus the `gh` and `git` command lines, so the job that holds the keys installs nothing.

The opinion behind the split: **the model decides what is wrong, and code decides everything else**. Which commits are compared, what the model may read, how long it may run, what counts as reviewed, where a comment lands and what it may contain are all rules a prompt could only ask for.

## The reviewer

| File | What it does |
| --- | --- |
| [`bob/post_review.py`](bob/post_review.py) | The entry point. Finds the commit last reviewed in its own summary comment, works out what the author changed since, runs the review, and posts it. Every `@`, character reference that could write one, image, HTML tag or comment and link definition is broken with an invisible space, so a comment notifies nobody and loads nothing. A write that GitHub refuses falls back to the run's token; a review GitHub stored while answering a server error is read back before anything is posted again. `--dry-run` prints and posts nothing. |
| [`bob/review.py`](bob/review.py) | The review itself: `DEFAULT_CONFIG`, the task each pass gets, the passes in parallel, the merge of duplicates, and the review of a later push in the kept session or a new one. Rules are read at the base commit, so a pull request's own commits cannot rewrite the rules it is reviewed by. |
| [`bob/tool_loop.py`](bob/tool_loop.py) | One model working through one task with the four read-only tools, inside a time limit and a reading budget. |
| [`bob/repo_view.py`](bob/repo_view.py) | The repository at two commits, served from git objects: no checkout, no working tree, no path outside the repository. It also numbers the diff, deals a large change out into groups of files, and tells the author's changes from what a merge of the base branch brought, by replaying that merge on git objects. |
| [`bob/foundry.py`](bob/foundry.py) | The client for Azure AI Foundry's Responses API: streaming, retries that wait the time Azure names, the fallback from the Flex tier, and what each call cost. It tells a deployment that is over its limit from a request that failed, because only the second is a reason to replace a session. |
| [`bob/session_store.py`](bob/session_store.py) | Saves the session for the workflow to upload, and loads the one the previous review left, only from a run of the reviewer's own workflow. |

## The prompts

| File | What it does |
| --- | --- |
| [`bob/prompts/reviewer.md`](bob/prompts/reviewer.md) | What to report and what to leave out, the Security section, how to work, the severity scale and the output. The opening paragraph and "The system and who attacks it" describe an example product, marked `TODO`: they are yours to write. The rest carries over as it is. |
| [`bob/prompts/merger.md`](bob/prompts/merger.md) | How to tell two reports of one defect from two defects. |

The description of the system earns its place and is also the riskiest text here. A wrong sentence in it (a check that does not exist, a service said to be private that is not) hides real findings on every pull request, silently. Write it from the code, split it into single claims, check each one, and check again when the system changes.

## Tests

[`tests/test_bob.py`](tests/test_bob.py) covers all of the above and passes against the code as published: `python3 -m pytest scripts/tests`, with Python 3.11+, pytest and git 2.40+, no network and no credentials. The repository view runs on real git repositories; the model, Azure's answers and GitHub's are stand-ins. The tests of the model client, and the one that says which model asks for the Flex tier, name the example models and their prices and change with them.

## To run them for real

Replace what is marked `TODO`: the models in `bob/review.py`, their prices in `bob/foundry.py`, the folders to leave out of the diff in `bob/repo_view.py`, and the two parts of the prompt. Then set `AZURE_API_KEY`, `AZURE_OPENAI_BASE_URL` and `GITHUB_REPOSITORY`, and start with `--dry-run` ([Trying him by hand](../README.md#trying-him-by-hand)).
