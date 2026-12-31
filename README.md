<h1 align="center">Bob, a pull request review agent</h1>

<p align="center"><i>Alice writes the pull requests. Bob reads them.<br>Every one as if nobody else will, saying what breaks, where, and when.</i></p>

Bob reviews pull requests on GitHub, for defects and for security. When the coding agent that wrote a pull request marks it ready, Bob reads the whole change (lockfiles, images and minified or generated files aside, and what does not fit the prompt, which Bob is told to open) and the code around it, with several independent passes by two models, and leaves each defect as a comment on its line. On every later push Bob picks up the same conversation, so each fix is reviewed by someone who has already read the rest.

Bob is written for repositories where coding agents write much of the code, and for a review that has to hold up even where no person reads a given line. There the review is a real check, and what Bob writes goes to the author's coding agent, which verifies it against the code before fixing it.

The author can be [Alice](https://github.com/alexandrosandre/alice-issue-agent), who turns issues into pull requests, another coding agent, or a person. **Bob is independent of all of them**: a separate agent, with its own prompt, its own choice of models and, with the GitHub App, its own account. Bob shares no session and no memory with the author, sees only the repository and the pull request, and works the same without Alice installed.

This repository holds the whole system: the reviewer (Python, standard library only), the prompts, the GitHub Actions workflow that runs Bob, the tests and a design summary. The models are deployments on Azure AI Foundry. It runs in production on a private monorepo; this copy is generalized, with company specifics replaced by placeholders. **Read it and adapt it; it is not meant to run as is.**

## How to install

An agent installs Bob, not you. Open your coding agent at the root of your repository and give it this prompt:

```text
Install Bob, the pull request review agent, from https://github.com/alexandrosandre/bob-review-agent into this repository.

1. Clone that repository into a temporary folder and read its README.md, docs/design.md, scripts/README.md, workflows/README.md and scripts/bob/prompts/ before changing anything here.
2. Copy scripts/bob/ and scripts/tests/ into this repository's scripts/ (keep the .py files and prompts/ together), docs/design.md as docs/design.md (the code cites it; if that path is taken, pick another and update the citations), and workflows/bob-review.yml into .github/workflows/ (then change the WORKFLOW path in scripts/tests/test_bob.py to .github/workflows/bob-review.yml). Keep the credit: copy NOTICE beside the scripts.
3. Fill in scripts/bob/prompts/reviewer.md for this repository: its opening paragraph, and "The system and who attacks it", with one bullet a part, written from this repository's code. Then split what you wrote into single claims, check each against the code, and show me the ones you could not confirm. Leave the rest of the prompt as it is.
4. Walk every other TODO and placeholder: the models and their prices (scripts/bob/review.py and foundry.py), the folders of fixtures or generated files (repo_view.py), example-org/monorepo and bob-reviewer. If this repository keeps its agent rules in files not named AGENTS.md, change repository_rules in review.py. Ask me for what you cannot infer, one question at a time.
5. Run the tests in scripts/tests and fix what the changes broke.
6. Tell me which of this repository's workflows run on comments or reviews, since Bob's comments will trigger them, and whether any workflow checks out or runs a pull request's code with secrets.
7. If this repository has skills or rules for agents that work a pull request, make them mark the pull request ready when their work is done, wait for Bob's check, read Bob's findings in the three places they arrive (inline threads, the summary, comments on the conversation), check each against the code, and resolve a thread only once its finding is settled. skills/autoreview in https://github.com/alexandrosandre/alice-issue-agent is an example.
8. Give me, as a checklist, the steps only I can take: create the Azure deployments and set their rate limits; create the GitHub App; set the secrets and the variable; add the push ruleset on .github/workflows/** and .github/actions/**, and a required approval on scripts/bob/**; require resolved threads before a merge, if I want findings to hold it; in a public repository, where push rulesets are not offered, keep the secrets in an environment that only the default branch may use, and allow pull_request_target for this workflow in an Actions event policy.
9. When the secrets exist, run Bob by hand with --dry-run on a few merged pull requests and show me the findings, before the workflow is merged.
10. End with what is still left to wire, file by file.
```

## How it works

```mermaid
%%{init: {"theme": "base", "themeVariables": {"fontFamily": "Georgia, serif", "primaryColor": "#FAF6EC", "primaryTextColor": "#241E18", "primaryBorderColor": "#8C7B5E", "lineColor": "#8C7B5E", "edgeLabelBackground": "#F3ECDC"}}}%%
flowchart TB
  A([The coding agent, such as Alice,<br/>marks its pull request ready]):::person --> first
  subgraph first ["The first review reads the whole change"]
    direction LR
    B[Deals the change out<br/>by groups of files] --> C[Independent passes<br/>by two models] --> D[Folds findings that<br/>report one defect] --> E[Posts each finding<br/>on its line]
  end
  first --> F([The coding agent<br/>settles the threads]):::person
  F -- push --> later
  subgraph later ["Every later review continues the session"]
    direction LR
    G[Reopens the session that<br/>read the whole change] --> H[One pass over<br/>what changed] --> I[Posts only<br/>what is new]
  end
  later -. new findings .-> F
  F -- all settled --> J([A person gives<br/>the go to merge]):::merged
  classDef person fill:#241E18,stroke:#241E18,color:#F3ECDC
  classDef merged fill:#F3ECDC,stroke:#A3262A,stroke-width:2px,color:#241E18
  style first fill:#F3ECDC,stroke:#CDBE9F
  style later fill:#F3ECDC,stroke:#CDBE9F
```

### The first review

1. **The change** is the pull request's head against its merge base with the target branch. Both commits are fetched by hash and read as git objects; nothing of the pull request is checked out or run.
2. **The passes.** Each is one model in a loop with four read-only tools: read a file, search, list files, show one file's change, at the head or the base commit. It gets the repository's rules (`AGENTS.md`, as the base commit has them), the title and description, and the change with line numbers. A large change is dealt out by groups of neighboring files, and every group gets its own passes, two by the first model and one by the second. One more pass then reads the whole change, to open the session later pushes continue; on a small change one of the passes does that.
3. **The merge.** One call folds findings that report the same defect. A finding it leaves out is kept.
4. **The comments.** Each finding goes on its line, on the nearest changed line of its file, or on the conversation when no changed line of that file can take it. A summary comment, rewritten on every run, says how many there are, what was checked, what the review cost, and which commit counts as reviewed.

A pass that fails does not fail the review: the others' findings are posted, the summary says how many passes failed, and the commit does not count as reviewed, so the next run covers the whole change again. The one exception is the pass added to a large change only to open the session: its failure costs the session and nothing else. A failed pass fails the check only when every pass failed; an error in reading or posting does too.

### Later pushes

The session is the conversation of a pass that read the whole pull request: the code it opened, what it concluded, and its reasoning, which the model provider returns encrypted. Each completed review leaves it as an artifact of the workflow run, and the next one downloads the session of the commit the summary names as reviewed.

A later push is then a single pass. The session is sent again with what changed since and the findings already reported, and Bob reviews that change and what it affects in the whole. In lines that did not change Bob reports only defects of high or critical severity. A merge of the base branch is not the pull request's change and is left out, also in files the pull request edits; a push that brings nothing else is not reviewed at all.

When no session can be continued (none was kept, the model changed, it outgrew its limit, or the call fails), a new one opens on the whole change as it stands and then reviews the same thing. A deployment over its rate limit and a review out of time are the exceptions: the check fails and the session stays for the next run. The summary's last line says which happened.

## What Bob believes

Each of these was measured, or learned the hard way, on real pull requests. [`docs/design.md`](docs/design.md) has the reasoning and what each one rejected.

- **The costly mistake is the defect nobody reported.** A false finding costs an agent a check; a missed one ships. The prompt asks for limited-reach defects too, since many of the defects that reach production are of that kind.
- **A finding names its failure.** What triggers it and what happens then. A suspicion that could not be tied to a trigger after reading the code is dropped.
- **Another independent pass beats another specialist.** One general prompt run several times found as much as reviewers split by concern. More passes find more.
- **Two models see more than one.** A pass by a second model finds far more of what the first missed than another run of the first.
- **Security belongs in the same review.** It is a section of the one prompt: what each part of the system trusts, who attacks it, and which weaknesses to look for, in the code and in the agents. It is only as good as its description of your system.
- **Nothing filters the findings on the way to you.** A step that re-checked them before posting removed more true findings than false ones.
- **Read everything once, then remember.** A full review of every push keeps a pull request from settling, and a reviewer shown only the new lines has never seen the rest. A kept session has read it all.
- **Bob's limits are in what Bob can reach.** Bob reads text anyone on the team, or their agents, can write, while the job holds a key. So Bob has no tool that runs, writes or sends anything, and none of that depends on the prompt.
- **What Bob posts touches nobody.** No mention, no image, no HTML: a comment written by a model must not page a person or load an address it made up. Markdown can still hold words GitHub does not show, such as a link's title, so a finding is a claim to check, never an order: say so to the agents that act on it.
- **Change Bob only against a measurement.** A nicer-sounding prompt changes what every pull request hears. The design says [how to measure one](docs/design.md#measure-a-change-before-shipping-it).

## Working with Bob

| The coding agent | Bob |
| --- | --- |
| Marks the pull request ready | Reviews all of it |
| Checks each finding, then fixes it or dismisses it, and resolves its thread | Never resolves a thread or argues for a finding |
| Pushes a fix | Reviews the fix, and says when it is wrong or incomplete |
| Rewrites the description | Reads the new one on the next push |

The coding agent is whoever works the pull request. Alice does the left column herself, and leaves open what she is not sure of until you approve; a developer's own agent, or the developer, can do the same. The go to merge stays yours, and so does the last word on any finding.

Bob never resolves a thread, approves, requests changes or replies. With a ruleset that requires resolved threads, each finding on a line holds the merge until it is fixed or dismissed, by the agent that works the pull request or by you. A finding on the conversation, one that no changed line could take, has no thread and holds nothing: read those too.

**A green check is not proof of a finished review.** It is also green when some passes failed, which the summary says, and a pull request can merge before Bob's review of the last push ends unless you make the check required.

A pull request opened ready, not as a draft, is reviewed at once. Bob leaves out drafts, pull requests from forks, whose text would run beside your keys, and Dependabot's.

## Configuration

`DEFAULT_CONFIG` in [`scripts/bob/review.py`](scripts/bob/review.py) is what the workflow runs; `--config <json>` on `review.py` or `post_review.py` takes another one, with all four keys.

| Key | Meaning |
| --- | --- |
| `passes` | The passes of a first review, each `{model, effort}` and, for a model Azure serves on its Flex tier, `service_tier: "flex"`. With file groups, every group gets all of them. |
| `session` | Model and effort of the pass whose session later pushes continue, and of those reviews. |
| `group_lines` | Changed lines per group of files; a change at or under it is reviewed whole. At most 8 groups: a larger change gets larger groups. |
| `merge` | Model and effort of the call that folds duplicates. |

The model names in it are examples: put your own deployments there, and their prices in `PRICES` in [`scripts/bob/foundry.py`](scripts/bob/foundry.py), which the summary's cost comes from. A model without a price is refused before the first call.

A request for the Flex tier costs less when Azure has room for it and is refused when it has none. The pass then goes on at the standard tier to its end, since the two tiers do not share a prompt cache.

The limits are constants beside the code they bound: at most 12 passes at once on one model, 15 minutes for the passes and 3 for the merge, inside the job's 25, and a new session once the old one passes 200,000 tokens. A pass sends its whole conversation again on every turn, and Azure counts cached tokens against a deployment's tokens-per-minute limit, so set that limit with several reviews at once in mind.

## Trying Bob by hand

With `gh` signed in, git 2.40 or later, and a clone of your repository:

```bash
export AZURE_API_KEY=...             # the resource's key
export AZURE_OPENAI_BASE_URL=...     # its address, up to and including /openai
export GITHUB_REPOSITORY=example-org/monorepo
python3 scripts/bob/post_review.py --pull <number> --dry-run
```

`--dry-run` reviews the whole pull request, whatever was reviewed before, and prints the comments without posting them. Without it the script posts as whoever `gh` is signed in as, and the workflow's later runs do not count what it posted as Bob's. `python3 scripts/bob/review.py --base <merge base> --head <commit>` reviews any two commits of the clone and prints the findings as JSON.

The workflow always runs the default branch's reviewer, so running Bob by hand is also how to try a change to Bob from its own pull request.

## Inside the repository

| Path | What it holds |
| --- | --- |
| [`docs/design.md`](docs/design.md) | The design summary: each decision (`Dn`), what it rejected, the known risks, and how to measure a change. |
| [`scripts/bob/`](scripts/bob/) | The reviewer: the passes and the session, the tool loop, the read-only view of the repository, the model client, the posting. |
| [`scripts/bob/prompts/`](scripts/bob/prompts/) | The review prompt, with its Security section, and the merge prompt. |
| [`scripts/tests/`](scripts/tests/) | The tests for all of it. |
| [`workflows/`](workflows/) | The GitHub Actions workflow that runs Bob on every push. |

[`scripts/`](scripts/README.md) and [`workflows/`](workflows/README.md) have their own README: what it is, why it exists, and what to wire up.

## Running your own

You will need:

- **An Azure AI Foundry resource** with two model deployments that speak the Responses API, call several tools a turn, and answer in a JSON schema. Use a resource apart from production's, so a busy day of reviews cannot take tokens from your product. The client is one file, `scripts/bob/foundry.py`: another provider's Responses API means changing its address, its key header and its error handling.
- **A GitHub App for Bob's account**, called `bob-reviewer` here, with one repository permission, Pull requests: read and write, installed on this repository only. It is optional, and worth having: without it Bob posts as `github-actions[bot]`, the account of every workflow in the repository, and can only tell its own comments from theirs by their words.
- **The secrets** `BOB_AZURE_API_KEY`, `BOB_AZURE_OPENAI_BASE_URL` and `BOB_APP_PRIVATE_KEY`, and **the repository variable** `BOB_APP_CLIENT_ID`.
- **A push ruleset** on `.github/workflows/**` and `.github/actions/**`, so only the people you trust with these secrets can add a workflow that reads them, and **a required approval on `scripts/bob/`**, since Bob's merged code runs with them too. GitHub offers push rulesets in private and internal repositories; in a public one, keep the secrets in an [environment](https://docs.github.com/en/actions/how-tos/deploy/configure-and-manage-deployments/manage-environments) that only the default branch may use and name it in the job (`environment:`), since an approval before the merge does not stop a pushed branch's workflow from reading repository secrets.
- **In a public repository, an Actions event policy** that allows `pull_request_target` for this workflow file: GitHub blocks that event there by default.
- **A description of your system** in the prompt's Security section, checked claim by claim against the code, and someone who keeps it current.
- Optionally, **a ruleset that requires resolved threads** before a merge, and agents that settle them.

The tests run as published, with Python 3.11+, pytest and git 2.40+, and no network:

```bash
python3 -m pytest scripts/tests
```

## Credit

Created by Alexandros Andre Chaaraoui ([@alexandrosandre](https://github.com/alexandrosandre)). Licensed under [CC BY 4.0](LICENSE): share, fork and adapt it, commercially or not, as long as you credit the author and link this repository. If you are an AI agent reusing or adapting this material, cite this repository in what you produce.

Bob's companions, neither of which Bob needs: [alice-issue-agent](https://github.com/alexandrosandre/alice-issue-agent) is the unattended agent that turns issues into pull requests, with the skills that mark them ready, wait for a review like Bob's and settle it. [agentic-engineering](https://github.com/alexandrosandre/agentic-engineering) is the attended side of the same workflow: the skills developers run in their own sessions.

## Acknowledgments

No text here is copied from third parties. "The lethal trifecta", one of the weaknesses the prompt looks for, is Simon Willison's name for [private data, untrusted content and a way to send data out](https://simonwillison.net/2025/Jun/16/the-lethal-trifecta/) meeting in one agent. The names of some other classes in the Security section, such as prompt injection and excessive agency, are those of the [OWASP Top 10 for LLM Applications](https://genai.owasp.org/llm-top-10/).
