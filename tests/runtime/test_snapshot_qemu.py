# Copyright 2026 Celesto AI
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""QEMU snapshot lifecycle regression tests."""

import asyncio
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal
from unittest.mock import MagicMock, patch

import pytest

from celesto.exceptions import (
    CelestoError,
    OperationTimeoutError,
    QemuDirtyBitmapStateError,
    VMNotFoundError,
)
from celesto.qmp import QMPDirtyBitmap, QMPJobFailedError, QMPJobTimeoutError
from celesto.runtime.base import QemuDirtyBitmapBackup, RuntimeLaunch
from celesto.runtime.qemu import (
    _QEMU_BLOCK_NODE_NAME_MAX,
    QemuRuntimeAdapter,
    _live_backup_identifiers,
)
from celesto.types import (
    GuestOS,
    NetworkConfig,
    SnapshotArtifacts,
    SnapshotCapturePolicy,
    SnapshotInfo,
    SnapshotType,
    VMConfig,
    VMInfo,
    VMState,
    VsockConfig,
)
from celesto.vm import CelestoManager, _start_bounded_console


@pytest.fixture
def qemu_smol_vm(tmp_path: Path) -> CelestoManager:
    """Create a QEMU-backed manager with mocked networking."""
    sdk = CelestoManager(
        data_dir=tmp_path / "data",
        socket_dir=tmp_path / "sockets",
        backend="qemu",
    )
    sdk.network = MagicMock()
    sdk.network.generate_mac.return_value = "AA:FC:00:00:00:01"
    return sdk


@pytest.fixture
def qemu_config(tmp_path: Path) -> VMConfig:
    """Create a sample QEMU VM config."""
    kernel = tmp_path / "vmlinux"
    rootfs = tmp_path / "rootfs.ext4"
    kernel.touch()
    rootfs.write_text("rootfs-data")
    return VMConfig(
        vm_id="vm001",
        vcpu_count=2,
        memory=512,
        kernel_path=kernel,
        rootfs_path=rootfs,
        backend="qemu",
        boot_args="console=ttyAMA0 reboot=k panic=1 init=/init",
    )


@pytest.fixture(autouse=True)
def _mock_qcow2_inspection_for_fake_snapshot_disks(
    request: pytest.FixtureRequest,
) -> Iterator[None]:
    """Keep mocked snapshot lifecycle tests independent of host qemu-img."""
    real_qemu_img_tests = {
        "test_full_snapshot_copy_preserves_internal_snapshot_on_backed_overlay",
        "test_full_snapshot_copy_requires_qemu_img",
        "test_restored_full_snapshot_disk_survives_snapshot_dir_delete",
        "test_restore_qemu_snapshot_removes_replaced_disk_sidecars",
        "test_async_delete_qemu_vm_removes_restored_backing_sidecars",
        "test_delete_qemu_vm_removes_restored_backing_sidecars",
    }
    if request.node.name in real_qemu_img_tests:
        yield
        return

    with patch.object(QemuRuntimeAdapter, "_qcow2_backing_file_required", return_value=None):
        yield


def _create_qemu_vm(sdk: CelestoManager, config: VMConfig) -> None:
    with patch.object(CelestoManager, "_create_qemu_overlay_disk") as mock_convert:
        mock_convert.side_effect = lambda source, target, **_kwargs: target.write_text(
            "managed-qcow2"
        )
        sdk.create(config)


def _running_qemu_vm(sdk: CelestoManager, config: VMConfig, tmp_path: Path) -> Path:
    _create_qemu_vm(sdk, config)
    control_socket_path = tmp_path / "sockets" / "qmp-vm001.sock"
    control_socket_path.parent.mkdir(parents=True, exist_ok=True)
    control_socket_path.touch()
    sdk.state.update_vm(
        "vm001",
        status=VMState.RUNNING,
        pid=12345,
        control_socket_path=control_socket_path,
    )
    return control_socket_path


def _mock_qmp_client() -> MagicMock:
    client = MagicMock()
    client.__enter__.return_value = client
    client.__exit__.return_value = False
    return client


def test_qemu_dirty_bitmap_lifecycle_is_public_and_idempotent(
    qemu_smol_vm: CelestoManager,
    qemu_config: VMConfig,
    tmp_path: Path,
) -> None:
    _running_qemu_vm(qemu_smol_vm, qemu_config, tmp_path)
    client = _mock_qmp_client()
    client.query_dirty_bitmaps.side_effect = [
        [
            QMPDirtyBitmap(
                name="celesto-chain0",
                recording=True,
                busy=False,
                persistent=True,
                inconsistent=False,
                granularity=65536,
                dirty_bytes=131072,
            )
        ],
        [
            QMPDirtyBitmap(
                name="celesto-chain0",
                recording=True,
                busy=False,
                persistent=True,
                inconsistent=False,
                granularity=65536,
                dirty_bytes=131072,
            )
        ],
        [],
    ]

    with patch("celesto.runtime.qemu.QMPClient", return_value=client):
        status = qemu_smol_vm.get_qemu_dirty_bitmap("vm001", "celesto-chain0")
        removed = qemu_smol_vm.remove_qemu_dirty_bitmap("vm001", "celesto-chain0")
        missing = qemu_smol_vm.remove_qemu_dirty_bitmap("vm001", "celesto-chain0")

    assert status is not None
    assert status.name == "celesto-chain0"
    assert status.granularity_bytes == 65536
    assert status.dirty_bytes == 131072
    assert removed is True
    assert missing is False
    client.remove_dirty_bitmap.assert_called_once_with("rootdisk0", "celesto-chain0")


def test_qemu_dirty_bitmap_removal_rejects_busy_bitmap(
    qemu_smol_vm: CelestoManager,
    qemu_config: VMConfig,
    tmp_path: Path,
) -> None:
    _running_qemu_vm(qemu_smol_vm, qemu_config, tmp_path)
    client = _mock_qmp_client()
    client.query_dirty_bitmaps.return_value = [
        QMPDirtyBitmap(
            name="celesto-chain0",
            recording=True,
            busy=True,
            persistent=True,
            inconsistent=False,
            granularity=65536,
            dirty_bytes=0,
        )
    ]

    with (
        patch("celesto.runtime.qemu.QMPClient", return_value=client),
        pytest.raises(QemuDirtyBitmapStateError) as exc_info,
    ):
        qemu_smol_vm.remove_qemu_dirty_bitmap("vm001", "celesto-chain0")

    assert exc_info.value.reason == "busy"
    client.remove_dirty_bitmap.assert_not_called()


def test_qemu_dirty_bitmap_removal_tolerates_already_removed_race(
    qemu_smol_vm: CelestoManager,
    qemu_config: VMConfig,
    tmp_path: Path,
) -> None:
    _running_qemu_vm(qemu_smol_vm, qemu_config, tmp_path)
    client = _mock_qmp_client()
    client.query_dirty_bitmaps.return_value = [
        QMPDirtyBitmap(
            name="celesto-chain0",
            recording=True,
            busy=False,
            persistent=True,
            inconsistent=False,
            granularity=65536,
            dirty_bytes=0,
        )
    ]
    client.remove_dirty_bitmap.side_effect = CelestoError(
        "bitmap not found",
        {"desc": "Dirty bitmap 'celesto-chain0' not found"},
    )

    with patch("celesto.runtime.qemu.QMPClient", return_value=client):
        assert qemu_smol_vm.remove_qemu_dirty_bitmap("vm001", "celesto-chain0") is False

    client.remove_dirty_bitmap.assert_called_once_with("rootdisk0", "celesto-chain0")


def test_dirty_bitmap_state_error_preserves_canonical_details_and_recovery() -> None:
    error = QemuDirtyBitmapStateError(
        "vm001",
        "celesto-chain0",
        "missing",
        details={"vm_id": "wrong", "reason": "busy"},
        recovery_command="celesto computer snapshot create vm001 --snapshot-type disk",
    )

    assert error.details["vm_id"] == "vm001"
    assert error.details["bitmap_name"] == "celesto-chain0"
    assert error.details["reason"] == "missing"
    assert error.details["recovery_command"] == (
        "celesto computer snapshot create vm001 --snapshot-type disk"
    )
    assert "celesto-chain0" in str(error)
    assert "celesto computer snapshot create vm001" in str(error)


def test_full_snapshot_copy_preserves_internal_snapshot_on_backed_overlay(
    tmp_path: Path,
) -> None:
    """Full QEMU snapshot copies must keep internal VM-state snapshot tags."""
    qemu_img = shutil.which("qemu-img")
    if qemu_img is None:
        pytest.skip("qemu-img is not installed")

    base = tmp_path / "base.qcow2"
    overlay = tmp_path / "overlay.qcow2"
    dest = tmp_path / "snapshot" / "disk.qcow2"
    dest.parent.mkdir()
    subprocess.run([qemu_img, "create", "-f", "qcow2", str(base), "10M"], check=True)
    subprocess.run(
        [qemu_img, "create", "-f", "qcow2", "-b", str(base), "-F", "qcow2", str(overlay)],
        check=True,
    )
    subprocess.run([qemu_img, "snapshot", "-c", "snap-001", str(overlay)], check=True)

    QemuRuntimeAdapter._copy_disk_standalone(overlay, dest)

    snapshots = subprocess.run(
        [qemu_img, "snapshot", "-l", str(dest)],
        capture_output=True,
        text=True,
        check=True,
    )
    info = subprocess.run(
        [qemu_img, "info", "--output=json", str(dest)],
        capture_output=True,
        text=True,
        check=True,
    )
    backing_path = Path(json.loads(info.stdout)["full-backing-filename"])
    assert "snap-001" in snapshots.stdout
    assert backing_path.parent == dest.parent
    assert backing_path.exists()


def test_full_snapshot_copy_requires_qemu_img(tmp_path: Path) -> None:
    """Full snapshots must fail rather than shallow-copy when disk layout is unknown."""
    source = tmp_path / "disk.qcow2"
    dest = tmp_path / "snapshot.qcow2"
    source.touch()

    with (
        patch("celesto.runtime.qemu.which", return_value=None),
        pytest.raises(CelestoError, match="qemu-img") as exc_info,
    ):
        QemuRuntimeAdapter._copy_disk_standalone(source, dest)

    message = str(exc_info.value)
    assert "sudo apt-get install -y qemu-utils" in message
    assert "sudo dnf install -y qemu-img" in message
    assert "sudo yum install -y qemu-img" in message
    assert "sudo pacman -S --needed qemu-base" in message
    assert not dest.exists()


def test_restored_full_snapshot_disk_survives_snapshot_dir_delete(tmp_path: Path) -> None:
    """Restored full snapshot disks should not depend on the snapshot directory."""
    qemu_img = shutil.which("qemu-img")
    if qemu_img is None:
        pytest.skip("qemu-img is not installed")

    source_dir = tmp_path / "source"
    snapshot_dir = tmp_path / "snap"
    disk_dir = tmp_path / "data" / "disks"
    source_dir.mkdir()
    snapshot_dir.mkdir()
    disk_dir.mkdir(parents=True)
    base = source_dir / "base.qcow2"
    overlay = source_dir / "overlay.qcow2"
    snapshot_disk = snapshot_dir / "disk.qcow2"
    restore_disk = disk_dir / "vm001.qcow2.restore-test"
    managed_disk = disk_dir / "vm001.qcow2"
    subprocess.run([qemu_img, "create", "-f", "qcow2", str(base), "10M"], check=True)
    subprocess.run(
        [qemu_img, "create", "-f", "qcow2", "-b", str(base), "-F", "qcow2", str(overlay)],
        check=True,
    )
    subprocess.run([qemu_img, "snapshot", "-c", "snap-001", str(overlay)], check=True)
    QemuRuntimeAdapter._copy_disk_standalone(overlay, snapshot_disk)

    QemuRuntimeAdapter._copy_disk_standalone(snapshot_disk, restore_disk)
    restore_disk.replace(managed_disk)
    shutil.rmtree(snapshot_dir)

    info = subprocess.run(
        [qemu_img, "info", "--output=json", str(managed_disk)],
        capture_output=True,
        text=True,
        check=True,
    )
    backing_path = Path(json.loads(info.stdout)["full-backing-filename"])
    snapshots = subprocess.run(
        [qemu_img, "snapshot", "-l", str(managed_disk)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert backing_path.parent == disk_dir
    assert backing_path.exists()
    assert "snap-001" in snapshots.stdout


def test_wait_for_runtime_retries_when_qmp_greeting_times_out(tmp_path: Path) -> None:
    """QEMU may create the QMP socket before its greeting is readable."""
    context = MagicMock()
    adapter = QemuRuntimeAdapter(context)
    process = MagicMock()
    process.poll.return_value = None
    control_socket_path = tmp_path / "qmp-vm001.sock"
    attempts = 0

    class _ReadyClient:
        def __enter__(self) -> "_ReadyClient":
            return self

        def __exit__(self, *args: object) -> Literal[False]:
            return False

    def _client_side_effect(_path: Path, timeout: float = 5.0) -> _ReadyClient:
        nonlocal attempts
        del timeout
        attempts += 1
        if attempts == 1:
            raise TimeoutError("timed out")
        return _ReadyClient()

    with patch.object(adapter, "_client", side_effect=_client_side_effect):
        adapter._wait_for_runtime(process, control_socket_path, timeout=1.0)

    assert attempts == 2


def test_pause_and_resume_qemu_vm(
    qemu_smol_vm: CelestoManager,
    qemu_config: VMConfig,
    tmp_path: Path,
) -> None:
    """Pause/resume should drive QMP stop/cont for QEMU VMs."""
    _running_qemu_vm(qemu_smol_vm, qemu_config, tmp_path)

    with patch("celesto.runtime.qemu.QMPClient") as mock_client_cls:
        mock_client = _mock_qmp_client()
        mock_client_cls.return_value = mock_client

        paused = qemu_smol_vm.pause("vm001")
        resumed = qemu_smol_vm.resume("vm001")

    assert paused.status == VMState.PAUSED
    assert resumed.status == VMState.RUNNING
    mock_client.stop_vm.assert_called_once()
    mock_client.cont.assert_called_once()


def test_create_qemu_snapshot_from_running_vm_leaves_source_paused_by_default(
    qemu_smol_vm: CelestoManager,
    qemu_config: VMConfig,
    tmp_path: Path,
) -> None:
    """QEMU snapshot creation should persist backend-neutral metadata and pause the source."""
    _running_qemu_vm(qemu_smol_vm, qemu_config, tmp_path)

    with patch("celesto.runtime.qemu.QMPClient") as mock_client_cls:
        mock_client = _mock_qmp_client()
        mock_client_cls.return_value = mock_client

        snapshot = qemu_smol_vm.create_snapshot("vm001", snapshot_id="snap-001")

    persisted = qemu_smol_vm.state.get_snapshot("snap-001")
    assert snapshot.backend == "qemu"
    assert snapshot.artifacts.state_path is None
    assert snapshot.artifacts.memory_path is None
    assert snapshot.artifacts.disk_path.read_text() == "managed-qcow2"
    assert persisted.artifacts.disk_path.name == "disk.qcow2"
    assert qemu_smol_vm.get("vm001").status == VMState.PAUSED
    mock_client.stop_vm.assert_called_once()
    mock_client.cont.assert_not_called()
    mock_client.snapshot_save.assert_called_once()
    mock_client.snapshot_delete.assert_called_once()


def test_create_qemu_snapshot_from_running_vm_can_resume_source(
    qemu_smol_vm: CelestoManager,
    qemu_config: VMConfig,
    tmp_path: Path,
) -> None:
    """QEMU snapshot creation should optionally resume the source VM after persistence."""
    _running_qemu_vm(qemu_smol_vm, qemu_config, tmp_path)

    with patch("celesto.runtime.qemu.QMPClient") as mock_client_cls:
        mock_client = _mock_qmp_client()
        mock_client_cls.return_value = mock_client

        qemu_smol_vm.create_snapshot("vm001", snapshot_id="snap-001", resume_source=True)

    assert qemu_smol_vm.get("vm001").status == VMState.RUNNING
    mock_client.cont.assert_called_once()


def test_create_qemu_snapshot_from_paused_vm_does_not_stop_again(
    qemu_smol_vm: CelestoManager,
    qemu_config: VMConfig,
) -> None:
    """Snapshotting an already paused QEMU VM should skip an extra stop command."""
    _create_qemu_vm(qemu_smol_vm, qemu_config)
    control_socket_path = qemu_smol_vm.socket_dir / "qmp-vm001.sock"
    control_socket_path.parent.mkdir(parents=True, exist_ok=True)
    control_socket_path.touch()
    qemu_smol_vm.state.update_vm(
        "vm001",
        status=VMState.PAUSED,
        pid=12345,
        control_socket_path=control_socket_path,
    )

    with patch("celesto.runtime.qemu.QMPClient") as mock_client_cls:
        mock_client = _mock_qmp_client()
        mock_client_cls.return_value = mock_client

        qemu_smol_vm.create_snapshot("vm001", snapshot_id="snap-001")

    mock_client.stop_vm.assert_not_called()
    assert qemu_smol_vm.get("vm001").status == VMState.PAUSED


def test_restore_qemu_snapshot_rehydrates_deleted_vm(
    qemu_smol_vm: CelestoManager,
    qemu_config: VMConfig,
) -> None:
    """Restoring a QEMU snapshot should recreate the original VM identity and managed disk."""
    _create_qemu_vm(qemu_smol_vm, qemu_config)
    vm_info = qemu_smol_vm.get("vm001")
    assert vm_info.network is not None

    snapshot_dir = qemu_smol_vm.snapshot_dir / "snap-001"
    snapshot_dir.mkdir(parents=True)
    snapshot = SnapshotInfo(
        snapshot_id="snap-001",
        vm_id="vm001",
        backend="qemu",
        artifacts=SnapshotArtifacts(disk_path=snapshot_dir / "disk.qcow2"),
        vm_config=vm_info.config.model_copy(update={"rootfs_format": None}),
        network_config=vm_info.network,
        created_at=datetime.now(UTC),
    )
    snapshot.artifacts.disk_path.write_text("snapshotted-qcow2")
    qemu_smol_vm.state.create_snapshot(snapshot)

    qemu_smol_vm.delete("vm001")
    process = MagicMock()
    process.pid = 98765
    process.poll.return_value = None

    with (
        patch.object(qemu_smol_vm, "_start_qemu", return_value=process),
        patch("celesto.runtime.qemu.QMPClient") as mock_client_cls,
    ):
        mock_client = _mock_qmp_client()
        mock_client_cls.return_value = mock_client
        restored = qemu_smol_vm.restore_snapshot("snap-001")

    restored_snapshot = qemu_smol_vm.state.get_snapshot("snap-001")
    managed_disk = qemu_smol_vm.data_dir / "disks" / "vm001.qcow2"
    assert restored.status == VMState.PAUSED
    assert restored.config.rootfs_format == "qcow2"
    assert restored_snapshot.restored is True
    assert managed_disk.read_text() == "snapshotted-qcow2"
    mock_client.snapshot_load.assert_called_once()
    mock_client.snapshot_delete.assert_called_once()


@pytest.mark.parametrize("identity", ["trusted", "replacement", "writable", "symlink", "cold_boot"])
def test_snapshot_preserves_only_verified_ssh_identity(
    qemu_smol_vm: CelestoManager,
    qemu_config: VMConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    identity: str,
) -> None:
    """Keep trust across source deletion without accepting a replacement peer.

    The KVM roundtrip owns VM-state restoration. This real-filesystem/SSH
    regression additionally rejects unsafe saved identity and stale cold-boot
    identity. Only QMP and the hypervisor process are substituted; manager
    snapshot persistence, runtime console creation and SSH verification are real.
    """
    import paramiko

    from celesto import Celesto
    from tests.windows.test_ssh_security import ssh_peer

    _running_qemu_vm(qemu_smol_vm, qemu_config, tmp_path)
    empty = tmp_path / "empty-known-hosts"
    empty.touch()
    monkeypatch.setenv("CELESTO_SSH_KNOWN_HOSTS", str(empty))
    processes: list[subprocess.Popen[bytes]] = []
    popen = subprocess.Popen

    def launch(command: list[str], **kwargs: Any) -> subprocess.Popen[bytes]:
        if command[0] != sys.executable:
            return popen(command, **kwargs)
        process = popen([sys.executable, "-c", "import time; time.sleep(30)"], **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr("celesto.vm.subprocess.Popen", launch)
    monkeypatch.setattr(CelestoManager, "_find_qemu_binary", lambda _self: Path(sys.executable))
    with ssh_peer(tmp_path) as (port, known, authenticated):
        public_key = " ".join(known.read_text().split()[1:])
        if identity == "replacement":
            other_key = paramiko.RSAKey.generate(1024)
            public_key = f"{other_key.get_name()} {other_key.get_base64()}"
        console = qemu_smol_vm.data_dir / "vm001.log"
        console.write_text(f"CELESTO_SSH_HOST_KEY {public_key}\n")
        console.chmod(0o600)
        client = None
        restored = None
        try:
            with patch("celesto.runtime.qemu.QMPClient", return_value=_mock_qmp_client()):
                snapshot = qemu_smol_vm.create_snapshot("vm001", snapshot_id="snap-identity")
                qemu_smol_vm.state.update_vm("vm001", status=VMState.STOPPED)
                qemu_smol_vm.delete("vm001")
                assert not console.exists()
                saved_key = snapshot.artifacts.disk_path.parent / "ssh-host-key"
                if identity == "writable":
                    saved_key.chmod(0o666)
                elif identity == "symlink":
                    target = tmp_path / "substituted-key"
                    target.write_bytes(saved_key.read_bytes())
                    saved_key.unlink()
                    saved_key.symlink_to(target)
                restored = Celesto.from_snapshot(
                    snapshot.snapshot_id,
                    data_dir=qemu_smol_vm.data_dir,
                    socket_dir=qemu_smol_vm.socket_dir,
                    backend="qemu",
                    resume_vm=True,
                    comm_channel="ssh",
                )
                if identity == "cold_boot":
                    restored.stop()
                    restored._sdk.start("vm001")
            restored._ssh_password = "synthetic-test-password"
            client = restored._new_ssh_client(host="127.0.0.1", port=port)
            if identity == "trusted":
                assert client.run("ignored", shell="raw").stdout == "hello"
                assert authenticated == ["root"]
                assert saved_key.stat().st_mode & 0o077 == 0
            else:
                with pytest.raises(CelestoError):
                    client.run("ignored", shell="raw")
                assert not authenticated
            (tmp_path / "snapshot-ssh-result.json").write_text(
                json.dumps({"identity": identity, "authenticated": authenticated})
            )
        finally:
            if client is not None:
                client.close()
            for process in processes:
                process.terminate()
                process.wait(timeout=5)
            if restored is not None:
                restored._sdk.close()


def test_restore_validates_artifacts_before_stopping_existing_vm(
    qemu_smol_vm: CelestoManager,
    qemu_config: VMConfig,
) -> None:
    """A bad snapshot should not stop the active VM before failing."""
    _create_qemu_vm(qemu_smol_vm, qemu_config)
    vm_info = qemu_smol_vm.get("vm001")
    assert vm_info.network is not None
    qemu_smol_vm.state.update_vm("vm001", status=VMState.RUNNING, pid=12345)
    snapshot = SnapshotInfo(
        snapshot_id="snap-missing-disk",
        vm_id="vm001",
        backend="qemu",
        artifacts=SnapshotArtifacts(disk_path=qemu_smol_vm.snapshot_dir / "missing.qcow2"),
        vm_config=vm_info.config,
        network_config=vm_info.network,
        created_at=datetime.now(UTC),
    )
    qemu_smol_vm.state.create_snapshot(snapshot)

    with (
        patch.object(qemu_smol_vm, "stop") as mock_stop,
        pytest.raises(CelestoError, match="disk_path"),
    ):
        qemu_smol_vm.restore_snapshot("snap-missing-disk")

    mock_stop.assert_not_called()


def test_restore_qemu_snapshot_reserves_persisted_vsock_cid(
    qemu_smol_vm: CelestoManager,
    qemu_config: VMConfig,
) -> None:
    """Restored QEMU VMs must keep their vsock CID tracked in state."""
    qemu_config = qemu_config.model_copy(
        update={"vsock": VsockConfig(guest_cid=42), "comm_channel": "ssh"}
    )
    _create_qemu_vm(qemu_smol_vm, qemu_config)
    vm_info = qemu_smol_vm.get("vm001")
    assert vm_info.network is not None

    snapshot_dir = qemu_smol_vm.snapshot_dir / "snap-vsock"
    snapshot_dir.mkdir(parents=True)
    snapshot = SnapshotInfo(
        snapshot_id="snap-vsock",
        vm_id="vm001",
        backend="qemu",
        artifacts=SnapshotArtifacts(disk_path=snapshot_dir / "disk.qcow2"),
        vm_config=vm_info.config,
        network_config=vm_info.network,
        created_at=datetime.now(UTC),
    )
    snapshot.artifacts.disk_path.write_text("snapshotted-qcow2")
    qemu_smol_vm.state.create_snapshot(snapshot)

    qemu_smol_vm.delete("vm001")
    process = MagicMock()
    process.pid = 98765
    process.poll.return_value = None

    with (
        patch.object(qemu_smol_vm, "_start_qemu", return_value=process),
        patch("celesto.runtime.qemu.QMPClient") as mock_client_cls,
    ):
        mock_client = _mock_qmp_client()
        mock_client_cls.return_value = mock_client
        qemu_smol_vm.restore_snapshot("snap-vsock")

    assert qemu_smol_vm.state.get_vsock_cid("vm001") == 42


def test_restore_qemu_snapshot_persistence_failure_removes_placeholder(
    qemu_smol_vm: CelestoManager,
    qemu_config: VMConfig,
) -> None:
    """If restore cannot create the VM row, the managed placeholder is removed."""
    snapshot_dir = qemu_smol_vm.snapshot_dir / "snap-persist-fail"
    snapshot_dir.mkdir(parents=True)
    snapshot = SnapshotInfo(
        snapshot_id="snap-persist-fail",
        vm_id="vm001",
        backend="qemu",
        artifacts=SnapshotArtifacts(disk_path=snapshot_dir / "disk.qcow2"),
        vm_config=qemu_config,
        network_config=NetworkConfig(
            guest_ip="10.0.2.15",
            tap_device="qemu-user",
            guest_mac="52:54:00:5d:00:04",
            ssh_host_port=2205,
        ),
        created_at=datetime.now(UTC),
    )
    snapshot.artifacts.disk_path.write_text("snapshotted-qcow2")
    qemu_smol_vm.state.create_snapshot(snapshot)

    with (
        patch.object(qemu_smol_vm.state, "create_vm", side_effect=CelestoError("persist failed")),
        pytest.raises(CelestoError, match="persist failed"),
    ):
        qemu_smol_vm.restore_snapshot("snap-persist-fail")

    assert not (qemu_smol_vm.data_dir / "disks" / "vm001.qcow2").exists()


def test_restore_qemu_snapshot_rolls_back_new_vm_resources_on_failure(
    qemu_smol_vm: CelestoManager,
    qemu_config: VMConfig,
) -> None:
    """Failed QEMU restores should unwind the recreated VM record and managed disk."""
    _create_qemu_vm(qemu_smol_vm, qemu_config)
    vm_info = qemu_smol_vm.get("vm001")
    assert vm_info.network is not None

    snapshot_dir = qemu_smol_vm.snapshot_dir / "snap-001"
    snapshot_dir.mkdir(parents=True)
    snapshot = SnapshotInfo(
        snapshot_id="snap-001",
        vm_id="vm001",
        backend="qemu",
        artifacts=SnapshotArtifacts(disk_path=snapshot_dir / "disk.qcow2"),
        vm_config=vm_info.config,
        network_config=vm_info.network,
        created_at=datetime.now(UTC),
    )
    snapshot.artifacts.disk_path.write_text("snapshotted-qcow2")
    qemu_smol_vm.state.create_snapshot(snapshot)

    qemu_smol_vm.delete("vm001")
    process = MagicMock()
    process.pid = 98765
    process.poll.return_value = None

    with (
        patch.object(qemu_smol_vm, "_start_qemu", return_value=process),
        patch("celesto.runtime.qemu.QMPClient") as mock_client_cls,
    ):
        mock_client = _mock_qmp_client()
        mock_client.wait_for_job.side_effect = CelestoError("load failed")
        mock_client_cls.return_value = mock_client

        with pytest.raises(CelestoError, match="load failed"):
            qemu_smol_vm.restore_snapshot("snap-001")

    with pytest.raises(VMNotFoundError):
        qemu_smol_vm.state.get_vm("vm001")
    assert qemu_smol_vm.state.get_ssh_port("vm001") is None
    assert not (qemu_smol_vm.data_dir / "disks" / "vm001.qcow2").exists()


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize(
    ("failure_phase", "recovery"),
    [
        ("publication", "stop"),
        ("persistence", "stop"),
        ("readiness", "stop"),
        ("interrupt", "none"),
        ("readiness", "async_stop"),
        ("readiness", "delete"),
        ("readiness", "async_delete"),
        ("readiness", "restore"),
        ("readiness", "stop_persistence"),
        ("readiness", "async_stop_persistence"),
        ("handoff", "stop"),
        ("registration", "stop"),
        ("rollback_once", "none"),
        ("rollback_both", "stop"),
        ("state_interrupt", "stop"),
        ("start_handoff", "none"),
        ("async_start_handoff", "none"),
        ("start_persistence", "none"),
        ("async_start_persistence", "none"),
        ("retired_pid", "none"),
        ("retired_before_stop", "none"),
        ("retired_cleanup", "none"),
        ("retired_start", "none"),
        ("retired_async_start", "none"),
        ("retired_publication", "none"),
        ("retired_cleanup_retry", "stop"),
        ("retired_cleanup_retry", "async_stop"),
        ("retired_publish_cleanup", "stop"),
        ("retired_publish_cleanup", "async_stop"),
    ],
)
def test_restore_rollback_preserves_real_process_ownership(
    qemu_smol_vm: CelestoManager,
    qemu_config: VMConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    existing: bool,
    failure_phase: str,
    recovery: str,
) -> None:
    """Failed stop cannot authorize disk rollback; Ctrl+C must clean an owned child."""
    _create_qemu_vm(qemu_smol_vm, qemu_config)
    original = qemu_smol_vm.get("vm001")
    assert original.network is not None and original.config.rootfs_path is not None
    managed = original.config.rootfs_path
    original_bytes = managed.read_bytes()
    owner = qemu_smol_vm._read_disk_owner_bytes(managed)
    saved = tmp_path / "process-snapshot.qcow2"
    saved.write_text("restored data")
    snapshot = SnapshotInfo(
        snapshot_id="process-rollback",
        vm_id=original.vm_id,
        backend="qemu",
        vm_config=original.config,
        network_config=original.network,
        artifacts=SnapshotArtifacts(disk_path=saved),
        created_at=datetime.now(UTC),
    )
    qemu_smol_vm.state.create_snapshot(snapshot)
    start_only = failure_phase in {
        "start_handoff",
        "async_start_handoff",
        "start_persistence",
        "async_start_persistence",
        "retired_start",
        "retired_async_start",
    }
    retired = failure_phase.startswith("retired_")
    if existing:
        qemu_smol_vm.state.update_vm(original.vm_id, status=VMState.STOPPED)
    elif not start_only:
        qemu_smol_vm.delete(original.vm_id)
    adapter = qemu_smol_vm._runtime_adapter_for_backend("qemu")
    real_stop = adapter.stop
    allow_stop = failure_phase == "interrupt" or start_only or retired
    allow_error_publication = (
        not recovery.endswith("_persistence") and failure_phase != "state_interrupt"
    )
    children = []
    child_writers = []
    relays = []
    staged = []
    ready = tmp_path / "process-ready"
    if failure_phase == "async_start_handoff":
        failure = OSError("launch cleanup failed")
    elif failure_phase in {"interrupt", "handoff", "registration", "start_handoff"}:
        failure = KeyboardInterrupt("restore interrupted")
    else:
        failure = CelestoError("publication failed")

    def copy_disk(source, target):
        shutil.copy2(source, target)
        staged.append(target)

    real_popen = subprocess.Popen
    child_script = (
        "import os,pathlib,sys; f=open(sys.argv[1],'rb'); "
        "pathlib.Path(sys.argv[2]).touch(); os.read(int(sys.argv[3]),1)"
    )

    def launch(command, *args, **options):
        if "-machine" not in command:
            return real_popen(command, *args, **options)
        ready.unlink(missing_ok=True)
        child_read, child_write = os.pipe()
        child_writers.append(child_write)
        options["pass_fds"] = (*options.get("pass_fds", ()), child_read)
        try:
            child = real_popen(
                [
                    sys.executable,
                    "-I",
                    "-c",
                    child_script,
                    str(managed if start_only else staged[-1]),
                    str(ready),
                    str(child_read),
                ],
                *args,
                **options,
            )
        finally:
            os.close(child_read)
        children.append(child)
        deadline = time.monotonic() + 5
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ready.exists(), "owned child did not open the staged disk"
        return child

    stop_calls = 0

    def stop(info, **options):
        nonlocal stop_calls
        stop_calls += 1
        if failure_phase == "rollback_once":
            if stop_calls == 1:
                raise KeyboardInterrupt("rollback interrupted")
            return real_stop(info, **options)
        if not allow_stop:
            if failure_phase == "rollback_both":
                raise KeyboardInterrupt("rollback interrupted")
            raise CelestoError("owned process could not stop")
        return real_stop(info, **options)

    def runtime_ready(*_args):
        if failure_phase in {"retired_cleanup", "retired_cleanup_retry", "retired_publish_cleanup"}:
            _args[1].parent.mkdir(parents=True, exist_ok=True)
            _args[1].touch()
        if failure_phase in {"retired_start", "retired_async_start"}:
            children[0].terminate()
            children[0].wait(timeout=5)
            raise failure
        if failure_phase == "interrupt" or (
            failure_phase in {"readiness", "state_interrupt"} and not allow_stop
        ):
            raise failure

    update_vm = qemu_smol_vm.state.update_vm
    failed_persistence = False

    def publish(vm_id, **updates):
        nonlocal failed_persistence
        if updates.get("status") == VMState.ERROR and not allow_error_publication:
            if failure_phase == "state_interrupt":
                raise KeyboardInterrupt("error publication interrupted")
            raise CelestoError("error state unavailable")
        if (
            failure_phase == "persistence"
            and updates.get("status") == VMState.PAUSED
            or failure_phase in {"start_persistence", "async_start_persistence"}
            and updates.get("status") == VMState.RUNNING
        ) and not failed_persistence:
            failed_persistence = True
            raise failure
        return update_vm(vm_id, **updates)

    monkeypatch.setattr(qemu_smol_vm, "_find_qemu_binary", lambda: Path(sys.executable))
    monkeypatch.setattr(qemu_smol_vm, "_runtime_adapter_for_snapshot", lambda _snapshot: adapter)
    monkeypatch.setattr(qemu_smol_vm, "_runtime_adapter_for_backend", lambda _backend: adapter)
    monkeypatch.setattr(adapter, "_copy_disk_standalone", copy_disk)
    monkeypatch.setattr(adapter, "_wait_for_runtime", runtime_ready)
    monkeypatch.setattr(adapter, "stop", stop)
    monkeypatch.setattr(qemu_smol_vm.state, "update_vm", publish)
    monkeypatch.setattr(subprocess, "Popen", launch)
    client = _mock_qmp_client()
    if failure_phase in {"rollback_once", "rollback_both"} or (
        retired and failure_phase != "retired_publish_cleanup"
    ):
        client.snapshot_load.side_effect = failure
    monkeypatch.setattr("celesto.runtime.qemu.QMPClient", MagicMock(return_value=client))
    interrupted = False
    retired_probes = []
    retired_signals = []
    if retired:
        real_running = adapter._context.is_process_running
        real_kill = os.kill

        def running(pid):
            if children and pid == children[0].pid and children[0].returncode is not None:
                retired_probes.append(pid)
                return True  # Simulate the old numeric PID now naming another process.
            return real_running(pid)

        def signal_process(pid, sig):
            if children and pid == children[0].pid and children[0].returncode is not None:
                retired_signals.append((pid, sig))
                raise AssertionError("attempted to signal a retired child PID")
            return real_kill(pid, sig)

        monkeypatch.setattr(adapter._context, "is_process_running", running)
        monkeypatch.setattr(os, "kill", signal_process)
        if failure_phase == "retired_publication":
            real_copy = VMInfo.model_copy

            def retire_copy(info, **options):
                nonlocal interrupted
                if options.get("update") == {"pid": None} and not interrupted:
                    interrupted = True
                    raise KeyboardInterrupt("PID retirement interrupted")
                return real_copy(info, **options)

            monkeypatch.setattr(VMInfo, "model_copy", retire_copy)
        if failure_phase == "retired_before_stop":

            def load_failure(*_args):
                children[0].terminate()
                children[0].wait(timeout=5)
                raise failure

            client.snapshot_load.side_effect = load_failure
        if failure_phase in {"retired_cleanup", "retired_cleanup_retry", "retired_publish_cleanup"}:
            real_unlink = adapter._context.unlink_socket
            unlink_failures = 0

            def unlink(path):
                nonlocal interrupted, unlink_failures
                limit = 2 if failure_phase == "retired_cleanup_retry" else 1
                if children and children[0].returncode is not None and unlink_failures < limit:
                    unlink_failures += 1
                    interrupted = True
                    raise KeyboardInterrupt("socket cleanup interrupted")
                return real_unlink(path)

            monkeypatch.setattr(adapter._context, "unlink_socket", unlink)

    if failure_phase in {"handoff", "start_handoff", "async_start_handoff"}:
        qemu_smol_vm._qemu_log_limit_bytes = 8 * 1024**2

        def console(*args, **options):
            relay = _start_bounded_console(*args, **options)
            relays.append(relay)
            assert relay.stdin is not None
            close = relay.stdin.close

            def close_with_interrupt():
                nonlocal interrupted
                close()
                if children and not interrupted:
                    interrupted = True
                    raise failure

            monkeypatch.setattr(relay.stdin, "close", close_with_interrupt)
            return relay

        monkeypatch.setattr("celesto.vm._start_bounded_console", console)
    elif failure_phase == "registration":

        class LogFiles(dict):
            def __setitem__(self, key, value):
                nonlocal interrupted
                if children and not interrupted:
                    interrupted = True
                    raise failure
                super().__setitem__(key, value)

        monkeypatch.setattr(qemu_smol_vm, "_log_files", LogFiles(qemu_smol_vm._log_files))
    try:
        if failure_phase in {"start_persistence", "async_start_persistence"}:
            qemu_smol_vm._qemu_log_limit_bytes = 8 * 1024**2
        if failure_phase in {"publication", "retired_publish_cleanup"}:
            monkeypatch.setattr(
                qemu_smol_vm.state, "mark_snapshot_restored", MagicMock(side_effect=failure)
            )
        with pytest.raises(BaseException) as caught:
            if failure_phase in {
                "async_start_handoff",
                "async_start_persistence",
                "retired_async_start",
            }:
                asyncio.run(qemu_smol_vm.async_start(original.vm_id))
            elif start_only:
                qemu_smol_vm.start(original.vm_id)
            else:
                qemu_smol_vm.restore_snapshot(snapshot.snapshot_id)
        assert caught.value is failure
        assert len(children) == 1
        if start_only:
            assert children[0].poll() is not None
            if retired:
                assert not retired_probes and not retired_signals
            failed = qemu_smol_vm.get(original.vm_id)
            assert failed.status == VMState.ERROR and failed.pid is None
            assert original.vm_id not in qemu_smol_vm._unrecorded_public_launches
            assert original.vm_id not in qemu_smol_vm._qemu_console_relays
            assert managed.read_bytes() == original_bytes
            qemu_smol_vm.delete(original.vm_id)
        elif retired and recovery in {"stop", "async_stop"}:
            assert children[0].poll() is not None
            assert not retired_probes and not retired_signals
            pending = qemu_smol_vm._unrecorded_public_launches[original.vm_id]
            assert pending.pid is None
            assert pending.control_socket_path is not None and pending.control_socket_path.exists()
            failed = qemu_smol_vm.state.get_vm(original.vm_id)
            assert failed.status == VMState.ERROR and failed.pid is None
            if recovery == "async_stop":
                asyncio.run(qemu_smol_vm.async_stop(original.vm_id))
            else:
                qemu_smol_vm.stop(original.vm_id)
            assert not pending.control_socket_path.exists()
            assert original.vm_id not in qemu_smol_vm._unrecorded_public_launches
            assert not retired_probes and not retired_signals
            qemu_smol_vm.delete(original.vm_id)
        elif failure_phase in {"interrupt", "rollback_once"} or retired:
            assert children[0].poll() is not None
            if retired:
                assert not retired_probes and not retired_signals
                assert original.vm_id not in qemu_smol_vm._unrecorded_public_launches
                assert children[0].pid not in qemu_smol_vm._process_handles
                if failure_phase == "retired_cleanup":
                    assert interrupted
                    assert "socket cleanup interrupted" in " ".join(failure.__notes__)
                if failure_phase == "retired_publication":
                    assert interrupted
                    assert "PID retirement interrupted" in " ".join(failure.__notes__)
            if existing:
                assert managed.read_bytes() == original_bytes
                assert qemu_smol_vm._read_disk_owner_bytes(managed) == owner
            else:
                with pytest.raises(VMNotFoundError):
                    qemu_smol_vm.get(original.vm_id)
        else:
            assert children[0].poll() is None
            retained = qemu_smol_vm.get(original.vm_id)
            if allow_error_publication:
                assert retained.pid == children[0].pid and retained.status == VMState.ERROR
            else:
                assert retained.pid is None
                with pytest.raises(CelestoError, match="is still stopping"):
                    qemu_smol_vm.start(original.vm_id)
            if failure_phase in {"publication", "persistence"}:
                assert managed.read_text() == "restored data"
            else:
                assert staged[0].exists()
            stop_error = (
                "rollback interrupted"
                if failure_phase == "rollback_both"
                else "owned process could not stop"
            )
            assert stop_error in " ".join(failure.__notes__)
            if existing:
                assert any(
                    path.read_bytes() == original_bytes
                    for path in managed.parent.glob(f"{managed.name}.backup-*")
                )
            allow_stop = True
            if failure_phase == "state_interrupt":
                allow_error_publication = True
            if recovery.endswith("_persistence"):
                with pytest.raises(CelestoError, match="error state unavailable"):
                    if recovery == "async_stop_persistence":
                        asyncio.run(qemu_smol_vm.async_stop(original.vm_id))
                    else:
                        qemu_smol_vm.stop(original.vm_id)
                assert children[0].poll() is not None
                with pytest.raises(CelestoError, match="is still stopping"):
                    qemu_smol_vm.start(original.vm_id)
                with pytest.raises(CelestoError, match="is still stopping"):
                    asyncio.run(qemu_smol_vm.async_start(original.vm_id))
                allow_error_publication = True
                # Persistence retry must not signal the exited process again.
                monkeypatch.setattr(adapter, "stop", MagicMock(side_effect=AssertionError))
            if recovery == "restore":
                assert qemu_smol_vm.restore_snapshot(snapshot.snapshot_id).status == VMState.PAUSED
                assert len(children) == 2
                assert managed.read_text() == "restored data"
                assert original.vm_id not in qemu_smol_vm._unrecorded_public_launches
                qemu_smol_vm.stop(original.vm_id)
                qemu_smol_vm.delete(original.vm_id)
            elif recovery == "async_delete":
                asyncio.run(qemu_smol_vm.async_delete(original.vm_id))
            elif recovery == "delete":
                qemu_smol_vm.delete(original.vm_id)
            else:
                stopped = (
                    asyncio.run(qemu_smol_vm.async_stop(original.vm_id))
                    if recovery in {"async_stop", "async_stop_persistence"}
                    else qemu_smol_vm.stop(original.vm_id)
                )
                assert stopped.status == VMState.ERROR and stopped.pid is None
                with pytest.raises(CelestoError, match="Cannot start computer in state 'error'"):
                    qemu_smol_vm.start(original.vm_id)
                with pytest.raises(CelestoError, match="Cannot start computer in state 'error'"):
                    asyncio.run(qemu_smol_vm.async_start(original.vm_id))
                qemu_smol_vm.delete(original.vm_id)
            assert all(child.poll() is not None for child in children)
            assert not managed.exists() and not any(path.exists() for path in staged)
        assert saved.read_text() == "restored data"
    finally:
        for writer in child_writers:
            os.close(writer)
        for child in children:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)
        for relay in relays:
            try:
                relay.wait(timeout=5)
            except subprocess.TimeoutExpired:
                relay.kill()
                relay.wait(timeout=5)
        qemu_smol_vm._process_handles.clear()
        qemu_smol_vm.close()


@pytest.mark.parametrize("console_timeout", [False, True])
@pytest.mark.parametrize("failure_stage", ["launch", "publish"])
def test_failed_restore_retains_new_row_until_console_cleanup_finishes(
    qemu_smol_vm: CelestoManager,
    qemu_config: VMConfig,
    tmp_path: Path,
    console_timeout: bool,
    failure_stage: str,
) -> None:
    """A pending writer must leave a reachable row and retryable artifacts."""
    _create_qemu_vm(qemu_smol_vm, qemu_config)
    original = qemu_smol_vm.get("vm001")
    assert original.network is not None
    snapshot_disk = tmp_path / "saved.qcow2"
    snapshot_disk.write_text("snapshot")
    snapshot = SnapshotInfo(
        snapshot_id="pending-restore",
        vm_id=original.vm_id,
        backend="qemu",
        vm_config=original.config,
        network_config=original.network,
        artifacts=SnapshotArtifacts(disk_path=snapshot_disk),
        created_at=datetime.now(UTC),
    )
    qemu_smol_vm.state.create_snapshot(snapshot)
    qemu_smol_vm.delete(original.vm_id)
    failure = CelestoError("restore fixture failed")
    relay = MagicMock()
    if console_timeout:
        relay.wait.side_effect = subprocess.TimeoutExpired("console", 5)
    adapter = MagicMock()
    artifacts: list[Path] = []

    def restore(request):
        disk = request.managed_disk_path
        backing = disk.with_name(f"{disk.name}.backing-0.qcow2")
        disk.write_text("restored disk")
        backing.write_text("backing disk")
        artifacts.extend([disk, backing])
        qemu_smol_vm._qemu_console_relays[original.vm_id] = relay
        if failure_stage == "launch":
            raise failure
        return RuntimeLaunch(pid=98765, control_socket_path=None, status=VMState.RUNNING)

    adapter.restore_snapshot.side_effect = restore
    managed = qemu_smol_vm.data_dir / "disks" / "vm001.qcow2"
    try:
        with (
            patch.object(qemu_smol_vm, "_runtime_adapter_for_snapshot", return_value=adapter),
            patch.object(qemu_smol_vm.state, "mark_snapshot_restored", side_effect=failure),
            pytest.raises(CelestoError, match="restore fixture failed") as caught,
        ):
            qemu_smol_vm.restore_snapshot(snapshot.snapshot_id)
        assert caught.value is failure
        if console_timeout:
            failed = qemu_smol_vm.get(original.vm_id)
            assert failed.status == VMState.ERROR and failed.pid is None
            assert managed.exists() and artifacts[1].exists()
            assert "Console cleanup is still pending" in " ".join(failure.__notes__)
            relay.wait.side_effect = None
            relay.wait.return_value = 0
            qemu_smol_vm.stop(original.vm_id)
            assert original.vm_id not in qemu_smol_vm._qemu_console_relays
            qemu_smol_vm.delete(original.vm_id)
        with pytest.raises(VMNotFoundError):
            qemu_smol_vm.get(original.vm_id)
        assert not managed.exists()
        assert not any(path.exists() for path in artifacts)
        assert snapshot_disk.read_text() == "snapshot"
    finally:
        qemu_smol_vm._qemu_console_relays.clear()
        qemu_smol_vm.close()


def test_restore_finishes_pending_console_before_staging_disks(
    qemu_smol_vm: CelestoManager, qemu_config: VMConfig, tmp_path: Path
) -> None:
    _create_qemu_vm(qemu_smol_vm, qemu_config)
    original = qemu_smol_vm.state.update_vm("vm001", status=VMState.STOPPED)
    managed = original.config.rootfs_path
    assert managed is not None and original.network is not None
    original_bytes = managed.read_bytes()
    owner = qemu_smol_vm._read_disk_owner_bytes(managed)
    disk = tmp_path / "saved.qcow2"
    disk.write_text("snapshot")
    snapshot = SnapshotInfo(
        snapshot_id="pending-preflight",
        vm_id=original.vm_id,
        backend="qemu",
        vm_config=original.config,
        network_config=original.network,
        artifacts=SnapshotArtifacts(disk_path=disk),
        created_at=datetime.now(UTC),
    )
    qemu_smol_vm.state.create_snapshot(snapshot)
    relay = MagicMock()
    relay.wait.side_effect = subprocess.TimeoutExpired("console", 5)
    qemu_smol_vm._qemu_console_relays[original.vm_id] = relay
    adapter = MagicMock()

    def restore(request):
        qemu_smol_vm._close_runtime_log(original.vm_id, "qemu")
        request.managed_disk_path.write_text("restored disk")
        return RuntimeLaunch(pid=98765, control_socket_path=None, status=VMState.PAUSED)

    adapter.restore_snapshot.side_effect = restore
    try:
        with patch.object(qemu_smol_vm, "_runtime_adapter_for_snapshot", return_value=adapter):
            with pytest.raises(CelestoError, match="Console cleanup is still pending"):
                qemu_smol_vm.restore_snapshot(snapshot.snapshot_id)
            assert qemu_smol_vm.get(original.vm_id).status == VMState.STOPPED
            assert managed.read_bytes() == original_bytes
            assert qemu_smol_vm._read_disk_owner_bytes(managed) == owner
            adapter.restore_snapshot.assert_not_called()
            relay.wait.side_effect = None
            relay.wait.return_value = 0
            assert qemu_smol_vm.restore_snapshot(snapshot.snapshot_id).status == VMState.PAUSED
            adapter.restore_snapshot.assert_called_once()
    finally:
        qemu_smol_vm._qemu_console_relays.clear()
        qemu_smol_vm.close()


@pytest.mark.parametrize("console_timeout", [False, True])
def test_restore_qemu_snapshot_restores_backup_when_status_update_fails(
    qemu_smol_vm: CelestoManager,
    qemu_config: VMConfig,
    console_timeout: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Disk/owner rollback must survive both persistence and console failures."""
    _create_qemu_vm(qemu_smol_vm, qemu_config)
    managed_disk = qemu_smol_vm.data_dir / "disks" / "vm001.qcow2"
    managed_disk.write_text("original-managed-qcow2")
    previous_owner = qemu_smol_vm._read_disk_owner_bytes(managed_disk)
    vm_info = qemu_smol_vm.get("vm001")
    assert vm_info.network is not None

    snapshot_dir = qemu_smol_vm.snapshot_dir / "snap-001"
    snapshot_dir.mkdir(parents=True)
    snapshot = SnapshotInfo(
        snapshot_id="snap-001",
        vm_id="vm001",
        backend="qemu",
        artifacts=SnapshotArtifacts(disk_path=snapshot_dir / "disk.qcow2"),
        vm_config=vm_info.config,
        network_config=vm_info.network,
        created_at=datetime.now(UTC),
    )
    snapshot.artifacts.disk_path.write_text("snapshotted-qcow2")
    qemu_smol_vm.state.create_snapshot(snapshot)

    relay = MagicMock()
    if console_timeout:
        relay.wait.side_effect = subprocess.TimeoutExpired("console", 5)

    def fail_state_update(*_args, **_kwargs):
        # This attempt's writer appears after the pending-writer preflight.
        if console_timeout:
            qemu_smol_vm._qemu_console_relays["vm001"] = relay
        raise CelestoError("state failed")

    with (
        patch.object(qemu_smol_vm.state, "update_vm", side_effect=fail_state_update),
        pytest.raises(CelestoError, match="state failed"),
    ):
        qemu_smol_vm.restore_snapshot("snap-001")

    assert managed_disk.read_text() == "original-managed-qcow2"
    assert qemu_smol_vm._read_disk_owner_bytes(managed_disk) == previous_owner
    if console_timeout:
        assert qemu_smol_vm._qemu_console_relays["vm001"] is relay
        assert "Console cleanup is still pending" in caplog.text
        qemu_smol_vm._qemu_console_relays.clear()


