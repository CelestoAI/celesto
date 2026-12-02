# Native bounded guest execution: PR 1

Celesto can submit a synchronous command through the Rust core over the
Firecracker Unix bridge. Python remains the production default. This change is
for review; it does not enable native execution or publish any artifacts.

## Scope and ownership

- Base: `7788c66ddf557a999c5f95c80c60123af44b28ba`, fetched 2026-11-29.
- Branch: `codex/native-firecracker-exec`.
- Worktree: `${CELESTO_WORKSPACE}/celesto-native-exec-pr1-20261129`.
- Owner: this PR for the request; the caller's existing worker owns in-flight
  calls until return. No VM, process, networking or state ownership changes.
- Native selection is restricted to Linux + Unix bridge + supporting core,
  behind `_NATIVE_EXEC_ENABLED = False`. It is selected before any I/O.
- Legacy execution stays for old core wheels, rollback and initial observation.
  Never retry a native failure through Python. Other endpoints stay Python.
- No public migration switch, daemon, pool, guest protocol or image change.

Hyper's existing workspace HTTP implementation now has its client feature
enabled for core. Each call owns a current-thread Tokio runtime, connection
and driver. The driver is aborted and awaited before return; the runtime drops
with the call. There is no netlink-executor reuse or additional worker thread.
PyO3 releases the GIL around the request. Python keeps validation, timeout
rounding, JSON/domain conversion, results, callbacks and `asyncio.to_thread`.
The public `celesto_core.guest_exec` wrapper leaves existing top-level exports
unchanged. The dependency range remains compatible with older core wheels.

A bounded response adapter uses the already locked `httparse` dependency before
Hyper sees the response. It preserves Python's integer-header rules, response
limits and incomplete-chunk details. Header/chunk/trailer line limits and header,
interim-response and trailer counts remain finite. It keeps chunk counters, not
a second body copy; Hyper still drives HTTP framing and payload decoding.

Header limits are checked incrementally on every socket read. Partial headers
are reparsed when the buffered input doubles; a complete header or EOF always
triggers parsing. This bounds cumulative parsing work for fragmented replies.
A malformed partial header can be rejected later than before, or time out if
the peer stalls below the next parse threshold. Existing limits and the
production guard remain unchanged.

## Failure design (written before implementation)

PR1 failure design, written before implementation:
- Real AF_UNIX listener must see CONNECT 1024 then exact POST /exec JSON/headers;
  FakeRustChannel._open cannot prove native I/O. Reuse its response writer.
- Invalid/empty handshake sends no HTTP; ambiguous EOF after POST sends once.
- Wire JSON cap (not decoded output): below/at/over including escaped/UTF8 text;
  status >=400 uses 1MiB cap before HTTP error; both size headers checked.
- Missing length/chunks are bounded; fixed-length truncation preserves IncompleteRead;
  bytes after declared length remain ignored as on main; JSON errors stay Python.
- Connect/handshake use connect_timeout; HTTP socket idle timeout uses ceil(run)+connect;
  guest timed_out reports ceil(run). No total deadline change for trickled output.
- Native calls release GIL; simultaneous real sockets can proceed; each call owns
  its runtime/driver/socket and leaves no FDs/tasks/threads behind on all outcomes.
- async_run cancellation leaves to_thread working through guest completion; callback
  veto prevents POST. Old core/unsupported connector route Python before I/O.
- Source rollback constant false affects only new calls, no retries or VM changes.
- Hardware E2E, performance, platform artifacts unavailable block activation.

## Recorded evidence

Paths below use `CELESTO_WORKSPACE` for the parent directory of the worktrees.
The referenced artifacts are retained local review evidence; fresh CI results
belong to the PR's exact head.

Current parity-fix source, rebuilt wheel/sdist and installed-artifact evidence is
in `${CELESTO_WORKSPACE}/outputs/celesto-exec-parity-fix-20261129/`.
Earlier packaging evidence remains in
`${CELESTO_WORKSPACE}/outputs/celesto-exec-publication-20261129/`.
Earlier adversarial review and Rust-check evidence remains in
`${CELESTO_WORKSPACE}/outputs/celesto-exec-review-20261129/`.
Initial compatibility, published rollback and image-pin evidence remains in
`${CELESTO_WORKSPACE}/outputs/celesto-native-exec-pr1-20261129/`.
The fixture suites use real local Unix listeners and the existing HTTP
request/response handlers. Socket fixtures do not establish hardware behavior.

