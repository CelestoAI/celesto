# Disabled native process foundation and launch recovery

Celesto can own a temporary Linux child through the native core while Python
keeps lifecycle coordination. Production launches still use Python. This change
carries the native-process foundation from #759 and repairs launch interruption
and failed-exec recovery. Its merge scope is the disabled foundation
and recovery fixes. QEMU routing is deferred to a separate migration; native
production activation remains unqualified and disabled. Current-head review,
required CI, signed commits and supported API/build compatibility remain merge
requirements.

## Baseline and scope

- Recovery branch: `codex/native-process-recovery-759`, based on #759 at
  `2f7b2ef65007d9acbeb7010f04a45727ea5d646f`.
- Integrated main: `93472e00524e772f754b688556d8f492eba9f7e4`; the recovery
  branch's integration commit is `c452c7205c26d7a06e16bbab5a1fe940e23f1723`.
- Secured QEMU launch/console/TAP #733 is inherited from main at
  `a6c640813a838eccfa7d174645a7f91612e75359`. Its production launch contracts remain unchanged.
- PR 1/#758 is inherited from main at
  `b861f8ddaca28970da1a70aedab801f36137e7e5`. Its parser hardening is preserved;
  it was not reimplemented for process recovery.
- Cancellation ownership #737 is inherited at
  `7a9105f29c4cc3a3cad618cfcfc7619ca839754d`. No new lifecycle lock protocol.
- Local evidence paths use `${CELESTO_WORKSPACE}` for the parent workspace.
  Current recovery evidence is under
  `${CELESTO_WORKSPACE}/outputs/celesto-native-process-recovery-759/`.

The public wrapper supplies PID/cached return code, poll, timed wait, terminate
and kill. `ProcessHandle` is the narrow SDK protocol used by existing manager
bookkeeping. `_NATIVE_PROCESS_ENABLED = False` remains the production guard;
its selector has no production launch caller. No public routing switch, durable
metadata/schema, privilege, daemon, guest protocol, dependency or release-version
change is included.

## Stable identity and ownership

The Linux launcher uses `clone(CLONE_PIDFD)` with an independent address space
and descriptor table. The kernel creates the child's owning pidfd atomically
with the child. It does not use `std::process::Command::spawn`, a later numeric
PID lookup, or shared VM/files/signal-handler flags. Arguments, environment,
working directory and child stack are prepared before clone. Child setup uses
stack data and async-signal-safe syscalls; it does not run Python callbacks,
allocate, unwind, or invoke application atfork handlers.

The child also sends its own pidfd through the existing private close-on-exec
Unix datagram channel. The atomic parent pidfd remains owned until receipt
succeeds. `MSG_PEEK` keeps the queued descriptor recoverable under FD exhaustion.
Poll, wait and signal can use the atomic identity even while receipt is pending.
Every wait and signal uses a pidfd. Numeric PID is observation/recovery metadata;
an external reap records Popen-compatible unknown exit status 0 without allowing
PID reuse to redirect an operation.

Launch confirmation is cached independently from the exit status. Poll, wait
and signal may observe exit first without discarding an unread launch report.
Repeated confirmation keeps the original exec errno; a program exiting 127
after successful exec still has a successful launch result. Pending descriptors
remain owned until confirmation finishes or the owner is dropped. A terminal
poll or wait also finalizes an already-ready report and closes its descriptors,
even while a recovered owner or its exception remains referenced.

The Python result receives a preallocated native handle before the GIL is
released. Native code installs the child into that handle before reacquiring
the GIL. An interruption preserves the original exception instance and exposes
the selected owner as `error.process`. An incomplete launch check raises
`ProcessLaunchError` with that same recoverable process; it never relaunches
through Python.

The binding returns native launch I/O failures separately from Python
interruptions. A signal handler's `TimeoutError` therefore keeps its original
instance instead of becoming `ProcessLaunchError`. Recovery metadata is written
through the base exception dictionary so a custom attribute setter cannot
replace the interruption. No process-wide recovery registry is introduced.

