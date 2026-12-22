# CLI reference

The CLI creates and manages disposable computers. Run `celesto COMMAND --help` for the current options on your installed version; this page helps you choose the right command. `celesto sandbox` is an equivalent spelling for every `celesto computer` subcommand.

## Prepare your machine

| Command | Use it to |
| --- | --- |
| `celesto setup` | Install or check local runtime dependencies. Add `--macos` to prepare the runtime for macOS computers. |
| `celesto doctor` | Check whether this machine can run computers. Use `--backend vz` to check macOS computer support. |
| `celesto bridge check BRIDGE` | Check an existing Linux bridge before connecting a computer to it. |
| `celesto update` | Upgrade to the latest stable release. |
| `celesto prune` | Remove stale cached images (alias for `celesto image prune`). |

On Linux, `celesto setup` stores Firecracker—the program that starts a computer—in `~/.celesto/bin`. Use `--firecracker-dir` to choose another folder for one setup run:

```bash
celesto setup --firecracker-dir "$HOME/.local/bin"
```

Set `CELESTO_FIRECRACKER_DIR` when future commands also need to find a folder that is not on `PATH`. See [Install Celesto](../installation.md) for Fedora Atomic and build-machine setup.

## Local usage telemetry

Celesto gives you a first-use notice before local CLI usage telemetry starts. It counts active installations and broad features used. It does not send commands, file paths, URLs, or computer names as event properties. PostHog may derive an approximate location, such as country or city, from the IP address used to deliver an event and may retain that address. See the [privacy policy](https://celesto.ai/legal/privacy-policy) for details.

```bash
celesto config telemetry       # Show the effective setting
celesto config telemetry off   # Stop sending usage events
celesto config telemetry on    # Allow usage events again
```

The Python SDK reads the same saved setting. Set `CELESTO_NO_TELEMETRY=1` or `DO_NOT_TRACK=1` in the CLI or SDK environment to turn telemetry off without using the command. Those environment settings take precedence over `celesto config telemetry on`. CI and pytest runs do not send usage events.

## Work with computers

Run these in the order you need them:

| Command | Use it to |
| --- | --- |
| `celesto computer create` | Create a minimal local computer. Add `--desktop` for a computer with a Linux desktop, `--os macos` or `--os windows` for another operating system, or `--cloud` for Celesto Cloud. Add `--network bridge --bridge BRIDGE` when a local computer should appear on an existing network bridge. |
| `celesto computer list` / `info` | Find or inspect local computers. Add `--desktop` to list computers created with `--desktop`, or `--cloud` for cloud computers. |
| `celesto computer shell` / `ssh` | Open a shell. `shell` uses Celesto's fast control channel when available; `ssh` explicitly uses SSH. |
| `celesto computer desktop` | Open a macOS computer's screen in the Screen Sharing app on your Mac. Add `--start` to start a stopped computer first. For computers created with `--desktop`, use `celesto computer open` instead. |
| `celesto computer exec` | Run one command and return its exit code. Put the command after `--`, e.g. `celesto computer exec demo -- ls -la`. Add `--start` to start a stopped local computer first, `--desktop` for a computer created with `--desktop`, or `--cloud` for a cloud computer. |
| `celesto computer logs` | Show a computer's boot and console logs. Add `--follow` to keep printing new lines. |
| `celesto computer start` / `stop` | Start or stop a computer. |
| `celesto computer pause` / `resume` | Temporarily freeze and continue a running computer. |
| `celesto computer delete` | Remove one or more local computers. Add `--desktop` for a computer created with `--desktop`, or `--cloud` for a cloud computer. |
| `celesto computer prune` | Delete disks and logs left behind by computers that no longer exist. Add `--dry-run` to list those files without deleting them. Disks you asked Celesto to save are kept unless you add `--include-saved`. |

### Computer data and connections

| Command | Use it to |
| --- | --- |
| `celesto computer file upload` / `download` | Copy a file in or out. |
| `celesto computer env set` / `unset` / `list` | Manage persistent environment variables. |
| `celesto computer port expose` / `close` / `list` | Manage local port forwarding. |
| `celesto computer snapshot create` / `restore` / `list` / `delete` | Save and restore a supported computer's state. |

## Manage downloaded images

The first time you start a computer or agent, Celesto downloads the files it boots from and keeps them on disk so later starts are fast. These commands manage that storage, and they work like Docker's image commands if you know those:

| Command | Use it to |
| --- | --- |
| `celesto image pull <preset>` | Download an image ahead of time, for example before going offline. |
| `celesto image pull --all` | Download every image available for this machine in one go. |
| `celesto images` (or `image list` / `image ls`) | See which images are downloaded, when, and how much space they use. |
| `celesto image inspect <name>` | See one image in detail: files, checksums, and where it came from. |
| `celesto image build -t NAME .` | Build a custom image from a Dockerfile (needs Docker installed). |
| `celesto image build --os macos --ipsw latest -t NAME` | Prepare a reusable macOS image locally from an Apple restore file. |
| `celesto image save <name> -o FILE` / `image load -i FILE` | Copy an image to a machine without internet access. |
| `celesto image rm <name>` | Remove a downloaded image to free disk space. |
| `celesto image prune` | Remove images left behind by older Celesto versions. |

Images are stored in `~/.celesto/images`. To keep them somewhere else, set the `CELESTO_IMAGE_DIR` environment variable — computers read it too, so images you pull are found when a computer starts. The `--image-dir` option points a single `celesto image` command at a different folder; computers do not read that folder.

## Desktops, cloud computers, browsers, and services

| Command | Use it to |
| --- | --- |
| `celesto browser start` / `open` / `list` / `logs` / `stop` | Manage browser sessions. |
| `celesto auth login` | Save a cloud API key for later `--cloud` commands. |
| `celesto computer create --desktop --name NAME` | Start a local computer with a Linux desktop, a browser-based viewer, and Chromium. |
| `celesto computer list --desktop` / `open NAME` / `delete NAME --desktop` | Find that computer, open its desktop viewer in your browser, or delete it. |
| `celesto computer create --cloud [--size micro] [--template ID] [--no-internet]` / `list --cloud` / `info ID --cloud` | Create, find, or inspect cloud computers. |
| `celesto computer start ID --cloud` / `stop ID --cloud` | Resume or stop a cloud computer. Without `--cloud`, `start` and `stop` act on local computers. |
| `celesto computer port publish` / `unpublish` | Publish or unpublish a cloud computer's port on a public URL. Local `port expose` only forwards to your machine. |
| `celesto computer templates` | List the available desktop templates. |
| `celesto ui` | Start the local dashboard and open the private sign-in link it prints. |
| `celesto server start` | Start the local HTTP API; use its printed token in `Authorization: Bearer <token>`. |
| `celesto windows build-image` | Build a Windows qcow2 image. |

Computer commands select local execution by default; `--local` makes that choice explicit.
Set `CELESTO_DASHBOARD_TOKEN` or `CELESTO_SERVER_TOKEN` before binding the corresponding service beyond localhost. See [secure local access](../security.md#open-the-dashboard) for token handling and browser-origin requirements.
Use `--cloud` for cloud `create`, `list`, `info`, `start`, `stop`, `ssh`, `exec`, and `delete` commands; it cannot be combined with `--local`.
Cloud `list` requests at most 50 computers by default; add `--limit NUMBER` to request more. If the response fills the limit, Celesto warns that more computers may exist, and JSON output sets `possibly_truncated` to `true`.
The existing `open`, `logs`, and `templates` commands remain local-only.
See [Run locally or in the cloud](../local-first.md) for setup, examples, and current cloud limits.

## Check Cloud billing

```bash
celesto billing rates
celesto billing balance --json
celesto billing auto-topup --json
```

All three commands support `--json`. Rates are public. For workspace reads, use
`celesto auth login` or set `CELESTO_API_KEY` with the workspace's default API key.
This key has broader permissions. Keep it in a trusted service outside PR jobs.
Scoped computer and cache keys cannot read billing.

- **rates** returns `data.rates`, with `id` and `hourly_rate_usd` for each size.
  [CI runners](https://celesto.ai/docs/ci#sizes-and-prices) are billed by the second.
- **balance** returns `data.available`, `data.state`, and `data.prepaid_credit_remaining_usd`.
  Check availability and treat a null amount as unknown. The balance accounts
  for recorded usage on running jobs. Concurrent workflows can see the same
  balance. Allow for remaining runtime and retries, since a check reserves no credit.
- **auto-topup** shows the threshold, purchase amount, pause reason, monthly
  limit and automatic purchases this month. The threshold includes unrestricted
  rewards. The limit counts pending automatic purchases, excludes manual purchases,
  and resets on the first of the month at 00:00 UTC. Existing credit stays usable.

JSON amounts are decimal strings in USD. A successful read can report zero
credit. If credit runs out, new jobs can queue and active jobs can stop at their
next funding check. For manual purchases, use **Add credit** in
[Settings → Billing](https://celesto.ai/settings/billing).

## See what CI used

```bash
celesto ci usage
celesto ci usage --from 2026-11-01 --to 2026-11-30 --json
```

Shows billed CI runtime and its estimated cost by repository. The figures
match the CI rows on the dashboard's Usage page. The default range is this UTC
month so far. `--from` and `--to` are UTC days, both included, and a range
covers at most 92 days. With only `--from`, the range ends today or after 92
days, whichever comes first. Use the same login as the billing commands; scoped keys cannot read it.
The first read of a range can be slow, so the command waits up to 60 seconds for Celesto to respond.

A runner is billed only while it runs a job. Queueing, boot, waiting for a
job, teardown and spare runners are free. Totals update about every 15 minutes.
Costs are estimates before credit, not an invoice or a balance. For the
balance, run `celesto billing balance`.

`--json` returns `data.billed_seconds`, `data.estimated_cost_usd`, and
`data.daily` and `data.by_repository` rows with `seconds` and
`estimated_cost_usd`. A `null` repository is CI runtime that could not be
matched to one repository. A day missing from `daily` had no billed runtime.
`data.running_now` lists runners working on a job right now, read live. Each
`accrued_cost_usd` covers its job through the host's last confirmation, and the
totals may already include part of that time, so don't add the two. Zero means no billed runtime
was recorded.
If usage history is unavailable, the command fails with `ci_usage_unavailable`
rather than reporting zero.

The hosted MCP server's `ci_usage` tool returns the same `data` to agents
connected with your dashboard's default API key. OAuth connections and scoped
keys can't read it, because CI usage includes spend.

## Check whether CI passed for one commit

Before you ship a commit, ask whether its required checks passed for that exact
commit:

```bash
celesto ci status --repo acme/api --sha "$(git rev-parse HEAD)"
```

```text
CI: passed
All 3 required checks passed for 2222222 in acme/api (rules of branch main).

Repository:  acme/api
Commit:      2222222222222222222222222222222222222222 (the requested SHA)
Rules:       main (default branch): rulesets 77; branch protection

REQUIRED CHECK  RESULT               FROM            LINK
tests           passed, run 2 times  github-actions  https://github.com/acme/api/runs/13
build           passed (skipped)     github-actions  https://github.com/acme/api/runs/11
lint            passed               status          https://ci.example.com/lint/2222222
Warning: Required check 'tests' ran 2 times in one workflow run (failure, then success); the latest attempt counts.
Warning: Required check 'build' ended skipped; GitHub counts that as passing.
Checks:      https://github.com/acme/api/commit/2222222222222222222222222222222222222222/checks
This describes the CI checks GitHub reports for this commit. It does not show that the commit was deployed.
```

Each required check's note, and each other note its results carry (a matrix's
earlier failure, say), prints once as `Note on NAME: ...`.

The command exits 0 only for `passed`. Every other answer exits 1 and names the
reason:

| Verdict | Meaning |
| --- | --- |
| `passed` | Every required check reported for this commit and passed. GitHub counts skipped and neutral as passing; the output warns about them. |
| `failed` | A required check failed, was cancelled, timed out or is waiting for action. |
| `pending` | A required check is still running, or has not reported while other checks or workflow runs for this commit run. |
| `no_run` | GitHub has no workflow runs, check runs or commit statuses for this commit. |
| `permission_denied` | Celesto's GitHub App can't read something the answer needs; `permission.needed` names it. |
| `indeterminate` | The branch requires no checks, a required check never reported, or the evidence is incomplete. No checks never means passed. |

- `--sha` takes the full 40-character SHA. Branch names and short SHAs are refused,
  so the answer is always about one fixed commit.
- `--branch` picks whose required checks apply. With `--sha` it defaults to the
  repository's default branch; with `--pr`, to the pull request's base branch.
  It takes the branch names the backend takes: ones Git accepts
  (`git check-ref-format --branch`; not `HEAD`), at most 255 bytes. Others are
  usage errors that make no request.
- A GitHub Actions check counts as GitHub counts it for a required check: only
  from the latest workflow run of its workflow, and only when that run was
  triggered by `push`, `pull_request`, `pull_request_review`,
  `pull_request_target`, `deployment`, `deployment_status` or `merge_group`.
  A check from a `workflow_dispatch` run, for example, doesn't count, and the
  output warns. A workflow's latest run is its highest run number. While that
  run is still running, a required check only an earlier run reported is
  `pending`.
- Within one workflow run, the latest run attempt counts; the output lists the
  earlier results. For every finished workflow run that counts, Celesto reads
  GitHub's list of its latest attempt's jobs (**Actions: read**), which
  includes jobs carried over from earlier attempts. Each job on that list must
  be in the check runs as the same check, in the same state, and each other
  check run of that workflow run must be a job of an earlier attempt (found in
  an earlier attempt's list, or looked up). Otherwise that run's checks, and any
  required check it may hold, are `indeterminate`: only the names the list shows
  when Celesto read it whole, any name when it couldn't. A check run from a
  newer attempt than the workflow run shows makes them `pending`. A check
  created through the API inside a workflow run is no job, and counts as it
  stands. If GitHub refuses to list the workflow runs, a check GitHub Actions
  could report is `permission_denied` (it needs **Actions: read**) unless it
  failed; if they are unavailable or keep changing, it is `indeterminate`. A
  refused job list or job lookup leaves that run's checks `indeterminate`.
- One answer reads at most 20 of these job lists and looks up at most 20
  single jobs. Checks those limits leave unconfirmed are `indeterminate`.
- While a workflow run is still running, a required check it hasn't reported is
  `pending`, and while it runs a rerun, its checks are `pending`. A `passed`
  answer while one still runs warns that a check it reports later can change
  the answer; ask again once CI finishes before you ship.
  Two jobs with one name in the latest attempt, or results Celesto can't order
  by attempt, that disagree are `indeterminate`, as is the same check in
  separate workflow runs that disagree. A rule
  that names an app counts only that app's check runs, and a failing commit
  status of the same name makes it `indeterminate`. A rule for any source needs
  every check run and commit status of that name to pass. When several results
  decide a check, each gets its own row, outcome and link.
- Evidence Celesto can't read completely is `indeterminate`, never `passed`:
  more rules, check runs or statuses than it reads, a list longer than one
  page whose first two reads differ, workflow runs, commit statuses or
  required checks that changed while it read the checks, an entry without its
  name or ID, or a ruleset that requires workflows. Celesto reads each answer
  once and never again, so while CI for the commit is changing (a rerun
  starting, a status being posted) the answer is `indeterminate`: ask again
  in a minute. A failure in check runs or statuses Celesto couldn't
  read completely is `indeterminate` too, since a result it didn't read may
  have replaced it.
- `--pr NUMBER --target head|merged` resolves a pull request to its current head
  commit or to the commit its merge created. It never uses GitHub's test merge
  commit. If the head moves while checks are read, the answer stays about the
  commit it read and warns, as it does if the pull request's base changes; a
  terminal also shows the head's new commit (`Head now:`).
  Celesto's GitHub App does not have **Pull requests: read**, so on a private
  repository `--pr` answers `permission_denied` and prints the `--sha` command
  to use instead: `celesto ci status --repo OWNER/REPO --sha <sha> --branch <base-branch>`, with the pull request's base branch, since `--sha` alone
  checks the default branch's required checks, or with the `--branch` you
  gave. A pull request that isn't found (`pull_request_not_found`) prints the
  same command. A pull request whose commit isn't found (`commit_not_found`)
  prints the command with that commit's SHA and the branch whose rules apply,
  when the backend names them for the same request (repository, pull request,
  `--target` and `--branch`, or none), or else the same command.
- `--json` returns the backend's answer in `data`: `verdict`, `sha`, `source`,
  `rules` (its `status` is `incomplete` when Celesto couldn't read them whole,
  which a terminal shows as `not read whole`), `required` with each result's
  app id and link, `warnings`, `incomplete` (why the evidence Celesto read is
  incomplete), `permission` and `links`. A
  non-passing
  answer also sets `error.code` to `ci_<verdict>`; `pending` and
  `indeterminate` add the command to ask again about the same commit and rules.
- A command to run again names exactly the branch asked about. JSON quotes it
  as it is. Git allows control characters such as U+0085 in a branch name, and
  a terminal never gets one: the printed command writes such a branch in bash
  and zsh ANSI-C quoting, each control character as its UTF-8 bytes
  (`--branch $'a\xc2\x85b'`), also where the summary names the command, under
  the repository name as asked or as GitHub capitalizes it.
- A non-passing answer exits 1 even when the reader closes early
  (`celesto ci status ... | head -1`).
- If GitHub takes more than 20 seconds to answer, the command fails with
  `github_timeout` and prints the same command to run again in a minute. When
  GitHub is down (`github_unavailable`), it prints the same command too.
  Rate limits (`rate_limited`, `github_rate_limited`) print the same command
  with when to run it again. So does `github_quota_reserved`: Celesto keeps
  half of this hour's GitHub requests for Celesto CI for your CI runners,
  which use the same limit, counts every request any answer sends (and ones
  still on their way to GitHub), and stops reading before it would spend one
  of them. So does `github_requests_uncounted`: Celesto couldn't count its
  GitHub requests just then, so it stopped before using requests kept for
  your CI runners. If Celesto can't be reached (`cloud_transport_error`), the
  command prints the same command to run once your connection works. A
  terminal shows such a command on a line of its own below the error, where
  it isn't wrapped; JSON keeps it in `error.message`. A terminal also shows
  the command to ask again after `pending`, `indeterminate` or a pull request
  it can't read on a line of its own, so a quoted `--branch` never nests
  quotes; JSON keeps it in `error.recovery`, inside the outer quotes.
- The CLI accepts `passed` only when every required check is named and its
  results show it passed, each required check (name and app id) once: a
  finished check run that ended success, neutral or skipped, or a commit
  status in state success (for a check required from one
  app, only check runs whose `app_id` is that app's; each required check must
  give its `app_id`, null for any app; a commit status has no conclusion).
  Each required check run must name its app, by id or name, and not two apps
  (GitHub Actions' id 15368 with another app's name, or another id with the
  name `github-actions`); every app name is a GitHub app slug, a check run's
  results name the app its listed check does, and one check's runs name one
  app. The answer must mark required exactly the checks a
  required check counts (same name, and the rule's app when it names one),
  list them first, and each must have passed by its own status and
  conclusion; a status or a check run without an app id carrying a pinned
  check's name must pass too (and, unless it is GitHub Actions', whose runs are
  ordered by attempt, every earlier result of it too), and no check run naming
  no app at all (neither
  id nor name), or two apps that may be the pinned app (its id, or GitHub
  Actions on either side), may carry it. A commit status, listed or as a
  result, names no app. Required or not, no two listed statuses share a name,
  no two listed check runs share a name and app, and no listed check's name is
  blank. Each required check
  gives exactly the results it counts of all the answer shows, once each:
  every check run of its name (from its app, when it names one) that any
  required check or listed check shows, and, for a rule for any app, the same
  commit statuses as any other rule of its name ignoring case, including
  every status listed with that name (exactly those when none were left
  out). Each
  check marked required must be one the required checks' results came from:
  a check run's link, status and conclusion are its newest result's (the
  highest run ID), it ran at least as often as they say, and exactly as often
  with the same earlier results when it has one result. A check lists one
  earlier result for each run before its newest, and those hold the earlier
  results of each of its other results and how each ended. Each result's run
  belongs to one check only, listed or not, two required checks that count
  one check give it the same runs, a result ran once more than its earlier
  results, only a GitHub Actions check run ran more than once (only its runs
  are ordered by attempt), another app's check ran exactly as often as its
  results, and so did a GitHub Actions check unless at least two of its
  results ran once each (a matrix's jobs, whose earlier attempts no result
  holds), and a status ran once. No check run is listed twice, no name is longer than 255
  characters, and every result's check is listed unless the answer left
  checks out, which it may do only after listing 100 (it lists no more), and only after listing
  every check as required when a required check is among those left out.
  Its counts, in all and by outcome and kind, must match the checks it lists
  (be no lower when it left some out, and count no more than the 1,000 check
  runs and 1,000 commit statuses the backend reads), with at least one passing, a check run
  for each check left out that isn't a status (and no more statuses than
  checks left out), and room among them for the required checks not listed,
  all passing (each status given and not listed is one, even when several
  share a link and state), with the required check runs not listed among those left out
  that aren't statuses, and enough check runs left out for every attempt of
  those and one for each other check left out that isn't a status (exactly
  their attempts when every check left out that isn't a status is a required
  one, unless one of them is a matrix as above). It must
  name the branch whose rules it read, each check's
  rule source must be one of those rules, its `incomplete` list must be
  empty, and its `permission` given as null. Every listed check that passed,
  required or not, must show it by its own result, a check run must name one
  app (never GitHub Actions' id with another app's name, or the reverse), and every
  earlier run of such a check run must have finished with one of GitHub's
  conclusions (GitHub reruns a workflow run only once it finished), a passing
  one for a check not from GitHub Actions. Its links
  must be GitHub's pages for this repository and commit (a check run always
  has one), a status link must be https with a port of at most 65535, no
  query but a numeric `buildId`, and nothing in its path, also percent-decoded,
  that the backend would hide as a possible credential (a parameter name such
  as `token=`, a word naming one, split at marks and capitals, such as
  `access_token/`, `auth:bearer:` or `apiKey`, a value shaped like a JSON web
  token or a GitHub, GitLab, Slack (an app-level `xapp-` token too), AWS, Google, npm, PyPI, Stripe,
  Atlassian, CircleCI, Buildkite, Celesto (`cel_pat_`, `cel_oat_`, `cel_ort_`) or Telegram bot
  token, also in its host name, a
  nested link's user info such as `//robot@` or `robot:hunter2@`, or a
  backslash), no `.` or `..` segment, which a browser resolves to another
  path, nor a link to an incoming webhook (Slack, GovSlack, Zapier,
  Microsoft Teams, Discord, also after repeated slashes, or a self-hosted one on any host: a `hooks` path
  segment followed by a key, after one or more slashes and whatever follows
  it, as Mattermost and Rocket.Chat give), or naming one in its path, such as a CI
  server's redirect (also after a dotted segment such as `/v1.2/`, or with a
  trailing dot such as `discord.com.`), which lets
  anyone post with the link alone; a `--sha`
  answer must name no pull request, and all its text
  must be Unicode. Any other answer, or one nested too deep to read, is
  `cloud_invalid_response`.
