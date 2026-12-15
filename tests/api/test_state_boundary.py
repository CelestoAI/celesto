# Copyright 2026 Celesto AI
"""Regression tests for the SDK/CLI persistence boundary."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import threading
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from celesto.cli.service import CLIService
from celesto.cli.state import create_cli_state_manager
from celesto.exceptions import CelestoError, OperationTimeoutError
from celesto.storage import MemoryStateManager
from celesto.types import VMState
from celesto.vm import CelestoManager


def _run_isolated(script: str, data_dir: Path) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["CELESTO_DATA_DIR"] = str(data_dir)
    result = subprocess.run(
        [sys.executable, "-c", script],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert result.returncode == 0, result.stderr or result.stdout
    return result


def test_sdk_uses_memory_state_without_importing_sqlite(tmp_path: Path) -> None:
    result = _run_isolated(
        """
import sys
from pathlib import Path
from celesto.vm import CelestoManager
manager = CelestoManager(backend='qemu')
assert type(manager.state).__name__ == 'MemoryStateManager'
assert not (manager.data_dir / 'celesto.db').exists()
assert 'celesto.cli._sqlite' not in sys.modules
manager.close()
print('ok')
""",
        tmp_path / "sdk",
    )
    assert result.stdout.strip() == "ok"


def test_http_api_does_not_import_cli_sqlite(tmp_path: Path) -> None:
    pytest.importorskip("fastapi")
    result = _run_isolated(
        """
