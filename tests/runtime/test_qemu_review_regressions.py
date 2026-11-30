"""Review regressions, designed before the repairs.

Failure inventory: relay timeout leaves a stopped VM marked running; repeat stop
stops it twice; async cleanup blocks the loop or releases its claim on cancellation;
cgroup-only launch accepts a path as an identity; closed standard descriptors
replace inherited console/TAP handles; runtime writer failure loses diagnostics.
Fault injection covers cleanup/persistence failures that hardware E2E cannot
reliably force. Descriptor and console diagnostics use real disposable children.
"""

import asyncio
import json
import os
import subprocess
import sys
import threading
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from celesto.exceptions import CelestoError
from celesto.runtime.base import RuntimeLaunch
from celesto.types import NetworkConfig, SnapshotArtifacts, SnapshotInfo, VMConfig, VMState
from celesto.vm import CelestoManager, _start_bounded_console
from celesto.vm import __file__ as vm_file


@pytest.fixture
def manager(tmp_path: Path):
    kernel, disk = tmp_path / "kernel", tmp_path / "disk"
    kernel.touch()
    disk.touch()
    sdk = CelestoManager(data_dir=tmp_path / "state", backend="qemu")
    sdk.state.create_vm(
        VMConfig(vm_id="review-vm", kernel_path=kernel, rootfs_path=disk, backend="qemu")
    )
    sdk.state.update_vm(
        "review-vm",
        status=VMState.RUNNING,
        pid=12345,
        control_socket_path=tmp_path / "custom.sock",
        network=NetworkConfig(
            guest_ip="10.0.2.15", tap_device="qemu-user", guest_mac="52:54:00:00:00:01"
        ),
    )
    yield sdk
    sdk._qemu_console_relays.clear()
    sdk.close()