- Any answer naming a branch `--branch` would refuse, as its rules' branch or
  its pull request's base, is `cloud_invalid_response`, whatever its verdict:
  the backend names only branches Git accepts, and the command to ask again
  couldn't use it.

The repository must run on Celesto CI for your organization; others answer
`repository_not_found`. A repository renamed on GitHub answers
`repository_renamed` with the command for its new name. Use your dashboard's default API key, as for
`celesto ci jobs list`. In MCP clients connected to Celesto, the same answer comes
from the `ci_commit_status` tool, which needs `ci:read`. Celesto reads check runs,
commit statuses and branch rules with its GitHub App and returns no logs, check
output or status descriptions. A passed answer is CI evidence only; it does not
show that the commit was deployed.

## Read the Celesto Bazel cache from your laptop

Builds on your laptop can reuse what Celesto CI already built. Bazel only reads the cache; it never gets your API key:

```bash
celesto auth login
celesto bazel setup --write
```

`setup --write` saves four lines to `user.bazelrc` in your Bazel workspace: the cache URL for the repository named by your git remote, the credential helper and a longer timeout for it, and `--noremote_upload_local_results`. Run `celesto bazel setup` without `--write` to print the lines instead. If your `.bazelrc` does not already read `user.bazelrc`, add `try-import %workspace%/user.bazelrc` to it.

