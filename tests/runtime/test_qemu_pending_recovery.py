"""Pending ownership regressions designed before the repair.

Failure inventory: refresh/liveness/wait reaps a pending child's handle and
rollback mistakes a reused numeric PID for that child; restore reconstructs an
already retired PID; close discards an unrecorded live launch after persistence
and rollback both fail; a failed recovery save prevents close from being retried.
Successfully recorded ordinary guests must still detach when the manager closes.

The public start/restore paths launch real Python children blocked on a pipe
owned by this test. Only hypervisor readiness/arguments and specific failures are
substituted. Every numeric signal after an owned child exits is trapped.
"""

import gc
import os
import shutil
import subprocess
import sys
import weakref
from contextlib import nullcontext, suppress
from datetime import UTC, datetime
from pathlib import Path

import pytest

from celesto.exceptions import CelestoError
from celesto.runtime.qemu import QemuRuntimeAdapter
from celesto.types import (
    NetworkConfig,
    SnapshotArtifacts,
    SnapshotInfo,
    SnapshotType,
    VMConfig,
    VMState,
)
from celesto.vm import CelestoManager


def finish_child(child: subprocess.Popen[bytes]) -> None:
    """Parent-owned EOF makes exit independent of sleeps or external signals."""
    if child.stdin is not None and not child.stdin.closed:
        child.stdin.close()
    try:
        child.wait(timeout=5)
    except subprocess.TimeoutExpired:
        child.kill()  # Only this fixture's retained, live child handle.
        child.wait(timeout=5)


@pytest.fixture
def owned_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    manager = CelestoManager(
        data_dir=tmp_path / "state", socket_dir=tmp_path / "sockets", backend="qemu"
    )
    disk = manager.disk_dir / "pending-vm.qcow2"
    disk.write_bytes(b"original owned disk")
    config = VMConfig(
        vm_id="pending-vm",
        boot_mode="firmware",
        backend="qemu",
        rootfs_path=disk,
        rootfs_format="qcow2",
    )
    network = NetworkConfig(
        tap_device="qemu-user", guest_mac="52:54:00:00:00:01", guest_ip="10.0.2.15"
    )
    manager.state.create_vm(config)
    manager.state.update_vm(config.vm_id, status=VMState.STOPPED, network=network)
    children: list[subprocess.Popen[bytes]] = []
    command = [sys.executable, "-I", "-c", "import os; os.read(0, 1)"]
    popen = subprocess.Popen

    def launch(argv, **options):
        if argv == command:
            options["stdin"] = subprocess.PIPE
            child = popen(argv, **options)
            children.append(child)
            return child
        return popen(argv, **options)

    monkeypatch.setattr("celesto.vm.subprocess.Popen", launch)
    monkeypatch.setattr("celesto.vm.build_qemu_argv", lambda *_args, **_kwargs: command)
    monkeypatch.setattr(manager, "_find_qemu_binary", lambda: Path(sys.executable))
    monkeypatch.setattr(manager, "_resolve_boot_args", lambda _info: "")
    monkeypatch.setattr(QemuRuntimeAdapter, "_wait_for_runtime", lambda *_args: None)
    monkeypatch.setattr(QemuRuntimeAdapter, "_copy_disk_standalone", staticmethod(shutil.copy2))
    monkeypatch.setattr(QemuRuntimeAdapter, "_client", lambda *_args: nullcontext(object()))
    try:
        yield manager, config, children
    finally:
        for child in children:
            finish_child(child)
        with suppress(Exception):
            manager.close()