def test_stop_records_state_and_retries_only_pending_console(
    manager: CelestoManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = MagicMock()
    monkeypatch.setattr(manager, "_runtime_adapter_for_backend", lambda _backend: adapter)
    relay = MagicMock()
    relay.wait.side_effect = [subprocess.TimeoutExpired("console", 5), 0]
    manager._qemu_console_relays["review-vm"] = relay
    with pytest.raises(CelestoError, match="Console cleanup is still pending"):
        manager.stop("review-vm")
    info = manager.state.get_vm("review-vm")
    assert info.status == VMState.STOPPED and info.pid is None
    assert info.control_socket_path is None
    assert manager._qemu_console_relays["review-vm"] is relay
    assert manager.stop("review-vm").status == VMState.STOPPED
    adapter.stop.assert_called_once()
    assert relay.wait.call_count == 2 and not manager._qemu_console_relays


@pytest.mark.skipif(sys.platform != "linux", reason="descriptor inventory uses /proc")
def test_closed_console_log_fails_before_allocating_pipes(tmp_path: Path) -> None:
    log = (tmp_path / "closed.log").open("w")
    log.close()
    before = set(os.listdir("/proc/self/fd"))
    with pytest.raises(ValueError, match="closed file"):
        _start_bounded_console(log, 8 * 1024**2)
    assert set(os.listdir("/proc/self/fd")) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_start_with_pending_console_stays_stopped_and_can_recover(
    manager: CelestoManager, monkeypatch: pytest.MonkeyPatch, asynchronous: bool
) -> None:
    """A pre-launch cleanup timeout must not enter failed-launch rollback."""
    manager.state.update_vm("review-vm", status=VMState.STOPPED, clear_pid=True)
    relay = MagicMock()
    relay.wait.side_effect = subprocess.TimeoutExpired("console", 5)
    manager._qemu_console_relays["review-vm"] = relay
    adapter = MagicMock(async_start=AsyncMock(), async_stop=AsyncMock())
    adapter.start.side_effect = lambda info, **options: manager._start_qemu(
        info, options["log_path"]
    )

    async def start(info, **options):
        return await asyncio.to_thread(adapter.start, info, **options)

    adapter.async_start.side_effect = start
    monkeypatch.setattr(manager, "_runtime_adapter_for_backend", lambda _backend: adapter)
    monkeypatch.setattr(manager, "_find_qemu_binary", lambda: Path("/usr/bin/qemu-system-x86_64"))
    monkeypatch.setattr(manager, "_check_qemu_slirp_host_forward_ports", lambda _info: None)
    with pytest.raises(CelestoError, match="Console cleanup is still pending"):
        if asynchronous:
            await manager.async_start("review-vm")
        else:
            manager.start("review-vm")
    assert manager.state.get_vm("review-vm").status == VMState.STOPPED
    assert manager._qemu_console_relays["review-vm"] is relay
    adapter.start.assert_not_called()
    adapter.async_start.assert_not_awaited()

    relay.wait.side_effect = None
    relay.wait.return_value = 0
    stopped = await manager.async_stop("review-vm") if asynchronous else manager.stop("review-vm")
    assert stopped.status == VMState.STOPPED
    assert not manager._qemu_console_relays
    adapter.stop.assert_not_called()
    adapter.async_stop.assert_not_awaited()

    launch = RuntimeLaunch(pid=23456, status=VMState.RUNNING, control_socket_path=None)
    adapter.start.side_effect = None
    adapter.start.return_value = launch
    adapter.async_start.side_effect = None
    adapter.async_start.return_value = launch
    started = await manager.async_start("review-vm") if asynchronous else manager.start("review-vm")
    assert started.status == VMState.RUNNING and started.pid == launch.pid


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["stop", "start-preflight", "start-rollback", "delete"])
@pytest.mark.parametrize("cancel", [False, True])
@pytest.mark.parametrize("timeout", [False, True])
async def test_async_console_cleanup_owns_claim_until_worker_finishes(
    manager: CelestoManager,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    cancel: bool,
    timeout: bool,
) -> None:
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    entered, release = asyncio.Event(), threading.Event()

    def wait(**_kwargs):
        assert threading.get_ident() != loop_thread, "relay wait ran on event loop"
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5), "test did not release its owned worker"
        if timeout:
            raise subprocess.TimeoutExpired("console", 5)
        return 0

    relay = MagicMock()
    relay.wait.side_effect = wait
    manager._qemu_console_relays["review-vm"] = relay
    adapter = MagicMock(async_stop=AsyncMock(), async_start=AsyncMock())

    async def fail_start(*_args, **_kwargs):
        manager._qemu_console_relays["review-vm"] = relay
        raise CelestoError("launch failed")

    adapter.async_start.side_effect = fail_start
    if operation == "start-rollback":
        manager._qemu_console_relays.pop("review-vm")
    monkeypatch.setattr(manager, "_runtime_adapter_for_backend", lambda _backend: adapter)
    monkeypatch.setattr(manager, "_check_qemu_slirp_host_forward_ports", lambda _info: None)
    if operation in {"start-preflight", "start-rollback", "delete"}:
        manager.state.update_vm("review-vm", status=VMState.STOPPED, clear_pid=True)
        call = (
            manager.async_start("review-vm")
            if operation.startswith("start-")
            else manager.async_delete("review-vm")
        )
    else:
        call = manager.async_stop("review-vm")
    task = asyncio.create_task(call)
    waiter = asyncio.create_task(entered.wait())
    try:
        done, _ = await asyncio.wait({task, waiter}, timeout=3, return_when=asyncio.FIRST_COMPLETED)
        if task in done:
            task.result()
        assert waiter in done, "cleanup worker never started"
        if operation == "stop":
            info = manager.state.get_vm("review-vm")
            assert info.status == VMState.STOPPED and info.pid is None
        elif operation == "start-preflight":
            assert manager.state.get_vm("review-vm").status == VMState.STOPPED
            adapter.async_start.assert_not_awaited()
        if cancel:
            for _ in range(2):
                task.cancel()
                await asyncio.sleep(0)
            assert not task.done()
            with pytest.raises(CelestoError, match="busy"):
                manager.stop("review-vm")
        assert "review-vm" in manager._active_vm_operations
        release.set()
        done, _ = await asyncio.wait({task}, timeout=5)
        assert task in done, "operation did not finish after its worker was released"
        if cancel:
            with pytest.raises(asyncio.CancelledError):
                task.result()
        elif timeout and operation != "start-rollback":
            with pytest.raises(CelestoError, match="Console cleanup is still pending"):
                task.result()
        elif operation.startswith("start-"):
            with pytest.raises(CelestoError, match="launch failed"):
                task.result()
        elif operation == "stop":
            assert task.result().status == VMState.STOPPED
        else:
            assert task.result() is None
        if timeout:
            assert manager._qemu_console_relays["review-vm"] is relay
        assert not manager._active_vm_operations
    finally:
        release.set()
        waiter.cancel()
        done, _ = await asyncio.wait({task, waiter}, timeout=5)
        assert task in done and waiter in done, "test cleanup did not finish"
        with suppress(Exception, asyncio.CancelledError):
            task.result()
        with suppress(asyncio.CancelledError):
            waiter.result()


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("console_timeout", [False, True])
async def test_stop_persistence_failure_still_cleans_log_and_preserves_error(
    manager: CelestoManager,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    asynchronous: bool,
    console_timeout: bool,
) -> None:
    original = CelestoError("stopped state could not be saved")
    adapter = MagicMock(async_stop=AsyncMock())
    monkeypatch.setattr(manager, "_runtime_adapter_for_backend", lambda _backend: adapter)
    monkeypatch.setattr(manager.state, "update_vm", MagicMock(side_effect=original))
    log = (tmp_path / "stop.log").open("w")
    manager._log_files["qemu:review-vm"] = log
    relay = MagicMock()
    if console_timeout:
        relay.wait.side_effect = subprocess.TimeoutExpired("console", 5)
        manager._qemu_console_relays["review-vm"] = relay
    try:
        with pytest.raises(CelestoError, match="stopped state could not be saved") as caught:
            if asynchronous:
                await manager.async_stop("review-vm")
            else:
                manager.stop("review-vm")
        assert caught.value is original
        if console_timeout:
            relay.wait.assert_called_once()
            assert "Console cleanup is still pending" in " ".join(original.__notes__)
            assert manager._qemu_console_relays["review-vm"] is relay
        else:
            assert log.closed
    finally:
        log.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_error_state_stop_retries_console_without_stopping_runtime(
    manager: CelestoManager, monkeypatch: pytest.MonkeyPatch, asynchronous: bool
) -> None:
    manager.state.update_vm("review-vm", status=VMState.ERROR, clear_pid=True)
    relay = MagicMock()
    manager._qemu_console_relays["review-vm"] = relay
    adapter = MagicMock(async_stop=AsyncMock())
    monkeypatch.setattr(manager, "_runtime_adapter_for_backend", lambda _backend: adapter)
    result = await manager.async_stop("review-vm") if asynchronous else manager.stop("review-vm")
    assert result.status == VMState.ERROR
    relay.wait.assert_called_once()
    assert not manager._qemu_console_relays
    adapter.stop.assert_not_called()
    adapter.async_stop.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_failed_delete_preserves_tap_and_lease_until_console_is_reaped(
    manager: CelestoManager, monkeypatch: pytest.MonkeyPatch, asynchronous: bool
) -> None:
    info = manager.state.get_vm("review-vm")
    manager.state.update_vm(
        "review-vm",
        status=VMState.STOPPED,
        clear_pid=True,
        config=info.config.model_copy(update={"qemu_network": "tap"}),
    )
    manager.state.allocate_ip("review-vm", "tap42")
    lease = manager.state.get_ip_lease("review-vm")
    network = MagicMock(
        async_cleanup_all_local_port_forwards=AsyncMock(),
        async_remove_egress_rules=AsyncMock(),
        async_cleanup_nat_rules=AsyncMock(),
        async_cleanup_tap=AsyncMock(),
        async_remove_network_policy=AsyncMock(),
    )
    monkeypatch.setattr(manager, "network", network)
    relay = MagicMock()
    relay.wait.side_effect = subprocess.TimeoutExpired("console", 5)
    manager._qemu_console_relays["review-vm"] = relay
    with pytest.raises(CelestoError, match="Console cleanup is still pending"):
        if asynchronous:
            await manager.async_delete("review-vm")
        else:
            manager.delete("review-vm")
    assert manager.state.get_ip_lease("review-vm") == lease
    network.cleanup_tap.assert_not_called()
    network.async_cleanup_tap.assert_not_awaited()
    assert manager.state.get_vm("review-vm").status == VMState.STOPPED


