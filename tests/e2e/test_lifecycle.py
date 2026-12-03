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

"""End-to-end lifecycle of real sandboxes via the public ``Celesto`` API.

The shared-sandbox tests are a deliberately *ordered, stateful* smoke: the one
VM from the ``vm`` fixture (booted once per variant) is walked through its
lifecycle, asserting one capability per step. An early failure (e.g. boot)
cascades — the signal we want from a smoke suite.

Sequence: start -> exec -> upload/download -> pause/resume -> stop/cleanup.

Snapshot/restore is the exception: ``restore_snapshot`` rebuilds the *original*
VM identity in place, which would corrupt a shared sandbox, so it runs against
its own throwaway VM at the end.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import threading
import uuid
from contextlib import suppress
from pathlib import Path

import pytest
from _util import (
    BOOT_TIMEOUT,
    E2E_BACKENDS,
    E2EBackend,
    require_backend_available,
    selected_backend,
)

from celesto import Celesto
from celesto.exceptions import VMNotFoundError
from celesto.runtime.backends import BACKEND_FIRECRACKER
from celesto.types import SnapshotType, VMState

pytestmark = pytest.mark.e2e

# ---------------------------------------------------------------------------
# Shared sandbox: one VM (per transport), walked through its lifecycle.
# ---------------------------------------------------------------------------


def test_start(vm: Celesto) -> None:
    """The fixture booted; the VM is running and ready to take commands."""
    assert vm.status == VMState.RUNNING
    assert vm.can_run_commands()


@pytest.mark.parametrize("native_exec", [False, True], ids=["default", "native-exec"])
def test_exec(vm: Celesto, e2e_variant, native_exec, monkeypatch, tmp_path) -> None:
    """A command runs and its stdout comes back."""
    if native_exec:
        if e2e_variant.backend != BACKEND_FIRECRACKER or e2e_variant.transport != "vsock":
            pytest.skip("native exec selection is limited to the Firecracker Unix bridge")
        from celesto_core import guest_exec

        from celesto.comm import rust_http_vsock_channel as transport

        assert guest_exec.available(), "candidate core must implement native execution"
        monkeypatch.setattr(transport, "_NATIVE_EXEC_ENABLED", True)
        python_request = transport.RustHttpVsockChannel._request_json

        def legacy_request(self, method, path, *args, **kwargs):
            assert path != "/exec", "forced-native exec used Python I/O"
            return python_request(self, method, path, *args, **kwargs)

        monkeypatch.setattr(transport.RustHttpVsockChannel, "_request_json", legacy_request)
    result = vm.run("echo hello")
    assert result.exit_code == 0
    assert result.stdout.strip() == "hello"
    evidence = {"result": result.model_dump(), "native_exec": native_exec}
    if native_exec:
        sentinel = f"/tmp/celesto-cancel-{uuid.uuid4().hex}"
        command = f"sleep 1; printf completed > {sentinel}"
        submitted = threading.Event()
        native_request = guest_exec.request

        def observe_submission(socket_path, port, body, *args):
            if json.loads(body)["command"] == command:
                submitted.set()
            return native_request(socket_path, port, body, *args)

        monkeypatch.setattr(guest_exec, "request", observe_submission)

        async def cancel_waiter():
            task = asyncio.create_task(vm.async_run(command))
            assert await asyncio.to_thread(submitted.wait, 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            deadline = asyncio.get_running_loop().time() + 10
            while asyncio.get_running_loop().time() < deadline:
                observed = await asyncio.to_thread(vm.run, f"cat {sentinel}", shell="raw")
                if observed.stdout == "completed":
                    return observed.stdout
                await asyncio.sleep(0.1)
            raise AssertionError("cancelled waiter lost the submitted guest outcome")

        try:
            evidence["guest_outcome_after_waiter_cancellation"] = asyncio.run(cancel_waiter())
        finally:
            vm.run(f"rm -f {sentinel}", shell="raw")
    (tmp_path / "exec-result.json").write_text(json.dumps(evidence))


def test_exec_exit_code(vm: Celesto) -> None:
    """Non-zero exit codes propagate faithfully (not just the happy path)."""
    result = vm.run("exit 7")
    assert result.exit_code == 7


def test_upload_download(vm: Celesto, tmp_path: Path) -> None:
    """A file round-trips host -> guest -> host byte-for-byte."""
    payload = os.urandom(4096)
    src = tmp_path / "payload.bin"
    src.write_bytes(payload)
    expected = hashlib.sha256(payload).hexdigest()

    vm.upload_file(str(src), "/tmp/payload.bin")

    digest = vm.run("sha256sum /tmp/payload.bin")
    assert digest.exit_code == 0
    assert digest.stdout.split()[0] == expected

    dest = tmp_path / "roundtrip.bin"
    vm.download_file("/tmp/payload.bin", str(dest))
    assert dest.read_bytes() == payload


def test_pause_resume(vm: Celesto) -> None:
    """Pause halts the VM; resume brings it back and it still runs commands."""
    vm.pause()
    assert vm.status == VMState.PAUSED

    vm.resume()
    assert vm.status == VMState.RUNNING
    assert vm.run("echo back").stdout.strip() == "back"


def test_stop_keeps_files_written_just_before_it(vm: Celesto) -> None:
    """A file written right before stop is still there after start (issue #668)."""
    assert vm.run("echo kept > /root/written-before-stop.txt").exit_code == 0

    vm.stop()
    assert vm.status == VMState.STOPPED
    vm.start(boot_timeout=BOOT_TIMEOUT)

    result = vm.run("cat /root/written-before-stop.txt")
    assert result.exit_code == 0, result.stderr
    assert result.stdout.strip() == "kept"


def test_stop_and_cleanup(vm: Celesto) -> None:
    """Stop transitions to STOPPED; delete removes the VM for good.

    This is the shared sandbox's final step; the fixture teardown is just a
    safety net for earlier failures.
    """
    vm.stop()
    assert vm.status == VMState.STOPPED

    vm.delete()
    with pytest.raises(VMNotFoundError):
        vm.refresh()


# ---------------------------------------------------------------------------
# Snapshot / restore: standalone, own VM (restore rebuilds the VM in place).
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("backend", E2E_BACKENDS, ids=str)
def test_snapshot_restore(backend: E2EBackend, request: pytest.FixtureRequest) -> None:
    """Snapshot a VM, restore it, and confirm guest state survived.

    Self-contained: ``from_snapshot`` restores into the *original* vm_id, so a
    shared sandbox can't be used. We stop the source before restoring so the
    restore path doesn't race to kill a still-live runtime process.
    """
    selected = selected_backend(request.config)
    if selected != "all" and backend != selected:
        pytest.skip(
            f"End-to-end tests for '{backend}' are skipped because this run selected "
            f"'{selected}'; rerun all backends with: pytest tests/e2e."
        )
    require_backend_available(backend, request.config, sandbox_name=f"snapshot-{backend}")

    sandbox = Celesto(backend=backend, os="alpine", comm_channel="ssh")
    restored: Celesto | None = None
    try:
        sandbox.start(boot_timeout=BOOT_TIMEOUT)
        assert sandbox.run("echo sentinel-content > /root/sentinel.txt").exit_code == 0

        snapshot_type = SnapshotType.DISK if backend == BACKEND_FIRECRACKER else SnapshotType.FULL
        snap = sandbox.snapshot(snapshot_type=snapshot_type)
        sandbox.stop()
        sandbox.delete()

        restored = Celesto.from_snapshot(snap.snapshot_id, backend=backend, resume_vm=True)
        result = restored.run("cat /root/sentinel.txt")
        assert result.exit_code == 0
        assert result.stdout.strip() == "sentinel-content"
    finally:
        # restored reuses the source vm_id, so deleting either removes the VM.
        target = restored or sandbox
        with suppress(Exception):
            target.stop()
        with suppress(Exception):
            target.delete()
