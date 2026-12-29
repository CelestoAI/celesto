# Python cloud computers

Run commands on a Celesto Cloud computer using the same Python interface as local execution. Your machine does not need virtualization software when you use the cloud.

Install Celesto from this checkout and set `CELESTO_API_KEY` in your environment.
These examples use the local-first SDK; earlier published versions may not expose
`CloudComputer` yet.

```bash
pip install .
```

```python
from celesto import CloudComputer as Computer

with Computer(size_id="micro") as comp:
    result = comp.run("echo hello")
    print(result.stdout)
```

The constructor validates configuration without contacting the server. Entering the block creates a computer and waits for it to run. Each command returns `stdout`, `stderr`, and `exit_code`; nonzero command exit codes do not raise an exception. Cloud commands support up to 10,000 characters and a timeout of 1–300 seconds.

The free trial allows 10 retained cloud sandboxes per workspace, including stopped
and failed sandboxes. To create another when all 10 slots are occupied, delete a
sandbox in the cloud dashboard or add prepaid credit. To reuse it, reconnect with `Computer.get(computer_id)` instead
of creating a new `Computer()`. Stopping a sandbox does not free the trial slot.
When this limit is reached, `CloudAPIError` explains the restriction and recovery
options alongside HTTP 429. Paid workspaces can run 50 machines by default, shared
across CI and sandboxes. The error reports the workspace limit when available.

## Choose a cloud size

Pass `size_id="micro"` for a small cloud computer, or choose another named size
allowed by your credits. The free trial covers machines up to Memory
(`memory`, 2 vCPUs, 8 GB RAM). Larger sizes require eligible workspace
credit. Omit the size to let the backend choose your account's default.
CPU, RAM, and disk overrides are not supported by the current cloud API.
For exact CPU, RAM, and disk values, check the current size catalog
(`GET /v1/billing/sizes`) rather than relying on a display name such as Large.

```console
celesto computer create --cloud --size micro
celesto computer create --cloud --size micro --template scratch --no-internet
```

The Python equivalent is `Computer(size_id="micro", network_policy={"mode": "off"})`.
Cloud creation also accepts `image`, `template_id`, and `template_version`.
Scratch has a shell and basic network tools. Choose `template_id="coding-agent"`
when your workflow needs Python or Node.js.

## Stream command output

`run_stream()` returns the same event types for cloud and local computers. Local
computers deliver output as it arrives. Cloud computers currently deliver the
events after the command finishes because the cloud API returns a completed
command response. Cloud stdout is yielded before stderr, so their original
interleaving is unavailable. Use `terminal()` when you need live output from a
cloud shell. The cloud API does not expose `POST /v1/computers/{id}/exec/stream`;
use `POST /v1/computers/{id}/exec` if you only need the final result.

```python
from celesto import CloudComputer as Computer
from celesto import CommandExitEvent, CommandOutputEvent

with Computer(size_id="micro") as comp:
    for event in comp.run_stream("uname -a"):
        if isinstance(event, CommandOutputEvent):
            print(event.data, end="")
        elif isinstance(event, CommandExitEvent):
            print(f"exit code: {event.exit_code}")
```

The iterator begins with a `CommandStartedEvent`, yields `CommandOutputEvent`
objects whose `type` is `"stdout"` or `"stderr"`, and ends with one
`CommandExitEvent`. On cloud computers, the first event arrives after execution
finishes. On local computers, close the iterator if you stop early to close its
connection. Do not assume an interrupted iterator stopped the command.

## Open an interactive terminal

Use `terminal()` when a person needs an interactive shell rather than a single
command. `attach()` connects the current process's terminal and blocks until the
shell exits or you detach.

```python
from celesto import CloudComputer as Computer

with Computer() as comp:
    terminal = comp.terminal()
    terminal.attach()
```

Press Ctrl+\] to detach without ending the cloud shell. A cloud terminal has a
durable ID that can be used to request fresh short-lived connection credentials:

```python
terminal_id = terminal.terminal_id
assert terminal_id is not None
comp.terminal(terminal_id=terminal_id).attach()
```

Reattachment works only while the computer and terminal session still exist.
The connection token is intentionally private and does not appear in
`TerminalConnection` representations. Terminal connection creation and
WebSocket attachment are never retried automatically; this avoids duplicating a
session or replaying terminal input after an ambiguous network failure.

`LocalComputer().terminal()` (imported from `celesto`) has the same `attach()` API but no durable
terminal ID because the current local transport does not support reattachment.

