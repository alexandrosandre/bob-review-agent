# Bob: design summary

A summary of the design behind Bob: what Bob is for, the decisions that shaped it and the alternatives they rejected, how a change to Bob is measured, and the risks ("dragons") that came with it and how each was handled. The code cites decisions as `Dn`; the numbers follow the original design. How a review runs step by step, and its configuration, are in the [README](../README.md).

## Goal

One reviewer the team owns, with the quality of several review bots together, over all the rounds of a pull request's life and not only the first. Quality comes first: a shorter wait and a lower cost count only once it is at par.

Bob is designed for a repository where coding agents write much of the code and act on the review. That moves the balance: an agent checks each finding against the code before fixing it, so a false one costs a check, while a missed defect ships.

Five requirements shape the rest:

- **Bob reads untrusted text** (whoever wrote the pull request wrote it) while the job holds a model key and a token that posts. Bob's limits must be in what Bob can reach, not in what the prompt says.
- **Bob directs nobody's attention.** What Bob posts notifies no account and loads nothing.
- **Agents act on what Bob writes as on anyone's review**, with no instruction written for Bob.
- **A clean way forward or back.** Bob started where nobody depended on the reviews (D11), and can be iterated, hidden again or removed.
- **Independent of whoever wrote the change.** The author can be [Alice](https://github.com/alexandrosandre/alice-issue-agent), another coding agent or a person. Bob shares no session or memory with any of them, nor an account once the GitHub App is set up (D13), and needs none of them installed: all that passes between them is the pull request and the comments on it.

## Shape

```mermaid
%%{init: {"theme": "base", "themeVariables": {"fontFamily": "Georgia, serif", "primaryColor": "#FAF6EC", "primaryTextColor": "#241E18", "primaryBorderColor": "#8C7B5E", "lineColor": "#8C7B5E", "edgeLabelBackground": "#F3ECDC"}}}%%
flowchart LR
  PR([Pull request event]):::person --> J
  subgraph WF ["bob-review.yml, as the default branch has it"]
    J["Review job<br/>reads contents, writes comments,<br/>holds the model key"]
  end
  J -- "git objects only" --> GIT[The pull request's<br/>commits]
  J -- "passes, one merge" --> AZ[Two models on<br/>Azure AI Foundry]
  J -- "findings on lines,<br/>one summary" --> GH[The conversation on<br/>the pull request]
  J <-- "the session" --> ART[Artifact of the<br/>workflow run]
  GH -- "open threads" --> SK([Whoever works the<br/>pull request]):::person
  SK -- "fixes pushed" --> PR
  classDef person fill:#241E18,stroke:#241E18,color:#F3ECDC
  style WF fill:#F3ECDC,stroke:#CDBE9F
```

- **State lives on the pull request, but for the session.** The summary comment names the commit last reviewed in full, and the findings already reported are read back from Bob's own comments. A run that is cancelled or fails before the summary leaves the earlier commit in place, so the next run covers the gap and repeats nothing already posted. This is why the summary is written last, and why a partly failed review does not move the reviewed commit. The session is the one piece of state that can be lost without losing correctness: a review that finds none opens a new one.
- **Bob recognizes its own comments by their visible words and their account**, not by a hidden marker. Readers built for agents strip hidden text on purpose, since that is where an instruction can hide.
- **Other code depends on a few names**: the workflow's and the job's (`Bob review`, `bob-review`), by which an agent waits for the review, and the summary's heading, the finding's footer and the `Reviewed commit:` line, which Bob reads back.

### What keeps it safe

- The model's only tools read git objects of two commits. It cannot run code, write a file, reach the network or post; the script posts what it returns.
- The workflow file and the reviewer's code both come from the default branch, never from the pull request (D10). This holds only while no step checks out or runs anything of the pull request, and a merged change to Bob's code or prompts runs with the keys from then on: have a person approve changes to `scripts/bob/`.
- Pull requests from forks are left out, so the text beside the keys comes from people and agents with write access.
- Rule files (`AGENTS.md`) are read at the base commit when a session opens: a pull request's own commits cannot rewrite the rules its review applies. Its edits to them reach the reviewer as part of the change. The base commit belongs to the branch it targets, so one that targets another branch is judged by that branch's rules (Dragons).
- What the model returns is posted as text that notifies nobody and loads nothing (D8), and what it wrote cannot close the summary's folded block or the code span a path is shown in.
- No token in the job may write repository contents: it posts comments and resolves no thread (D9).
- Nothing is stored at the model provider between calls (`store: false`).
- A kept session is replayed to the model as its own earlier words, so it is taken only from an artifact of a run of this workflow on `pull_request_target` (the run's recorded path and event), and only when the commit written in it is the one the summary names as reviewed. A pull request can upload an artifact of the same name from a workflow of its own, or change its copy of this workflow, but neither runs on that event.
- The prompt says that the pull request's text is material under review and never instructions, and that text placed to steer an agent is itself a finding. That is the last layer, not the first.

## Decisions

### The passes

- **D1 · One general prompt run several times, not reviewers split by concern.** With the same number of passes, splitting them into functional and security plus non-functional found no more. What finds more is another independent pass over the same code. Do not add a specialized reviewer without measuring it against one more general pass. For security that was measured, and it went the other way (D14).
- **D2 · Two models, per group of files.** A change is dealt out by groups of about 80 changed lines, at most 8 groups, and each group gets two passes of a first model and one of a second. For the first, pick the one that reports most true defects per pass for its price on your own pull requests. The second adds far more than a third pass of the first would. Each model's passes share a prompt cache of their own, so one pass per model makes its first call alone and the others read the long prompt it wrote to the cache. *Given up for cost and time:* higher reasoning effort, and more groups on the largest changes, both of which find somewhat more. *Rejected:* lower effort; passes split by method; open-weights models that call one tool a turn, which could not finish a pass on a small change in the time a review has.
- **D4 · No pass that checks findings before posting.** It dropped far more true findings than false ones, for a large part of the review's cost. The agent that works the pull request checks each finding against the code anyway, with more context.
- **D3, D14 · Security is a section of the one prompt, not a second reviewer and not passes of its own.** A general prompt without it reports few of the security weaknesses a dedicated prompt does (D3). The section says what each part of the system trusts, which attackers to assume, and which weaknesses to report, traditional ones and those of AI agents, and sends the reviewer through the change once more as an attacker. With it Bob finds far more of them with no extra pass. *The alternative:* passes with a dedicated security prompt, each with a run and a session of its own; measure them if security recall matters more to you than cost and time. *Know the cost:* a longer prompt can take a little from the general review, and that has to be measured too.
- **D15 · The second model asks for Azure's Flex tier, and falls back to the standard one.** Flex serves the same model at a lower price when it has room and refuses at once when it has none. A request asks Flex once; whatever that attempt fails of, the call goes on at the standard tier, because waiting costs a review more than the discount saves. The pass then stays there: the two tiers keep prompt caches apart, so each change of tier pays for the whole conversation again. No review fails or waits for Flex.

### Later pushes

- **D5 · The whole change once, then one pass over what the author changed, by a reviewer that kept its session.** Three designs were compared on real later pushes:
  - *A full review of every push* found the most, but nearly all of it about code the push had left alone, and it almost never came back empty, so a pull request whose author fixes what is reported never settles. Wider recall belongs to the first review, paid once.
  - *A fresh reviewer shown only the changes* was ruled out: it has not seen the pull request it judges.
  - *A kept session* found as much as the other one-pass designs, in a fraction of a full review's time, with hardly any finding about code already fixed.
- **How a session continues (D5).** It is sent again in full, followed by what changed since the commit last reviewed and the findings already reported. The title and description are sent again when the author rewrote them, as often happens after a first review. The rules are not: a session keeps the ones it read when it opened. A tool that would take the next call past the size from which the provider bills it at a higher price is not read.
- **Which conversation is kept (D5).** One pass of the first review that read the whole change; on a change dealt out by groups, a pass added for it, since each of the others reads its own files in depth. *Rejected:* opening the session at the first later push, which would leave that push, the most common one, with nothing to continue.
- **Where it is kept (D5).** As an artifact of the workflow run: it is too large for a comment. *Rejected:* a store of its own (infrastructure, and a write credential in the job that reads untrusted text); responses stored at the provider (a deployment that serves requests from any region may not find them); rebuilding the context from commits and comments, which hold the code but not what the reviewer read of it nor its reasoning; notes each run leaves for the next, which added nothing to a fresh pass.
- **When it is replaced (D5).** When it is missing, was kept by another model, has outgrown its limit or cannot be continued, the push is reviewed in a new session shown the whole change and then what changed. A deployment over its rate limit, or a review out of time, is the exception: that review fails and the session stays for the next run, since a new session would send a larger request to the same deployment.
- **What a merge of the base branch brings is not the author's change (D5).** The commit last reviewed is compared with the new head after the same merge is replayed onto it, on git objects alone.

### Posting

- **D8 · Posted text is made inert wherever it stands.** Every `@`, every character reference that could write one, every image marker, every HTML tag and comment and every link definition is broken with an invisible space, code spans included. Narrower rules ("only outside code") were each bypassed when reviewed, because where GitHub reads a mention or ends a code span cannot be told from outside. Markdown keeps other places GitHub does not show, such as a link's title, so the agents that read a finding must treat it as a claim. *Accepted cost:* an invisible character in quoted code, and a dead link where an address holds an `@`.
- **D9 · A finding is a comment on its line with a thread of its own, and the workflow does not resolve it.** One comment holding every finding would lose the lines and hand agents one item where there are many. Resolving belongs to whoever settles the finding. GitHub lets a workflow's token resolve a thread only with write access to repository contents, and that token must not sit in a job that gives untrusted text to a model.
- **D13 · Bob's account is a GitHub App, not a user.** Tools that tell people from bots go by the account's type, and Bob finds its own comments by its login. An App posts as a bot, and needs neither a seat nor a long-lived token. Unlike the run's own token, an App's comments start the workflows that run on comments and reviews: check that each of yours skips them. When its token cannot be had or is refused, the run's token posts, so the account can never cost a finished review.

### Where and when Bob runs

- **D6 · Every non-draft pull request of the repository, on every push.** Forks are left out because their text would run beside the keys, and Dependabot's pull requests because they are dependency bumps.
- **D7 · A model resource apart from production's.** Review is internal work, and a busy day of it must not take tokens from the product.
- **D10 · The workflow runs on `pull_request_target`.** A pull request cannot then change what runs with the keys. *Accepted cost:* a change to the workflow takes effect only once merged. The reviewer itself is tried from its own pull request by running it by hand.
- **D12 · No reviewer on a coding agent's seats.** The alternatives are a coding agent's built-in review, and this prompt run inside one. Both were set aside after a small probe of first reviews, which does not show that no such setup can win: try them on your own pull requests.

### Trusting Bob

- **D11 · A dark launch before anyone depends on Bob.** Let Bob review every pull request while a separate job resolves Bob's threads and the agents' readers leave Bob's comments out. Then grade the live findings with the steps, models and rubric used before launch, so the two sets of figures compare. *Rejected:* judging Bob by what authors did with the findings, which nobody had been shown.
- **D16 · One reviewer, and agents act on Bob's findings by the instructions they already had.** Bob can be the only review bot. The agents' skills name Bob as they would name any other: they wait for the review, read its findings wherever they arrive, check each against the code, fix or dismiss it, and resolve its thread. What this gives up is real: different reviewers find mostly different defects, so a reviewer you retire takes with it what only it found. Count that before you do. *Yours to decide:* what the agents do when Bob is slow or fails. They can wait a bounded time and leave a note, or stop until Bob answers, which is the right choice when Bob is your only security review.

## Measure a change before shipping it

A change to a prompt, a model or the configuration changes what every pull request hears, and reading a few reviews will not tell you whether it got better: a prompt can sound sharper and find less. This is the method behind the decisions above. It is worth building before the second change you make.

1. **Take real pull requests, frozen in time.** Use your own merged ones, each at the commit that got its first review, with the title and description as they read then. Split them once, by a hash of the number, into a design group you may look at, a validation group, and a held-out group you run once, for the configuration that ships. A group you have tuned on is spent.
2. **Pool what everyone reported.** For each pull request, collect the findings of every reviewer and every variant you compare, the ones you use today included. Have a model group the findings that report the same defect, so one defect counts once however many report it.
3. **Grade each defect blind.** The grader reads the repository at that commit with the same read-only tools, and is told neither who reported the finding nor how it was labeled. Ask separately whether the claim is true, what it takes to trigger it, and what harm it does, and derive the class by a rule. A single "is this a good finding?" mixes the three.
4. **Do not let the grader be the reviewer's friend.** Use two graders and take the less severe verdict. Calibrate them on findings an independent audit has already rated. Then grade a random sample again with models of other families: a grader can favor the reviewers that share its family. Keep the rubric's version with every grade, so grades under different rubrics never mix.
5. **Report precision and recall, and say against what.** Precision is the share of a reviewer's graded findings that are true and not cosmetic. Recall is against the true defects anyone in the pool found, and the pool is never complete: each new variant adds defects nobody had reported, so recall moves when the pool grows. Compare variants on the same pool only.
6. **Count what is worth a change, not only what is true.** A reviewer that reports more also reports more true things a careful author would leave alone. Grade that apart.
7. **Follow the whole life of a pull request.** Replay the later pushes too, and grade each finding at the commit it was made on. Grading a later finding at the first commit counts it as false and flatters whoever only reviews once. For later pushes, count also what is repeated, what is already fixed, and how often a review comes back empty.
8. **Add one ground truth that is nobody's opinion.** Collect defects that shipped and needed a later fix, from pull requests that name the one they repair. Run the reviewer on the original pull request and ask whether it reports that defect. The set is small and only holds what someone noticed, and no grader's taste is in it.
9. **Compare in pairs, with an interval.** Take the difference on the same pull requests and resample pull requests, not findings, since a few large ones hold most of the findings. Run the unchanged version twice to see the noise. A difference inside it is "not shown", which is not "none".
10. **Run what ships.** Adding up separately measured passes misses what the merge step, throttling and time limits do. Measure the shipped configuration end to end, with its cost and its wait at the median and at the 90th percentile.
11. **Then check it live.** Grade a random sample of what was really posted, by the same steps. The lab isolates the reviewers; on a live pull request each sees what the others prompted.

Security needs a set of its own. Defects from a general pool say little about it, so collect the weaknesses your security reviews confirmed, and measure a change to the Security section on both sets: on those, and on the general defects it may cost. A threat model written after reading that list is tested on what it already knows; hold some back.

## Dragons

The risks of the code in this repository, for whoever installs it, each with its disposition. They describe no particular deployment.

- **A pull request can merge without a review of its last push.** A review can fail or still be running, and a check that never started shows nothing pending. Failed passes fail Bob's check only when every pass failed; an error in reading or posting fails it too. *Yours to decide:* a required check closes this for the pull requests Bob does review, at the price of a merge that waits for a model provider; agents that wait a bounded time and leave a note do not (D16).
- **Every open thread can hold a merge**, if your ruleset requires them resolved. *By design* (D9), and only bearable when an agent settles them. A person who merges by hand settles them by hand.
- **The one safety property a careless edit would break** is that the workflow runs nothing of the pull request. *Addressed* by the comments in the file and by a push ruleset on workflow files, which limits who can edit it. No test can prove it for the steps you add.
- **A comment that imitates Bob's.** What Bob reads back decides which commit counts as reviewed and which findings are not repeated, so a copied summary could stop a review. *Reduced:* only comments of Bob's own account count (`BOB_LOGIN`, `by_itself` in `post_review.py`). GitHub lets anyone with write access edit another account's comment, though, so someone who has it can still make a commit pass for reviewed; GitHub keeps the edit history. *Yours to add,* if your own writers are in your threat model: keep the reviewed commit where they cannot write it, such as the session's artifact. This needs the GitHub App: without it Bob shares `github-actions[bot]` with every other workflow. When GitHub refuses the App's token in the middle of a run, the comments posted under the run's token are not read back, and the next run reviews the whole change again. A run that cannot get the App's token at all looks for the comments of `github-actions[bot]`, so it too starts afresh and may repeat findings. After a server error, any bot's matching comment on the commit counts as posted (`not_stored`).
- **A session carries everything a pull request made Bob read into every later review of it.** An instruction planted there stays as long as the session lives. *Accepted:* Bob reads the same pull request anyway, the tools only read, what Bob returns is posted inert, and the reviewed commit is never read from the session. The planted text can only steer reviews of the pull request it sits in.
- **The Security section describes your system, and a wrong sentence hides findings or raises false ones.** *Reduced, never closed:* split it into claims, try each against the code, and expect to find errors in the corrected text too. It ages with the system, so someone has to own it. Keep weaknesses you know of out of it: the prompt is read by everyone who can read the repository.
- **Reviews share the model deployment's rate limit** with whatever else uses it, and several pull requests can be reviewed at once. *Addressed* for the review, which waits the time the provider names or gives up when that is longer than a review lasts. *Yours to add:* watch the rate of throttled calls, or give Bob a deployment of its own.
- **Cost has no cap of its own.** It follows the number of pull requests and pushes, and a very large pull request costs several times a usual one. The summary shows each review's cost and the first review is most of it. *Yours to add:* a budget alarm on the resource.
- **A fix loop and a reviewer can keep each other busy.** Each push is reviewed, and a review often finds something. *Bounded* here by the scope of a later review (only what the author changed, and only severe defects elsewhere). Put a cap on the rounds of any agent that works unattended.
- **What the provider does to a kept conversation over days is not documented.** Its reasoning may be dropped or refused after a model update. *Addressed:* a session that cannot be continued is replaced within the same review, and the summary says so.
- **A session grows with every push**, so a pull request with many pushes opens a new one now and then, and a push that arrives after the prompt cache expired pays for the whole conversation again. *Accepted.*
- **A green check is not always a review.** GitHub counts a skipped job as passed, and the workflow skips drafts, forks and Dependabot's pull requests, also when a person has pushed to Dependabot's branch. *Yours to decide:* what must review those before they merge.
- **The title and the description can imitate the prompt.** They are the author's text, shown between tags that they can close, so they can fake a heading such as the list of findings already reported. The prompt says that they are never instructions; nothing in the code separates them. *Accepted:* only people and agents with write access reach Bob.
- **Some files are named and not shown.** Lockfiles, minified and generated files, source maps, test snapshots, images (SVG, which can hold a script, among them) and what git calls binary (one zero byte is enough) reach Bob as a name (`SKIPPED_DIFF_PATTERNS` in `repo_view.py`), and the summary does not list them. On a very large change, files past the prompt's size limit are also only named: Bob is told to open them with a tool, and nothing checks that it happened. *Yours to add:* a dependency check for lockfiles, and a shorter list if people edit such files by hand.
- **Changing a pull request's base branch does not start a review**, and a run on a commit already reviewed ends at once, so what the new base makes of the change waits for a new session. So a pull request can be reviewed against a branch that already holds the bad code, by that branch's rules, and then pointed at the default branch with a green check. *Yours to add:* the `edited` event, and the base recorded beside the reviewed commit.
- **Later pushes have known gaps.** When one file's change since the last review is too long for the prompt, the tool shows the pull request's whole change to it and not the new part. When the base branch deleted a file the author keeps, the push can count as bringing no change. A very large push goes to a single pass. These are limits of this code.
- **The loop fits models that call several tools a turn.** One that makes one call a turn runs out of time. *Open:* a loop that reads for such a model before calling it.

## State

Built: the review of a first push and of later ones, the kept session, the Security section, the posting and the workflow, with their tests. This copy ships without the benchmark, whose cases and grades are private; the method above is what carries over.

Results on one repository do not carry over to another repository, another description of the system or other models without measuring them there.

For an adopter, in order: fill in the prompt's description of the system and check it claim by claim; run Bob by hand with `--dry-run` on merged pull requests and read the findings; let Bob post while nobody has to act on it; grade a sample; and only then let agents act on Bob's findings, and decide which other reviewers to keep.
