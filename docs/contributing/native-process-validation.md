# Native process migration: PR 2

Celesto can own a temporary Linux child through the native core while Python
keeps lifecycle coordination. Production launches still use Python. This is a
work-in-progress draft of the combined PR 2, opened for review with explicit
dependency blockers. QEMU wiring belongs in this same PR after the final #733
launch contract is merged; the current draft is not ready to merge or activate.

## Baseline and scope

- Local paths below use `${CELESTO_WORKSPACE}` for the parent workspace directory.
- Branch: `codex/native-process-pr2`; main/base
  `b861f8ddaca28970da1a70aedab801f36137e7e5` (includes merged PR 1/#758).
- #733 remains open at `7d3a75a7bbb719c0b1d949c1fe54f78de9aac0da`; there is no
  final merge SHA. Its secured launch/console/TAP proposal was read, not imported.
- PR 1/#758 merged into main as
  `b861f8ddaca28970da1a70aedab801f36137e7e5`. This refresh includes its core
  registration, dependencies, packaging and CI changes. Both native guards remain
  off. Its evidence does not validate the combined PR 2 candidate or qualify QEMU
  process routing.
- #737 merged as `7a9105f29c4cc3a3cad618cfcfc7619ca839754d`; its cancellation
  ownership tests remain part of validation. No new lifecycle/locking protocol.
- Historical dependency receipts: `dependencies.json` in the pidfd evidence directory below.

The Rust module is independent of Python types and async runtimes. Its public
Python wrapper supplies PID/cached return code, poll, timed wait, terminate and
kill. `ProcessHandle` is the narrow SDK protocol used by the manager's existing
handle map and runtime context. `_NATIVE_PROCESS_ENABLED = False` remains the
internal production guard. Its selector has no production launch caller yet.
No defaults, releases, manifests/dependency versions, metadata, inventory schema,
privileges, host policy, daemon, guest protocol or transport selection changed.

## Stable identity and ownership

The owner uses Linux-only pidfds, which keep a stable reference to a process
even if its numeric PID is reused. The earlier numeric-PID prototype is
superseded. A trusted Rust pre-exec routine
opens a pidfd for the child itself while it is alive, then sends that descriptor
through a private close-on-exec Unix datagram socket. This avoids looking up a PID
in the parent after an early exit or external reap. QEMU's actual argv, environment,
working directory and same-PID exec remain the caller's inputs.

After std::Command confirms exec, its temporary Child is dropped without waiting
or killing. The owning state contains the queued identity or received pidfd.
After that successful spawn return, native owner waits use `waitid(P_PIDFD)` and signals use
`pidfd_send_signal`. Numeric PID is observation/recovery metadata only. An external
reap caches the same unknown exit code 0 as Popen; it cannot redirect a native
wait or signal to a replacement process with the same PID.

If receiving the pidfd fails after spawn, `ProcessLaunchError.process` retains
the selected handle and PID. `MSG_PEEK` preserves the kernel's queued pidfd even
when FD exhaustion prevents receipt. Operations retry descriptor receipt through
that same owner after capacity returns. Never retry a launch through Python.
Future QEMU integration must retain this error's process before publication or
cleanup can fail; no existing lifecycle path has been switched here.

Drop is nonblocking and never kills. A native-only reaper receives only identity
descriptors, retries pending receipt and reaps the original child. It retains no
Python object or manager. There is no SIGCHLD handler, process-wide wait(-1),
kill-on-drop, Tokio runtime or async task lifetime dependency. Successful terminal
observation closes the identity. Manager close preserves detached survival.

Launch setup uses Rust code and async-signal-safe syscalls after fork, never a
Python callback. close_range(CLOSE_RANGE_CLOEXEC) closes unrelated descriptors at
exec without an enumeration race; explicit pass_fds keep their numeric values.
Private sockets and received pidfds stay above standard-stream slots and close on
exec. The caller retains its original log/console and allowlisted descriptors.

## Platform boundary

The process implementation and bindings compile only on Linux. Both public core
and SDK probes reject non-Linux platforms before reaching Linux syscalls, even
with the test guard forced on. The kernel probe checks close_range, pidfd handoff,
pidfd signals and waitid(P_PIDFD) before launch. Missing/denied capabilities or
supported old core wheels select Python before launch; forced-native tests fail
clearly. A later failure never selects a second owner.

Macintosh support stays on existing QEMU/libkrun or VZ/Lume paths. The existing
Mac x86_64/arm64 wheel matrix and macOS pytest lane remain unchanged. Actual Mac
artifact/runtime validation is still required; Linux fixture simulations do not
qualify a Mac. Windows guests on Linux remain outside this pilot, including their
firmware/TPM/sidecar ownership. Native Windows-host support is not introduced:
the current core has Unix-only QMP code and no Windows release-build lane.

## Failure design, written before implementation

The initial failure design covered successful/early exit, spawn failures, exact
argv/environment/cwd/session/streams, descriptor allowlists and high FDs, finite
wait/TERM/KILL, repeated/concurrent waits, failed signals, external reaping,
detached survival, manager close, GIL release, Ctrl-C, resource inventories, no
relaunch and old-core selection. Actual disposable children exercise these cases.

The approved pidfd revision added the following before its implementation:

- Preserve original identity even when another waiter reaps before descriptor
  receipt. Deliberately stale numeric PID metadata must not redirect a signal.
- Exhaust FDs in an isolated caller after native spawn. Report the actual errno,
  retain its process in the launch error and recover after capacity returns.
- Drop a pending owner while receipt is failing: return promptly, leave its child
  alive, then let the native reaper receive/reap after capacity returns.
- Keep handoff/pidfd descriptors close-on-exec and above 2, including callers with
  standard streams already closed; preserve the parent's descriptor state.
- Exercise non-Linux selection independently of Linux-only process tests, and
  exercise missing/denied kernel support without launching a replacement.

A closed-stdio reproduction exposed the initial receipt putting a pidfd into
FD 1. Normalizing all private descriptors above 2 repairs that case. The diagnostic
keeps every assertion and always cleans up the disposable child. Earlier prototype
runs also exposed lost OSError.errno and delayed Ctrl-C; the explicit errno binding
and bounded signal-check intervals remain covered in the pidfd revision.

## Recorded evidence

The results below were recorded for the original process candidate
`2980d028f57c3bcef541e9dc25e16f3602f230bb`, before this main refresh. The
process implementation, wrapper and disabled selector are unchanged; shared core
composition now includes #758 and requires fresh combined validation. No new
hardware, installed-artifact or performance result is claimed by this refresh.

Recorded evidence directory:
`${CELESTO_WORKSPACE}/outputs/celesto-native-process-pidfd-20261130/`.
Earlier numeric-PID prototype evidence remains under
`${CELESTO_WORKSPACE}/outputs/celesto-native-process-pr2-20261130/`; it is historical,
not validation for the revised owner or a process/security rollback tuple.

Historical test and artifact results are recorded after final validation below.
No KVM, vhost-vsock, prepared AppArmor/cgroup/helper host, actual Mac machine,
released-artifact/live-VM downgrade or performance evidence is claimed here.
Local builds retain source versions solely for review; their hashes distinguish
candidate bytes. Never publish them over existing released versions.

## Remaining combined PR 2 and PR 3 gates

Native failed-exec cleanup is an additional merge blocker. An isolated review
reproduction set `SIGCHLD=SIG_IGN` and attempted an absolute nonexistent
executable. The capability probe returned True, but Rust's internal
`std::process::Command::spawn` failure cleanup panicked while waiting for the
already-reaped child. PyO3 exposed `pyo3_runtime.PanicException` instead of
`OSError`. No child or descriptor leak was observed in that reproduction.
The passing suite below does not cover this case.

This internal cleanup still performs a numeric child wait before a successful
spawn return; the pidfd guarantee above applies after that return. A concurrent
external reaper can expose the same cleanup window. PID reuse during failed-exec
cleanup is a residual concern, not a demonstrated result. Repair this failure
path and add a regression before merge or native routing qualification.
The exact diagnostic and result are saved as `adversarial-failed-exec.py` and
`adversarial-failed-exec.txt` in the current evidence directory. Production is
unaffected because its guard is False and no QEMU launch caller is switched.

1. Reconcile the final merged #733 contract and validate the combined PR 1/PR 2
   core registration, manifests/lockfile, wrappers, packaging/license material and
   CI. PR 1 is now inherited from main; its merge does not complete these gates.
2. Wire exactly a prepared Linux-image QEMU cold boot with userspace networking.
   Exclude TAP/bridge/public egress, firmware/TPM/unqualified sidecars, other backends/guests,
   snapshot/restore and unknown modes. Qualify each start_qemu caller explicitly;
   start_paused=False alone is insufficient. Keep the guard False in PR 2.
3. Keep Python constructing the secured spec and owning admission, allocation,
   state, publication, readiness, guest communication and cleanup. Preserve
   #733's aa-exec, sanitized env, same-PID shim, assigned cgroup before execution,
   deadline, TAP allowlist, bounded-console identity/relay and failure cleanup.
4. Exercise actual manager A/B, non-child/reconnected and exit-race cases from
   #709 (`53e311ec308d973ab31903e93da3419377a89aaf`, open). Primitive external-reap
   tests do not establish manager-level recovery. Force native in the existing
   QEMU startup/stop/cancellation/failed-cleanup suites after final wiring.
5. Keep current TERM/wait/KILL policy. #676
   (`510684aefaaca0952afd9c63f80f8a5765378c72`) and #712
   (`78a923131db7006935c7986f03d7942345d5d4f5`) remain open; guest flushing versus
   destructive-delete durability must be resolved before PR 3 activation.
   Do not import #669's incompatible lock protocol
   (`4693f607b939e44da02bee9611fa11706ca26c49`, open).
6. Qualify real QEMU readiness/Python guest execution, startup cancellation and
   failed-cleanup identity retention; final console/security regressions; actual
   requested host controls; affected platform artifacts; and performance variance
   plus an agreed regression budget. Do not provision hosts or grant privileges.
7. Before PR 3, prove Python-start/Rust-stop and reverse, CLI exit/reconnect/delete,
   live downgrade, failed-stop resource retention, and the exact released
   SDK/core/helper/image combination including accepted #733. No such qualified
   process/security tuple exists here. PR 1 transport rollback is insufficient.

Rollback continues to select Python for production launches. Forced-native test
resources finish through their selected native handle, including a handle attached
to ProcessLaunchError. Preserve PID/socket/log/allocation identity on failed
cleanup. Do not kill existing VMs, relaunch, or transfer an in-flight owner to roll
back. No merge, tag, package publication, deployment or PR 3 cutover is part of this work.

Raw-fork lifetime failure design (before the correction): a Python fork child
inherits descriptors and locks but not the native reaper thread. Reject native
selection there before launch; inherited owner operations must fail without
locking or inspecting potentially interrupted state. Dropping the copied handle
must not use the absent reaper or drop that state; its copied close-on-exec
descriptors close at exec/exit. A real isolated os.fork test must prove the
parent's owner stays alive and usable.
This adds only ephemeral process-local detection, no durable owner metadata or
lifecycle lock protocol. A fresh exec has fresh state and can qualify normally.

## Final local validation of the pidfd revision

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

Source tests use CPython 3.13.18/Linux x86_64. Installed replays use fresh
CPython 3.13.18 and 3.14.10 environments outside the checkout, with dependency
versions constrained to the tested source environment. Both core wheels were
built from the clean source archive; inspected archive sources match this
worktree exactly and generated bytecode is absent from the wheels. The fixture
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
booted, and #733 still has no final merge SHA.

Repeat source checks after rebuilding the local core with Rust 1.89:

```sh
.venv/bin/python -m pytest tests/runtime tests/vm/test_vm_qemu.py \
  tests/host/test_vm_start_cancellation.py tests/api/test_async_lifecycle.py \
  tests/api/test_celesto_core.py tests/macos/test_vm_macos.py \
  tests/macos/test_facade_macos_desktop.py tests/windows/test_workspace.py \
  tests/host/test_setup.py
```

To repeat a candidate replay outside the checkout, use the matching installed
Python (the corresponding `installed314` environment covers 3.14):

```sh
/tmp/celesto-pidfd-installed313-20261130/bin/python -m pytest \
  "${CELESTO_WORKSPACE}/outputs/celesto-native-process-pidfd-20261130/installed-tests" \
  -k 'not production_code_does_not_import_private_core_extension'
```

The source-tree-only import scan is not relied on as installed evidence. No
assertion or checker was weakened to obtain these results. Final combined PR 2
completion still requires the dependency and integration gates above; its
production process guard stays False regardless of local test outcomes.