A private close-on-exec Unix stream reports child setup/exec errno. The launcher
preflights the exact stream `sendmsg` and peek operations before creating a
child. Using `sendmsg(MSG_NOSIGNAL)` preserves reporting under policies that deny
`send`/`sendto` even for Unix sockets. Complete error reports are retained with
`MSG_PEEK` while the atomic pidfd is reaped. Failed-exec cleanup polls within the
remaining launch-check interval and uses `waitid(P_PIDFD, WEXITED | WNOHANG)`;
a child stopped after reporting errno cannot block Python interruption or owner
cleanup indefinitely. Signal termination is decoded as a negative return code.
After cleanup, the original errno maps to the standard Python exception, such
as `FileNotFoundError(ENOENT)`, including ignored/auto-reaped SIGCHLD and an
external reaper winning the wait. Parent signal policy is unchanged.

Launch progress uses nonblocking operations under the owner mutex and sleeps
outside it. Timed checks and waits count lock contention against one budget;
a zero-timeout wait does not queue behind another launch check. Descriptors
remain exclusively owned while inspected, without an unlocked raw-FD window.

EOF means no launch error report. It cannot distinguish successful exec from
a child dying before exec; the owning identity is still retained. Exit status
127 is not treated as an exec-error protocol because a real executable can
return it.

Drop is nonblocking and never kills. A native-only reaper receives the owning
identity and reaps the original child without retaining a Python object or
manager. It does not need successful descriptor receipt first. There is no
process-wide SIGCHLD handler, `wait(-1)`, kill-on-drop policy, Tokio runtime or
async task lifetime dependency. Confirmed terminal observation closes the
identity. If exit is observed before launch confirmation, the pending report
is finalized when ready, preserving its result independently of the exit
status. An unready report is retained until confirmation or drop; dropping an
already-reaped owner closes those descriptors directly.

Launch setup preserves stdin EOF, merged output and a new session.
`close_range(CLOSE_RANGE_CLOEXEC)` closes unrelated descriptors at exec without
an enumeration race; explicit `pass_fds` retain their numeric values. Private
sockets and received pidfds stay above standard-stream slots and close on exec.
The caller retains its original output and allowlisted descriptors through
spawn's return.

## Platform and fork boundary

The process module/binding is Linux-only. Public core and SDK probes reject
other platforms before Linux syscalls. The conservative probe exercises
close-range, pidfd transfer/signaling/waiting and the exact reporting stream.
After establishing pidfd support, it tests the actual clone flags with an
out-of-userspace pidfd output address. Linux rejects that address with `EFAULT`
and rolls back before starting the task. A host trace confirms no started child
or descriptor leak. This probe still allocates temporary kernel task state;
resource pressure can make it conservatively unavailable. Actual launch remains
authoritative if policy or resources change, and its failure never triggers a
second launch.

A raw Python fork inherits descriptors and locks but not the native reaper
thread. Native selection is rejected in that child. Inherited owner operations
fail before touching the copied lock/state; dropping the copied handle avoids
the missing reaper and leaves copied CLOEXEC descriptors to close at exec/exit.
The parent's owner remains usable. A fresh exec has fresh process-local state.
No durable owner metadata or new lifecycle lock protocol is introduced.

macOS remains on existing QEMU/libkrun or VZ/Lume paths. Native Windows-host
support is not introduced, and Windows guests on Linux remain outside the pilot.
The new clone launcher has not been qualified on other architectures/libcs,
actual macOS hardware, or installed Python 3.14 artifacts. Earlier receipts
below cannot qualify these new bytes.

## Recovery regressions and current evidence

Failure design preceded the relevant implementation. Disposable interpreters
exercise interruption before Python handle publication, interruption at native
launch-check return, SIGINT during exec, ordinary missing executable, ignored
SIGCHLD, `SA_NOCLDWAIT`, an external reaping thread, denied `send`, denied clone,
signal death after errno reporting, and a stopped child after reporting errno.
Existing real-child tests cover descriptor exhaustion/recovery, closed stdio,
allowlists, parent descriptor flags, concurrent waits, drop/reaping, raw fork,
timeouts and stable identity despite stale numeric PID metadata. No assertions,
time limits or skips were relaxed to obtain passing process results.

Fresh pre-fix probes failed for denied-send errno loss, positive signal status
and missed clone denial. A stop-after-report probe hung in the old cleanup until
its watchdog terminated the disposable interpreter. The repaired cases pass;
interruption preserves its owner and permits deterministic pidfd cleanup.