import sys
from pathlib import Path
from celesto.server.app import create_app
create_app()
assert not (Path(__import__('os').environ['CELESTO_DATA_DIR']) / 'celesto.db').exists()
assert 'celesto.cli._sqlite' not in sys.modules
print('ok')
""",
        tmp_path / "api",
    )
    assert result.stdout.strip() == "ok"


def test_cli_state_keeps_existing_database_location(tmp_path: Path) -> None:
    db_path = tmp_path / "celesto.db"
    state = create_cli_state_manager(db_path)
    try:
        assert db_path.exists()
    finally:
        state.close()


def test_memory_state_requires_a_secure_lock_directory() -> None:
    with pytest.raises(ValueError, match="data_dir is required"):
        MemoryStateManager()


def test_cli_service_reuses_one_inventory(tmp_path: Path) -> None:
    state_manager = MagicMock()
    with patch(
        "celesto.cli.state.create_cli_state_manager", return_value=state_manager
    ) as create_state:
        service = CLIService(tmp_path)

    assert service.state_manager() is state_manager
    assert service.state_manager() is state_manager
    create_state.assert_called_once_with(tmp_path / "celesto.db")


def test_transient_resource_claims_coordinate_process_local_managers(tmp_path: Path) -> None:
    first = MemoryStateManager(tmp_path)
    second = MemoryStateManager(tmp_path)

    assert first.reserve_ssh_port("one") == 2200
    assert second.reserve_ssh_port("two") == 2201

    first.release_ssh_port("one")
    assert second.reserve_ssh_port("three") == 2200


@pytest.mark.asyncio
@pytest.mark.parametrize("inventory", ["cli", "memory"])
@pytest.mark.parametrize(
    "operation",
    ["start", "async_start", "pause", "resume", "create_snapshot", "delete", "async_delete"],
)
async def test_inventory_lifecycle_claim(tmp_path: Path, inventory: str, operation: str) -> None:
    """Independent handles coordinate before reading state, even with different runtime paths."""
    root = tmp_path / "inventory"

    def manager(name: str) -> CelestoManager:
        state = CLIService(root).state_manager() if inventory == "cli" else MemoryStateManager(root)
        return CelestoManager(data_dir=tmp_path / name, state_manager=state, backend="firecracker")

    with manager("first") as first, manager("second") as second:
        with (
            first._vm_operation_guard("demo", "stop"),
            patch.object(second.state, "get_vm", side_effect=AssertionError("unexpected read")),
            patch.object(second, "_snapshot_operation_locks") as snapshot_locks,
        ):
            with pytest.raises(CelestoError, match="busy") as error:
                if operation.startswith("async_"):
                    await getattr(second, operation)("demo")
                else:
                    getattr(second, operation)("demo")
            action = operation.removeprefix("async_").replace("create_snapshot", "snapshot create")
            assert error.value.details["recovery_command"].startswith(
                f"celesto computer {action} demo"
            )
            assert not second._active_vm_operations
            snapshot_locks.assert_not_called()
            with second._vm_operation_guard("other", "stop"):
                assert "other" in second._active_vm_operations

        with second._vm_operation_guard("demo", "stop"):
            assert "demo" in second._active_vm_operations


def test_network_repair_reads_claimed_inventory(tmp_path: Path) -> None:
    service = CLIService(tmp_path)
    with (
        service.manager(data_dir=tmp_path, backend="firecracker") as first,
        service.manager(data_dir=tmp_path, backend="firecracker") as second,
        patch.object(second.state, "get_vm") as read,
        patch.object(second, "_ensure_network_connectivity_claimed") as repair,
    ):
        info = MagicMock(vm_id="demo")
        info.config.backend = "firecracker"
        info.config.guest_os = "linux"
        with first._vm_operation_guard("demo", "delete"), pytest.raises(CelestoError, match="busy"):
            second.ensure_network_connectivity(info, timeout=0)
        read.assert_not_called()
        repair.assert_not_called()
        second.ensure_network_connectivity(info)
        read.assert_called_once_with("demo")
        repair.assert_called_once_with(read.return_value)


@pytest.mark.asyncio
async def test_policy_worker_holds_shared_claim_through_cancellation(tmp_path: Path) -> None:
    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), threading.Event()

    def prepare(*_args: object) -> None:
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5), "test did not release the policy worker"

    with (
        CLIService(tmp_path).manager(data_dir=tmp_path, backend="firecracker") as first,
        CLIService(tmp_path).manager(data_dir=tmp_path, backend="firecracker") as second,
        patch.object(
            first.state, "get_vm", return_value=MagicMock(vm_id="demo", status=VMState.STOPPED)
        ),
        patch.object(first, "_check_workspace_mounts"),
        patch.object(first, "_backend_for_vm", return_value="firecracker"),
        patch.object(first, "_prepare_execution_policy", side_effect=prepare),
        patch.object(first, "_runtime_adapter_for_backend") as runtime,
    ):
        task = asyncio.create_task(first.async_start("demo"))
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            task.cancel()
            await asyncio.sleep(0)
            with (
                pytest.raises(CelestoError, match="busy"),
                second._vm_operation_guard("demo", "delete"),
            ):
                pytest.fail("claim released before policy completion")
        finally:
            release.set()
            await asyncio.wait({task}, timeout=5)
        with pytest.raises(asyncio.CancelledError):
            task.result()
        runtime.assert_not_called()
        with second._vm_operation_guard("demo", "delete"):
            assert "demo" in second._active_vm_operations


class TestRepairCoordination:
    @pytest.fixture
    def info(self) -> MagicMock:
        info = MagicMock(vm_id="demo")
        info.config.backend = "firecracker"
        info.config.guest_os = "linux"
        return info

    def test_waits_for_start_then_reads_current_state(
        self, tmp_path: Path, info: MagicMock
    ) -> None:
        with (
            CelestoManager(data_dir=tmp_path, backend="firecracker") as first,
            CelestoManager(data_dir=tmp_path, backend="firecracker") as second,
            ExitStack() as holder,
            patch.object(second.state, "get_vm") as read,
            patch.object(second, "_ensure_network_connectivity_claimed") as repair,
            patch("celesto.vm.time.sleep", side_effect=lambda _: holder.close()) as wait,
        ):
            holder.enter_context(first._vm_operation_guard("demo", "start"))
            second.ensure_network_connectivity(info, timeout=5)
            wait.assert_called_once()
            read.assert_called_once_with("demo")
            repair.assert_called_once_with(read.return_value)

    def test_parallel_repair_respects_deadline(self, tmp_path: Path, info: MagicMock) -> None:
        command = "celesto computer ssh demo"
        with (
            CelestoManager(data_dir=tmp_path, backend="firecracker") as first,
            CelestoManager(data_dir=tmp_path, backend="firecracker") as second,
            first._vm_operation_guard("demo", None),
            patch.object(second.state, "get_vm") as read,
            patch("celesto.vm.time.monotonic", return_value=10.0) as clock,
            patch(
                "celesto.vm.time.sleep", side_effect=lambda _: setattr(clock, "return_value", 11.0)
            ) as wait,
            pytest.raises(OperationTimeoutError) as error,
        ):
            second.ensure_network_connectivity(info, timeout=0.01, recovery_command=command)
        wait.assert_called_once_with(pytest.approx(0.01))
        read.assert_not_called()
        assert error.value.details["recovery_command"] == command
        assert error.value.details["vm_id"] == "demo"
        assert "pause" not in str(error.value)

    def test_live_capture_allows_repair_but_excludes_delete(self, tmp_path: Path) -> None:
        with (
            CelestoManager(data_dir=tmp_path, backend="firecracker") as first,
            CelestoManager(data_dir=tmp_path, backend="firecracker") as second,
            first._vm_operation_guard("demo", "snapshot create", live_snapshot=True),
        ):
            for manager in (first, second):
                with (
                    manager._vm_operation_guard("demo", None),
                    pytest.raises(CelestoError, match="busy"),
                    second._vm_operation_guard("demo", "delete"),
                ):
                    pytest.fail("deletion should be exclusive")
            with (
                pytest.raises(CelestoError, match="busy"),
                second._vm_operation_guard("demo", "delete"),
            ):
                pytest.fail("live capture should exclude deletion")

    def test_slirp_needs_no_repair_claim(self, tmp_path: Path, info: MagicMock) -> None:
        info.config.backend = "qemu"
        info.config.qemu_network = "slirp"
        info.config.network_attachment.mode = "nat"
        info.config.internet_settings = None
        with (
            CelestoManager(data_dir=tmp_path, backend="qemu") as manager,
            patch.object(manager, "_acquire_operation_lock") as acquire,
            patch.object(manager, "_validate_network_policy") as validate,
        ):
            manager.ensure_network_connectivity(info)
            acquire.assert_not_called()
            validate.assert_called_once()

    def test_close_keeps_session_until_it_can_claim_stop(self, tmp_path: Path) -> None:
        with (
            CelestoManager(data_dir=tmp_path, backend="qemu") as owner,
            CelestoManager(data_dir=tmp_path, backend="qemu") as peer,
            patch.object(owner, "_stop_claimed") as stop,
        ):
            session = MagicMock()
            owner._public_egress["demo"] = session
            with (
                peer._vm_operation_guard("demo", "start"),
                pytest.raises(CelestoError, match="busy"),
            ):
                owner.close()
            stop.assert_not_called()
            session.delete.assert_not_called()
            owner.close()
            stop.assert_called_once_with("demo", 10.0)
            session.delete.assert_called_once()

    def test_lock_error_releases_claim(self, tmp_path: Path) -> None:
        with CelestoManager(data_dir=tmp_path, backend="firecracker") as manager:
            with (
                patch.object(manager, "_acquire_operation_lock", side_effect=PermissionError),
                pytest.raises(CelestoError, match="Could not lock computer") as error,
                manager._vm_operation_guard("demo", "start"),
            ):
                pytest.fail("lock required")
            assert error.value.details["recovery_command"] == "celesto computer start demo"
            with manager._vm_operation_guard("demo", "start"):
                pass

    def test_new_lock_belongs_to_invoking_user(self, tmp_path: Path) -> None:
        with CelestoManager(data_dir=tmp_path, backend="firecracker") as manager:
            manager.state.operation_lock_dir.mkdir(parents=True, exist_ok=True)
            owner = MagicMock(pw_uid=1234, pw_gid=5678)
            with (
                patch("celesto.vm._get_sudo_user_info", return_value=owner),
                patch("celesto.vm.os.fchown") as assign,
            ):
                for _ in range(2):
                    with manager._vm_operation_guard("demo", "start"):
                        pass
                assign.assert_called_once()
                assert assign.call_args.args[1:] == (1234, 5678)
