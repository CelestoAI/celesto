# Optional QEMU launch controls

Celesto can use additional launch controls when a Linux pool operator has prepared the matching system policies and resource limits. Ordinary SDK users do not need a pool helper, extra privileges, or a different setup. These controls stay off unless the operator explicitly supplies the private launch options.

## Existing SDK behavior

Normal constructors, QEMU networking, start/stop/delete, snapshots, and detached computers keep their existing behavior. The existing `_qemu_apparmor_profile` option still selects one prepared AppArmor policy, which limits the files and operations QEMU can access. Service environment variables alone do not turn on these options for a standalone SDK caller.

The extra options are an internal integration contract for a prepared Linux pool. They are not public configuration for customer workloads and must not be copied into guest code.

## Prepared pool contract

| Option | Required preparation | Behavior |
| --- | --- | --- |
| `_qemu_per_vm_confinement=True` | Existing AppArmor profile prefix and an already owned TAP network interface | Selects a policy named with the computer ID and passes only its opened network descriptor to QEMU. |
| `_qemu_cgroup_root=Path(...)` | Root-owned per-computer resource groups and `/usr/local/sbin/celesto-pool-vm-helper` | Runs a small launcher that asks the trusted helper to join the assigned group before executing QEMU. |
| `_qemu_deadline_epoch=...` | The resource-group option and an operator-owned absolute expiry | Refuses execution after that deadline, including after helper work. The external pool must also enforce expiry for an already running computer. |
| `_qemu_log_limit_bytes=...` | At least 8 MiB of retention | Starts a detached console writer that keeps the initial 4 MiB used for SSH identity and a bounded recent tail. When a resource group is configured, the writer joins the same group. |

The SDK does not install the helper, grant sudo access, create policies or resource groups, or activate host-wide isolation. Missing preparation causes an opted-in launch to fail. Installed helper behavior, AppArmor enforcement, resource limits, network policy, and deadline enforcement require separate integration qualification.

The launcher keeps the tracked process ID across execution. It closes unrelated descriptors and uses the existing clean environment when an AppArmor policy is selected. Both confinement and resource-group-only launches validate the computer identity before using it in a path. The inherited network descriptor requests supported virtual network headers, matching QEMU's default attachment mode. The trusted helper receives only the computer identity, launcher PID, and process start time; the SDK does not request permission to write shared resource-group ancestors.

## Console ownership and cleanup

Each bounded-console boot publishes a fresh private log inode, so output from an older detached writer cannot overwrite a later boot. Root preserves the validated owner's user and group IDs before publishing the file. A failed ownership transfer keeps the original file and its contents. An ordinary owner retains the normal group of the fresh file, including when the old file's group is no longer assignable.

Each bounded console uses one background diagnostic reader in the SDK process. It retains at most 4 KiB of error output and logs an unexpected writer exit with the affected log path. It also reaps the writer, without retaining the manager or its log handle. Closing the manager leaves successfully recorded ordinary computers and their writers running. It retries cleanup for unrecorded launches; if cleanup fails, close reports the failure and can be retried.

Stopping a computer records it as stopped before waiting for its console writer. If cleanup times out, the writer remains tracked; repeating stop retries cleanup without stopping the computer again, including after a failed start or restore leaves an error state. Delete reaps the writer before removing its network interface or releasing its address. A new launch must finish pending cleanup before replacing the tracked writer; a cleanup timeout preserves its existing state so cleanup can be retried.

Async cleanup waits in a worker and retains its lifecycle claim through cancellation. Cancellation is propagated after the worker finishes, with cleanup failures logged separately. Start and restore keep their original error when console cleanup also fails. Stop still attempts console cleanup if saving its stopped state fails.

Managers using the same local inventory coordinate through per-computer file locks, including across CLI processes. Creation holds an exclusive lock through disk preparation, network setup and rollback. Start, pause, resume, stop, delete, snapshots that can pause the computer, and restore also require exclusive access. A conflicting lifecycle command reports that the computer is busy and gives a retry command.

Live-only backups can run alongside network repair. Repairs run one at a time and wait up to 30 seconds by default for access. When waiting for SSH, that wait counts against the SSH timeout. A synchronous repair called on an active event loop reports contention immediately to avoid blocking the operation that needs to finish. QEMU slirp skips the repair lock.

Celesto retains lock files after operations so all processes keep locking the same file. Closing a lock releases it. Custom inventories should provide the same `operation_lock_dir` path to every manager. Older inventories without this property coordinate only within a shared data directory. When Celesto runs under sudo, newly created locks belong to the invoking account.

Disk rollback waits until the runtime is confirmed stopped, including when restore is interrupted. If stopping fails, the manager retains its process identity and files for stop/delete retry. The computer remains in an error state after stop succeeds, so a second start cannot use an unfinished restore; retry the snapshot restore or delete the computer. If saving that error state fails, the manager continues to block start until stop/delete retries finish saving it. A failed restore that created a new computer retains its row and files while console cleanup is pending.

An unrecorded QEMU launch retains its original process handle under the computer's identity until publication or cleanup finishes. Status refresh and process waiting can reap that child without losing this ownership. Rollback uses the original handle even if another computer has since reused its numeric process ID. A retired process ID is not reconstructed from the earlier launch result.

## Verification and limits

Ordinary QEMU starts retain pending ownership through the manager's state save,
including async starts. Cleanup uses the original child process handle while
it is available. Once exit is confirmed, the pending record drops its PID but
keeps the remaining cleanup information, so retrying cleanup cannot signal a
new process with the old PID. Interrupted cleanup and failed state saves keep
that recovery record until cleanup and persistence finish. Existing detached
process recovery still uses its previous PID-based path.

The [QEMU manager tests](../../tests/vm/test_vm_qemu.py) cover existing networking/AppArmor launches and the opted-in descriptor and environment contract. The [launcher tests](../../tests/runtime/test_qemu_launch_shim.py) cover preflight refusal, deadlines, process identity, and assigned group membership. Helper refusal is covered separately by the [startup diagnostics tests](../../tests/runtime/test_qemu_console_diagnostics.py).

The [bridge E2E test](../../tests/e2e/test_bridge_networking.py) boots and snapshots QEMU through ordinary network attachment, then restores that memory snapshot with an inherited descriptor opened by the production helper. It checks supported header flags, restored guest execution and network connectivity, and writes a JSON receipt for CI artifacts.

The console [startup](../../tests/runtime/test_qemu_console_startup.py), [relay](../../tests/runtime/test_qemu_console_relay.py), [identity](../../tests/runtime/test_qemu_console_identity.py), [diagnostics](../../tests/runtime/test_qemu_console_diagnostics.py), and [cleanup](../../tests/runtime/test_qemu_console_cleanup.py) tests exercise actual child processes and produce repeatable receipts. Root-only file-ownership cases need an isolated test container; they must not change host users or request interactive sudo.

These local tests do not establish deployed helper compatibility, hardware isolation, or production readiness. The security integration can remain unactivated while the SDK continues to serve ordinary local and cloud workflows.