@pytest.mark.parametrize("reaper", ["none", "refresh", "liveness", "wait", "adapter-retired"])
def test_restore_metadata_failure_never_signals_reaped_child_pid(
    owned_runtime, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, reaper: str
) -> None:
    manager, config, children = owned_runtime
    saved = tmp_path / "snapshot.qcow2"
    saved.write_bytes(b"owned snapshot disk")
    manager.state.create_snapshot(
        SnapshotInfo(
            snapshot_id="pending-snapshot",
            vm_id=config.vm_id,
            backend="qemu",
            artifacts=SnapshotArtifacts(disk_path=saved),
            vm_config=config,
            network_config=manager.state.get_vm(config.vm_id).network,
            created_at=datetime.now(UTC),
            snapshot_type=SnapshotType.DISK,
        )
    )
    original = OSError("snapshot metadata could not be saved")
    signals: list[tuple[int, int]] = []
    numeric_live = True
    wait_for_process = manager._wait_for_process

    def reused_numeric_pid(pid: int, sig: int) -> None:
        nonlocal numeric_live
        assert pid == children[0].pid, "fixture must never target another process"
        if sig:
            signals.append((pid, int(sig)))
            numeric_live = False
        elif not numeric_live:
            raise ProcessLookupError(pid)

    # The restore adapter captures these helpers before the persistence hook.
    monkeypatch.setattr(manager, "_kill_process", lambda pid: signals.append((pid, 9)))
    monkeypatch.setattr(manager, "_wait_for_process", lambda *_args: None)
    monkeypatch.setattr(manager, "_is_zombie_process", lambda _pid: False)

    def fail_metadata(*_args):
        child = children[0]
        current = manager.state.get_vm(config.vm_id)
        assert manager._process_handles[child.pid] is child
        finish_child(child)
        if reaper == "refresh":
            refreshed = manager.refresh_status(current)
            assert refreshed.status == VMState.ERROR and refreshed.pid is None
        elif reaper == "liveness":
            assert not manager._is_process_running(child.pid)
        elif reaper == "wait":
            wait_for_process(child.pid, 0.01)
        elif reaper == "adapter-retired":
            # Model runtime cleanup completing before its caller saves metadata.
            manager._runtime_adapter_for_backend("qemu").stop(current, timeout=0.01)
            assert manager._unrecorded_public_launches[config.vm_id].pid is None
        monkeypatch.setattr(os, "kill", reused_numeric_pid)
        raise original

    monkeypatch.setattr(manager.state, "mark_snapshot_restored", fail_metadata)
    with pytest.raises(OSError, match="snapshot metadata") as caught:
        manager.restore_snapshot("pending-snapshot")
    assert caught.value is original
    assert not signals, f"rollback signalled retired numeric identity: {signals}"
    assert config.rootfs_path.read_bytes() == b"original owned disk"
    assert config.vm_id not in manager._unrecorded_public_launches
    assert children[0].pid not in manager._process_handles


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("recovery_save_fails", [False, True], ids=["stop-retry", "save-retry"])
async def test_close_retries_unrecorded_ordinary_launch(
    owned_runtime,
    monkeypatch: pytest.MonkeyPatch,
    asynchronous: bool,
    recovery_save_fails: bool,
) -> None:
    manager, config, children = owned_runtime
    publication_error = OSError("launch inventory could not be saved")
    stop_error = OSError("owned child is still live")
    update_vm = manager.state.update_vm

    def refuse_launch(vm_id, **changes):
        if changes.get("pid") is not None:
            raise publication_error
        return update_vm(vm_id, **changes)

    def refuse_stop(*_args, **_kwargs):
        raise stop_error

    with monkeypatch.context() as failure:
        failure.setattr(manager.state, "update_vm", refuse_launch)
        failure.setattr(QemuRuntimeAdapter, "stop", refuse_stop)
        with pytest.raises(OSError) as start_failure:
            if asynchronous:
                await manager.async_start(config.vm_id)
            else:
                manager.start(config.vm_id)
        child = children[0]
        assert child.poll() is None
        assert manager._unrecorded_public_launches[config.vm_id].pid == child.pid
        assert manager._process_handles[child.pid] is child
        assert manager.state.get_vm(config.vm_id).pid is None
        with pytest.raises(OSError, match="owned child is still live"):
            manager.close()
        assert not manager._closed
        assert child.poll() is None
        assert manager._process_handles[child.pid] is child
        assert manager._unrecorded_public_launches[config.vm_id].pid == child.pid

    if recovery_save_fails:
        recovery_error = OSError("recovered inventory could not be saved")

        def refuse_recovery(vm_id, **changes):
            if changes.get("clear_pid"):
                raise recovery_error
            return update_vm(vm_id, **changes)

        with monkeypatch.context() as failure:
            failure.setattr(manager.state, "update_vm", refuse_recovery)
            with pytest.raises(OSError, match="recovered inventory") as caught:
                manager.close()
            assert caught.value is recovery_error
        assert not manager._closed
        assert child.poll() is not None
        assert child.pid not in manager._process_handles
        assert manager._unrecorded_public_launches[config.vm_id].pid is None

        def retired_signal(*_args, **_kwargs):
            raise AssertionError("close retry signalled an already retired child")

        monkeypatch.setattr(os, "kill", retired_signal)
        monkeypatch.setattr(QemuRuntimeAdapter, "stop", retired_signal)

    manager.close()
    assert manager._closed
    assert child.poll() is not None
    assert not manager._process_handles
    assert config.vm_id not in manager._unrecorded_public_launches
    assert start_failure.value is publication_error
    assert "owned child is still live" in " ".join(publication_error.__notes__)


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
async def test_close_still_detaches_successfully_recorded_ordinary_guest(
    owned_runtime, asynchronous: bool
) -> None:
    manager, config, children = owned_runtime
    started = (
        await manager.async_start(config.vm_id) if asynchronous else manager.start(config.vm_id)
    )
    assert started.pid == children[0].pid
    assert not manager._unrecorded_public_launches
    manager.close()
    assert manager._closed
    assert children[0].poll() is None
    assert not manager._process_handles