@pytest.mark.asyncio
async def test_restore_cannot_replace_console_while_stop_owns_cleanup(
    manager: CelestoManager, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), threading.Event()

    def wait(**_options):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        return 0

    relay = MagicMock()
    relay.wait.side_effect = wait
    manager._qemu_console_relays["review-vm"] = relay
    info = manager.state.get_vm("review-vm")
    disk = tmp_path / "snapshot.qcow2"
    disk.touch()
    snapshot = SnapshotInfo(
        snapshot_id="review-snapshot",
        vm_id=info.vm_id,
        backend="qemu",
        vm_config=info.config,
        network_config=info.network,
        artifacts=SnapshotArtifacts(disk_path=disk),
        created_at=datetime.now(UTC),
    )
    monkeypatch.setattr(manager, "get_snapshot", lambda _id: snapshot)
    adapter = MagicMock(async_stop=AsyncMock())
    monkeypatch.setattr(manager, "_runtime_adapter_for_backend", lambda _backend: adapter)
    restore_adapter = MagicMock(side_effect=AssertionError("unguarded restore reached runtime"))
    monkeypatch.setattr(manager, "_runtime_adapter_for_snapshot", restore_adapter)
    task = asyncio.create_task(manager.async_stop("review-vm"))
    ready = asyncio.create_task(entered.wait())
    try:
        done, _ = await asyncio.wait({ready}, timeout=3)
        assert ready in done
        with pytest.raises(CelestoError, match="busy"):
            manager.restore_snapshot(snapshot.snapshot_id)
        restore_adapter.assert_not_called()
    finally:
        release.set()
        ready.cancel()
        done, _ = await asyncio.wait({task, ready}, timeout=5)
        assert task in done and ready in done
        with suppress(asyncio.CancelledError):
            ready.result()
        task.result()