The pre-follow-up candidate `eea2156` was built from the exact core sources with Rust
1.89 and CPython 3.13.18 on Linux x86_64. The installed wrapper/extension were
fingerprinted against that build. These are local debug-build results, not a
published release or installed-artifact/platform qualification.

The following receipts predate the CodeRabbit follow-up and do not qualify its
changed source. Follow-up evidence is recorded separately below.

| Check | Pre-follow-up recovery result |
| --- | --- |
| Native process/recovery/selection tests | 36 passed; `final-focused-cleanup.xml` |
| Adjacent QEMU lifecycle/cancellation/console/TAP and #758 parser tests in the default run | 465 passed, 3 root-only permission skips |
| Rust core library tests | 29 passed; `final-rust.log` (correct Python library loader path supplied) |
| Default Python suite, private `/tmp` and CI-style umask 022 | 3668 passed, 40 skipped, 4 failed; 86 e2e tests deselected; `final-host-ci-suite.xml` |
| Static checks | Repository Ruff and formatting, changed Rust formatting, and diff checks passed |
| Capability probe | Actual `clone(CLONE_PIDFD \| SIGCHLD)` returned `EFAULT`; no child or FD leak; `final-capability-trace.log` |
| Source review | Prior reviews reported no remaining actionable defects; CodeRabbit subsequently identified the issues addressed below. The prior adversarial reader reviewed fixtures in summary mode. |

The four default-suite failures are unchanged `TestResolveImageDir` cases. This
machine already has `~/.smolvm/images`, so the unchanged resolver intentionally
selects it while those tests expect `~/.celesto/images`. They are disclosed,
not counted as passing. An earlier run used group-writable workspace temporary
paths and inherited umask 002, triggering existing inventory/SSH trust checks;
private `/tmp` and umask 022 repaired that runner configuration without changing
source policy or test assertions. Root-only permission tests remain skipped.

Recovery sources, exact commands, full counts, source/build fingerprints,
red/green evidence and remaining limits are recorded in `final-status.json`,
`final-state-manifest.json` and the named logs in the recovery evidence directory.
The last test-only fallback cleanup check was rerun in the 36-test focused lane;
the broad run used the same final production source. No performance gain is
claimed, and local source versions must not be published over released versions.

### CodeRabbit follow-up evidence

The follow-up preserves launch errno across repeated checks and exit observers,
keeps Python interruptions unchanged, and counts lock contention against timed
waits without sleeping under the owner mutex. It also closes descriptors after
terminal recovery while the owner remains referenced. Regression fixtures now
isolate SIGINT and descriptor-limit changes, bound acknowledgment reads, prove
native wait entry before checking Python progress, and require a completion
artifact to demonstrate child survival after owner drop.

The exact final sources were rebuilt with Rust 1.89.0 and CPython 3.13.18 on
Linux x86_64. The installed extension and wrapper match the build manifest.
Receipts are in the `coderabbit-followup/` evidence subdirectory; source and
test fingerprints establish which bytes each command exercised.

| Check | Follow-up result |
| --- | --- |
| Native process/recovery/selection | 46 passed, no skips, 20.07 s; `python-final.xml` and `python-final-manifest.json` |
| Rust core library, including process and parser regressions | 40 passed, no ignored tests, 2.80 s; `rust-all-final.log` and `rust-all-final-command.json` |
| Adjacent QEMU lifecycle, cancellation and public API checks | 338 passed, 13 skipped, 175.61 s; `adjacent-final.xml` and `adjacent-final-command.json` |
| Merged #758 Python/native parser regressions | 318 passed, no skips, 30.04 s; `parser-final.xml` and `parser-final-command.json` |
| Minimum Rust version | Rust 1.85.0 `cargo check --locked --offline -p celesto-core --all-targets` passed; `msrv-final.log` and `msrv-final-command.json` |
| Extension build | Passed; installed extension SHA-256 `de7e4a292b02c9835a4cd8aa165bc1df61dafe7852ba084bf6d2dd859fe7deb8`; `final-build-manifest.json` |
| Source review | Independent reviewers read the final production changes and full regression fixtures; no remaining concrete blocking defect reported; `final-review-confirmed.md` |