def test_restore_qemu_snapshot_preserves_existing_managed_disk_on_failure(
    qemu_smol_vm: CelestoManager,
    qemu_config: VMConfig,
) -> None:
    """Failed restores should not clobber an existing QEMU managed disk."""
    _create_qemu_vm(qemu_smol_vm, qemu_config)
    managed_disk = qemu_smol_vm.data_dir / "disks" / "vm001.qcow2"
    managed_disk.write_text("original-managed-qcow2")
    vm_info = qemu_smol_vm.get("vm001")
    assert vm_info.network is not None

    snapshot_dir = qemu_smol_vm.snapshot_dir / "snap-001"
    snapshot_dir.mkdir(parents=True)
    snapshot = SnapshotInfo(
        snapshot_id="snap-001",
        vm_id="vm001",
        backend="qemu",
        artifacts=SnapshotArtifacts(disk_path=snapshot_dir / "disk.qcow2"),
        vm_config=vm_info.config,
        network_config=vm_info.network,
        created_at=datetime.now(UTC),
    )
    snapshot.artifacts.disk_path.write_text("snapshotted-qcow2")
    qemu_smol_vm.state.create_snapshot(snapshot)

    process = MagicMock()
    process.pid = 98765
    process.poll.return_value = None

    with (
        patch.object(qemu_smol_vm, "_start_qemu", return_value=process),
        patch("celesto.runtime.qemu.QMPClient") as mock_client_cls,
    ):
        mock_client = _mock_qmp_client()
        mock_client.wait_for_job.side_effect = CelestoError("load failed")
        mock_client_cls.return_value = mock_client

        with pytest.raises(CelestoError, match="load failed"):
            qemu_smol_vm.restore_snapshot("snap-001")

    assert managed_disk.read_text() == "original-managed-qcow2"
    assert qemu_smol_vm.get("vm001").status == VMState.ERROR