| Check | Result |
| --- | --- |
| Communication + core wrapper + callback + async lifecycle source tests | 362 passed, 1 macOS-only skip, no expected failures; `source-tests.xml` |
| Same tests from a clean installed candidate pair, outside the checkout | 361 passed, 1 skip, 1 source-only assertion deselected, no expected failures; `installed-tests.xml` |
| Full default local suite | 3,449 passed, 37 skipped, 86 deselected; four existing `TestResolveImageDir` failures also reproduced on unchanged main; `full-tests.xml` |
| Rust core tests, Rust 1.89, managed Python 3.13 shared-library path | 25 passed; `rust-tests.log` |
| `cargo +1.85.0 check --locked -p celesto-core --offline` | Passed declared minimum toolchain; `rust-msrv.log` |
| Rust format, repository Ruff lint/format, focused strict mypy | Passed |
| Clippy library with `-D warnings` | Passed |
| Clippy all targets with `-D warnings` | Existing untouched `route.rs:227` items-after-test-module warning; not fixed in this PR |
| Candidate wheel selection Python → native → Python rollback | Passed; `installed-selection-rollback.json` |
| Candidate SDK + published old core, guard forced on | Selected Python before I/O; initial `installed-oldcore.json`; SDK wheel bytes unchanged |
| Restored published SDK + published core | Fixture execution passed; initial `installed-rollback.json`; published tuple unchanged |
| Actual Firecracker, published-agent execution and guest cancellation outcome | Not run: `/dev/kvm` and `/dev/vhost-vsock` absent |
| Same-host/backend/image execution latency and resources | Not run: hardware unavailable; no variance, regression budget or speedup claimed |
| macOS/aarch64 and remaining Python wheel build matrix | Not run locally; existing publish/pytest job names and platform matrix retained |