The 13 adjacent skips require isolated root permissions (3), QEMU tools (9),
or macOS (1). They do not qualify those paths. Failure designs preceded repairs:
the old installed build failed all nine new Python interruption cases, and
separate Rust regressions exposed launch-result loss, lock contention and
retained descriptors before the corresponding fixes. Intermediate failing
runs remain in the evidence directory and are not counted as final passes.

The broad default Python suite was not repeated for this follow-up; its older
four cache-dependent failures remain disclosed above. These local checks do
not qualify native QEMU routing, hardware, other platforms or architectures,
released artifacts, performance or production activation. The production guard
remains false. Current-head GitHub checks and review disposition remain separate
merge requirements.

Repeat the focused source tests after rebuilding/installing the local core:

```sh
umask 022
PYTHONPATH=src .venv/bin/python -m pytest \
  tests/runtime/test_native_process_recovery.py \
  tests/runtime/test_native_process.py tests/runtime/test_process_selection.py
```

For the full default suite, use a private temporary location with trusted
ancestors; do not weaken inventory/SSH permissions to accommodate the runner:

```sh
umask 022
CELESTO_PROCESS_TEST_TMP=$(mktemp -d /tmp/celesto-native-process-replay.XXXXXX)
printf 'Test artifacts: %s\n' "$CELESTO_PROCESS_TEST_TMP"
PYTHONPATH=src .venv/bin/python -m pytest --basetemp="$CELESTO_PROCESS_TEST_TMP"
```

## Foundation merge requirements

The two launch-recovery defects are repaired in this candidate. The disabled
foundation still requires current-head review, supported public API/build
compatibility, all applicable required checks, signed commits and disposition
of open review threads. Local real-child tests cover the native API directly;
the false production guard does not waive its correctness requirements. Merged
#733 and #758 behavior is inherited and covered by adjacent local checks. These
results do not qualify production QEMU routing or activation.

## Follow-up: QEMU migration and activation

The following unfinished work is retained from the original combined migration
plan. It is outside the foundation merge scope and must be implemented
and qualified before production routing changes. No schema migration is part of
the foundation or these recovery repairs.

1. Qualify every QEMU launch caller before routing only a prepared Linux-image
   cold boot with userspace networking. Exclude TAP/bridge/public egress,
   firmware/TPM/unqualified sidecars, other backends/guests, snapshot/restore and
   unknown modes. `start_paused=False` alone is insufficient. Keep the guard False.
2. Keep Python constructing the secured spec and owning admission, allocation,
   state, publication, readiness, guest communication and cleanup. Preserve
   #733's aa-exec, sanitized environment, same-PID shim, assigned cgroup before
   execution, deadline, descriptor/TAP allowlists and bounded-console contracts.
3. Exercise actual manager A/B, non-child/reconnected and exit-race recovery
   tracked in #709. Primitive pidfd checks do not establish manager recovery.
   Force native through QEMU startup/stop/cancellation/failed-cleanup only after
   the pending wiring has been implemented and qualified.
4. Keep current TERM/wait/KILL policy. Track guest flushing #676 and destructive
   delete durability #712 before activation; do not import #669's incompatible
   locking protocol.
5. Qualify real QEMU readiness/guest execution and cleanup, requested security
   controls, affected platform artifacts, and an agreed performance budget.
   No infrastructure or privilege changes are part of this draft.
6. Before activation, qualify Python-start/native-stop and reverse, CLI
   exit/reconnect/delete, live downgrade, failed-stop resource retention, and the
   exact released SDK/core/helper/image tuple. No such rollback tuple is claimed.

Rollback continues to select Python for production. Forced-native resources
finish through their selected owner, including the handle on a launch error or
interruption. Preserve process/socket/log/allocation identity when cleanup fails.
Do not relaunch or transfer an in-flight owner. This work does not merge, tag,
publish packages, deploy, or activate the native path.

## Historical evidence

The following receipts belong to original candidate
`2980d028f57c3bcef541e9dc25e16f3602f230bb`, not the recovery launcher. They remain
for provenance only. They do not qualify this revision's installed wheels,
Python 3.14, MSRV, macOS, security controls, hardware or performance.
Historical evidence is under
`${CELESTO_WORKSPACE}/outputs/celesto-native-process-pidfd-20261130/`; the earlier
numeric-PID prototype remains under
`${CELESTO_WORKSPACE}/outputs/celesto-native-process-pr2-20261130/`.