def test_restore_qemu_snapshot_removes_replaced_disk_sidecars(
    qemu_smol_vm: CelestoManager,
    qemu_config: VMConfig,
    tmp_path: Path,
) -> None:
    """Re-restoring over an existing full restore should not leak old sidecars."""
    qemu_img = shutil.which("qemu-img")
    if qemu_img is None:
        pytest.skip("qemu-img is not installed")

    managed_disk = qemu_smol_vm.data_dir / "disks" / "vm001.qcow2"
    old_sidecar = managed_disk.with_name(f"{managed_disk.name}.restore-old.backing-0.qcow2")
    subprocess.run([qemu_img, "create", "-f", "qcow2", str(old_sidecar), "10M"], check=True)
    subprocess.run(
        [
            qemu_img,
            "create",
            "-f",
            "qcow2",
            "-b",
            str(old_sidecar),
            "-F",
            "qcow2",
            str(managed_disk),
        ],
        check=True,
    )
    config = qemu_config.model_copy(update={"rootfs_path": managed_disk, "rootfs_format": "qcow2"})
    qemu_smol_vm.state.create_vm(config)
    qemu_smol_vm.state.update_vm(
        "vm001",
        network=NetworkConfig(
            guest_ip="10.0.2.15",
            tap_device="qemu-user",
            guest_mac="52:54:00:5d:00:03",
            ssh_host_port=2204,
        ),
    )

    snapshot_dir = qemu_smol_vm.snapshot_dir / "snap-replace"
    snapshot_dir.mkdir(parents=True)
    snapshot_disk = snapshot_dir / "disk.qcow2"
    subprocess.run([qemu_img, "create", "-f", "qcow2", str(snapshot_disk), "10M"], check=True)
    network = qemu_smol_vm.state.get_vm("vm001").network
    assert network is not None
    snapshot = SnapshotInfo(
        snapshot_id="snap-replace",
        vm_id="vm001",
        backend="qemu",
        artifacts=SnapshotArtifacts(disk_path=snapshot_disk),
        vm_config=config,
        network_config=network,
        created_at=datetime.now(UTC),
    )
    qemu_smol_vm.state.create_snapshot(snapshot)
    process = MagicMock()
    process.pid = 98765
    process.poll.return_value = None

    with (
        patch.object(qemu_smol_vm, "_start_qemu", return_value=process),
        patch("celesto.runtime.qemu.QMPClient") as mock_client_cls,
    ):
        mock_client = _mock_qmp_client()
        mock_client_cls.return_value = mock_client
        qemu_smol_vm.restore_snapshot("snap-replace")

    assert not old_sidecar.exists()


