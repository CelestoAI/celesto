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

## Run T3 Code in the cloud

| Command | Use it to |
| --- | --- |
| `celesto t3 hub --env NAME` | Set up a hub that gives every T3 Code chat its own cloud computer, and print a pairing link. |
| `celesto t3 hub COMPUTER` | Update a hub and print a link for another device. Your chats and settings stay. |

`--env NAME` copies a variable, such as `ANTHROPIC_API_KEY`, from your terminal to every chat, and can be repeated. `--size` sets the size of new chat computers. `--idle-minutes` (default 10) and `--max-running` (default 5) limit what you pay for.

See [T3 Code in the cloud](../guides/t3-code.md) for setup, costs, access, and current limits.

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

## Read the Celesto Bazel cache from your laptop

Builds on your laptop can reuse what Celesto CI already built. Log in, then set up the workspace once:

```bash
celesto auth login
celesto bazel setup --write
```

Build as usual. Bazel reads the cache through a small proxy that `celesto` runs on your laptop at `127.0.0.1`. Bazel only reads the cache, and it never sees your API key.

`setup --write` saves six lines to `user.bazelrc` in your Bazel workspace:

- the proxy's address for the repository named by your git remote, such as `--remote_cache=http://127.0.0.1:20501/CelestoAI/celesto`
- the credential helper, `celesto-bazel-credential-helper`, which is installed with `celesto`, and a longer timeout for it
- `--remote_upload_local_results=false`, because laptops only read the cache
- `--remote_local_fallback`, so Bazel builds locally whenever the cache cannot help
- `--remote_download_toplevel`, so Bazel downloads only the outputs you asked for

Run `celesto bazel setup` without `--write` to print the lines instead. If your `.bazelrc` does not already read `user.bazelrc`, add `try-import %workspace%/user.bazelrc` to it.

### How the proxy works

When Bazel starts a build, it runs the credential helper. The helper starts the proxy if it is not running, and gives Bazel a credential tied to your current login. The helper derives it from a private secret in `~/.celesto/bazel/secret`. The proxy rejects credentials from a different login.

For each object Bazel asks for, the proxy uses the API key from `celesto auth login` (or `CELESTO_API_KEY`) to get a short-lived, read-only cache token, asks Celesto where the object is, and streams it from storage. Large objects are downloaded in parallel pieces. The key needs the dashboard's default permissions or `ci:read`; a key limited to computers is refused. The proxy reads your saved login on every request, so a new `celesto auth login` or a logout applies at once. If a build sets a different `CELESTO_API_KEY`, the helper restarts the proxy with that key. Helper answers expire immediately so Bazel checks again on the next build. If Bazel still has an answer cached from an older helper, run `bazel shutdown` before building with the new login.

The cache never stops a build. When you are not logged in, Celesto cannot be reached, or an object is missing, Bazel builds that step on your laptop.

Bazel prints this warning on every build, because the proxy listens on plain HTTP:

```text
WARNING: Credentials are transmitted in plaintext to http://127.0.0.1:20501/...
```

The connection never leaves your laptop, and the credential it carries only reads the cache through your own login.

### Manage the proxy

| Command | What it does |
| --- | --- |
| `celesto bazel status` | Show whether the proxy is running, its port and its log file. |
| `celesto bazel start` | Start the proxy now, in the background. Bazel's credential helper does this for you. |
| `celesto bazel stop` | Stop the proxy. The next build starts it again. |
| `celesto bazel serve` | Run the proxy in this terminal, logging to it, until you press Ctrl+C. |

The proxy stops after 30 minutes without requests and writes its log to `~/.celesto/bazel/serve.log`. It listens on a port fixed for your user account. If another program has that port, choose another with `celesto bazel setup --port PORT --write`, and pass the same `--port` to the other commands.

To start the proxy before Bazel itself starts, add a `tools/bazel` wrapper to the workspace. Bazel runs this wrapper in place of itself:

```bash
mkdir -p tools
celesto bazel setup --print-tools-bazel > tools/bazel
chmod +x tools/bazel
```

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