## Historical validation of the original pidfd revision

| Check | Actual result |
| --- | --- |
| Affected source runtime/QEMU/lifecycle/cancellation/core suites plus Mac/Windows guest/setup fixtures | 596 passed, 11 hardware/platform skips; `source-tests.xml` |
| Native process and platform boundary cases within that run | 20 real-child cases and 5 selection cases passed; names in `test-evidence.json` |
| Clean installed SDK/core pair, CPython 3.13 | 182 passed, 1 macOS-only skip, 1 source-tree scan deselected; `installed313-tests.xml` |
| Clean installed SDK/core pair, CPython 3.14 | 182 passed, 1 macOS-only skip, 1 source-tree scan deselected; `installed314-tests.xml` |
| Rust core | 28 passed; `rust-tests.log` |
| Declared MSRV | Rust 1.85 locked offline core check with all targets passed; `rust-msrv.log` |
| Other checks | Rust 1.89 Clippy library `-D warnings`, fmt, repository Ruff lint/touched-file format and focused strict mypy passed |
| SDK candidate + published older core | Guard forced on selects Python before launch; required-native fails clearly; `oldcore-selection.json` |
| Actual QEMU/security/platform/release/performance gates | Not run; remain as listed above |

These historical source tests used CPython 3.13.18/Linux x86_64. Installed replays use fresh
CPython 3.13.18 and 3.14.10 environments outside the checkout, with dependency
versions constrained to the tested source environment. Both core wheels were
built from the clean source archive; inspected archive sources match this
historical source archive, not this recovery candidate, and generated bytecode is absent from the wheels. The fixture
replays assert native support and run actual native children, not fake Popen
handles. They do not establish hardware QEMU routing or Mac hardware support.
Local-socket tests ran outside the runner's restrictive socket sandbox; no host
privilege, AppArmor/cgroup policy or infrastructure was changed.

| Local artifact | SHA-256 |
| --- | --- |
| `celesto-0.1.15-py3-none-any.whl` | `bbae7053b9aa3bb1eca1bd669a268adcd69c774ad720b7427c3c9fd2195b429a` |
| `celesto_core-2026.10.25-cp313-cp313-linux_x86_64.whl` | `8f246d89e3a833468425943cbcca035f4b882cec2b4165cc080d7d7092a7f29d` |
| `celesto_core-2026.10.25-cp314-cp314-linux_x86_64.whl` | `70fb4bbc5c3b659403f0e69378e81877f8a743f00c6214de42aa8f2b6938b9fd` |
| `celesto_core-2026.10.25.tar.gz` | `9541f94a050b029f480c5f0dcda3532ca52504046691c92fe6b09071d7e371b4` |

Names/sizes/hashes are also in `artifacts.json`. Superseded pre-fork core builds
are retained only under `pre-fork-artifacts/`, not the final candidate directory.
The old-core check reused published wheel bytes with SHA-256
`a753ad1e87369a4eba3ef80d95fb8310d989ed13c2765c80f287f0ecafc08390`;
this PR's fresh installation/selection result is its own evidence, but no
process/security rollback tuple has been qualified. No helper or image was
booted. At the time of those receipts, #733 had not yet merged.

The original source replay command was:

```sh
.venv/bin/python -m pytest tests/runtime tests/vm/test_vm_qemu.py \
  tests/host/test_vm_start_cancellation.py tests/api/test_async_lifecycle.py \
  tests/api/test_celesto_core.py tests/macos/test_vm_macos.py \
  tests/macos/test_facade_macos_desktop.py tests/windows/test_workspace.py \
  tests/host/test_setup.py
```

To inspect the historical installed replay, use its matching installed
Python (the corresponding `installed314` environment covers 3.14):

```sh
/tmp/celesto-pidfd-installed313-20261130/bin/python -m pytest \
  "${CELESTO_WORKSPACE}/outputs/celesto-native-process-pidfd-20261130/installed-tests" \
  -k 'not production_code_does_not_import_private_core_extension'
```

The source-tree-only import scan is not relied on as installed evidence. No
assertion or checker was weakened to obtain these results. Completing the
separate QEMU migration still requires the integration and activation gates
above; the production process guard stays False regardless of local test
outcomes.