def test_delete_qemu_snapshot_rejects_active_restored_vm(
    qemu_smol_vm: CelestoManager,
    qemu_config: VMConfig,
) -> None:
    """QEMU snapshots should not be deleted while their restored VM is active."""
    _create_qemu_vm(qemu_smol_vm, qemu_config)
    vm_info = qemu_smol_vm.get("vm001")
    assert vm_info.network is not None

    snapshot_dir = qemu_smol_vm.snapshot_dir / "snap-001"
    snapshot_dir.mkdir(parents=True)
    snapshot = SnapshotInfo(
        snapshot_id="snap-001",
        vm_id="vm001",
        backend="qemu",
        artifacts=SnapshotArtifacts(disk_path=snapshot_dir / "disk.qcow2"),
        vm_config=vm_info.config,
        network_config=vm_info.network,
        created_at=datetime.now(UTC),
    )
    snapshot.artifacts.disk_path.write_text("snapshotted-qcow2")
    qemu_smol_vm.state.create_snapshot(snapshot)

    qemu_smol_vm.delete("vm001")
    process = MagicMock()
    process.pid = 98765
    process.poll.return_value = None

    with (
        patch.object(qemu_smol_vm, "_start_qemu", return_value=process),
        patch("celesto.runtime.qemu.QMPClient") as mock_client_cls,
    ):
        mock_client = _mock_qmp_client()
        mock_client_cls.return_value = mock_client
        qemu_smol_vm.restore_snapshot("snap-001", resume_vm=True)

    with pytest.raises(CelestoError, match="active"):
        qemu_smol_vm.delete_snapshot("snap-001")


