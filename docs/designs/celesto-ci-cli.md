# Celesto CI from the terminal

Status: accepting. PR 1 (backend #1069) merged and deployed 2026-11-04. PR 2 (CLI #702): A-02, A-04 pass in production; A-05 waits for a named-key login
Acceptance target: PR 1 on the backend local stack (`scripts/run_all.sh` in a backend worktree); PR 2 read-only against production (`celesto auth login` with Celesto's own default API key, done by the user)

## Context

Customers who run their GitHub Actions jobs on Celesto (labels such as
`celesto-standard`) can only see those jobs in the dashboard. Blacksmith ships a
CLI that lets people and their coding agents list jobs, read logs, browse
machine sizes, manage caches, read usage and run tests on a remote box. We want
Celesto CI customers to have the same from `celesto`.

Facts from the code (verified 2026-11-03):

- The backend already serves jobs and logs to the dashboard:
  `GET /v1/integrations/github/actions/jobs/page`, `/jobs/groups`,
  `/jobs/summary`, `/jobs/{job_id}`, `/jobs/{job_id}/steps` and
  `/jobs/{job_id}/steps/{number}/log`
  (`backend/src/celesto_api/v1/integrations/github_actions_ci.py:327-470`).
- A step log is the last 5,000 lines GitHub wrote for that step, read live from
  GitHub (`backend/src/celesto_cloud_core/services/github_actions_logs.py:144-151`).
  Celesto stores no logs, so nothing can be searched across jobs.
- Those routes accept the dashboard's default API key. Named (scoped) keys are
  refused on every route outside `/v1/computers`
  (`backend/src/celesto_cloud_core/core/security.py:478-547,589-592`).
- An API key carries its organization, so no organization header is needed
  (`backend/src/celesto_api/dependencies.py:116-118`).
- Machine sizes and their vCPU, RAM, disk and hourly price live in
  `backend/src/celesto_cloud_core/services/sandbox_sizes.py:22-29`; CI labels map
  to them in `github_actions_ci_sizes.py:6-29`. No endpoint returns them.
- The CLI's generated client lacks `/jobs/page`, `/jobs/groups`, `/jobs/summary`,
  `/jobs/{id}/steps` and the step-log route
  (`src/_celesto_cloud_api/api/git_hub_actions_on_celesto/`). It is regenerated
  from `openapi/cloud.json` (`docs/python-cloud.md:302-308`).
- CLI commands default to human output and take `--json`
  (`src/celesto/cli/commands/app.py`, `src/celesto/cli/output.py`).

Non-goals (D-01): cache list/delete, usage and cost, Testbox, per-job CPU and
memory, sticky disks, cross-job log search.

## Decisions

### D-01: Ship only commands over data the backend already has: jobs, logs, machine sizes

- Why: these need at most one small backend route; the rest need new storage
  or data collection, and Testbox alone outweighs the whole MVP.
- Rejected: one feature for all Blacksmith parity — too large for one review
  and blocks the cheap wins on the slow ones.
- Implementation: commands under D-02; follow-up features get their own
  decision logs.
- Tests: n/a (scope decision).
- Acceptance: n/a.

### D-02: One new top-level group, `celesto ci`, with `jobs list`, `jobs show <job-id>`, `logs <job-id>` and `runners list`

- Why: one top-level name for the whole CI area; `logs` mirrors
  `celesto sandbox logs` and is the most-read command. Signed off by the user as
  the CLAUDE.md top-level discussion (2026-11-03).
- Rejected: `celesto ci jobs logs` (strict noun-verb, more typing);
  per-noun top-level commands (`celesto jobs`, clashes with sandboxes).
- Implementation: a `ci` click group in `src/celesto/cli/commands/app.py` with
  `jobs` and `runners` subgroups and a `logs` command; handlers in a new
  `src/celesto/cli/ci.py`. Add `ci` to the CLI design list in AGENTS.md
  (CLAUDE.md is a symlink to it).
- Tests: CLI e2e tests for each command (see slice plan).
- Acceptance: A-01..A-04 (to be drafted).

### D-03: Only the default API key works; the CLI rewrites the named-key refusal into a clear recovery message

- Why: keeps backend permissions unchanged in this feature while telling the
  user exactly what to run.
- Rejected: passing the backend's generic message through (no recovery
  command); adding a `ci:read` scope now (backend, dashboard and security
  review — first follow-up after this ships).
- Implementation: in `src/celesto/cli/ci.py`, a 403 whose `error_code` is
  `api_key_endpoint_not_allowed` becomes: "This API key can't read CI jobs. Run
  'celesto auth login' with your dashboard's default API key." Same text in
  human output and in the JSON `error` payload.
- Tests: CLI e2e test with a named key gets the message and a non-zero exit.
- Acceptance: A-05 (to be drafted).

### D-04: `jobs list` reads `/jobs/page`; the backend gains `failed` and `passed` status filters

- Why: "which of my jobs failed?" is the main question; today failures hide
  inside `completed` (`backend/.../github_actions_status.py:25`).
- Rejected: only the existing tabs (cannot list failures); filtering in the
  CLI (slow, uneven pages).
- Implementation:
  - Backend: `CIJobTab` gains `"failed"` and `"passed"`. Both are finished
    jobs (`native_status == "completed"`). `passed` = result `success` or
    `neutral`; `failed` = any other result except `skipped`, `cancelled`,
    `stale`, `completed` — the same split as `_bucket`
    (`github_actions_status.py:45-57`), expressed once and shared by `_bucket`
    and the SQL filter in `crud/github_actions_ci.py:807` so they cannot drift.
    Counts include the two new tabs.
  - CLI: `celesto ci jobs list [--repo OWNER/REPO] [--workflow NAME] [--status in-progress|needs-action|completed|failed|passed] [--search TEXT] [--limit N]`. `--limit` default 20, max 100, read as
    one page of that size.
- Tests: backend API test seeding passed, failed, cancelled, skipped and
  running jobs, asserting each tab's rows and counts; CLI e2e test for flag
  mapping.
- Acceptance: A-01 (to be drafted).

### D-05: `logs <job-id>` prints every step in order; `--step N` prints one

- Why: one command answers "what happened in this job"; agents can `grep` the
  output. No backend change.
- Rejected: failed steps only by default (a passed job prints nothing); a new
  whole-log backend route (more backend work, rethinks the 5,000-line cap).
- Implementation: `src/celesto/cli/ci.py` calls `/jobs/{id}/steps`, then
  `/jobs/{id}/steps/{n}/log` per step, printing `── Step <n>: <name> (<conclusion or status>) ──` before each step's lines. A step whose log is
  `truncated` gets a line saying only the last 5,000 lines are shown. `--json`
  returns `{"job_id", "steps": [{number, name, status, conclusion, lines, truncated}]}`. `--step N` with an unknown N exits non-zero with: "Job <id>
  has no step <N>. Run 'celesto ci logs <id>' to see all steps."
- Tests: CLI e2e test against a backend stub with a multi-step job (all
  steps, `--step`, unknown step, truncated step).
- Acceptance: A-02 (to be drafted).

### D-06: New backend route `GET /v1/integrations/github/actions/runners` returns the documented sizes; no price

- Why: one source of truth, so the CLI never shows stale specs. Price is left
  out because CI billing may not match the sandbox hourly rates.
- Rejected: a copy of the table in the CLI (goes stale).
- Implementation: route in `backend/src/celesto_api/v1/integrations/github_actions_ci.py`,
  same auth dependencies as `/jobs` (`activated_only`). Response:
  `{"runners": [{"label": "celesto-micro", "size": "micro", "vcpus": 1, "ram_mb": 2048, "disk_size_mb": 20480}, ...]}`, one entry per
  `CI_SIZE_LABELS` key (`github_actions_ci_sizes.py:6-13`) in that order,
  specs from `SANDBOX_SIZES_BY_ID`. Legacy labels are not listed.
  CLI: `celesto ci runners list` prints LABEL, VCPU, RAM, DISK.
- Tests: backend API test asserting the six labels and their specs match
  `SANDBOX_SIZES`; CLI e2e test for the table and `--json`.
- Acceptance: A-03 (to be drafted).

### D-07: Human output by default, `--json` for the standard envelope

- Why: every other `celesto` command works this way; agents already pass
  `--json`.
- Rejected: Blacksmith's JSON-by-default (makes `celesto ci` the odd one out).
- Implementation: every `celesto ci` command takes the existing `json_option`
  and emits through `emit_json` (`src/celesto/cli/output.py`) with command names
  `ci.jobs.list`, `ci.jobs.show`, `ci.logs`, `ci.runners.list`.
- Tests: covered by each command's e2e test (human and `--json`).
- Acceptance: covered by A-01..A-03.

### D-08 (superseded by D-13): Two PRs: backend first and deployed, then the CLI PR with a regenerated client

- Why: customers never get a CLI that calls routes production lacks.
- Rejected: releasing both together off the local stack (a CLI release ahead
  of the backend deploy breaks for customers).
- Implementation: PR 1 in `celesto.ai/backend` (D-04 filters, D-06 route).
  After it deploys, export the schema into `openapi/cloud.json`, regenerate
  `src/_celesto_cloud_api` with the pinned generator
  (`docs/python-cloud.md:302-308`), and commit both in PR 2 here.
- Tests: the regenerated client is exercised by the CLI e2e tests.
- Acceptance: A-04 (to be drafted) runs PR 2 against production after PR 1
  deploys.

### D-09: `logs` on an unfinished job prints what GitHub has, then a note; no follow mode

- Why: GitHub often serves no log until the job finishes
  (`backend/.../github_actions_logs.py:148`), so a follow mode would mostly wait.
- Rejected: `--follow` polling.
- Implementation: `logs` first reads `/jobs/{id}`; if the job is not finished,
  it prints the steps it gets and then, on stderr: "Job <id> is still running,
  so its log may be incomplete. Run 'celesto ci logs <id>' again when it
  finishes." Exit 0. With `--json`, the same text goes in `data.warnings`
  (the JSON envelope has no warnings field).
- Tests: CLI e2e test with a running job stub (human and `--json`).
- Acceptance: A-02 covers a finished job; running-job behaviour is covered by
  the test.

### D-10: Accept PR 1 on the local stack with seeded jobs; accept PR 2 read-only against production

- Why: filters and the runners route need no GitHub; `logs` can only be proven
  against real GitHub logs.
- Rejected: local stack only (never reads a real GitHub log).
- Implementation: seed script for A-01/A-03 inserts finished (success,
  failure, cancelled, skipped) and running jobs into the slot database. PR 2
  runs only GET commands in production.
- Tests: n/a.
- Acceptance: A-01..A-05.

### D-11: The jobs page counts finished, failed and passed jobs in one query

- Why: D-04 made every jobs-page load (polled every 5-10 s) run 3 COUNTs
  over the full filter set instead of 1 (review finding, ruled by the user
  2026-11-03).
- Rejected: keeping three COUNTs; counting only the active tab (the page
  shows every tab's count).
- Implementation: `GitHubActionsCRUD.completed_counts(filters)` in
  `backend/src/celesto_cloud_core/crud/github_actions_ci.py` returns
  `{"completed", "failed", "passed"}` from one `SELECT count(*), sum(CASE...), sum(CASE...)`; `page_jobs` uses it. The failed/passed conditions stay shared
  with `job_page`.
- Tests: a test counting finished-job COUNT statements per page load (one);
  the existing count tests keep the numbers right.
- Acceptance: A-01.

### D-12: The CI jobs-tab and runners tests run in GitHub CI on Postgres

- Why: CI runs a fixed list of files, so the new tests never ran there and
  never on Postgres (review finding, ruled by the user 2026-11-03).
- Rejected: leaving them local-only (`make verify-db`).
- Implementation: a step in the Postgres job of
  `backend/.github/workflows/tests.yml` runs
  `tests/e2e/test_ci_jobs_result_tabs.py tests/e2e/test_ci_runners_route.py -q --require-postgres`.
- Tests: the step itself; run locally against Postgres before pushing.
- Acceptance: the PR's CI run shows the step passing.

### D-13: Build the CLI PR now against the backend PR's schema; it opens as a draft and merges only after backend #1069 deploys

- Why: the user asked for the CLI PR alongside the backend PR (2026-11-03).
  D-08's reason still holds: no CLI release may call routes production lacks.
- Rejected: waiting for the deploy before writing the CLI (D-08).
- Implementation: export `/openapi.json` from the PR 1 branch's running
  backend (slot 14, :9900) into `openapi/cloud.json`, regenerate
  `src/_celesto_cloud_api`, build slices 3-9. Open PR 2 as a draft that names
  CelestoAI/backend#1069. Before merging, re-export the schema from the
  deployed backend and confirm the generated client has no diff.
- Tests: CLI tests as in the slice plan.
- Acceptance: A-02, A-04, A-05 run against production after #1069 deploys.

### D-14: Every `celesto ci` error says what happened and the exact recovery, and each has a test

- Why: review found two misleading messages (a GitHub 404 read as "job not
  found", a GitHub outage blamed on the login) and several untested ones
  (ruled by the user 2026-11-04).
- Rejected: one generic HTTP message for everything.
- Implementation: in `src/celesto/cli/ci.py`, same text in human output and
  the JSON `error`:
  - not logged in or unreadable login (`ValueError` opening the connection; a
    stored login with non-text fields is checked up front and raises it), `not_logged_in`: "Your Celesto login is missing or invalid.
    Run 'celesto auth login'."
  - 401, `unauthorized`: "Your Celesto API key was refused. Run 'celesto auth
    login'."
  - 403 named key: D-03.
  - 404 on job details, `ci_job_not_found`: "CI job <id> was not found. Run
    'celesto ci jobs list' to see your jobs."
  - 404 on steps or a step log, `ci_log_unavailable`: "GitHub no longer has the
    log for job <id>. Open \<github_job_url> to check it."
  - 502, `github_unavailable`: "GitHub is unavailable right now. Retry in a
    minute."
  - transport failure, `cloud_transport_error`: "Could not reach Celesto
    (<error type>). Check your connection and retry." For `ci status`: "...
    Check your connection, then run '<the same command>' again."
  - unreadable body, `cloud_invalid_response`: "Celesto returned an invalid
    response. Retry, or run 'celesto update' if it keeps happening."
  - any other status, `http_<status>`: "Celesto CI returned HTTP <status>.
    Retry, then check 'celesto auth status'."
  - `--search` over 200 characters, `--repo`/`--workflow` over 255: click
    usage error (exit 2) naming the flag and its limit, before any request.
- Tests: one CLI test per message through the HTTP stub (or a closed port for
  the transport failure).
- Acceptance: A-04 covers the happy path; errors are covered by tests.

### D-15: `celesto ci` records no local-usage telemetry

- Why: telemetry features count local computer use; CI commands are cloud
  reads, like `auth` (ruled by the user 2026-11-04).
- Rejected: counting them as `setup`.
- Implementation: `ci` joins the nouns that return early in `_before_command`
  (`src/celesto/cli/commands/app.py`); the update notice still shows.
- Tests: n/a (no behaviour visible to the user).
- Acceptance: n/a.

### D-16: When `jobs list` hits `--limit 100` and more jobs exist, the hint suggests narrowing

- Why: suggesting `--limit 100` when already at 100 is a dead end (ruled by
  the user 2026-11-04).
- Implementation: below 100: "Showing <n> of <total> jobs. Run 'celesto ci
  jobs list --limit 100' to see more." At 100: "Showing 100 of <total> jobs.
  Narrow the list with --status, --repo or --search."
- Tests: CLI test for both hints.
- Acceptance: n/a.

### D-17: A backend 502 for lost GitHub App access gets its own message

- Why: the backend sends 502 both when GitHub is down and when Celesto's
  GitHub App lost access; "Retry in a minute" never fixes the second (review
  finding, ruled by the user 2026-11-04).
- Rejected: one 502 message (D-14 as first written).
- Implementation: in `_api_error` (`src/celesto/cli/ci.py`), a 502 whose
  `detail` is exactly "GitHub access is unavailable. Check the App
  installation." (`backend/.../github_actions_logs.py:174`) becomes
  `github_access_denied`: "Celesto's GitHub App can't read this repository.
  Check its installation in your GitHub organization's settings." Every other
  502 keeps D-14's `github_unavailable`. Only that exact text is matched;
  other server text is never printed.
- Tests: CLI test for both 502 bodies.
- Acceptance: n/a.

### D-18: Only the backend's own GitHub-outage 502 says GitHub is down; other 502s get the generic message

- Why: a 502 can come from a Celesto gateway while GitHub is fine; D-14's
  "GitHub is unavailable" would then mislead (CodeRabbit review on #702,
  2026-11-04, under the user's Auto-fix authorization).
- Supersedes: D-14's 502 line.
- Implementation: `_api_error` returns `github_unavailable` only for a 502
  whose `detail` is exactly "GitHub is unavailable. Try again."
  (`backend/.../github_actions_logs.py:175,178`); D-17's access text keeps
  `github_access_denied`; any other 502 is `http_502`.
- Tests: CLI tests for all three 502 bodies.
- Acceptance: n/a.

### D-19: Recovery commands match how the user ran the command

- Why: Greptile review on #702 (2026-11-04, under the user's Auto-fix
  authorization) found three recoveries that don't work as written.
- Amends: D-03, D-14 (401) and D-16.
- Implementation:
  - When `CELESTO_API_KEY` is set, it wins over the stored login, so `celesto auth login` alone can't fix a refused key. The named-key refusal becomes:
    "This API key can't read CI jobs. Set CELESTO_API_KEY to your dashboard's
    default API key, or unset it and run 'celesto auth login'." The 401
    becomes: "Your Celesto API key was refused. Set CELESTO_API_KEY to a valid
    key, or unset it and run 'celesto auth login'." Without the variable, the
    D-03 and D-14 texts stay.
  - The "see more" hint repeats the user's own filters:
    "Run 'celesto ci jobs list --status failed --repo acme/api --limit 100'
    to see more." Values are shell-quoted.
  - Usage errors (`celesto ci jobs list --limit 101 --json`) name the command
    (`ci.jobs.list`, `ci.runners.list`, `ci.logs`) and recommend its own help
    (`celesto ci jobs list --help`), in `_command_name_from_argv` and
    `_recovery_from_argv` (`src/celesto/cli/main.py`).
  - The live check tries up to five failed jobs for one whose log GitHub
    still keeps, and skips when none does.
- Tests: CLI tests for each message with and without `CELESTO_API_KEY`, for
  the hint with filters, and for usage errors through `main`.
- Acceptance: the live check re-run against production.

### D-20: `celesto ci status` says whether CI passed for one exact commit

- Why: Celesto's MCP connector could not read CI jobs, and the PR tools showed
  checks for the pre-merge commit, so a release check could not answer "did CI
  pass for the commit we ship?" (user request, 2026-12-21). D-01's non-goals
  still hold: this is no new job list.
- Rejected: reading the PR's checks (they describe the head or GitHub's test
  merge commit, not the release commit); `ci jobs list` filtered by SHA (Celesto
  only knows jobs that ran on Celesto, not the branch's required checks).
- Implementation: backend route `GET /v1/integrations/github/actions/commit-status`
  and hosted MCP tool `ci_commit_status` (CelestoAI/backend#1835) share one service
  (`backend/src/celesto_cloud_core/services/github_commit_ci_status.py`).
  The CLI command is `celesto ci status --repo OWNER/REPO --sha SHA`
  (`src/celesto/cli/ci.py`, `run_status`), human by default, `--json` for the
  backend's answer in `data`.
- Tests: `tests/cli/test_ci.py` (`test_status_*`); backend
  `tests/e2e/test_ci_commit_status.py`.
- Acceptance: A-06, A-07.

### D-21: Only a full SHA, and an answer about exactly that SHA, can pass

- Why: GitHub's check-runs endpoint also accepts branch names and short SHAs,
  which can move or become ambiguous between the check and the release.
- Implementation: `--sha` must be 40 hex characters (lowercased); branch names
  and short SHAs are usage errors that make no request. The CLI rejects an
  answer whose `sha` differs from `--sha` as an invalid response. The backend
  ignores check runs GitHub lists for another commit and never falls back to a
  PR head, test merge commit or branch.
- Tests: usage-error and other-commit CLI tests; backend pre/post-merge test.

### D-22: Six verdicts; exit 0 only for `passed`

- Why: "no checks" or "checks unreadable" must not read as success.
- Implementation: `passed`, `failed`, `pending`, `no_run`, `permission_denied`,
  `indeterminate`. GitHub's rules apply: success, neutral and skipped pass
  (with warnings); an Actions check (app id 15368) counts only from its
  workflow's latest run (highest run number) and from events GitHub accepts
  for required checks; within one workflow run the latest run attempt counts
  (read from the Actions job of that workflow run) when it reran every job of
  that name, and two jobs with one name, runs Celesto can't order, the
  same check in separate workflow runs that disagree, or a finished workflow
  run whose latest attempt's job list (carried-over jobs included) the check
  runs don't all match yet, or whose other check runs aren't shown to be
  earlier attempts' jobs of the same name and result (or no jobs at all), or
  whose latest attempt doesn't show a later job for every earlier job of a
  name, are unknown, as is any required
  check it may hold (any name when its list can't be read or trusted, or the
  workflow runs are unavailable or keep changing; when GitHub refuses to list
  them, a check GitHub Actions may report that didn't fail is
  `permission_denied`, needing `actions:read`); a check run from a newer attempt, a
  workflow run that is running a rerun, or a running or newer run that hasn't
  reported a check yet, is pending; an app-specific rule counts
  only that app's runs, but a failing same-name status makes it unknown; an
  any-source rule needs every check run and status of that name to pass. No
  required checks, a check that never reported while nothing runs, or
  incomplete evidence (including a failure a run Celesto didn't read may have
  replaced) is `indeterminate`. JSON sets `error.code` to
  `ci_<verdict>` for every non-passing answer; `pending` adds the command to
  ask again about the same commit and rules. A closed reader never turns a
  non-passing answer into exit 0. The CLI accepts an answer only when it
  echoes the request made, for the requested repository, source, commit and
  `--branch` rules (and, for `--pr`,
  that pull request's own full head or merge commit, merged for `merged`,
  with its base branch's rules unless `--branch` was given), and a `passed`
  answer only when the rules were read for a named branch, chosen for the
  reason the request implies (`requested` with `--branch`, else the pull
  request's base or the default branch), and every required check it lists
  passed in every result, each backed by its own evidence (a completed check
  run with a passing conclusion, or a commit status in state success; only
  check runs naming that app's id for a check required from one app), and
  every required check is
  named, gives its app id (null for any app), the answer's `incomplete` list
  is empty and its `permission` null, and each required check run names its
  app (id or name) and not two (GitHub Actions' id 15368 with another name,
  or another id with `github-actions`), every app name is a GitHub app slug,
  a check run's results name its listed check's app, and one check's runs
  name one app; exactly the checks a required check counts (name, and app when
  pinned) are marked required in `checks`, listed first, and passed by their
  own evidence, as must any status or app-less check run carrying a pinned
  check's name, and no check run naming two apps that may be the pinned one
  (its id, or GitHub Actions on either side) carries it; each required check gives exactly the
  results it counts of all the answer shows, once each (every check run of
  its name, and app when pinned, that any required or listed check shows, and
  for an any-app rule the same statuses as every rule of its name ignoring
  case, including every status listed with that name, exactly those when none
  were left out); each check marked required is one the required checks'
  results came from (a check run with its newest result's link, status and
  conclusion, the highest run ID, having run at least as often as they say,
  and exactly as often with the same earlier results when it has one
  result), each check lists one earlier result per run before its newest,
  holding its other results' earlier results and how each ended, each
  result's run belongs to one check only (listed or not), two required
  checks counting one check give it the same runs, a result ran once more
  than its earlier results and a status once, no check run is listed twice,
  no name is longer than 255 characters, and every result's check is listed
  unless checks were left out, which only a full list of 100 may do, all
  marked required when a required check is left out; the counts in all, by
  outcome and by kind match the checks listed (no lower when some were left
  out), with at least one passing, a run for each check left out that isn't
  a status (no more statuses than checks left out), and room among them for
  the required checks not listed, all passing (each status given and not
  listed is one, even when several share a link), with the required check runs
  not listed among the checks left out that aren't statuses, and enough runs
  left out for every attempt of those plus one for each other check left out
  that isn't a status; a status link is https with a
  port of at most 65535, no query but a numeric `buildId`, and no possible
  credential in its path (also percent-decoded; a parameter name, a word
  naming one split at marks and capitals, a token-shaped value, a nested
  link's user info such as `//robot@` or `robot:hunter2@`, or a backslash),
  as the backend shows it,
  and a check run always has its link; each check's rule source is one of the rules
  read; the links are this repository's and commit's own GitHub pages; a
  `--sha` answer names no pull request; and all its text is Unicode.
  `indeterminate`, like `pending`,
  prints the command to ask again, as do `github_timeout`, the backend's
  own GitHub-outage 502 (`github_unavailable`), its 503s
  (`github_rate_limited`, `github_quota_reserved`, and
  `github_requests_uncounted` when it couldn't count its GitHub requests), and
  a transport failure (`cloud_transport_error`); a terminal prints such an
  error's command on a line of its own below it, unwrapped, and JSON keeps it
  in the message. `--branch` takes only names
  the backend takes (Git's, at most 255 bytes), and any answer naming another
  (as its rules' branch or its pull request's base) is invalid, since the
  command to ask again couldn't use it; that command
  quotes the branch exactly, in JSON as it is and on a terminal in ANSI-C
  quoting when it has a control character (`$'a\xc2\x85b'`). Pull
  request numbers must be JSON integers: `true` is not pull request 1. Each
  result of a check is printed with its own outcome and link.
- Tests: one CLI test per non-passing verdict; backend rule tests.

### D-23: `--pr` resolves to a named commit and needs a permission Celesto CI lacks

- Why: a PR is a convenient handle, but its head and its merge commit are
  different commits with different checks.
- Implementation: `--pr N --target head|merged`; `merged` refuses an unmerged
  PR with a recovery for `--target head`; GitHub's test merge commit is never
  used. If the head moves during the read the answer stays about the commit read
  and warns. Reading a PR needs Pull requests: read (or Contents: read), which
  the Celesto CI App does not request, so on private repositories `--pr`
  answers `permission_denied` naming `pull_requests:read`, with the `--sha`
  command as recovery. Granting it is an operator decision outside this change.
- Tests: PR target CLI test; backend PR head/merged/moving-head tests.

### D-24: The CLI's API snapshot adds only the commit-status path

- Why: re-exporting the backend's full schema would pull 53 unrelated new
  paths into the generated client.
- Implementation: `openapi/cloud.json` keeps the D-13 export and adds the one
  path, copied from the backend branch's `app.openapi()`;
  `openapi/SOURCE.md` records it. As in D-13, the CLI PR names the backend PR
  and merges only after that backend deploys; it opens ready for review so
  review bots run. A CLI released early answers `ci_status_unavailable` for
  the missing route rather than a wrong verdict.

## Open questions

(none)

## Slice plan

Test seam for PR 2: `CliRunner` invoking `build_cli()`, going through the real
generated client to a local HTTP stub that serves backend-shaped JSON (the
style of `tests/cli/test_computer_providers.py`, but stubbing HTTP, not
handlers). The live check is `tests/test_ci_live.py`, skipped unless
`CELESTO_CI_LIVE=1`, which writes its output to `artifacts/ci-cli-live/`.

PR 1, backend (`celesto.ai/backend`):

1. `/jobs/page?tab=failed|passed` returns the right rows and counts — seam:
   backend API test over seeded jobs — D-04
1. `GET /integrations/github/actions/runners` returns the six labels and specs —
   seam: backend API test — D-06

PR 2, CLI (this repo, after PR 1 deploys):
3\. Tracer: regenerated client plus `celesto ci runners list` (human and
`--json`), `ci` group registered, CLAUDE.md CLI list updated — seam:
CliRunner + HTTP stub — D-02, D-06, D-07, D-08
4\. `celesto ci jobs list` with all filters and `--limit` paging — seam:
CliRunner + HTTP stub asserting query parameters — D-04, D-07
5\. `celesto ci jobs show <id>`, including the not-found message — seam:
CliRunner + HTTP stub — D-02, D-07
6\. `celesto ci logs <id>` (all steps, `--step`, unknown step, truncated) —
seam: CliRunner + HTTP stub — D-05, D-07
7\. Running-job note — seam: CliRunner + HTTP stub — D-09
8\. Named-key refusal message — seam: CliRunner + HTTP stub returning the
backend's 403 body — D-03
9\. Live check `tests/test_ci_live.py` — D-10

## Acceptance plan

### A-01 (D-04): Failed and passed filters on the running backend

- Steps: on the backend worktree's local stack, seed one job per result, then
  `GET /v1/integrations/github/actions/jobs/page?tab=failed` and `tab=passed`
  with a default key.
- Expect: `failed` lists only the failure job, `passed` only success and
  neutral; counts match; cancelled, skipped and running jobs appear in neither.
- Result: not run — the local stack was stopped before seeding; the D-04 tabs are covered by `tests/e2e/test_ci_jobs_result_tabs.py` on Postgres in CI

### A-02 (D-05, D-09): Logs of a real failed job in production

- Steps: `celesto ci jobs list --status failed --limit 5 --json`, then
  `celesto ci logs <first id>` and `celesto ci logs <first id> --step <failed step>`.
- Expect: every step printed in order with headers; the failed step's lines
  match GitHub's log for that step; exit 0.
- Result: pass (2026-11-04, production): `celesto ci logs 126161118913` printed 16 steps, 1,666 lines, failed step 11; `tests/test_ci_live.py` with `CELESTO_CI_LIVE=1`, evidence `artifacts/ci-cli-live/logs.json` (local, gitignored)

### A-03 (D-06): Runner sizes from the running backend

- Steps: local stack `GET .../actions/runners`; after deploy,
  `celesto ci runners list` in production.
- Expect: six labels, specs equal to `sandbox_sizes.py:22-29`, no price.
- Result: pass for the CLI half (2026-11-04, production): `celesto ci runners list` showed the six labels with specs matching `sandbox_sizes.py`, no price; evidence `artifacts/ci-cli-live/runners-list.json`. Local-stack half not run

### A-04 (D-02, D-04, D-07, D-08): Released CLI against deployed backend

- Steps: in production, `celesto ci jobs list`, `--status failed`,
  `--repo <a Celesto repo>`, `celesto ci jobs show <id>`, each with and without
  `--json`.
- Expect: readable tables; valid JSON envelopes; filters narrow the rows.
- Result: pass (2026-11-04, production): `jobs list --status failed --limit 5` returned 5 of 1,028 jobs, all `failure`; `jobs show` returned the same job; tables and `--json` envelopes checked; evidence `artifacts/ci-cli-live/jobs-*.json`

### A-05 (D-03): Named key gets the recovery message

- Steps: user logs in with a named key (computers-only), runs
  `celesto ci jobs list` and `--json`; then logs back in with the default key.
- Expect: "This API key can't read CI jobs. Run 'celesto auth login' with your
  dashboard's default API key." in both outputs; non-zero exit.
- Result: pending

### A-06 (D-20, D-21, D-22): `celesto ci status` against the backend branch

- Steps: run the backend branch's API on a local Postgres with GitHub replaced
  by a local fake; run the installed `celesto ci status` and an MCP client's
  `ci_commit_status` for a merge commit that passed and its PR head that failed.
- Expect: opposite verdicts for the two SHAs, exit 0 only for the passing one,
  the same answer from REST and MCP, and no request for any other commit.
- Result: pending

### A-07 (D-20): Released CLI against the deployed backend

- Steps: after the backend deploys, `celesto ci status --repo CelestoAI/celesto --sha <a main commit>` with and without `--json`.
- Expect: the required checks of `main`'s ruleset with links; exit 0 only when
  they passed.
- Result: pending