The block deletes the computer on exit, even if your code raises. Cleanup waits until the API reports deletion or no longer finds the computer. A cleanup error remains visible and you can retry `comp.delete()`. If both your code and cleanup fail, Python reports both in an exception group.

## Keep and reconnect

```python
comp = Computer(lifetime="persistent")
comp.run("echo hello")
computer_id = comp.id
reconnected = Computer.get(computer_id)
reconnected.run("echo again")
reconnected.stop()
reconnected.resume()
reconnected.delete()
```

Persistent and reconnected handles cannot enter a `with` block. Reconnecting never creates or starts a replacement computer. Outside a block, both lifetimes require explicit deletion. Neither lifetime adds server-side expiry or guarantees cleanup after a process crash or network loss. Cloud service policies still apply.

Persistence here means retaining the computer resource; it does not enable an
external disk. Pool computers do not support `external_volume_enabled=True`.

`stop()` waits until the cloud computer is stopped. `resume()` starts that same
computer and waits until it is running. Both work on a reconnected handle and
preserve the computer ID and its ephemeral disk on the cloud server where it runs.
Do not rely on running processes surviving a stop and resume, even if one did
before. After resuming, restart any missing services and check that they respond
before sending traffic to them.

Deleting a computer while it is still `creating` can return HTTP 409. If it does,
poll that computer's status until it leaves `creating`, then retry deletion using
the same computer ID. If creation does not finish before your deadline, keep the
ID so you can check and clean up that computer later.

## Connect to the browser or screen

Control the browser with an automation tool, or watch the computer's screen while
an agent works. These connections use the same computer as `run()`.

Browser and display connections are available in Celesto 0.1.3.

```python
from celesto import CloudComputer as Computer

with Computer(template_id="browser-agent") as comp:
    browser = comp.browser()
    display = comp.display()  # read_only; use mode="read_write" to control it
```

`browser.url` is a CDP WebSocket address. CDP is Chromium's browser-control
interface; pass the address to Playwright's `chromium.connect_over_cdp()` to open
pages, click, type, and inspect content. Playwright is an optional application
dependency, not installed by Celesto.

`display.url` is a VNC-over-WebSocket address for a viewer such as noVNC. It shows
the whole desktop. It is not an HTML page you can open directly in a browser.
Read-only connections reject mouse, keyboard, and clipboard input at the display
service; read-write connections allow control. Cloud watching requires READ
permission; browser automation and display control require WRITE permission.

Both objects expose `url` and `expires_at`; display also exposes `mode`. Cloud
expiry is a timezone-aware timestamp for the attachment credential. Request
`comp.browser()` or `comp.display()` again to refresh it. A failed attachment does
not imply the computer was deleted, and Celesto does not replay browser actions.
Treat connection URLs as secrets: they are hidden from object representations,
but printing `.url` explicitly still reveals credentials.

The same methods work with
`LocalComputer(template_id="browser-agent")` (imported from `celesto`), which uses the local desktop
image. Local connections use loopback addresses and `expires_at=None`: they have
no timed credentials and require the computer and forwarding process to remain
available. Callers must run on the same machine. The SDK probes the installed
graphical tools, so existing desktop images can work without an image upgrade.
Default command-only local computers and cloud `scratch` templates do not gain a
browser automatically. Unsupported templates and network configurations fail
explicitly. Repeated connection calls preserve healthy browser sessions.

## Publish an application

Give an HTTP application inside your cloud computer a public URL. Start the
application first, listening on `0.0.0.0` and a port from `1024` to `65535`.
For example, this serves a small demo page from its own directory:

```python
from celesto import CelestoError
from celesto import CloudComputer as Computer

with Computer(size_id="micro", template_id="coding-agent") as comp:
    comp.run("mkdir -p /tmp/demo && printf 'Hello from Celesto' > /tmp/demo/index.html")
    comp.run(
        "nohup python3 -m http.server 8000 --bind 0.0.0.0 --directory /tmp/demo "
        ">/tmp/demo.log 2>&1 </dev/null &"
    )
    try:
        health = comp.run(
            "curl -fsS --max-time 2 --retry 5 --retry-connrefused "
            "--retry-delay 1 --retry-max-time 10 http://127.0.0.1:8000/",
            timeout=20,
        )
        if health.exit_code != 0:
            raise RuntimeError(health.stderr.strip() or f"curl exited with code {health.exit_code}")
    except (CelestoError, RuntimeError) as error:
        try:
            log = comp.run("tail -c 2048 /tmp/demo.log", timeout=5).stdout.strip()
        except CelestoError:
            log = ""
        raise RuntimeError(f"Preview did not start:\n{log or error}") from error

    route = comp.publish_port(8000)
    print(route.url)
    print(comp.published_ports())
    input("Press Enter to remove the public route and delete the computer. ")
    removed = comp.unpublish_port(8000)
    print(removed.status)
```