def test_snapshot_rejected_for_windows_guests(qemu_smol_vm: CelestoManager, tmp_path: Path) -> None:
    """Windows snapshot/restore is locked out in Phase 1 with a clear message."""
    rootfs = tmp_path / "win11.qcow2"
    rootfs.touch()
    config = VMConfig(
        vm_id="vm-win-snap",
        kernel_path=None,
        rootfs_path=rootfs,
        backend="qemu",
        guest_os=GuestOS.WINDOWS,
        boot_mode="firmware",
        disk_mode="shared",
    )
    vm_info = VMInfo(
        vm_id="vm-win-snap",
        status=VMState.RUNNING,
        config=config,
        network=NetworkConfig(
            guest_ip="10.0.2.15",
            tap_device="qemu-user",
            guest_mac="52:54:00:5d:00:01",
            ssh_host_port=2202,
        ),
    )
    with pytest.raises(CelestoError, match="Windows guests"):
        qemu_smol_vm._ensure_snapshot_supported(vm_info)


@pytest.mark.asyncio
async def test_async_delete_qemu_vm_removes_restored_backing_sidecars(
    qemu_smol_vm: CelestoManager,
    tmp_path: Path,
) -> None:
    """async_delete should mirror sync cleanup for restored backing sidecars."""
    qemu_img = shutil.which("qemu-img")
    if qemu_img is None:
        pytest.skip("qemu-img is not installed")

    kernel = tmp_path / "vmlinux"
    kernel.touch()
    managed_disk = qemu_smol_vm.data_dir / "disks" / "vm-async-sidecar.qcow2"
    sidecar = managed_disk.with_name(f"{managed_disk.name}.restore-test.backing-0.qcow2")
    subprocess.run([qemu_img, "create", "-f", "qcow2", str(sidecar), "10M"], check=True)
    subprocess.run(
        [
            qemu_img,
            "create",
            "-f",
            "qcow2",
            "-b",
            str(sidecar),
            "-F",
            "qcow2",
            str(managed_disk),
        ],
        check=True,
    )
    config = VMConfig(
        vm_id="vm-async-sidecar",
        kernel_path=kernel,
        rootfs_path=managed_disk,
        rootfs_format="qcow2",
        backend="qemu",
    )
    qemu_smol_vm.state.create_vm(config)

    await qemu_smol_vm.async_delete("vm-async-sidecar")

    assert not managed_disk.exists()
    assert not sidecar.exists()


def test_delete_qemu_vm_removes_restored_backing_sidecars(
    qemu_smol_vm: CelestoManager,
    tmp_path: Path,
) -> None:
    """Deleting a restored full snapshot should remove local backing sidecars too."""
    qemu_img = shutil.which("qemu-img")
    if qemu_img is None:
        pytest.skip("qemu-img is not installed")

    kernel = tmp_path / "vmlinux"
    kernel.touch()
    managed_disk = qemu_smol_vm.data_dir / "disks" / "vm-sidecar.qcow2"
    sidecar = managed_disk.with_name(f"{managed_disk.name}.restore-test.backing-0.qcow2")
    subprocess.run([qemu_img, "create", "-f", "qcow2", str(sidecar), "10M"], check=True)
    subprocess.run(
        [
            qemu_img,
            "create",
            "-f",
            "qcow2",
            "-b",
            str(sidecar),
            "-F",
            "qcow2",
            str(managed_disk),
        ],
        check=True,
    )
    config = VMConfig(
        vm_id="vm-sidecar",
        kernel_path=kernel,
        rootfs_path=managed_disk,
        rootfs_format="qcow2",
        backend="qemu",
    )
    qemu_smol_vm.state.create_vm(config)

    qemu_smol_vm.delete("vm-sidecar")

    assert not managed_disk.exists()
    assert not sidecar.exists()


def test_snapshot_rejected_for_raw_qemu_disks(
    qemu_smol_vm: CelestoManager,
    tmp_path: Path,
) -> None:
    """QEMU snapshot code only supports qcow2 managed disks today."""
    kernel = tmp_path / "vmlinux"
    rootfs = tmp_path / "vm-raw.ext4"
    kernel.touch()
    rootfs.touch()
    config = VMConfig(
        vm_id="vm-raw-snap",
        kernel_path=kernel,
        rootfs_path=rootfs,
        rootfs_format="raw-ext4",
        backend="qemu",
    )
    vm_info = VMInfo(
        vm_id="vm-raw-snap",
        status=VMState.RUNNING,
        config=config,
        network=NetworkConfig(
            guest_ip="10.0.2.15",
            tap_device="qemu-user",
            guest_mac="52:54:00:5d:00:02",
            ssh_host_port=2203,
        ),
    )

    with pytest.raises(CelestoError, match="raw QEMU disks"):
        qemu_smol_vm._ensure_snapshot_supported(vm_info)


def test_create_qemu_snapshot_defaults_to_full_type(
    qemu_smol_vm: CelestoManager,
    qemu_config: VMConfig,
    tmp_path: Path,
) -> None:
    """QEMU snapshots default to full for self-contained restore."""
    _running_qemu_vm(qemu_smol_vm, qemu_config, tmp_path)

    with patch("celesto.runtime.qemu.QMPClient") as mock_client_cls:
        mock_client = _mock_qmp_client()
        mock_client_cls.return_value = mock_client
        snapshot = qemu_smol_vm.create_snapshot("vm001", snapshot_id="snap-full")

    assert snapshot.snapshot_type is SnapshotType.FULL
    assert qemu_smol_vm.state.get_snapshot("snap-full").snapshot_type is SnapshotType.FULL


def test_create_qemu_disk_snapshot_uses_internal_sync_not_vmstate(
    qemu_smol_vm: CelestoManager,
    qemu_config: VMConfig,
    tmp_path: Path,
) -> None:
    """A disk-only snapshot must skip the RAM-dumping snapshot-save job.

    It uses the synchronous block-device internal snapshot instead, and still
    produces a self-contained disk artifact.
    """
    _running_qemu_vm(qemu_smol_vm, qemu_config, tmp_path)

    with patch("celesto.runtime.qemu.QMPClient") as mock_client_cls:
        mock_client = _mock_qmp_client()
        mock_client_cls.return_value = mock_client
        snapshot = qemu_smol_vm.create_snapshot(
            "vm001", snapshot_id="snap-disk", snapshot_type=SnapshotType.DISK
        )

    # No guest RAM dumped: the heavyweight job API is never touched.
    mock_client.snapshot_save.assert_not_called()
    mock_client.snapshot_delete.assert_not_called()
    # Disk-only internal snapshot taken and cleaned up synchronously.
    mock_client.blockdev_snapshot_internal_sync.assert_called_once()
    mock_client.blockdev_snapshot_delete_internal_sync.assert_called_once()

    persisted = qemu_smol_vm.state.get_snapshot("snap-disk")
    assert snapshot.snapshot_type is SnapshotType.DISK
    assert persisted.snapshot_type is SnapshotType.DISK
    # Self-contained standalone copy (like FULL), not an overlay.
    assert persisted.artifacts.disk_path.read_text() == "managed-qcow2"
    assert qemu_smol_vm.get("vm001").status == VMState.PAUSED


def _live_backup_commands() -> set[str]:
    return {
        "blockdev-add",
        "blockdev-backup",
        "blockdev-del",
        "block-dirty-bitmap-add",
        "block-dirty-bitmap-remove",
        "block-job-cancel",
        "job-cancel",
        "job-dismiss",
        "query-jobs",
        "query-named-block-nodes",
        "transaction",
    }


def _fake_qemu_img_create(command: list[str], **_kwargs: object) -> MagicMock:
    result = MagicMock(returncode=0, stdout="{}", stderr="")
    if len(command) > 1 and command[1] == "create":
        Path(command[-2]).touch()
    return result


def test_live_backup_identifiers_fit_qemu_block_node_limit() -> None:
    """Production QMP identifiers must fit QEMU's 31-character node-name cap."""
    job_id, target_node = _live_backup_identifiers("0123456789abcdef")

    assert job_id == "svmbj-0123456789abcdef"
    assert target_node == "svmbn-0123456789abcdef"
    assert len(job_id) <= _QEMU_BLOCK_NODE_NAME_MAX
    assert len(target_node) <= _QEMU_BLOCK_NODE_NAME_MAX


def test_qemu_dirty_bitmap_backup_rejects_empty_name() -> None:
    with pytest.raises(ValueError, match="bitmap_name"):
        QemuDirtyBitmapBackup(mode="new-base", bitmap_name="")


def test_qemu_dirty_bitmap_backup_requires_live_only_capture(
    qemu_smol_vm: CelestoManager,
    qemu_config: VMConfig,
    tmp_path: Path,
) -> None:
    _running_qemu_vm(qemu_smol_vm, qemu_config, tmp_path)

    with pytest.raises(CelestoError, match="live-only") as exc_info:
        qemu_smol_vm.create_snapshot(
            "vm001",
            snapshot_id="snap-bitmap-pausing",
            snapshot_type=SnapshotType.DISK,
            resume_source=True,
            qemu_dirty_bitmap_backup=QemuDirtyBitmapBackup(
                mode="new-base",
                bitmap_name="celesto-chain0",
            ),
        )

    assert exc_info.value.details["recovery_command"] == (
        "celesto computer snapshot create vm001 --snapshot-id snap-bitmap-pausing "
        "--snapshot-type disk --resume-source --live-only"
    )


def test_qemu_live_disk_snapshot_never_pauses_and_publishes_atomically(
    qemu_smol_vm: CelestoManager,
    qemu_config: VMConfig,
    tmp_path: Path,
) -> None:
    """LIVE_ONLY should use block backup and preserve the running source state."""
    _running_qemu_vm(qemu_smol_vm, qemu_config, tmp_path)

    with (
        patch("celesto.runtime.qemu.QMPClient") as mock_client_cls,
        patch.object(
            QemuRuntimeAdapter,
            "_qemu_img_virtual_size",
            return_value=(Path("/usr/bin/qemu-img"), 10 * 1024 * 1024),
        ),
        patch.object(QemuRuntimeAdapter, "_require_live_backup_space"),
        patch.object(QemuRuntimeAdapter, "_validate_live_backup_artifact"),
        patch("celesto.runtime.qemu.subprocess.run", side_effect=_fake_qemu_img_create),
    ):
        client = _mock_qmp_client()
        client.query_commands.return_value = _live_backup_commands()
        client.query_jobs.return_value = []
        client.query_named_block_nodes.return_value = []
        mock_client_cls.return_value = client

        snapshot = qemu_smol_vm.create_snapshot(
            "vm001",
            snapshot_id="snap-live",
            snapshot_type=SnapshotType.DISK,
            resume_source=True,
            capture_policy=SnapshotCapturePolicy.LIVE_ONLY,
        )

    client.stop_vm.assert_not_called()
    client.cont.assert_not_called()
    client.blockdev_snapshot_internal_sync.assert_not_called()
    client.blockdev_snapshot_delete_internal_sync.assert_not_called()
    client.blockdev_backup.assert_called_once()
    client.blockdev_del.assert_called_once()
    job_id = client.blockdev_backup.call_args.kwargs["job_id"]
    target_node = client.blockdev_backup.call_args.kwargs["target_node"]
    assert len(job_id) <= _QEMU_BLOCK_NODE_NAME_MAX
    assert len(target_node) <= _QEMU_BLOCK_NODE_NAME_MAX
    assert snapshot.artifacts.disk_path.name == "disk.qcow2"
    assert snapshot.artifacts.disk_path.exists()
    assert not (snapshot.artifacts.disk_path.parent / "disk.qcow2.partial").exists()
    assert qemu_smol_vm.get("vm001").status == VMState.RUNNING


