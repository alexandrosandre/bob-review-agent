# Workflows

The GitHub Actions workflow that runs Bob. It goes in `.github/workflows/` of the repository Bob reviews.

| Workflow | What it does |
| --- | --- |
| [`bob-review.yml`](bob-review.yml) | Runs [`scripts/bob/post_review.py`](../scripts/bob/post_review.py) when a pull request is opened, readied or reopened and on every push to it, unless it is a draft, comes from a fork or is Dependabot's. A new push cancels the review of the previous one. It then uploads the review's session as an artifact, for the next push to continue. |

## Why `pull_request_target`

The job holds the Azure key and a token that writes comments. On `pull_request`, GitHub would run the workflow as the pull request has it, so anyone who can push a branch could change what runs with those keys. On `pull_request_target` it runs the default branch's copy of the file, whatever branch the pull request targets, and a pull request cannot change it.

That event has a bad name for a reason: it gives secrets to a job started by someone else's change. It is safe here only because of what the job does not do:

- **It never checks out or runs anything of the pull request.** The checkout is the default branch. The pull request's commits are fetched as git objects and read with `git show`, `git grep`, `git diff` and the like. Never add a step that installs, builds or tests the pull request's code to this workflow.
- **It skips forks**, whose text and artifacts are anyone's.
- **Each token does one thing.** The run's token reads contents and the session's artifact, and writes comments when the App's token is missing or refused. The App's token writes to pull requests only. Neither can push code or resolve a thread.
- **The session comes only from this workflow.** An artifact is replayed to the model as its own earlier words, so [`session_store.py`](../scripts/bob/session_store.py) takes one only from a run whose recorded path is this file and whose event is `pull_request_target`, and only when it was written for the commit last reviewed.

The price is that a change to the workflow cannot be tried from its own pull request. Try a change to the reviewer by hand instead, with `--dry-run`.

GitHub has taken the file from the default branch since December 2025 ([changelog](https://blog.github.com/changelog/2025-11-07-actions-pull_request_target-and-environment-branch-protections-changes/)); before that it came from the branch the pull request targets. If your GitHub server is older, a pull request into a branch with a changed copy of this file runs that copy with the keys: check it, and rely on the push ruleset below.

## To wire it up

- Secrets: `BOB_AZURE_API_KEY`, `BOB_AZURE_OPENAI_BASE_URL` (the resource's address up to and including `/openai`) and `BOB_APP_PRIVATE_KEY`. Variable: `BOB_APP_CLIENT_ID`. Without the variable Bob posts as `github-actions[bot]`, an account every workflow of the repository shares, and then a comment another workflow posts in Bob's words passes for Bob's.
- The GitHub App: Pull requests, read and write, and no other repository permission, installed on this repository only. Its comments start the workflows that run on comments and reviews, which the run's own token does not: check that each of yours skips a bot's comment.
- A push ruleset restricting `.github/workflows/**` and `.github/actions/**` to the people you trust with these secrets. Anyone who can push another workflow file can read the repository's secrets with it. GitHub offers these rulesets in private and internal repositories; in a public one, keep the secrets in an [environment](https://docs.github.com/en/actions/how-tos/deploy/configure-and-manage-deployments/manage-environments) that only the default branch may use and name it in the job (`environment:`), since an approval before the merge does not stop a pushed branch's workflow from reading repository secrets.
- In a public repository, an Actions event policy that allows `pull_request_target` for this file alone: GitHub [blocks the event there by default](https://docs.github.com/en/actions/how-tos/administer/control-workflow-execution). The session's artifact is also readable by whoever can read the repository's workflow runs.
- If a merge must wait for Bob's review, make the check `bob-review` required. GitHub passes a required check whose job was skipped, which is what happens to drafts, forks and Dependabot's pull requests. If findings must hold the merge, require resolved threads.
- A CI job that runs `scripts/tests` on the pull requests that change the reviewer, on the `pull_request` event and without secrets. One test there reads this file: it fails when the artifact's name, its folder or the event no longer match what `session_store.py` looks for.
- Keep every third-party action pinned to a commit SHA.