Publishing makes the application accessible from the internet. Celesto does not
provide a header or cookie gate for published ports. Add authentication to the
application before publishing it if it needs access control. The route does not
start your application or guarantee it is ready to respond. These methods publish
HTTP applications, not arbitrary TCP or UDP services. Celesto system ports are
reserved and may be rejected by the service even within the allowed range.

Each result is a `PublishedPort`, importable from `celesto`, with `computer_id`,
`port`, `status`, and optional `id`, `url`, and `created_at` (the service's timestamp
string). Missing metadata is `None`. Results are immutable snapshots; call
`published_ports()` for current routes. URLs are omitted from `repr()` and printed
objects; access `.url` explicitly. Unpublishing removes the route without stopping
the application, and succeeds even when that port has no route.

All three methods are cloud-only. Local calls raise `CelestoError` before starting
a computer. Invalid port arguments raise `ValueError` before allocation. On a fresh
cloud handle, each valid method creates the computer if needed; use
`Computer.get(computer_id)` to manage an existing computer's routes. Publish and
unpublish requests are never automatically replayed: after an uncertain outcome,
inspect `published_ports()` or the cloud dashboard before retrying.

## Connection and creation options

Pass `api_key=` to override `CELESTO_API_KEY`, and `organization_id=` to select an organization. `base_url=` defaults to `https://api.celesto.ai` and must be the server origin without `/v1`. HTTPS is required except for localhost development servers. Credentials go only to that explicitly selected origin; redirects are not followed.

Named API keys work with the Python SDK. For a complete `with Computer()`
session, enable all three permissions in the dashboard: **See your computers**,
**Create, start, stop computers and run commands**, and **Delete computers**.
The block creates a computer, checks its state, and deletes it on exit. A key
with fewer permissions can perform only the corresponding operations; stopping
a computer does not require delete permission.

If you use `celesto auth login`, its saved key is used only when neither
`api_key=` nor `CELESTO_API_KEY` supplies a key. Updating the saved login does
not replace a key supplied by your script or environment. Named keys stay
restricted to their organization and their owner's organization role.

Use a named size for cloud creation. The Python SDK still accepts `vcpus`,
`ram_mb`, and `disk_size_mb` as arguments, but the current cloud API can reject
these overrides. Local options such as `mounts` and `data_dir` are not cloud
options and are rejected. `startup_timeout` and `cleanup_timeout` default to
120 seconds. The startup deadline limits how long the SDK waits between
attempts and when it can start a create request or readiness poll. An
in-flight request can finish after that deadline. For example, if the server
keeps sending data before each read times out, the synchronous create request
can take longer than `startup_timeout`.

When no host has room for the requested size (HTTP 503 with
`capacity_unavailable`), the SDK can start retries for up to 30 seconds from
the first request or until the startup deadline, whichever comes first.
Each attempt keeps the same workspace, request body and idempotency key.
The SDK waits longer between attempts with some randomness and respects
`Retry-After`. If another attempt would start too late, you get the last
`CloudAPIError` with its `request_id` when available. Other errors, including
lost responses, end the create attempt.

Use `CloudComputer(capacity_retry_timeout=0)` to disable retries or pass a
positive number of seconds to change the retry window. To cancel before a
request or during backoff, pass a `threading.Event` as `create_cancel_event`
and call its `set()` method. Cancellation raises `CloudOperationError` with
code `cloud_create_cancelled`. An in-flight synchronous request can still
complete, and a successful allocation proceeds to readiness polling.

HTTP failures raise `CloudAPIError` with `status_code` and a stable `code`.
Missing computers raise `VMNotFoundError`. Transport failures, unreadable
responses, and lifecycle timeouts raise `CloudOperationError`, a `CelestoError`
subclass. Existing `except CloudAPIError` and `except CelestoError` handlers
continue to work. These structured fields are available in Celesto 0.1.7.

Both cloud error classes expose `operation`, `computer_id`, `request_id`,
`idempotency_key`, `recovery_action`, and `side_effects`. References are `None`
when unavailable. `CloudAPIError` also exposes `required_scope`, `running_limit`,
and `validation_errors`, a tuple of safe field names and constraint codes.
Recognized public codes are preserved; other HTTP failures use `http_<status>`.
Submitted values, arbitrary server diagnostics, and connection credentials stay
private. The existing bounded HTTP 400 `details["detail"]` remains available
where the endpoint allows it.