def test_qemu_dirty_bitmap_new_base_returns_capture_metadata(
    qemu_smol_vm: CelestoManager,
    qemu_config: VMConfig,
    tmp_path: Path,
) -> None:
    """A new base should atomically create its bitmap and return its metadata."""
    _running_qemu_vm(qemu_smol_vm, qemu_config, tmp_path)
    created_bitmap = QMPDirtyBitmap(
        name="celesto-chain0",
        recording=True,
        busy=False,
        persistent=True,
        inconsistent=False,
        granularity=65536,
        dirty_bytes=0,
    )

    with (
        patch("celesto.runtime.qemu.QMPClient") as mock_client_cls,
        patch.object(
            QemuRuntimeAdapter,
            "_qemu_img_virtual_size",
            return_value=(Path("/usr/bin/qemu-img"), 10 * 1024 * 1024),
        ),
        patch.object(QemuRuntimeAdapter, "_require_live_backup_space"),
        patch.object(QemuRuntimeAdapter, "_validate_live_backup_artifact"),
        patch("celesto.runtime.qemu.subprocess.run", side_effect=_fake_qemu_img_create),
    ):
        client = _mock_qmp_client()
        client.query_commands.return_value = _live_backup_commands()
        client.query_dirty_bitmaps.side_effect = [[], [created_bitmap]]
        client.query_jobs.return_value = []
        client.query_named_block_nodes.return_value = []
        mock_client_cls.return_value = client

        snapshot = qemu_smol_vm.create_snapshot(
            "vm001",
            snapshot_id="snap-bitmap-base",
            snapshot_type=SnapshotType.DISK,
            resume_source=True,
            capture_policy=SnapshotCapturePolicy.LIVE_ONLY,
            qemu_dirty_bitmap_backup=QemuDirtyBitmapBackup(
                mode="new-base",
                bitmap_name="celesto-chain0",
            ),
        )

    client.start_full_backup_with_dirty_bitmap.assert_called_once()
    client.blockdev_backup.assert_not_called()
    assert snapshot.artifacts.disk_path.name == "disk.qcow2"
    assert snapshot.artifact_kind == "full"
    assert snapshot.virtual_size_bytes == 10 * 1024 * 1024
    assert snapshot.changed_bytes is None
    assert snapshot.bitmap_granularity_bytes == 65536
    assert snapshot.bitmap_name == "celesto-chain0"


def test_qemu_dirty_bitmap_increment_returns_sparse_capture_metadata(
    qemu_smol_vm: CelestoManager,
    qemu_config: VMConfig,
    tmp_path: Path,
) -> None:
    """An increment should require a usable bitmap and return dirty-byte metadata."""
    _running_qemu_vm(qemu_smol_vm, qemu_config, tmp_path)
    bitmap = QMPDirtyBitmap(
        name="celesto-chain0",
        recording=True,
        busy=False,
        persistent=True,
        inconsistent=False,
        granularity=65536,
        dirty_bytes=131072,
    )

    with (
        patch("celesto.runtime.qemu.QMPClient") as mock_client_cls,
        patch.object(
            QemuRuntimeAdapter,
            "_qemu_img_virtual_size",
            return_value=(Path("/usr/bin/qemu-img"), 10 * 1024 * 1024),
        ),
        patch.object(QemuRuntimeAdapter, "_require_live_backup_space") as require_live_backup_space,
        patch.object(QemuRuntimeAdapter, "_validate_live_backup_artifact"),
        patch("celesto.runtime.qemu.subprocess.run", side_effect=_fake_qemu_img_create),
    ):
        client = _mock_qmp_client()
        client.query_commands.return_value = _live_backup_commands()
        client.query_dirty_bitmaps.return_value = [bitmap]
        client.query_jobs.return_value = []
        client.query_named_block_nodes.return_value = []
        mock_client_cls.return_value = client

        snapshot = qemu_smol_vm.create_snapshot(
            "vm001",
            snapshot_id="snap-bitmap-increment",
            snapshot_type=SnapshotType.DISK,
            resume_source=True,
            capture_policy=SnapshotCapturePolicy.LIVE_ONLY,
            qemu_dirty_bitmap_backup=QemuDirtyBitmapBackup(
                mode="incremental",
                bitmap_name="celesto-chain0",
            ),
        )

    client.blockdev_backup_incremental.assert_called_once()
    client.blockdev_backup.assert_not_called()
    assert require_live_backup_space.call_args.kwargs["required_bytes"] == 131072
    assert snapshot.artifacts.disk_path.name == "increment.qcow2"
    assert snapshot.artifact_kind == "incremental"
    assert snapshot.virtual_size_bytes == 10 * 1024 * 1024
    assert snapshot.changed_bytes == 131072
    assert snapshot.bitmap_granularity_bytes == 65536
    assert snapshot.bitmap_name == "celesto-chain0"


def test_qemu_dirty_bitmap_increment_failure_keeps_bitmap(
    qemu_smol_vm: CelestoManager,
    qemu_config: VMConfig,
    tmp_path: Path,
) -> None:
    """A failed increment must not remove or clear its dirty bitmap."""
    _running_qemu_vm(qemu_smol_vm, qemu_config, tmp_path)
    bitmap = QMPDirtyBitmap(
        name="celesto-chain0",
        recording=True,
        busy=False,
        persistent=True,
        inconsistent=False,
        granularity=65536,
        dirty_bytes=131072,
    )

    with (
        patch("celesto.runtime.qemu.QMPClient") as mock_client_cls,
        patch.object(
            QemuRuntimeAdapter,
            "_qemu_img_virtual_size",
            return_value=(Path("/usr/bin/qemu-img"), 10 * 1024 * 1024),
        ),
        patch.object(QemuRuntimeAdapter, "_require_live_backup_space"),
        patch("celesto.runtime.qemu.subprocess.run", side_effect=_fake_qemu_img_create),
    ):
        client = _mock_qmp_client()
        client.query_commands.return_value = _live_backup_commands()
        client.query_dirty_bitmaps.return_value = [bitmap]
        client.query_jobs.return_value = []
        client.query_named_block_nodes.side_effect = lambda: (
            [{"node-name": client.blockdev_add.call_args.args[0]}]
            if client.blockdev_add.called
            else []
        )
        client.wait_for_job.side_effect = QMPJobFailedError(
            "QMP job failed", {"job_id": "job-increment", "error": "cancelled"}
        )
        mock_client_cls.return_value = client

        with pytest.raises(CelestoError, match="could not complete"):
            qemu_smol_vm.create_snapshot(
                "vm001",
                snapshot_id="snap-bitmap-failed",
                snapshot_type=SnapshotType.DISK,
                resume_source=True,
                capture_policy=SnapshotCapturePolicy.LIVE_ONLY,
                qemu_dirty_bitmap_backup=QemuDirtyBitmapBackup(
                    mode="incremental",
                    bitmap_name="celesto-chain0",
                ),
            )

    client.remove_dirty_bitmap.assert_not_called()
    assert not (qemu_smol_vm.snapshot_dir / "snap-bitmap-failed").exists()


def test_qemu_dirty_bitmap_new_base_failure_removes_new_bitmap(
    qemu_smol_vm: CelestoManager,
    qemu_config: VMConfig,
    tmp_path: Path,
) -> None:
    """A failed new base should remove the bitmap created by its transaction."""
    _running_qemu_vm(qemu_smol_vm, qemu_config, tmp_path)

    with (
        patch("celesto.runtime.qemu.QMPClient") as mock_client_cls,
        patch.object(
            QemuRuntimeAdapter,
            "_qemu_img_virtual_size",
            return_value=(Path("/usr/bin/qemu-img"), 10 * 1024 * 1024),
        ),
        patch.object(QemuRuntimeAdapter, "_require_live_backup_space"),
        patch("celesto.runtime.qemu.subprocess.run", side_effect=_fake_qemu_img_create),
    ):
        client = _mock_qmp_client()
        client.query_commands.return_value = _live_backup_commands()
        client.query_dirty_bitmaps.return_value = []
        client.query_jobs.return_value = []
        client.query_named_block_nodes.side_effect = lambda: (
            [{"node-name": client.blockdev_add.call_args.args[0]}]
            if client.blockdev_add.called
            else []
        )
        client.wait_for_job.side_effect = QMPJobFailedError(
            "QMP job failed", {"job_id": "job-base", "error": "write failed"}
        )
        mock_client_cls.return_value = client

        with pytest.raises(CelestoError, match="could not complete"):
            qemu_smol_vm.create_snapshot(
                "vm001",
                snapshot_id="snap-bitmap-base-failed",
                snapshot_type=SnapshotType.DISK,
                resume_source=True,
                capture_policy=SnapshotCapturePolicy.LIVE_ONLY,
                qemu_dirty_bitmap_backup=QemuDirtyBitmapBackup(
                    mode="new-base",
                    bitmap_name="celesto-chain0",
                ),
            )

    client.remove_dirty_bitmap.assert_called_once_with("rootdisk0", "celesto-chain0")
    assert not (qemu_smol_vm.snapshot_dir / "snap-bitmap-base-failed").exists()


def test_qemu_live_disk_snapshot_timeout_cancels_without_resuming(
    qemu_smol_vm: CelestoManager,
    qemu_config: VMConfig,
    tmp_path: Path,
) -> None:
    """A timed-out live backup should cancel and detach without sending cont."""
    _running_qemu_vm(qemu_smol_vm, qemu_config, tmp_path)

    with (
        patch("celesto.runtime.qemu.QMPClient") as mock_client_cls,
        patch.object(
            QemuRuntimeAdapter,
            "_qemu_img_virtual_size",
            return_value=(Path("/usr/bin/qemu-img"), 10 * 1024 * 1024),
        ),
        patch.object(QemuRuntimeAdapter, "_require_live_backup_space"),
        patch("celesto.runtime.qemu.subprocess.run", side_effect=_fake_qemu_img_create),
    ):
        client = _mock_qmp_client()
        client.query_commands.return_value = _live_backup_commands()

        def jobs() -> list[SimpleNamespace]:
            if not client.blockdev_backup.called:
                return []
            return [SimpleNamespace(job_id=client.blockdev_backup.call_args.kwargs["job_id"])]

        def nodes() -> list[dict[str, Any]]:
            if not client.blockdev_add.called:
                return []
            return [{"node-name": client.blockdev_add.call_args.args[0]}]

        client.query_jobs.side_effect = jobs
        client.query_named_block_nodes.side_effect = nodes
        client.wait_for_job.side_effect = [
            QMPJobTimeoutError(
                "Timed out waiting for QMP job",
                {"job_id": "job-timeout", "last_status": "running"},
            ),
            MagicMock(),
        ]
        mock_client_cls.return_value = client

        with pytest.raises(OperationTimeoutError, match="--snapshot-type disk --resume-source"):
            qemu_smol_vm.create_snapshot(
                "vm001",
                snapshot_id="snap-timeout",
                snapshot_type=SnapshotType.DISK,
                resume_source=True,
                capture_policy=SnapshotCapturePolicy.LIVE_ONLY,
                timeout_seconds=0.01,
            )

    client.cancel_job.assert_called()
    client.dismiss_job.assert_called()
    client.blockdev_del.assert_called()
    client.cont.assert_not_called()
    assert qemu_smol_vm.get("vm001").status == VMState.RUNNING
    assert not (qemu_smol_vm.snapshot_dir / "snap-timeout").exists()


def test_qemu_live_snapshot_shares_timeout_across_qemu_img_phases(
    qemu_smol_vm: CelestoManager,
    qemu_config: VMConfig,
    tmp_path: Path,
) -> None:
    """Preparation, job waiting, and validation should consume one deadline."""
    _running_qemu_vm(qemu_smol_vm, qemu_config, tmp_path)
    subprocess_timeouts: list[float] = []

    def run_qemu_img(command: list[str], *, timeout: float, **_kwargs: object) -> SimpleNamespace:
        subprocess_timeouts.append(timeout)
        action = command[1]
        stdout = ""
        if action == "info":
            stdout = '{"virtual-size": 10485760}' if "-U" in command else "{}"
        elif action == "measure":
            stdout = '{"required": 1}'
        elif action == "create":
            Path(command[-2]).touch()
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    with (
        patch("celesto.runtime.qemu.QMPClient") as mock_client_cls,
        patch("celesto.runtime.qemu.which", return_value=Path("/usr/bin/qemu-img")),
        patch("celesto.runtime.qemu.subprocess.run", side_effect=run_qemu_img),
        patch(
            "celesto.runtime.qemu.shutil.disk_usage",
            return_value=SimpleNamespace(free=1 << 40),
        ),
        patch("celesto.runtime.qemu.time.monotonic", side_effect=range(20)),
    ):
        client = _mock_qmp_client()
        client.query_commands.return_value = _live_backup_commands()
        client.query_jobs.return_value = []
        client.query_named_block_nodes.return_value = []
        mock_client_cls.return_value = client

        qemu_smol_vm.create_snapshot(
            "vm001",
            snapshot_id="snap-deadline",
            snapshot_type=SnapshotType.DISK,
            resume_source=True,
            capture_policy=SnapshotCapturePolicy.LIVE_ONLY,
            timeout_seconds=10.0,
        )

    assert subprocess_timeouts == [9.0, 8.0, 7.0, 5.0, 4.0]
    assert client.wait_for_job.call_args.kwargs["timeout"] == 6.0