@pytest.mark.parametrize("name", ["nested/name", "../other", "/absolute", "two words"])
def test_cgroup_only_launch_rejects_invalid_identity_before_io(
    manager: CelestoManager, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str
) -> None:
    manager._qemu_cgroup_root = tmp_path / "groups"
    info = manager.state.get_vm("review-vm").model_copy(update={"vm_id": name})
    monkeypatch.setattr(manager, "_find_qemu_binary", lambda: Path("/usr/bin/qemu-system-x86_64"))
    popen = MagicMock(side_effect=AssertionError("invalid identity reached launch"))
    monkeypatch.setattr("celesto.vm.subprocess.Popen", popen)
    with pytest.raises(CelestoError, match="Invalid QEMU computer identity"):
        manager._start_qemu(info, tmp_path / "must-not-exist.log")
    assert not (tmp_path / "must-not-exist.log").exists()
    popen.assert_not_called()


@pytest.mark.skipif(sys.platform != "linux", reason="TAP and descriptor receipts use Linux")
@pytest.mark.parametrize("mode", ["console-all", "console-output", "tap"])
def test_inherited_descriptors_survive_closed_standard_io(tmp_path: Path, mode: str) -> None:
    probe = r"""
import json, os, pathlib, struct, sys
sys.path.insert(0, sys.argv[1])
import celesto.vm as runtime
from celesto.runtime import _qemu_tap as tap
root, mode = pathlib.Path(sys.argv[2]), sys.argv[3]
receipt = {}
for fd in ((0, 1, 2) if mode != 'console-output' else (1, 2)):
    os.close(fd)
if mode == 'tap':
    import fcntl
    original_open = os.open
    tap.socket.if_nametoindex = lambda name: 42
    fcntl.ioctl = lambda fd, op, request: (
        struct.pack('I', 0) if op == 0x800454CF else struct.pack('16sH22x', b'tap42', 0))
    os.open = lambda path, flags: original_open('/dev/null', flags)
    fd = tap.open_qemu_tap('tap42')
    receipt = {'fd': fd, 'cloexec': not os.get_inheritable(fd)}
    os.close(fd)
else:
    with runtime._open_runtime_log(root / 'console.log', read_write=True) as log:
        relay = runtime._start_bounded_console(log, 8 * 1024**2)
        relay.stdin.write(b'closed standard descriptors\n')
        relay.stdin.close()
        receipt['exit'] = relay.wait(timeout=5)
        receipt['log'] = (root / 'console.log').read_text()
(root / 'fd-receipt.json').write_text(json.dumps(receipt))
os._exit(0)  # Standard streams were intentionally closed in this disposable child.
"""
    result = subprocess.run(
        [sys.executable, "-I", "-c", probe, str(Path(vm_file).parents[1]), str(tmp_path), mode],
        capture_output=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    receipt = json.loads((tmp_path / "fd-receipt.json").read_text())
    if mode == "tap":
        assert receipt["fd"] >= 3 and receipt["cloexec"], receipt
    else:
        assert receipt == {"exit": 0, "log": "closed standard descriptors\n"}


@pytest.mark.skipif(sys.platform != "linux", reason="real console child uses Unix pipes")
@pytest.mark.parametrize("failure", ["disk-full", "stderr-flood", "silent-exit"])
def test_console_failure_after_readiness_is_reported_with_bounded_tail(
    tmp_path: Path, failure: str
) -> None:
    probe = r'''
import errno, json, logging, os, pathlib, subprocess, sys, threading
sys.path.insert(0, sys.argv[1])
import celesto.vm as runtime
root, failure = pathlib.Path(sys.argv[2]), sys.argv[3]
reported, messages = threading.Event(), []
class Reports(logging.Handler):
    def emit(self, record):
        messages.append(record.getMessage())
        reported.set()
runtime.logger.addHandler(Reports())
original_popen = subprocess.Popen
worker = r"""
import errno, os, runpy, sys
script, failure = sys.argv[1:3]
def fail(fd, data, offset):
    if failure == 'silent-exit':
        os._exit(23)
    if failure == 'stderr-flood':
        remaining = 2 * 1024**2
        while remaining:
            remaining -= os.write(2, b'x' * min(4096, remaining))
    raise OSError(errno.ENOSPC, 'console fixture disk full')
os.pwrite = fail
sys.argv = [script, *sys.argv[3:]]
runpy.run_path(script, run_name='__main__')
"""
def launch(command, **options):
    return original_popen(
        [sys.executable, '-I', '-c', worker, command[2], failure, *command[3:]], **options)
runtime.subprocess.Popen = launch
with runtime._open_runtime_log(root / 'console.log', read_write=True) as log:
    relay = runtime._start_bounded_console(log, 8 * 1024**2, log_path=root / 'console.log')
    try:
        relay.stdin.write(b'trigger writer failure\n')
        relay.stdin.close()
        assert reported.wait(5), 'post-startup failure was silent'
        assert relay.wait(timeout=5) != 0
        for thread in threading.enumerate():
            if thread.name == f'celesto-console-errors-{relay.pid}':
                thread.join(timeout=5)
                assert not thread.is_alive()
        assert relay.stderr.closed
    finally:
        if not relay.stdin.closed:
            relay.stdin.close()
        if relay.poll() is None:
            relay.kill()
        relay.wait(timeout=5)
receipt = {'failure': failure, 'messages': messages,
           'log_bytes': (root / 'console.log').stat().st_size}
(root / 'runtime-diagnostic-receipt.json').write_text(json.dumps(receipt))
'''
    result = subprocess.run(
        [sys.executable, "-I", "-c", probe, str(Path(vm_file).parents[1]), str(tmp_path), failure],
        capture_output=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    receipt = json.loads((tmp_path / "runtime-diagnostic-receipt.json").read_text())
    assert len(receipt["messages"]) == 1, receipt
    message = receipt["messages"][0]
    assert "console.log" in message and "stopped unexpectedly" in message
    assert len(message) <= 4096 + len(str(tmp_path / "console.log")) + 150
    if failure != "silent-exit":
        assert "console fixture disk full" in message
    assert receipt["log_bytes"] == 0