Bazel then runs `celesto-bazel-credential-helper`, which is installed with `celesto`. It uses the API key from `celesto auth login` (or `CELESTO_API_KEY`) to get a read-only cache token for each repository, and gives Bazel only that token. The key needs the dashboard's default permissions or `ci:read`; a key limited to computers is refused. Each token lasts an hour at most, and Bazel asks for a new one when the cache stops accepting it.

## Shell completion

Turn on tab completion so your shell can finish `celesto` commands, options, and the names of your existing computers as you type. One command sets it up:

```bash
celesto completion bash --install   # also works with: zsh, fish
```

Open a new shell afterward, then type `celesto computer ssh` followed by a space and press Tab to complete a computer name.

Prefer to wire it up yourself? Run the same command without `--install` to print the script, then load it your own way:

```bash
# bash — add to ~/.bashrc
eval "$(celesto completion bash)"

# zsh — add to ~/.zshrc
eval "$(celesto completion zsh)"

# fish — create the folder once, then write the completion file
mkdir -p ~/.config/fish/completions
celesto completion fish > ~/.config/fish/completions/celesto.fish
```

## Common options

`--json` is available on commands that return structured output. `--backend` selects `auto`, `firecracker`, `qemu`, `libkrun`, or `vz` where the command supports that runtime. The `vz` choice is only for macOS computers on Apple Silicon. `--boot-timeout` controls how long an operation waits for a computer to be ready.

**Implementation notes:** the command definitions are the source of truth in [`src/celesto/cli/commands/app.py`](../../src/celesto/cli/commands/app.py), including available flags and help text. The CLI command surface is tested by [`tests/cli/test_cli.py`](../../tests/cli/test_cli.py).