def test_qemu_live_snapshot_subprocess_timeout_names_fallback_command(
    qemu_smol_vm: CelestoManager,
    qemu_config: VMConfig,
    tmp_path: Path,
) -> None:
    """A hung qemu-img phase should consume the shared budget and name recovery."""
    _running_qemu_vm(qemu_smol_vm, qemu_config, tmp_path)

    with (
        patch("celesto.runtime.qemu.QMPClient") as mock_client_cls,
        patch("celesto.runtime.qemu.which", return_value=Path("/usr/bin/qemu-img")),
        patch(
            "celesto.runtime.qemu.subprocess.run",
            side_effect=subprocess.TimeoutExpired(["qemu-img", "info"], 0.1),
        ),
    ):
        client = _mock_qmp_client()
        client.query_commands.return_value = _live_backup_commands()
        mock_client_cls.return_value = client

        with pytest.raises(OperationTimeoutError) as exc_info:
            qemu_smol_vm.create_snapshot(
                "vm001",
                snapshot_id="snap-prep-timeout",
                snapshot_type=SnapshotType.DISK,
                resume_source=True,
                capture_policy=SnapshotCapturePolicy.LIVE_ONLY,
                timeout_seconds=0.1,
            )

    assert exc_info.value.details["recovery_command"] == (
        "celesto computer snapshot create vm001 --snapshot-id snap-prep-timeout "
        "--snapshot-type disk --resume-source"
    )
    assert not (qemu_smol_vm.snapshot_dir / "snap-prep-timeout").exists()


def test_qemu_live_only_rejects_conflicting_final_state_before_qmp(
    qemu_smol_vm: CelestoManager,
    qemu_config: VMConfig,
    tmp_path: Path,
) -> None:
    """LIVE_ONLY cannot also request that a running source end paused."""
    _running_qemu_vm(qemu_smol_vm, qemu_config, tmp_path)

    with pytest.raises(CelestoError, match="--resume-source"):
        qemu_smol_vm.create_snapshot(
            "vm001",
            snapshot_id="snap-conflict",
            snapshot_type=SnapshotType.DISK,
            capture_policy=SnapshotCapturePolicy.LIVE_ONLY,
        )

    assert not (qemu_smol_vm.snapshot_dir / "snap-conflict").exists()


def test_qemu_bitmap_reconciliation_preserves_completed_unpublished_capture(
    qemu_smol_vm: CelestoManager,
    qemu_config: VMConfig,
    tmp_path: Path,
) -> None:
    """A successful bitmap capture must survive a process interruption."""
    _running_qemu_vm(qemu_smol_vm, qemu_config, tmp_path)
    job_id, target_node = _live_backup_identifiers("1111111111111111")
    snapshot_root = qemu_smol_vm.snapshot_dir / "snap-pending-increment"
    snapshot_root.mkdir()
    final_path = snapshot_root / "increment.qcow2"
    final_path.write_text("captured-delta")
    manifest_path = snapshot_root / "live-backup.json"
    manifest_path.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "vm_id": "vm001",
                "snapshot_id": "snap-pending-increment",
                "job_id": job_id,
                "target_node": target_node,
                "partial_path": str(snapshot_root / "increment.qcow2.partial"),
                "final_path": str(final_path),
                "phase": "artifact-published",
                "backup_mode": "incremental",
                "bitmap_name": "celesto-chain0",
                "virtual_size_bytes": 10 * 1024 * 1024,
            }
        )
    )

    with patch("celesto.runtime.qemu.QMPClient") as mock_client_cls:
        client = _mock_qmp_client()
        client.query_jobs.return_value = []
        client.query_named_block_nodes.return_value = []
        mock_client_cls.return_value = client

        with pytest.raises(CelestoError) as exc_info:
            qemu_smol_vm.create_snapshot(
                "vm001",
                snapshot_id="snap-next",
                snapshot_type=SnapshotType.DISK,
                resume_source=True,
                capture_policy=SnapshotCapturePolicy.LIVE_ONLY,
            )

    assert exc_info.value.details["capture_recovery_pending"] is True
    assert exc_info.value.details["artifact_path"] == str(final_path)
    assert exc_info.value.details["recovery_command"] == (
        "celesto computer snapshot delete snap-pending-increment"
    )
    assert "vm001" in str(exc_info.value)
    assert final_path.read_text() == "captured-delta"
    assert manifest_path.exists()
    client.blockdev_backup.assert_not_called()


def test_delete_snapshot_clears_adopted_bitmap_recovery_artifact(
    qemu_smol_vm: CelestoManager,
) -> None:
    """The documented delete command should clear an adopted recovery record."""
    snapshot_id = "snap-adopted-increment"
    snapshot_root = qemu_smol_vm.snapshot_dir / snapshot_id
    snapshot_root.mkdir()
    final_path = snapshot_root / "increment.qcow2"
    final_path.write_text("adopted-delta")
    (snapshot_root / "live-backup.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "vm_id": "vm001",
                "snapshot_id": snapshot_id,
                "backup_mode": "incremental",
                "phase": "artifact-published",
                "final_path": str(final_path),
            }
        )
    )

    qemu_smol_vm.delete_snapshot(snapshot_id)

    assert not snapshot_root.exists()


def test_qemu_bitmap_reconciliation_recovers_concluded_job_before_phase_write(
    qemu_smol_vm: CelestoManager,
    qemu_config: VMConfig,
    tmp_path: Path,
) -> None:
    """A crash after QMP submission must not discard a successful increment."""
    _running_qemu_vm(qemu_smol_vm, qemu_config, tmp_path)
    job_id, target_node = _live_backup_identifiers("3333333333333333")
    snapshot_root = qemu_smol_vm.snapshot_dir / "snap-concluded-increment"
    snapshot_root.mkdir()
    partial_path = snapshot_root / "increment.qcow2.partial"
    partial_path.write_text("completed-delta")
    final_path = snapshot_root / "increment.qcow2"
    manifest_path = snapshot_root / "live-backup.json"
    manifest_path.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "vm_id": "vm001",
                "snapshot_id": "snap-concluded-increment",
                "job_id": job_id,
                "target_node": target_node,
                "partial_path": str(partial_path),
                "final_path": str(final_path),
                "phase": "node-attached",
                "backup_mode": "incremental",
                "bitmap_name": "celesto-chain0",
                "artifact_kind": "incremental",
                "virtual_size_bytes": 10 * 1024 * 1024,
                "changed_bytes": 131072,
                "bitmap_granularity_bytes": 65536,
            }
        )
    )

    def qemu_img_result(command: list[str], **_kwargs: object) -> SimpleNamespace:
        stdout = '{"backing-filename": null}' if "info" in command else ""
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    with (
        patch("celesto.runtime.qemu.QMPClient") as mock_client_cls,
        patch("celesto.runtime.qemu.which", return_value="/usr/bin/qemu-img"),
        patch("celesto.runtime.qemu.subprocess.run", side_effect=qemu_img_result),
    ):
        client = _mock_qmp_client()
        client.query_jobs.return_value = [
            SimpleNamespace(job_id=job_id, status="concluded", error=None)
        ]
        client.query_named_block_nodes.return_value = [{"node-name": target_node}]
        mock_client_cls.return_value = client

        with pytest.raises(CelestoError) as exc_info:
            qemu_smol_vm.create_snapshot(
                "vm001",
                snapshot_id="snap-next",
                snapshot_type=SnapshotType.DISK,
                resume_source=True,
                capture_policy=SnapshotCapturePolicy.LIVE_ONLY,
            )

    assert exc_info.value.details["capture_recovery_pending"] is True
    assert final_path.read_text() == "completed-delta"
    assert not partial_path.exists()
    assert json.loads(manifest_path.read_text())["phase"] == "artifact-published"
    client.dismiss_job.assert_called_once_with(job_id)
    client.blockdev_del.assert_called_once_with(target_node)


def test_qemu_bitmap_recovery_timeout_keeps_pending_artifact(
    qemu_smol_vm: CelestoManager,
    qemu_config: VMConfig,
    tmp_path: Path,
) -> None:
    """A slow qemu-img recovery check should remain pending and actionable."""
    _running_qemu_vm(qemu_smol_vm, qemu_config, tmp_path)
    job_id, target_node = _live_backup_identifiers("4444444444444444")
    snapshot_root = qemu_smol_vm.snapshot_dir / "snap-slow-recovery"
    snapshot_root.mkdir()
    partial_path = snapshot_root / "increment.qcow2.partial"
    partial_path.write_text("completed-delta")
    manifest_path = snapshot_root / "live-backup.json"
    manifest_path.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "vm_id": "vm001",
                "snapshot_id": "snap-slow-recovery",
                "job_id": job_id,
                "target_node": target_node,
                "partial_path": str(partial_path),
                "final_path": str(snapshot_root / "increment.qcow2"),
                "phase": "job-concluded",
                "backup_mode": "incremental",
                "bitmap_name": "celesto-chain0",
                "artifact_kind": "incremental",
                "virtual_size_bytes": 10 * 1024 * 1024,
            }
        )
    )

    with (
        patch("celesto.runtime.qemu.QMPClient") as mock_client_cls,
        patch("celesto.runtime.qemu.which", return_value="/usr/bin/qemu-img"),
        patch(
            "celesto.runtime.qemu.subprocess.run",
            side_effect=subprocess.TimeoutExpired(["qemu-img", "check"], 1),
        ),
    ):
        client = _mock_qmp_client()
        client.query_jobs.return_value = []
        client.query_named_block_nodes.return_value = []
        mock_client_cls.return_value = client

        with pytest.raises(CelestoError) as exc_info:
            qemu_smol_vm.create_snapshot(
                "vm001",
                snapshot_id="snap-retry-after-timeout",
                snapshot_type=SnapshotType.DISK,
                resume_source=True,
                capture_policy=SnapshotCapturePolicy.LIVE_ONLY,
                timeout_seconds=1,
            )

    assert exc_info.value.details["capture_recovery_pending"] is True
    assert "vm001" in str(exc_info.value)
    assert "celesto computer snapshot create vm001" in exc_info.value.details["recovery_command"]
    assert partial_path.read_text() == "completed-delta"
    assert manifest_path.exists()


def test_qemu_bitmap_reconciliation_rejects_ambiguous_missing_job(
    qemu_smol_vm: CelestoManager,
    qemu_config: VMConfig,
    tmp_path: Path,
) -> None:
    """A missing job at the capture boundary must force a new base instead of guessing."""
    _running_qemu_vm(qemu_smol_vm, qemu_config, tmp_path)
    job_id, target_node = _live_backup_identifiers("2222222222222222")
    snapshot_root = qemu_smol_vm.snapshot_dir / "snap-ambiguous-increment"
    snapshot_root.mkdir()
    partial_path = snapshot_root / "increment.qcow2.partial"
    partial_path.write_text("unknown-delta")
    manifest_path = snapshot_root / "live-backup.json"
    manifest_path.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "vm_id": "vm001",
                "snapshot_id": "snap-ambiguous-increment",
                "job_id": job_id,
                "target_node": target_node,
                "partial_path": str(partial_path),
                "final_path": str(snapshot_root / "increment.qcow2"),
                "phase": "job-running",
                "backup_mode": "incremental",
                "bitmap_name": "celesto-chain0",
                "virtual_size_bytes": 10 * 1024 * 1024,
            }
        )
    )

    with patch("celesto.runtime.qemu.QMPClient") as mock_client_cls:
        client = _mock_qmp_client()
        client.query_jobs.return_value = []
        client.query_named_block_nodes.return_value = []
        mock_client_cls.return_value = client

        with pytest.raises(CelestoError) as exc_info:
            qemu_smol_vm.create_snapshot(
                "vm001",
                snapshot_id="snap-next",
                snapshot_type=SnapshotType.DISK,
                resume_source=True,
                capture_policy=SnapshotCapturePolicy.LIVE_ONLY,
            )

    assert exc_info.value.details["bitmap_state_ambiguous"] is True
    assert partial_path.read_text() == "unknown-delta"
    assert manifest_path.exists()
    client.blockdev_backup.assert_not_called()


def test_qemu_live_snapshot_reconciles_interrupted_backup(
    qemu_smol_vm: CelestoManager,
    qemu_config: VMConfig,
    tmp_path: Path,
) -> None:
    """Retrying the same ID should reclaim stale QMP resources and artifacts."""
    _running_qemu_vm(qemu_smol_vm, qemu_config, tmp_path)
    old_job, old_node = _live_backup_identifiers("deadbeefdeadbeef")
    old_root = qemu_smol_vm.snapshot_dir / "snap-interrupted"
    old_root.mkdir()
    old_partial = old_root / "disk.qcow2.partial"
    old_partial.touch()
    (old_root / "live-backup.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "vm_id": "vm001",
                "snapshot_id": "snap-interrupted",
                "job_id": old_job,
                "target_node": old_node,
                "partial_path": str(old_partial),
                "final_path": str(old_root / "disk.qcow2"),
                "phase": "job-running",
            }
        )
    )

    with (
        patch("celesto.runtime.qemu.QMPClient") as mock_client_cls,
        patch.object(
            QemuRuntimeAdapter,
            "_qemu_img_virtual_size",
            return_value=(Path("/usr/bin/qemu-img"), 10 * 1024 * 1024),
        ),
        patch.object(QemuRuntimeAdapter, "_require_live_backup_space"),
        patch.object(QemuRuntimeAdapter, "_validate_live_backup_artifact"),
        patch("celesto.runtime.qemu.subprocess.run", side_effect=_fake_qemu_img_create),
    ):
        client = _mock_qmp_client()
        jobs = {old_job}
        nodes = {old_node}
        client.query_commands.return_value = _live_backup_commands()
        client.query_jobs.side_effect = lambda: [SimpleNamespace(job_id=job_id) for job_id in jobs]
        client.query_named_block_nodes.side_effect = lambda: [
            {"node-name": node_name} for node_name in nodes
        ]
        client.blockdev_add.side_effect = lambda node_name, _path: nodes.add(node_name)
        client.blockdev_backup.side_effect = lambda **kwargs: jobs.add(kwargs["job_id"])
        client.wait_for_job.side_effect = lambda job_id, **_kwargs: jobs.discard(job_id)
        client.blockdev_del.side_effect = lambda node_name: nodes.discard(node_name)
        mock_client_cls.return_value = client

        qemu_smol_vm.create_snapshot(
            "vm001",
            snapshot_id="snap-interrupted",
            snapshot_type=SnapshotType.DISK,
            resume_source=True,
            capture_policy=SnapshotCapturePolicy.LIVE_ONLY,
        )

    assert old_root.exists()
    assert not old_partial.exists()
    assert (old_root / "disk.qcow2").exists()
    assert not (old_root / "live-backup.json").exists()
    assert old_job not in jobs
    assert old_node not in nodes
    client.cancel_job.assert_any_call(old_job)