The four image-directory failures use the host's existing `~/.smolvm/images`
instead of the expected `~/.celesto/images`. The unchanged-main reproduction is
in `${CELESTO_WORKSPACE}/outputs/celesto-pr733-refresh-20261129/main-control.log`.
CI on transport commit `10afcd3b385faec1fb9505296d1ca7fdbe900a0f` passed
Linux Python 3.13/3.14, macOS Python 3.14, Rust checks, package smoke, Linux/macOS
package jobs, lint and security analysis. The [pytest run](https://github.com/CelestoAI/celesto/actions/runs/46302194537)
passed with a clean home, including the repaired macOS fixtures. This is source
and package CI evidence; it does not qualify the published-agent, live rollback
or performance requirements below. Marking the PR ready starts the full existing
Firecracker/QEMU E2E workflows; their results must be checked on the final head.

The publication candidate includes the package's Apache license and the locked
HTTP/Tokio dependency subtree's license material under `celesto_core/licenses/`.
Both the wheel and source distribution were inspected; generated bytecode is
excluded. Installed tests use the wheel built from that source distribution.
The updated core wrapper and Rust sources match the inspected source archive;
the SDK runtime wheel is reused with exact source-byte comparison.

The source-only installed-test exclusion checks source imports; its source run
passed. GIL/concurrency is tested by eight native callers waiting while Python
handlers synchronize. FD counts return to baseline, server-side EOF confirms
connection closure, and async executor shutdown waits for the fixture's observed
command completion after the waiter is cancelled. These are fixture outcomes;
they do not claim that a real guest was cancelled or observed here.

### Adversarial repairs

The in-host adversarial review reproduced three additional defects before fixes:

1. Successful partial writes reset the native timeout, allowing submission to
   exceed Python's total `sendall` deadline. Keep one write deadline through the
   complete request flush, including successful partial writes.
2. Native response reads started during upload, spending their timeout before
   Python would begin reading. Start response reads after the request flush.
   This relies on the pinned Hyper flattened writer and the single `Full<Bytes>`
   body; changing the body or write strategy requires rechecking this boundary.
3. A saturated Unix listener backlog became a timeout and lost errno. Preserve
   `WouldBlock` as an OS error and reconstruct standard Python exceptions with
   their errno and message in the public wrapper.

All three reproductions and their replays now pass; five new parametrized cases
cover the repairs. The selected public-path regression suite has 13 passes.
Missing-socket coverage also checks errno and message. Earlier captures remain
historical, with final-source reruns for every relied-on command. The evidence
ledger is `qa/evidence.json`; the review is `review.md`. No new defect was found
on that in-host adversarial re-review. This was not an external model review;
Claude Code was unavailable.

### Error-parity repairs

The three strict expected failures were reproduced and repaired without changing
Python's public error behavior. All now pass on both routes:

1. Invalid and negative Content-Length retain CelestoError and its exact message.
2. Truncated chunk replies retain only preceding complete chunks in IncompleteRead.
3. Both size headers preserve Python integer spelling and configured digit limits,
   including one sign, underscores, negative zero and Latin-1 whitespace.

Adversarial probes also exposed and repaired line/count bounds, zero-padded chunk
accounting, EOF after headers or the zero chunk, and response-size error precedence
over invalid trailers. The final targeted fix-check matched 11 Python/native
comparisons. Earlier repaired cases matched 13 comparisons. Paired public-path
tests cover the same cases, fragmented socket reads and exact limit boundaries.
Fixtures received summary coverage in the in-host adversarial review; the parent
reviewed the full test diff. External-model review was unavailable.

Hyper has other stricter malformed HTTP checks; exhaustive malformed-message
compatibility has not been claimed.

Header-hardening evidence is retained in
`${CELESTO_WORKSPACE}/outputs/celesto-pr733-push-and-parser-20261202/`.
The deterministic work regression fails on the previous parser and checks a
four-times-input bound after every fragment, including one-byte fragments and
maximum-size header lines. Public Unix-socket tests compare Python and Rust
with fragmented headers following interim responses. The retained timing probe
uses a debug build and synthetic headers; it does not measure guest execution
latency or qualify native activation.

Native handshake input is bounded to 64 KiB, whereas legacy Python's CONNECT
line reader is unbounded. Normal CONNECT bytes and rejection behavior are tested.

The macOS fixtures now use a short missing-socket path and pace uploads by bytes
rather than recv call count. Timeout budgets are unchanged. The production guard
remains false while hardware, performance and supported-artifact gates are open.

## Remaining enablement gates

- Review fresh CI for the exact updated head, including macOS fixtures.
- Run the forced-native existing lifecycle execution case on Firecracker:
  `pytest -m e2e tests/e2e/test_lifecycle.py --e2e-backend firecracker -k exec`.
  Readiness remains Python and forced-native execution fails if it falls back.
  The native lifecycle case also cancels an async waiter and observes a guest
  sentinel written by the still-running submitted command.
  The shared Alpine fixture normally builds the local agent: set the existing
  `CELESTO_GUEST_AGENT_BINARY` to a verified published agent to qualify the
  published-agent requirement. Its URL and hash are in `image-pins.json`.
- Exercise actual guest completion after async cancellation and rollback on that
  exact installed artifact/agent/image tuple, without restarting a VM.
- Run the existing `scripts/benchmarks/ubuntu_transport.py` probe for the
  Firecracker/vsock variant with published rootfs, on the same host and image
  for Python and native. Retain raw runs, establish baseline variance, and agree
  a regression budget before activation. Do not assume a speedup.
- Qualify supported publication/platform builds and the release artifact pair.
  Current candidate wheels reuse source versions only for local validation;
  their SHA-256 values distinguish them from released bytes. Assign a new core
  release version before publishing. Publish compatible core artifacts before
  a Celesto release requires them; do not publish these candidates as replacements
  for existing versions. No release was tagged or published in this task.

## Exact local artifact tuples

The candidate was built for CPython 3.13, Linux x86_64. It is not a claim about
manylinux or the full supported release matrix.

| Candidate artifact | SHA-256 |
| --- | --- |
| `celesto-0.1.15-py3-none-any.whl` | `eb9a32fefa23b932ad7986ae6cb12c486eb8b1bef2f3719f587b84223e1872a2` |
| `celesto_core-2026.10.25-cp313-cp313-linux_x86_64.whl` | `d4d96eec583aef1f1376d4daf7ae1537f9d885dafdca99c09d33dae8287e04d8` |
| `celesto_core-2026.10.25.tar.gz` | `ff0fdcc7d24291c6496470bb345c7bc89d6e2425d55e4ef5138912dbccefc493` |

Published rollback pair, downloaded from PyPI and checked against its advertised
hashes. It was installed into a fresh environment and executed against the same
Unix fixture. This proves transport rollback installation; live-VM rollback
remains part of the hardware gate.

| Published rollback artifact | SHA-256 |
| --- | --- |
| `celesto-0.1.15-py3-none-any.whl` | `d6e19a448c84a7d089f769bbf86c5292444cc439fb2813337a152eef46360bfe` |
| `celesto_core-2026.10.25-cp313-cp313-manylinux_2_17_x86_64.manylinux2014_x86_64.whl` | `a753ad1e87369a4eba3ef80d95fb8310d989ed13c2765c80f287f0ecafc08390` |

Image/agent pins match the published rollback SDK: `images-2026.10.25.0`, Ubuntu
amd64 rootfs `bc94d71d7bf822dd4a2a60e14bbf077fa3964850ebafb4bfa032716c541fd38d`,
amd64 agent `0d49151277d29dedcb9514aa9c2859f6741bc4559aa1be236138b1be849bf865`.
Complete architecture/preset pins are in `image-pins.json` and
`rollback-image-pins.json`. No guest/image bytes were changed or booted here.

## Rollback procedure

1. Keep or restore `_NATIVE_EXEC_ENABLED = False` in
   `src/celesto/comm/rust_http_vsock_channel.py`. Rebuild/release through the
   normal workflow after approval. This selects Python for new requests.
2. Let submitted or ambiguously submitted requests finish through their existing
   native owner. Cancelling an async waiter does not kill a guest command.
   Observe its outcome through the existing caller/guest mechanisms; never replay
   it to discover whether it ran. Do not hot-swap an in-flight owner or extension.
3. To restore the prior artifact tuple in a new client environment, install the
   two verified rollback wheel files from the output directory. The tested
   environment is `/tmp/celesto-exec-oldcore-20261129`; the concrete install was:

   ```sh
   UV_CACHE_DIR=/tmp/celesto-native-exec-uv uv pip install --offline \
     --python /tmp/celesto-exec-oldcore-20261129/bin/python \
     --reinstall-package celesto --reinstall-package celesto-core \
     ${CELESTO_WORKSPACE}/outputs/celesto-native-exec-pr1-20261129/rollback/celesto-0.1.15-py3-none-any.whl \
     ${CELESTO_WORKSPACE}/outputs/celesto-native-exec-pr1-20261129/rollback/celesto_core-2026.10.25-cp313-cp313-manylinux_2_17_x86_64.manylinux2014_x86_64.whl
   ```

4. Reconnect through the existing client/state mechanism. A transport rollback
   does not restart/delete VMs or change their state, disks, network or images.
   Actual reconnect/live-VM downgrade evidence is still required before enabling.

Keep legacy execution through the first validated released native-default
observation period and while older-core/configuration compatibility needs it.

## PR dispositions and next-step reminder

Refreshed on 2026-11-30; the referenced proposals remain open. Disposition does
not mean merge wholesale or accept an old proposal's entire policy.

| PR | Required disposition |
| --- | --- |
| [#674](https://github.com/CelestoAI/celesto/pull/674), `863864f76d9d103460d6e1ab965c152f2d38089f` | Compared actual current-main delta. Main already bounds exec JSON at 8 MiB and error replies at 1 MiB. This port retains wire-JSON accounting, GuestResponseTooLargeError, size-before-HTTP-error precedence and Content-Length framing. The proposal's shared decoded-output wording, HTTP-error-first policy, SSH/stream changes and capability-clamp regression are not adopted. No #674 merge prerequisite. |
| [#733](https://github.com/CelestoAI/celesto/pull/733) | Accepted baseline for next process work; does not block this transport PR. Refreshed and opened for review at `95b09206d12c590f1de233c9c14462eb1576e3ef`, retaining #737 cancellation and #746 vhost behavior. CI, including QEMU and Firecracker E2E, passed on that head. Focused local checks: 581 passed, 13 skipped. Full default local checks: 3,222 passed, 40 skipped, 82 deselected, four image-directory failures reproduced on unchanged main. Qualify the final merged SHA and optional/off controls before PR 2. |
| [#709](https://github.com/CelestoAI/celesto/pull/709) | Cover cross-manager reaping before process-owner activation. |
| [#676](https://github.com/CelestoAI/celesto/pull/676), [#712](https://github.com/CelestoAI/celesto/pull/712) | Settle flush/durability versus fast destructive-delete behavior before native stop/delete activation. |
| [#673](https://github.com/CelestoAI/celesto/pull/673), [#675](https://github.com/CelestoAI/celesto/pull/675) | Resolve numeric-limit and archive policies when those guest endpoint families move; outside PR 1. |
| [#669](https://github.com/CelestoAI/celesto/pull/669), [#713](https://github.com/CelestoAI/celesto/pull/713) | Lifecycle coordination and interrupted restore must be reconciled before later lifecycle/state/snapshot ownership. |

## Review-ready description

Add a bounded Rust POST /exec over the Firecracker Unix bridge, with a thin
public core wrapper and execution-only SDK routing. Preserve Python conversion,
hooks, readiness and async offloading; do not replay failures. Keep Python as the
production default while real published-agent
Firecracker execution, platform artifacts and performance gates remain open.

Validation includes paired real-Unix contract tests, GIL/concurrency and cleanup,
async cancellation outcome fixtures, declared MSRV, core tests, exact installed
candidate/older-core wheels, selection/artifact rollback and paired error-parity
regressions. All three former strict expected failures now pass.