@pytest.mark.parametrize("reaper", ["liveness", "wait"])
def test_completed_handle_without_pending_ownership_is_released(owned_runtime, reaper: str) -> None:
    manager, config, children = owned_runtime
    started = manager.start(config.vm_id)
    child = children[0]
    finish_child(child)
    assert not manager._unrecorded_public_launches
    if reaper == "liveness":
        assert not manager._is_process_running(child.pid)
    else:
        manager._wait_for_process(child.pid, 0.01)
    assert child.pid not in manager._process_handles
    assert manager.refresh_status(started).status == VMState.ERROR


@pytest.mark.parametrize("reaper", ["none", "refresh", "wait"])
def test_restore_preserves_owned_replacement_at_reused_pid(
    owned_runtime, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, reaper: str
) -> None:
    manager, config, children = owned_runtime
    replacement_disk = manager.disk_dir / "replacement-vm.qcow2"
    replacement_disk.write_bytes(b"separate owned replacement disk")
    replacement_config = config.model_copy(
        update={"vm_id": "replacement-vm", "rootfs_path": replacement_disk}
    )
    manager.state.create_vm(replacement_config)
    manager.state.update_vm(
        replacement_config.vm_id,
        status=VMState.STOPPED,
        network=manager.state.get_vm(config.vm_id).network,
    )
    replacement_info = manager.start(replacement_config.vm_id)
    replacement = children[0]
    saved = tmp_path / "snapshot.qcow2"
    saved.write_bytes(b"owned snapshot disk")
    manager.state.create_snapshot(
        SnapshotInfo(
            snapshot_id="replacement-snapshot",
            vm_id=config.vm_id,
            backend="qemu",
            artifacts=SnapshotArtifacts(disk_path=saved),
            vm_config=config,
            network_config=manager.state.get_vm(config.vm_id).network,
            created_at=datetime.now(UTC),
            snapshot_type=SnapshotType.DISK,
        )
    )
    original = OSError("snapshot metadata could not be saved")
    signals: list[tuple[int, int]] = []

    def trap_numeric_signal(pid: int, sig: int) -> None:
        assert pid in {children[-1].pid, replacement.pid}
        if sig:
            signals.append((pid, int(sig)))
            raise OSError("fixture blocked signal against replacement child")

    def fail_metadata(*_args):
        old_child = children[-1]
        current = manager.state.get_vm(config.vm_id)
        finish_child(old_child)
        # A different VM's owned Popen now occupies the old numeric lookup slot.
        # Its real PID is distinct so the test never depends on OS PID recycling.
        manager._process_handles[old_child.pid] = replacement
        monkeypatch.setattr(os, "kill", trap_numeric_signal)
        monkeypatch.setattr(manager, "_is_zombie_process", lambda _pid: False)
        if reaper == "refresh":
            manager.refresh_status(current)
        elif reaper == "wait":
            manager._wait_for_process(old_child.pid, 0.01)
        raise original

    monkeypatch.setattr(manager.state, "mark_snapshot_restored", fail_metadata)
    with pytest.raises(OSError, match="snapshot metadata") as caught:
        manager.restore_snapshot("replacement-snapshot")
    assert caught.value is original
    assert not signals, f"restore signalled a replacement process: {signals}"
    assert replacement.poll() is None
    assert manager.refresh_status(replacement_info).status == VMState.RUNNING
    assert config.rootfs_path.read_bytes() == b"original owned disk"


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
async def test_close_retries_log_cleanup_after_pending_child_stops(
    owned_runtime, monkeypatch: pytest.MonkeyPatch, asynchronous: bool
) -> None:
    manager, config, children = owned_runtime
    update_vm = manager.state.update_vm

    def refuse_publication(vm_id, **changes):
        if changes.get("pid") is not None:
            raise OSError("launch inventory could not be saved")
        return update_vm(vm_id, **changes)

    def refuse_stop(*_args, **_kwargs):
        raise OSError("owned child is still live")

    with monkeypatch.context() as failure:
        failure.setattr(manager.state, "update_vm", refuse_publication)
        failure.setattr(QemuRuntimeAdapter, "stop", refuse_stop)
        with pytest.raises(OSError):
            if asynchronous:
                await manager.async_start(config.vm_id)
            else:
                manager.start(config.vm_id)

    original_cleanup = manager._close_runtime_log
    cleanup_error = OSError("runtime log cleanup could not finish")
    attempts = 0

    def retryable_cleanup(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        assert children[0].poll() is not None, "log cleanup preceded child retirement"
        if attempts == 1:
            raise cleanup_error
        return original_cleanup(*args, **kwargs)

    monkeypatch.setattr(manager, "_close_runtime_log", retryable_cleanup)
    with pytest.raises(OSError, match="runtime log cleanup") as caught:
        manager.close()
    assert caught.value is cleanup_error
    assert not manager._closed
    assert config.vm_id in manager._unrecorded_public_launches

    def forbid_retired_signal(*_args):
        raise AssertionError("cleanup retry signalled a retired child")

    monkeypatch.setattr(os, "kill", forbid_retired_signal)
    manager.close()
    assert attempts == 2
    assert manager._closed
    assert not manager._unrecorded_public_launches


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
async def test_successful_publication_releases_completed_pending_child_handle(
    owned_runtime, monkeypatch: pytest.MonkeyPatch, asynchronous: bool
) -> None:
    manager, config, children = owned_runtime
    update_vm = manager.state.update_vm

    def child_exits_before_publication(vm_id, **changes):
        if changes.get("pid") is not None:
            finish_child(children[0])
            assert not manager._is_process_running(children[0].pid)
        return update_vm(vm_id, **changes)

    monkeypatch.setattr(manager.state, "update_vm", child_exits_before_publication)
    if asynchronous:
        await manager.async_start(config.vm_id)
    else:
        manager.start(config.vm_id)
    # This child is already reaped, so the fixture no longer needs to own it.
    reference = weakref.ref(children.pop())
    gc.collect()
    assert reference() is None, "successful publication retained a completed process handle"
    assert not manager._unrecorded_public_launches


@pytest.mark.parametrize("recovery_failure", ["state", "log", "delete"])
def test_restore_keeps_retired_recovery_pending_until_cleanup_succeeds(
    owned_runtime, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, recovery_failure: str
) -> None:
    manager, config, children = owned_runtime
    saved = tmp_path / "snapshot.qcow2"
    saved.write_bytes(b"owned snapshot disk")
    manager.state.create_snapshot(
        SnapshotInfo(
            snapshot_id="cleanup-snapshot",
            vm_id=config.vm_id,
            backend="qemu",
            artifacts=SnapshotArtifacts(disk_path=saved),
            vm_config=config,
            network_config=manager.state.get_vm(config.vm_id).network,
            created_at=datetime.now(UTC),
            snapshot_type=SnapshotType.DISK,
        )
    )
    original = OSError("snapshot metadata could not be saved")
    recovery_error = CelestoError(f"restore recovery {recovery_failure} cleanup failed")
    update_vm, close_log = manager.state.update_vm, manager._close_runtime_log
    delete_vm = manager.state.delete_vm
    if recovery_failure == "delete":
        # A saved snapshot can recreate its original computer after deletion.
        delete_vm(config.vm_id)
    recovery_saves = log_cleanups = 0
    fail_recovery = True
    signals: list[tuple[int, int]] = []

    def trap_retired_signal(pid: int, sig: int) -> None:
        assert pid == children[0].pid
        if sig:
            signals.append((pid, int(sig)))
            raise AssertionError("restore recovery signalled a retired numeric PID")

    def fail_metadata(*_args):
        finish_child(children[0])
        monkeypatch.setattr(os, "kill", trap_retired_signal)
        raise original

    def save_recovery(vm_id, **changes):
        nonlocal recovery_saves
        if changes.get("status") == VMState.ERROR:
            recovery_saves += 1
            if recovery_failure == "state" and fail_recovery:
                raise recovery_error
        return update_vm(vm_id, **changes)

    def cleanup_log(*args, **kwargs):
        nonlocal log_cleanups
        log_cleanups += 1
        assert children[0].poll() is not None
        if recovery_failure == "log" and fail_recovery:
            raise recovery_error
        return close_log(*args, **kwargs)

    def delete_recreated_row(vm_id):
        if fail_recovery:
            raise recovery_error
        return delete_vm(vm_id)

    monkeypatch.setattr(manager.state, "mark_snapshot_restored", fail_metadata)
    monkeypatch.setattr(manager.state, "update_vm", save_recovery)
    monkeypatch.setattr(manager, "_close_runtime_log", cleanup_log)
    if recovery_failure == "delete":
        monkeypatch.setattr(manager.state, "delete_vm", delete_recreated_row)
    with pytest.raises(OSError, match="snapshot metadata") as caught:
        manager.restore_snapshot("cleanup-snapshot")
    retained = manager._unrecorded_public_launches.get(config.vm_id)
    notes = " ".join(getattr(caught.value, "__notes__", []))
    if recovery_failure != "delete":
        assert config.rootfs_path.read_bytes() == b"original owned disk"
    fail_recovery = False
    manager.close()
    assert manager._closed
    assert caught.value is original
    assert str(recovery_error) in notes
    assert retained is not None and retained.pid is None and retained.status == VMState.ERROR
    assert not signals, f"restore cleanup signalled a retired numeric identity: {signals}"
    if recovery_failure != "delete":
        assert recovery_saves == 2
    else:
        recovered = manager.state.get_vm(config.vm_id)
        assert recovered.status == VMState.ERROR and recovered.pid is None
    if recovery_failure == "log":
        assert log_cleanups == 2, "close skipped the failed restore's runtime cleanup"
    assert config.vm_id not in manager._unrecorded_public_launches