def test_qemu_live_snapshot_removes_corrupt_same_id_journal(
    qemu_smol_vm: CelestoManager,
    qemu_config: VMConfig,
    tmp_path: Path,
) -> None:
    """A corrupt journal must not permanently block retries of that snapshot ID."""
    _running_qemu_vm(qemu_smol_vm, qemu_config, tmp_path)
    snapshot_root = qemu_smol_vm.snapshot_dir / "snap-corrupt"
    snapshot_root.mkdir()
    manifest_path = snapshot_root / "live-backup.json"
    # Invalid UTF-8 exercises the unreadable-journal recovery path (not just
    # a syntactically malformed JSON document).
    manifest_path.write_bytes(b"\xff")

    with (
        patch("celesto.runtime.qemu.QMPClient") as mock_client_cls,
        patch.object(
            QemuRuntimeAdapter,
            "_qemu_img_virtual_size",
            return_value=(Path("/usr/bin/qemu-img"), 10 * 1024 * 1024),
        ),
        patch.object(QemuRuntimeAdapter, "_require_live_backup_space"),
        patch.object(QemuRuntimeAdapter, "_validate_live_backup_artifact"),
        patch("celesto.runtime.qemu.subprocess.run", side_effect=_fake_qemu_img_create),
    ):
        client = _mock_qmp_client()
        client.query_commands.return_value = _live_backup_commands()
        client.query_jobs.return_value = []
        client.query_named_block_nodes.return_value = []
        mock_client_cls.return_value = client

        snapshot = qemu_smol_vm.create_snapshot(
            "vm001",
            snapshot_id="snap-corrupt",
            snapshot_type=SnapshotType.DISK,
            resume_source=True,
            capture_policy=SnapshotCapturePolicy.LIVE_ONLY,
        )

    assert snapshot.artifacts.disk_path == snapshot_root / "disk.qcow2"
    assert snapshot.artifacts.disk_path.exists()
    assert not manifest_path.exists()


def test_qemu_live_snapshot_rejects_untrusted_journal_cleanup_targets(
    qemu_smol_vm: CelestoManager,
    qemu_config: VMConfig,
    tmp_path: Path,
) -> None:
    """Journal fields must not select files or QMP resources for cleanup."""
    _running_qemu_vm(qemu_smol_vm, qemu_config, tmp_path)
    snapshot_root = qemu_smol_vm.snapshot_dir / "snap-hostile"
    snapshot_root.mkdir()
    external_partial = tmp_path / "keep-partial.qcow2"
    external_final = tmp_path / "keep-final.qcow2"
    external_partial.write_text("keep-partial")
    external_final.write_text("keep-final")
    manifest_path = snapshot_root / "live-backup.json"
    manifest_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "vm_id": "vm001",
                "snapshot_id": "snap-hostile",
                "job_id": "victim-job",
                "target_node": "rootdisk0",
                "partial_path": str(external_partial),
                "final_path": str(external_final),
                "phase": "job-running",
            }
        )
    )

    with (
        patch("celesto.runtime.qemu.QMPClient") as mock_client_cls,
        patch.object(
            QemuRuntimeAdapter,
            "_qemu_img_virtual_size",
            return_value=(Path("/usr/bin/qemu-img"), 10 * 1024 * 1024),
        ),
        patch.object(QemuRuntimeAdapter, "_require_live_backup_space"),
        patch.object(QemuRuntimeAdapter, "_validate_live_backup_artifact"),
        patch("celesto.runtime.qemu.subprocess.run", side_effect=_fake_qemu_img_create),
    ):
        client = _mock_qmp_client()
        client.query_commands.return_value = _live_backup_commands()
        client.query_jobs.return_value = [SimpleNamespace(job_id="victim-job")]
        client.query_named_block_nodes.return_value = [{"node-name": "rootdisk0"}]
        mock_client_cls.return_value = client

        snapshot = qemu_smol_vm.create_snapshot(
            "vm001",
            snapshot_id="snap-hostile",
            snapshot_type=SnapshotType.DISK,
            resume_source=True,
            capture_policy=SnapshotCapturePolicy.LIVE_ONLY,
        )

    assert snapshot.artifacts.disk_path == snapshot_root / "disk.qcow2"
    assert external_partial.read_text() == "keep-partial"
    assert external_final.read_text() == "keep-final"
    assert not manifest_path.exists()
    client.cancel_job.assert_not_called()
    assert all(call.args != ("rootdisk0",) for call in client.blockdev_del.call_args_list)


def test_qemu_live_snapshot_reclaims_unpersisted_published_artifact(
    qemu_smol_vm: CelestoManager,
    qemu_config: VMConfig,
    tmp_path: Path,
) -> None:
    """A crash after publication should not strand an invisible snapshot."""
    _running_qemu_vm(qemu_smol_vm, qemu_config, tmp_path)
    old_job, old_node = _live_backup_identifiers("feedfacefeedface")
    old_root = qemu_smol_vm.snapshot_dir / "snap-published-orphan"
    old_root.mkdir()
    old_final = old_root / "disk.qcow2"
    old_final.write_text("orphaned-published-artifact")
    (old_root / "live-backup.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "vm_id": "vm001",
                "snapshot_id": "snap-published-orphan",
                "job_id": old_job,
                "target_node": old_node,
                "partial_path": str(old_root / "disk.qcow2.partial"),
                "final_path": str(old_final),
                "phase": "artifact-published",
            }
        )
    )

    with (
        patch("celesto.runtime.qemu.QMPClient") as mock_client_cls,
        patch.object(
            QemuRuntimeAdapter,
            "_qemu_img_virtual_size",
            return_value=(Path("/usr/bin/qemu-img"), 10 * 1024 * 1024),
        ),
        patch.object(QemuRuntimeAdapter, "_require_live_backup_space"),
        patch.object(QemuRuntimeAdapter, "_validate_live_backup_artifact"),
        patch("celesto.runtime.qemu.subprocess.run", side_effect=_fake_qemu_img_create),
    ):
        client = _mock_qmp_client()
        client.query_commands.return_value = _live_backup_commands()
        client.query_jobs.return_value = []
        client.query_named_block_nodes.return_value = []
        mock_client_cls.return_value = client

        snapshot = qemu_smol_vm.create_snapshot(
            "vm001",
            snapshot_id="snap-published-orphan",
            snapshot_type=SnapshotType.DISK,
            resume_source=True,
            capture_policy=SnapshotCapturePolicy.LIVE_ONLY,
        )

    assert snapshot.artifacts.disk_path == old_final
    assert old_final.read_text() == ""
    assert not (old_root / "live-backup.json").exists()


def test_qemu_live_snapshot_preserves_persisted_published_artifact(
    qemu_smol_vm: CelestoManager,
    qemu_config: VMConfig,
    tmp_path: Path,
) -> None:
    """Journal cleanup must not remove a snapshot already recorded in state."""
    _running_qemu_vm(qemu_smol_vm, qemu_config, tmp_path)
    old_job, old_node = _live_backup_identifiers("cafebabecafebabe")
    old_root = qemu_smol_vm.snapshot_dir / "snap-persisted"
    old_root.mkdir()
    old_final = old_root / "disk.qcow2"
    old_final.write_text("persisted-artifact")
    vm_info = qemu_smol_vm.get("vm001")
    assert vm_info.network is not None
    snapshot = SnapshotInfo(
        snapshot_id="snap-persisted",
        vm_id="vm001",
        backend="qemu",
        artifacts=SnapshotArtifacts(disk_path=old_final),
        vm_config=vm_info.config,
        network_config=vm_info.network,
        created_at=datetime.now(UTC),
        snapshot_type=SnapshotType.DISK,
    )
    qemu_smol_vm.state.create_snapshot(snapshot)
    manifest_path = old_root / "live-backup.json"
    manifest_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "vm_id": "vm001",
                "snapshot_id": "snap-persisted",
                "job_id": old_job,
                "target_node": old_node,
                "partial_path": str(old_root / "disk.qcow2.partial"),
                "final_path": str(old_final),
                "phase": "artifact-published",
            }
        )
    )

    with patch("celesto.runtime.qemu.QMPClient") as mock_client_cls:
        client = _mock_qmp_client()
        client.query_jobs.return_value = []
        client.query_named_block_nodes.return_value = []
        mock_client_cls.return_value = client

        with pytest.raises(CelestoError, match="already exists"):
            qemu_smol_vm.create_snapshot(
                "vm001",
                snapshot_id="snap-persisted",
                snapshot_type=SnapshotType.DISK,
                resume_source=True,
                capture_policy=SnapshotCapturePolicy.LIVE_ONLY,
            )

    assert old_final.read_text() == "persisted-artifact"
    assert not manifest_path.exists()


@pytest.mark.parametrize(
    ("first_vm", "first_snapshot", "second_vm", "second_snapshot"),
    [
        ("vm001", "snap-a", "vm001", "snap-b"),
        ("vm001", "snap-shared", "vm002", "snap-shared"),
    ],
)
def test_snapshot_operation_locks_serialize_vm_and_snapshot_id(
    tmp_path: Path,
    first_vm: str,
    first_snapshot: str,
    second_vm: str,
    second_snapshot: str,
) -> None:
    """Concurrent requests must not reconcile another active snapshot."""
    first = CelestoManager(data_dir=tmp_path / "data", socket_dir=tmp_path / "sockets")
    second = CelestoManager(data_dir=tmp_path / "data", socket_dir=tmp_path / "sockets")
    acquired = threading.Event()

    def acquire_second() -> None:
        with second._snapshot_operation_locks(second_vm, second_snapshot):
            acquired.set()

    with first._snapshot_operation_locks(first_vm, first_snapshot):
        contender = threading.Thread(target=acquire_second)
        contender.start()
        assert not acquired.wait(timeout=0.1)

    assert acquired.wait(timeout=2.0)
    contender.join(timeout=2.0)
    assert not contender.is_alive()


def test_restore_qemu_disk_snapshot_boots_fresh_without_loading_vmstate(
    qemu_smol_vm: CelestoManager,
    qemu_config: VMConfig,
) -> None:
    """Restoring a disk-only snapshot boots fresh: no snapshot-load of RAM."""
    _create_qemu_vm(qemu_smol_vm, qemu_config)
    vm_info = qemu_smol_vm.get("vm001")
    assert vm_info.network is not None

    snapshot_dir = qemu_smol_vm.snapshot_dir / "snap-disk"
    snapshot_dir.mkdir(parents=True)
    snapshot = SnapshotInfo(
        snapshot_id="snap-disk",
        vm_id="vm001",
        backend="qemu",
        artifacts=SnapshotArtifacts(disk_path=snapshot_dir / "disk.qcow2"),
        vm_config=vm_info.config,
        network_config=vm_info.network,
        created_at=datetime.now(UTC),
        snapshot_type=SnapshotType.DISK,
    )
    snapshot.artifacts.disk_path.write_text("disk-only-qcow2")
    qemu_smol_vm.state.create_snapshot(snapshot)

    qemu_smol_vm.delete("vm001")
    process = MagicMock()
    process.pid = 98765
    process.poll.return_value = None

    with (
        patch.object(qemu_smol_vm, "_start_qemu", return_value=process),
        patch("celesto.runtime.qemu.QMPClient") as mock_client_cls,
    ):
        mock_client = _mock_qmp_client()
        mock_client_cls.return_value = mock_client
        restored = qemu_smol_vm.restore_snapshot("snap-disk", resume_vm=True)

    managed_disk = qemu_smol_vm.data_dir / "disks" / "vm001.qcow2"
    assert managed_disk.read_text() == "disk-only-qcow2"
    # Fresh boot: never resumes saved RAM, just continues the cold boot.
    mock_client.snapshot_load.assert_not_called()
    mock_client.cont.assert_called_once()
    assert restored.status == VMState.RUNNING


def test_create_qemu_diff_snapshot_records_type(
    qemu_smol_vm: CelestoManager,
    qemu_config: VMConfig,
    tmp_path: Path,
) -> None:
    """A diff QEMU snapshot records its type and takes the overlay copy path."""
    _running_qemu_vm(qemu_smol_vm, qemu_config, tmp_path)

    with (
        patch("celesto.runtime.qemu.QMPClient") as mock_client_cls,
        patch.object(
            QemuRuntimeAdapter,
            "_copy_disk_overlay",
            side_effect=lambda source, dest: dest.write_text(Path(source).read_text()),
        ) as mock_overlay,
    ):
        mock_client = _mock_qmp_client()
        mock_client_cls.return_value = mock_client
        snapshot = qemu_smol_vm.create_snapshot(
            "vm001", snapshot_id="snap-diff", snapshot_type=SnapshotType.DIFF
        )

    mock_overlay.assert_called_once()
    persisted = qemu_smol_vm.state.get_snapshot("snap-diff")
    assert snapshot.snapshot_type is SnapshotType.DIFF
    assert persisted.snapshot_type is SnapshotType.DIFF
    assert persisted.artifacts.disk_path.read_text() == "managed-qcow2"