`recovery_action` is `fix_and_retry`, `inspect`, or `ask_human`. It describes the
next step; it does not authorize automatic retries. `side_effects="unknown"`
means an operation may already have happened. A lost creation response includes
its `idempotency_key` as a support reference; the public constructor does not
accept that key for replay. Inspect your computers before creating another.
For an uncertain command, establish its intended result before rerunning it.
For stop/resume timeouts, inspect the computer's state before retrying that same
operation. Deletion is a separate choice that removes the computer.

```python
from celesto import CloudAPIError, CloudComputer, CloudOperationError

try:
    with CloudComputer() as comp:
        print(comp.run("echo hello").stdout)
except CloudAPIError as error:
    print(error.code, error.status_code, error.recovery_action)
    print(error)
except CloudOperationError as error:
    print(error.operation, error.computer_id, error.side_effects)
    print(error)
```

If your code and cleanup both fail, handle the resulting exception group so
both failures remain visible. The published [error-handling guide](https://celesto.ai/docs/cloud/errors)
shows a complete handler, safe recovery for each limit, and the structured fields.

### Create computers directly over HTTP

`POST /v1/computers` requires an `Idempotency-Key` header for pool computers.
Generate a unique key for each computer you intend to create. If you retry the
same create request, reuse its key and body. Send `{"size_id": "micro"}` to
select Micro, or `{}` to use the account default. The Python SDK sets the header
for you.

The create API does not support caller-supplied `name`, `labels`, or `size`
fields. Unknown fields may be silently ignored. Save the returned computer ID
with your job record and use that ID for cleanup rather than guessing which
computer belongs to your job.

## Run software in a cloud computer

- **Secrets and files:** Cloud `/exec` accepts command text, not stdin, and
  does not provide a file upload or download API. Server-side command logging
  and retention are not documented here. Do not embed secrets in command text
  or print them to output. Base64 does not protect secrets.
- **Background services:** Don't assume that a `systemd --user` manager is
  running. If an installer requires one, as `t3 service install` does, run the
  application in the foreground instead if it supports that mode.
- **GitHub downloads:** Unauthenticated `api.github.com` requests can hit
  GitHub's shared IP rate limit even from a fresh computer. If
  `X-RateLimit-Remaining` is `0`, wait until `X-RateLimit-Reset`, or use a
  pinned release asset URL if the installer supports it. A direct asset URL
  avoids the API call to list releases.

## Live smoke test

The live test creates one billable cloud computer, runs commands, reconnects to it,
publishes and fetches a test HTTP application, removes its route, and checks that
context exit deletes the computer. It is skipped by default. With
`CELESTO_API_KEY` already set, opt in explicitly:

```bash
CELESTO_LIVE_TEST=1 uv run --extra dev pytest tests/test_cloud_live.py -q -s
```

To also test real browser/display connections on that same billable computer:

```bash
CELESTO_LIVE_TEST=1 CELESTO_LIVE_CONNECTION_TEST=1 \
  uv run --extra dev --with playwright --with websockets pytest tests/test_cloud_live.py -q
```

No local Playwright browser download is needed: it connects to the remote Chromium.

The test retries cleanup on failure but cannot guarantee cleanup if the process
is killed or a create response is lost. Check the cloud dashboard in those cases.

The manually dispatched **Celesto cloud installed-wheel smoke** GitHub Actions
workflow builds the wheel, installs it in a clean environment, and runs the same
test. Add `CELESTO_API_KEY` as a repository secret before running the workflow.
Run it from the `main` branch. The workflow records the created computer ID and
makes a final cleanup attempt even when the test fails.

## Generated client

The private `_celesto_cloud_api` package contains generated requests and models. It ships
inside the same Python distribution as `celesto`; it is not a separate PyPI package or a
public SDK interface. The public `Computer` keeps these types out of its API and uses the
generated ordinary command, published-port, and terminal-session endpoints.
Cloud `run_stream()` turns the completed command response into events. Terminal
WebSocket I/O uses a small handwritten bounded adapter. Browser/display
connections use generated HTTP issuance calls and handwritten public result types.

The generator consumes the committed `openapi/cloud.json` snapshot. After updating that snapshot from the backend's exported document, regenerate with:

```bash
bash scripts/generate_cloud_client.sh
```

Review and commit the snapshot and generated diff together. The script pins `openapi-python-client==0.29.1` and replaces only `src/_celesto_cloud_api`. Never hand-edit those generated files. No schema export service, custom templates, or separate SDK publication is needed.
