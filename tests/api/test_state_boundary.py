# Copyright 2026 Celesto AI
"""Regression tests for the SDK/CLI persistence boundary."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from celesto.cli.service import CLIService
from celesto.cli.state import create_cli_state_manager
from celesto.exceptions import CelestoError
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
            assert error.value.details["recovery_command"] == f"celesto computer {action} demo"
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
        with first._vm_operation_guard("demo", "delete"), pytest.raises(CelestoError, match="busy"):
            second.ensure_network_connectivity(info)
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
