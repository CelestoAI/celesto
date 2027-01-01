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

"""Low-level Celesto manager.

Orchestrates VM lifecycle, networking, and state management across runtimes.
"""

from __future__ import annotations

import asyncio
import atexit
import base64
import hashlib
import json
import logging
import math
import os
import platform
import pwd
import re
import selectors
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import AsyncIterator, Coroutine, Iterator
from contextlib import ExitStack, asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, TextIO, cast
from uuid import uuid4

from celesto._compat import existing_legacy_path
from celesto._network_policy import parse_network_policy, validate_network_policy_options
from celesto.comm.select import ChannelResolution, VsockNotSupportedError, resolve_comm_channel
from celesto.exceptions import (
    BridgeTapOwnershipError,
    CelestoError,
    NetworkError,
    OperationTimeoutError,
    SnapshotAlreadyExistsError,
    SnapshotNotFoundError,
    VMAlreadyExistsError,
    VMNotFoundError,
)
from celesto.host._public_egress_session import PublicEgressSession
from celesto.host.manager import HostCapability, HostManager
from celesto.host.network import NetworkManager, check_network_prerequisites, resolve_domains_to_ips
from celesto.runtime._process import ProcessHandle
from celesto.runtime._qemu_console import MIN_CONSOLE_LIMIT_BYTES
from celesto.runtime._qemu_tap import open_qemu_tap
from celesto.runtime.backends import (
    BACKEND_FIRECRACKER,
    BACKEND_LIBKRUN,
    BACKEND_QEMU,
    BACKEND_VZ,
    resolve_backend,
    resolve_backend_for_guest,
)
from celesto.runtime.base import (
    QemuDirtyBitmapBackup,
    QemuDirtyBitmapStatus,
    RuntimeContext,
    SnapshotCreateRequest,
    SnapshotRestoreRequest,
)
from celesto.runtime.firecracker import FirecrackerRuntimeAdapter
from celesto.runtime.guest_platforms import get_guest_platform
from celesto.runtime.libkrun import LibkrunRuntimeAdapter
from celesto.runtime.qemu import QEMU_ROOT_NODE_NAME, QemuRuntimeAdapter
from celesto.runtime.qemu_args import build_qemu_argv
from celesto.runtime.smbios import build_smbios_tables
from celesto.runtime.vz import VzRuntimeAdapter
from celesto.ssh_trust import save_snapshot_host_key, snapshot_host_key
from celesto.storage import (
    SSH_PORT_END,
    SSH_PORT_START,
    MemoryStateManager,
    StateManagerProtocol,
    ip_to_pool_index,
)
from celesto.storage._base import VSOCK_CID_END, VSOCK_CID_START
from celesto.types import (
    GuestOS,
    NetworkConfig,
    RootfsFormat,
    SnapshotCapturePolicy,
    SnapshotInfo,
    SnapshotType,
    VMConfig,
    VMInfo,
    VMState,
    VsockConfig,
)
from celesto.utils import RUNTIME_PRIVILEGE_SETUP_HINT, which


class _VMOperationBusyError(CelestoError):
    """A conflicting operation still owns the computer."""


def _validate_cleanup_id(vm_id: str) -> None:
    # Cleanup also runs after an inventory miss, so VMConfig is not a guard.
    if (
        not isinstance(vm_id, str)
        or re.fullmatch(r"[a-z0-9](?:[a-z0-9_-]{0,62}[a-z0-9])?", vm_id) is None
    ):
        raise ValueError("Invalid sandbox name; run 'celesto sandbox list' to choose a sandbox.")


# qcow2 layout for a per-VM overlay when ``qcow2_subclusters`` is on. With
# extended L2 entries a 128 KiB cluster holds 32 subclusters of 4 KiB, so a
# small guest write allocates only what it touches instead of copying a whole
# cluster up from the backing image first (copy-on-write amplification).
_QCOW2_SUBCLUSTER_OPTIONS = "extended_l2=on,cluster_size=128k"


def _qcow2_subclusters(config: VMConfig) -> bool:
    """Return whether this VM's new qcow2 overlay should use subclusters."""
    return config.qemu_root_disk is not None and config.qemu_root_disk.qcow2_subclusters


def _qcow2_overlay_options(subclusters: bool) -> list[str]:
    """Return the ``qemu-img create`` options for a per-VM qcow2 overlay."""
    return ["-o", _QCOW2_SUBCLUSTER_OPTIONS] if subclusters else []


def _reject_external_qcow2_files(path: Path) -> None:
    """Inspect only the fixed header, without following any image references."""
    with path.open("rb") as source:
        header = source.read(104)
    # QEMU itself rejects malformed headers; only valid QCOW headers carry references.
    if len(header) < 20 or header[:4] != b"QFI\xfb":
        return
    version = int.from_bytes(header[4:8], "big")
    backing_offset = int.from_bytes(header[8:16], "big")
    backing_length = int.from_bytes(header[16:20], "big")
    external_data = version >= 3 and bool(int.from_bytes(header[72:80], "big") & (1 << 2))
    if version not in {2, 3} or backing_offset or backing_length or external_data:
        raise CelestoError(
            f"Image '{path.name}' refers to external files or an unsupported format; "
            "choose a standalone image and retry the create command."
        )


logger = logging.getLogger(__name__)


def _note_cleanup_failure(original: BaseException, cleanup: BaseException) -> None:
    detail = str(cleanup) or type(cleanup).__name__
    original.add_note(detail)
    logger.warning("%s", detail)


async def _await_claimed_worker(work: Coroutine[Any, Any, None]) -> None:
    """Defer caller cancellation until the worker finishes under the VM operation guard."""
    worker = asyncio.create_task(work)
    cancelled = False
    while True:
        try:
            await asyncio.shield(worker)
            break
        except asyncio.CancelledError:
            if worker.cancelled():
                raise
            cancelled = True
        except Exception as worker_error:
            if cancelled:
                logger.warning("%s", worker_error)
                raise asyncio.CancelledError from worker_error
            raise
    if cancelled:
        raise asyncio.CancelledError


# Default paths
DEFAULT_DATA_DIR_ENV = "CELESTO_DATA_DIR"
DEFAULT_SYSTEM_DATA_DIR = Path("/var/lib/celesto")
DEFAULT_SOCKET_DIR = Path("/tmp")

# Marks a per-VM disk that outlives its VM row on purpose, so the reclaim
# sweep can tell a deliberately kept disk from a leaked one.
RETAINED_DISK_MARKER_SUFFIX = ".retained"
DISK_OWNER_RECORD_SUFFIX = ".owner"


def _process_alive(pid: int) -> bool:
    """Return whether *pid* may still be running; this process counts as alive."""
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _file_open_by_any_process(
    path: Path,
    *,
    use_lsof: bool = True,
    proc_root: Path = Path("/proc"),
    runtime_uids: set[int] | None = None,
) -> bool | None:
    """Return whether any process holds *path* open, or None if unknown.

    *runtime_uids* are the users whose processes may hold the disk; by
    default, the disk's owner.
    """
    lsof = which("lsof") if use_lsof else None
    if lsof is not None:
        try:
            result = subprocess.run(
                [str(lsof), "-t", "-w", "--", str(path)],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if result.returncode == 0 and result.stdout.strip():
            return True
        # Exit 1 also covers errors such as a failed stat; only a silent one
        # means nobody has the file open.
        if result.returncode == 1 and not result.stdout.strip() and not result.stderr.strip():
            return False
        return None
    if not proc_root.is_dir():
        return None
    try:
        target = os.path.realpath(path)
        # A runtime runs as the user of the script that started it. Other
        # users' processes cannot be it, and non-root users cannot read them.
        uids = runtime_uids if runtime_uids is not None else {os.stat(path).st_uid}
        pid_dirs = [entry for entry in proc_root.iterdir() if entry.name.isdigit()]
    except OSError:
        return None
    incomplete = False
    for pid_dir in pid_dirs:
        try:
            if os.stat(pid_dir).st_uid not in uids:
                continue
            entries = list((pid_dir / "fd").iterdir())
        except (FileNotFoundError, ProcessLookupError):
            continue  # the process exited mid-scan
        except OSError:
            incomplete = True
            continue
        for entry in entries:
            # readlink, not realpath: realpath hides a failed lookup and would
            # report an unreadable descriptor as a different file.
            try:
                link = os.readlink(entry)
            except FileNotFoundError:
                continue  # the descriptor closed mid-scan
            except OSError:
                incomplete = True
                continue
            if link in (target, str(path)):
                return True
    return None if incomplete else False


# Backend-specific defaults
QEMU_GUEST_IP = "10.0.2.15"
_MIB = 1024 * 1024
LIBKRUN_GUEST_IP = "192.168.127.2"
LIBKRUN_GATEWAY_IP = "192.168.127.1"
_QEMU_VSOCK_CID_RE = re.compile(r"vhost-vsock-(?:pci|device),guest-cid=(\d+)")


@dataclass(frozen=True)
class LeftoverArtifact:
    """A file left behind by a sandbox that no longer exists."""

    vm_id: str
    path: Path
    size_bytes: int
    kind: str  # "disk" or "log"
    retained: bool = False


def _file_size(path: Path) -> int:
    """Return a file's size, or 0 when it cannot be read."""
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _linux_os_release_ids(os_release_path: Path = Path("/etc/os-release")) -> set[str]:
    """Return Linux distribution IDs from /etc/os-release."""
    ids: set[str] = set()
    try:
        lines = os_release_path.read_text().splitlines()
    except OSError:
        return ids

    for line in lines:
        key, sep, value = line.partition("=")
        if sep != "=" or key not in {"ID", "ID_LIKE"}:
            continue
        value = value.strip().strip('"').strip("'")
        ids.update(part.strip().lower() for part in value.split() if part.strip())
    return ids


def _qemu_system_package_for_host() -> str:
    """Return the distro package that provides the host-arch qemu-system binary."""
    arch = platform.machine().lower()
    if arch in {"arm64", "aarch64"}:
        return "qemu-system-arm"
    return "qemu-system-x86"


def _qemu_install_hint() -> str:
    """Return a host-specific QEMU installation hint."""
    system = platform.system()
    if system == "Darwin":
        return "Install QEMU with 'brew install qemu'."
    if system == "Linux":
        ids = _linux_os_release_ids()
        qemu_system_pkg = _qemu_system_package_for_host()
        if ids & {"debian", "ubuntu"}:
            return (
                "Install QEMU with 'sudo apt-get update && sudo apt-get install -y "
                f"{qemu_system_pkg} qemu-utils'."
            )
        if ids & {"fedora", "rhel", "centos"}:
            return f"Install QEMU with 'sudo dnf install -y {qemu_system_pkg} qemu-img'."
        if ids & {"arch"}:
            return f"Install QEMU with 'sudo pacman -S --needed {qemu_system_pkg} qemu-img'."
        if ids & {"alpine"}:
            qemu_system_bin_pkg = "qemu-system-aarch64"
            if qemu_system_pkg == "qemu-system-x86":
                qemu_system_bin_pkg = "qemu-system-x86_64"
            return f"Install QEMU with 'sudo apk add {qemu_system_bin_pkg} qemu-img'."
        return (
            "Install QEMU with your Linux package manager, then make sure "
            "qemu-system-x86_64 or qemu-system-aarch64 is on PATH."
        )
    return (
        "Install QEMU for this operating system, then make sure qemu-system-x86_64 "
        "or qemu-system-aarch64 is on PATH."
    )


QEMU_GATEWAY_IP = "10.0.2.2"
QEMU_NETMASK = "255.255.255.0"
SNAPSHOT_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}[a-z0-9]$|^[a-z0-9]$")

# Backends that reach the user-mode ("usernet") branch bring their own
# built-in NAT with fixed addresses: QEMU uses slirp's 10.0.2.0/24 and
# libkrun uses gvproxy's 192.168.127.0/24. Both are /24, so the netmask is
# shared. Firecracker always uses a host TAP and VZ returns before this
# branch, so neither appears here.
_USERNET_ADDRESSES: dict[str, tuple[str, str, str]] = {
    BACKEND_QEMU: (QEMU_GUEST_IP, QEMU_GATEWAY_IP, QEMU_NETMASK),
    BACKEND_LIBKRUN: (LIBKRUN_GUEST_IP, LIBKRUN_GATEWAY_IP, QEMU_NETMASK),
}


def _usernet_addresses(backend: str, vm_id: str) -> tuple[str, str, str]:
    """Return the (guest IP, gateway IP, netmask) a user-mode backend hands out.

    Both the sync and async creation paths call this, so the two can never
    drift into persisting one backend's addresses for another's guest.
    """
    try:
        return _USERNET_ADDRESSES[backend]
    except KeyError:
        raise NetworkError(
            f"Celesto does not know what network settings the '{backend}' backend "
            f"gives a computer. Run "
            f"'celesto computer create --name {vm_id} --backend {BACKEND_QEMU}' instead."
        ) from None


def _get_sudo_user_info() -> pwd.struct_passwd | None:
    """Return sudo user's passwd entry when running under sudo."""
    if os.geteuid() != 0:
        return None

    sudo_user = os.environ.get("SUDO_USER")
    if not sudo_user or sudo_user == "root":
        return None

    try:
        return pwd.getpwnam(sudo_user)
    except KeyError:
        return None


def _mkdir_private(path: Path) -> None:
    """Create missing components privately without changing existing directories."""
    try:
        path.mkdir(mode=0o700)
    except FileNotFoundError:
        _mkdir_private(path.parent)
        _mkdir_private(path)
        return
    except FileExistsError:
        if not path.is_dir():
            raise
        return

    # A root process acting for another account must leave every new parent
    # traversable by that account, not just the final data directory.
    owner = _get_sudo_user_info()
    if owner is not None:
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.chown(descriptor, owner.pw_uid, owner.pw_gid)
        finally:
            os.close(descriptor)


def _is_usable_dir(path: Path) -> bool:
    """Return True if *path* exists/is creatable and writable."""
    try:
        _mkdir_private(path)
    except OSError:
        return False

    return os.access(path, os.W_OK | os.X_OK)


def _open_runtime_log(
    path: Path, *, ssh_host_key: str | None = None, read_write: bool = False
) -> TextIO:
    """Start a private console without following or truncating an unsafe file."""
    descriptor = os.open(
        path,
        (os.O_RDWR if read_write else os.O_WRONLY)
        | os.O_CREAT
        | os.O_NOFOLLOW
        | os.O_CLOEXEC
        | os.O_NONBLOCK,
        0o600,
    )
    try:
        info = os.fstat(descriptor)
        owners = {os.geteuid()}
        owner = _get_sudo_user_info()
        if owner is not None:
            owners.add(owner.pw_uid)
        if not stat.S_ISREG(info.st_mode) or info.st_uid not in owners or info.st_nlink != 1:
            raise PermissionError(
                f"Console file '{path}' cannot be used safely; run "
                f"'celesto computer delete {path.stem}' before recreating the computer."
            )
        if read_write:
            # A reattached manager cannot wait on another process's detached
            # relay. Give each bounded-console boot a fresh inode so late old
            # pipe bytes cannot overwrite the next boot's diagnostics. Validate
            # the retained file above before replacing its pathname.
            fresh, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
            try:
                # Root preserves the validated sudo user's owner/group. An
                # ordinary owner keeps the fresh inode's normal group: their
                # old group may no longer be one they can assign.
                if os.geteuid() == 0:
                    os.fchown(fresh, info.st_uid, info.st_gid)
                os.fchmod(fresh, 0o600)
                os.replace(temporary, path)
            except BaseException:
                os.close(fresh)
                Path(temporary).unlink(missing_ok=True)
                raise
            os.close(descriptor)
            descriptor = fresh
        else:
            # A previous boot may have created a group-writable log. Validate
            # its descriptor before changing its mode or discarding its data.
            os.fchmod(descriptor, 0o600)
            os.ftruncate(descriptor, 0)
    except BaseException:
        os.close(descriptor)
        raise
    handle = os.fdopen(descriptor, "w+" if read_write else "w")
    try:
        if ssh_host_key is not None:
            # A memory restore resumes past init. Provision its saved, verified
            # identity before a runtime process can write any guest output.
            handle.write(f"CELESTO_SSH_HOST_KEY {ssh_host_key}\n")
            handle.flush()
        return handle
    except BaseException:
        handle.close()
        raise


def _watch_console_errors(
    relay: subprocess.Popen[bytes], log_name: str, error_tail: bytearray
) -> None:
    """Drain bounded diagnostics without retaining a manager or its log handle."""
    assert relay.stderr is not None
    with relay.stderr:
        while chunk := relay.stderr.read(4096):
            error_tail.extend(chunk)
            del error_tail[:-4096]
    status = relay.wait()
    if status:
        detail = " ".join(error_tail.decode("utf-8", errors="replace").split())
        logger.warning(
            "Console writer for '%s' stopped unexpectedly (exit %s). %s",
            log_name,
            status,
            detail,
        )


def _start_bounded_console(
    log_file: TextIO,
    limit: int,
    *,
    group: Path | None = None,
    deadline_epoch: float | None = None,
    log_path: Path | None = None,
) -> subprocess.Popen[bytes]:
    """Join the VM budget, then await the detached writer on a high-FD-safe pipe."""
    if type(limit) is not int or limit < MIN_CONSOLE_LIMIT_BYTES:
        raise CelestoError("QEMU console retention must be at least 8 MiB.")
    import fcntl

    log_fd = log_file.fileno()
    ready_read, ready_write = os.pipe()
    relay = None
    duplicate_log_fd = None
    diagnostics_started = False
    error_tail = bytearray()

    def drain_errors() -> bool:
        if relay is None or relay.stderr is None:
            return True
        # Bound each drain as well as retention: a failed child must never
        # extend cleanup by leaving another writer on its diagnostic pipe.
        for _ in range(16):
            try:
                chunk = os.read(relay.stderr.fileno(), 4096)
            except BlockingIOError:
                return False
            if not chunk:
                return True
            error_tail.extend(chunk)
            del error_tail[:-4096]
        return False

    try:
        # Popen redirects standard I/O in the child; inherited private handles
        # must not occupy those numbers, even if the caller closed stdio.
        if log_fd < 3:
            duplicate_log_fd = fcntl.fcntl(log_fd, fcntl.F_DUPFD_CLOEXEC, 3)
            log_fd = duplicate_log_fd
        if ready_write < 3:
            duplicate = fcntl.fcntl(ready_write, fcntl.F_DUPFD_CLOEXEC, 3)
            os.close(ready_write)
            ready_write = duplicate
        runtime = Path(__file__).resolve().parent / "runtime"
        command = [
            sys.executable,
            "-I",
            str(runtime / "_qemu_console.py"),
            str(log_fd),
            str(limit),
            str(ready_write),
        ]
        if group is not None:
            command = [
                sys.executable,
                "-I",
                str(runtime / "_qemu_launch.py"),
                str(group),
                str(deadline_epoch) if deadline_epoch is not None else "none",
                "--",
                *command,
            ]
        relay = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            start_new_session=True,
            close_fds=True,
            pass_fds=(log_fd, ready_write),
            env={"PATH": os.defpath, "LANG": "C.UTF-8"},
        )
        os.close(ready_write)
        ready_write = -1
        assert relay.stderr is not None
        os.set_blocking(relay.stderr.fileno(), False)
        deadline = time.monotonic() + 5.0
        with selectors.DefaultSelector() as readiness:
            readiness.register(ready_read, selectors.EVENT_READ)
            readiness.register(relay.stderr, selectors.EVENT_READ)
            while True:
                events = readiness.select(max(0.0, deadline - time.monotonic()))
                if not events or time.monotonic() >= deadline:
                    raise CelestoError("The bounded QEMU console could not start.")
                for key, _ in events:
                    if key.fd == ready_read:
                        if os.read(ready_read, 1) != b"1":
                            raise CelestoError("The bounded QEMU console could not start.")
                        os.set_blocking(relay.stderr.fileno(), True)
                        threading.Thread(
                            target=_watch_console_errors,
                            args=(relay, str(log_path or log_file.name), error_tail),
                            name=f"celesto-console-errors-{relay.pid}",
                            daemon=True,
                        ).start()
                        diagnostics_started = True
                        return relay
                    # EOF remains readable; unregister it rather than spin
                    # while the child still holds the readiness writer.
                    if drain_errors():
                        readiness.unregister(relay.stderr)
    except BaseException as exc:
        if relay is not None:
            if relay.stdin is not None:
                relay.stdin.close()
            if relay.poll() is None:
                relay.terminate()
            try:
                relay.wait(timeout=1)
            except subprocess.TimeoutExpired:
                relay.kill()
                relay.wait(timeout=1)
            drain_errors()
        if isinstance(exc, CelestoError) and error_tail:
            detail = " ".join(error_tail.decode("utf-8", errors="replace").split())
            raise CelestoError(f"The bounded QEMU console could not start. {detail}") from exc
        raise
    finally:
        if not diagnostics_started and relay is not None and relay.stderr is not None:
            relay.stderr.close()
        os.close(ready_read)
        if ready_write >= 0:
            os.close(ready_write)
        if duplicate_log_fd is not None:
            os.close(duplicate_log_fd)


def _candidate_data_dirs() -> list[Path]:
    """Build candidate data directories from most to least preferred."""
    sudo_user = _get_sudo_user_info()
    if sudo_user is not None:
        user_home = Path(sudo_user.pw_dir)
        xdg_state_home = user_home / ".local" / "state"
    else:
        user_home = Path.home()
        xdg_state_home_env = os.environ.get("XDG_STATE_HOME")
        if xdg_state_home_env:
            xdg_state_home = Path(xdg_state_home_env).expanduser()
        else:
            xdg_state_home = user_home / ".local" / "state"

    user_state_dir = existing_legacy_path(xdg_state_home / "celesto", xdg_state_home / "smolvm")

    if os.geteuid() == 0 and sudo_user is None:
        # Direct root session: keep system path first.
        return [DEFAULT_SYSTEM_DATA_DIR, user_state_dir]

    return [user_state_dir, DEFAULT_SYSTEM_DATA_DIR]


def resolve_data_dir(data_dir: Path | None = None) -> Path:
    """Resolve and ensure the data directory path.

    Priority:
    1) Explicit ``data_dir`` argument.
    2) ``CELESTO_DATA_DIR`` environment override.
    3) Auto-detected writable defaults (user state dir first for dev UX).
    """
    if data_dir is not None:
        resolved = data_dir.expanduser()
        _mkdir_private(resolved)
        return resolved

    env_override = os.environ.get(DEFAULT_DATA_DIR_ENV)
    if env_override:
        resolved = Path(env_override).expanduser()
        _mkdir_private(resolved)
        return resolved

    for candidate in _candidate_data_dirs():
        candidate = candidate.expanduser()
        if _is_usable_dir(candidate):
            return candidate

    attempted = ", ".join(str(p) for p in _candidate_data_dirs())
    raise PermissionError(
        f"Unable to find a writable Celesto data directory. Tried: {attempted}. "
        f"Set {DEFAULT_DATA_DIR_ENV} to an explicit writable path."
    )


def _crashed_message(vm_id: str) -> str:
    """User-facing message for a VM whose process is gone."""
    return (
        f"Computer '{vm_id}' is not running — its process has exited; "
        f"run 'celesto computer delete {vm_id}' to clear it."
    )


def _vsock_recovery_command(vm_id: str, backend: str) -> str:
    """Return a CLI recovery command for an explicit-vsock create failure."""
    return f"celesto computer create --name {vm_id} --backend {backend}"


def _vsock_not_supported_message(
    vm_id: str,
    error: VsockNotSupportedError,
    *,
    recovery_command: str,
) -> str:
    """Format a user-facing explicit-vsock failure at the VM boundary."""
    reason_by_code = {
        "vsock_not_supported_for_windows": "Windows guests use SSH in this release",
        "vsock_not_supported_for_backend": "this backend does not support vsock in this release",
        "vsock_host_device_missing": "this host is missing QEMU vsock support",
        "vsock_not_supported_for_firecracker_host": (
            "Firecracker vsock is only available on Linux"
        ),
    }
    reason = reason_by_code.get(error.code, "vsock is not available for this computer")
    return (
        f"Cannot use vsock for computer '{vm_id}': {reason}; "
        f"create it with SSH by running: {recovery_command}."
    )


class CelestoManager:
    """Low-level manager class for orchestrating sandbox VMs.

    Provides high-level operations for creating, starting, stopping,
    and managing VMs with proper state persistence and cleanup.
    """

    def __init__(
        self,
        data_dir: Path | None = None,
        socket_dir: Path | None = None,
        backend: str | None = None,
        state_manager: StateManagerProtocol | None = None,
        *,
        _qemu_apparmor_profile: str | None = None,
        _qemu_per_vm_confinement: bool = False,
        _qemu_cgroup_root: Path | None = None,
        _qemu_deadline_epoch: float | None = None,
        _qemu_log_limit_bytes: int | None = None,
    ) -> None:
        """Initialize the Celesto manager.

        Args:
            data_dir: Directory for state database. If omitted, Celesto resolves
                a writable default (``$CELESTO_DATA_DIR`` -> user state dir ->
                ``/var/lib/celesto`` as fallback).
            socket_dir: Directory for VM sockets (default: /tmp).
            backend: Runtime backend (``firecracker``, ``qemu``, or ``auto``).
                Defaults to ``auto`` via :func:`celesto.runtime.backends.resolve_backend`.
            state_manager: Optional inventory supplied by CLI integrations. SDK
                callers default to process-local state with no database.
        """
        # Reject invalid launch controls before backend discovery can allocate
        # pipes or spawn capability probes, or data-directory setup writes files.
        if _qemu_log_limit_bytes is not None and (
            type(_qemu_log_limit_bytes) is not int
            or _qemu_log_limit_bytes < MIN_CONSOLE_LIMIT_BYTES
        ):
            raise CelestoError("QEMU console retention must be at least 8 MiB.")
        if _qemu_per_vm_confinement and not _qemu_apparmor_profile:
            raise CelestoError("Per-computer QEMU confinement requires an AppArmor profile.")
        if _qemu_deadline_epoch is not None and not _qemu_cgroup_root:
            raise CelestoError("A QEMU lifetime requires a prepared resource group.")
        self.data_dir = resolve_data_dir(data_dir)
        self.socket_dir = socket_dir or DEFAULT_SOCKET_DIR
        self.backend = resolve_backend(backend)
        self._qemu_apparmor_profile = _qemu_apparmor_profile
        self._qemu_per_vm_confinement = _qemu_per_vm_confinement
        self._qemu_cgroup_root = _qemu_cgroup_root
        self._qemu_deadline_epoch = _qemu_deadline_epoch
        self._qemu_log_limit_bytes = _qemu_log_limit_bytes
        self._qemu_console_relays: dict[str, subprocess.Popen[bytes]] = {}
        self.disk_dir = self.data_dir / "disks"
        self.snapshot_dir = self.data_dir / "snapshots"
        self.disk_dir.mkdir(parents=True, exist_ok=True)
        _mkdir_private(self.snapshot_dir)

        # Under sudo, keep the chosen user-state path owned by the real user.
        owner = _get_sudo_user_info()
        if owner is not None:
            self._ensure_path_owner(self.data_dir, owner.pw_uid, owner.pw_gid)
            self._ensure_path_owner(self.disk_dir, owner.pw_uid, owner.pw_gid)
            self._ensure_path_owner(self.snapshot_dir, owner.pw_uid, owner.pw_gid)

        # Core state is process-local by default. Persistent inventory is an
        # explicit CLI concern and is injected by CLI entry points.
        self.state: StateManagerProtocol = state_manager or MemoryStateManager(self.data_dir)
        # Older custom inventories may only coordinate within a single data directory.
        directory = getattr(self.state, "operation_lock_dir", None)
        self._inventory_lock_dir = (
            directory if isinstance(directory, Path) else self.data_dir / "locks"
        )
        self.network = NetworkManager()
        self.host = HostManager()
        self._public_egress: dict[str, PublicEgressSession] = {}
        self._active_vm_operations: set[str] = set()
        self._vm_operation_lock = threading.Lock()
        self._close_requested = False
        self._closing = False
        # Keep launched runtime identity if persistence or teardown fails. Its
        # proxy port must stay reserved until the process is actually stopped.
        self._unrecorded_public_launches: dict[str, VMInfo] = {}
        # Keep original pending children independent of reusable numeric PIDs.
        self._pending_process_handles: dict[str, subprocess.Popen[bytes]] = {}
        self._public_egress_exit_registered = False

        # Track open log file handles per VM for proper cleanup
        self._log_files: dict[str, TextIO] = {}
        # Retain Popen handles so SIGKILL'd children can be reaped via Popen.wait()
        # — without this, killed VMs linger as zombies and _is_process_running stays True.
        self._process_handles: dict[int, ProcessHandle] = {}
        self._background_tasks: set[asyncio.Task[None]] = set()
        self._closed = False

        logger.info(
            "Celesto initialized: data_dir=%s, socket_dir=%s, backend=%s",
            self.data_dir,
            self.socket_dir,
            self.backend,
        )

    @staticmethod
    def _ensure_path_owner(path: Path, uid: int, gid: int) -> None:
        """Best-effort ownership alignment for sudo-created paths."""
        try:
            if not path.exists():
                return
            st = path.stat()
            if st.st_uid == uid and st.st_gid == gid:
                return
            os.chown(path, uid, gid)
        except OSError as exc:
            logger.debug("Could not update ownership for %s: %s", path, exc)

    # ------------------------------------------------------------------
    # Lifecycle & class methods
    # ------------------------------------------------------------------

    @classmethod
    def from_id(cls, vm_id: str, **kwargs: Any) -> CelestoManager:
        """Create an SDK instance and verify a VM exists.

        Useful for attaching to an existing VM from a different process.

        Args:
            vm_id: The VM identifier to look up.
            **kwargs: Forwarded to :meth:`__init__` (e.g. ``data_dir``).

        Returns:
            A :class:`CelestoManager` instance whose state DB contains *vm_id*.

        Raises:
            VMNotFoundError: If no VM with this ID exists.
        """
        sdk = cls(**kwargs)
        sdk.state.get_vm(vm_id)  # raises VMNotFoundError if absent
        return sdk

    def __enter__(self) -> CelestoManager:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def close(self) -> None:
        """Release all resources held by this manager.

        Closes open log-file handles.  Calling ``close()`` more than once
        is safe (idempotent).
        If a lifecycle operation is in progress, cleanup is deferred until
        the last operation finishes.
        """
        with self._vm_operation_lock:
            if self._closed or self._closing:
                return
            self._close_requested = True
            if self._active_vm_operations:
                # Waiting here would deadlock a launch running on this event
                # loop. Its final operation releases the claim and closes us.
                return
            self._closing = True
        try:
            self._close_resources()
        finally:
            with self._vm_operation_lock:
                self._closing = False
                self._close_requested = self._closed

    def _close_resources(self) -> None:
        """Close after all lifecycle operations have released their claims."""
        # A public-mode guest must stop before its proxy listener is released.
        # Otherwise a later process could inherit that same local port.
        failures: list[tuple[str, Exception]] = []
        for vm_id in dict.fromkeys((*self._public_egress, *self._unrecorded_public_launches)):
            try:
                with self._vm_operation_guard(vm_id, "stop", during_close=True):
                    self._stop_claimed(vm_id, 10.0)
                    self._stop_public_egress(vm_id)
            except Exception as exc:
                failures.append((vm_id, exc))
        if failures:
            # Keep failed guests' proxies, inventory, and process handles alive
            # for another close attempt, after trying every independent guest.
            if len(failures) == 1:
                raise failures[0][1]
            recovery = ", then ".join(
                f"'celesto computer stop {vm_id}'" for vm_id, _error in failures
            )
            raise ExceptionGroup(
                f"Celesto could not finish closing; run {recovery}.",
                [error for _vm_id, error in failures],
            )
        # Diagnostic readers also reap detached writers on EOF; they retain
        # neither this manager nor its log handles, and never stop the writer.
        self._qemu_console_relays.clear()
        for fh in self._log_files.values():
            with suppress(Exception):
                fh.close()
        self._log_files.clear()
        for handle in self._process_handles.values():
            with suppress(Exception):
                handle.wait(timeout=0)
        self._process_handles.clear()
        for task in list(self._background_tasks):
            if not task.done():
                task.cancel()
        self._background_tasks.clear()
        with suppress(Exception):
            self.state.close()
        self._closed = True
        logger.debug("Celesto resources released")

    def _resolve_vm_backend(self, backend_override: str | None) -> str:
        """Resolve a backend override with helpful error wrapping."""
        try:
            return resolve_backend(backend_override)
        except ValueError as e:
            raise CelestoError(str(e)) from e

    def _backend_for_config(self, config: VMConfig) -> str:
        """Return effective backend for the provided VM config."""
        requested = config.backend if config.backend else self.backend
        try:
            return resolve_backend_for_guest(requested, config.guest_os)
        except ValueError as exc:
            raise CelestoError(str(exc), {"backend": requested}) from exc

    def _backend_for_vm(self, vm_info: VMInfo) -> str:
        """Return effective backend for a persisted VM."""
        return self._backend_for_config(vm_info.config)

    def _runtime_context(self) -> RuntimeContext:
        """Build a shared adapter context from manager-owned helpers."""
        firmware_dir = self.data_dir / "firmware"
        firmware_dir.mkdir(parents=True, exist_ok=True)
        return RuntimeContext(
            data_dir=self.data_dir,
            socket_dir=self.socket_dir,
            firmware_dir=firmware_dir,
            log_files=self._log_files,
            process_handles=self._process_handles,
            resolve_boot_args=self._resolve_boot_args,
            start_firecracker=self._start_firecracker,
            start_qemu=self._start_qemu,
            start_libkrun=self._start_libkrun,
            unlink_socket=self._unlink_socket,
            kill_process=self._kill_process,
            wait_for_process=self._wait_for_process,
            is_process_running=self._is_process_running,
            find_qemu_binary=self._find_qemu_binary,
            async_start_libkrun=self._async_start_libkrun,
            pending_launches=self._unrecorded_public_launches,
            pending_process_handles=self._pending_process_handles,
        )

    def _clear_pending_launch(self, vm_id: str) -> None:
        """Release recovery ownership after publication or completed cleanup."""
        self._unrecorded_public_launches.pop(vm_id, None)
        process = self._pending_process_handles.pop(vm_id, None)
        if (
            process is not None
            and process.poll() is not None
            and self._process_handles.get(process.pid) is process
        ):
            self._process_handles.pop(process.pid)

    def _runtime_adapter_for_backend(
        self, backend: str
    ) -> FirecrackerRuntimeAdapter | QemuRuntimeAdapter | LibkrunRuntimeAdapter | VzRuntimeAdapter:
        """Construct a runtime adapter for the requested backend."""
        context = self._runtime_context()
        if backend == BACKEND_FIRECRACKER:
            return FirecrackerRuntimeAdapter(context)
        if backend == BACKEND_QEMU:
            return QemuRuntimeAdapter(context)
        if backend == BACKEND_LIBKRUN:
            return LibkrunRuntimeAdapter(context)
        if backend == BACKEND_VZ:
            return VzRuntimeAdapter(context)
        raise CelestoError("Unsupported backend", {"backend": backend})

    def _runtime_adapter_for_vm(
        self, vm_info: VMInfo
    ) -> FirecrackerRuntimeAdapter | QemuRuntimeAdapter | LibkrunRuntimeAdapter | VzRuntimeAdapter:
        """Resolve the runtime adapter for a persisted VM."""
        return self._runtime_adapter_for_backend(self._backend_for_vm(vm_info))

    def _runtime_adapter_for_snapshot(
        self,
        snapshot: SnapshotInfo,
    ) -> FirecrackerRuntimeAdapter | QemuRuntimeAdapter | LibkrunRuntimeAdapter | VzRuntimeAdapter:
        """Resolve the runtime adapter for a persisted snapshot."""
        return self._runtime_adapter_for_backend(snapshot.backend)

    def _instance_disk_path(
        self,
        vm_id: str,
        backend: str,
        rootfs_format: RootfsFormat | None = None,
    ) -> Path:
        """Return the managed isolated disk path for a VM ID and disk format."""
        suffix = ".qcow2" if backend == BACKEND_QEMU and rootfs_format != "raw-ext4" else ".ext4"
        return self.disk_dir / f"{vm_id}{suffix}"

    @staticmethod
    def _qemu_materialized_rootfs_format(config: VMConfig) -> RootfsFormat:
        """Return the on-disk format QEMU should create for an isolated rootfs."""
        if config.effective_rootfs_format == "raw-ext4" and config.grow_filesystem:
            return "raw-ext4"
        return "qcow2"

    def _materialized_rootfs_format(self, config: VMConfig, backend: str) -> RootfsFormat:
        """Return the format of the per-VM disk after materialization."""
        if backend == BACKEND_QEMU:
            return self._qemu_materialized_rootfs_format(config)
        return config.effective_rootfs_format

    def _managed_disk_path_for_create(self, config: VMConfig, backend: str) -> Path | None:
        """Return the deterministic managed disk path a create may materialize."""
        if config.guest_os is GuestOS.MACOS or config.disk_mode == "shared":
            return None
        return self._instance_disk_path(
            config.vm_id,
            backend,
            self._materialized_rootfs_format(config, backend),
        )

    def _cleanup_unpersisted_managed_disk(
        self,
        managed_disk_path: Path | None,
        *,
        existed_before: bool,
    ) -> None:
        """Remove a managed disk created before the VM row was persisted."""
        if managed_disk_path is None or existed_before:
            return
        if not (managed_disk_path.is_file() or managed_disk_path.is_symlink()):
            return
        try:
            managed_disk_path.relative_to(self.disk_dir)
        except ValueError:
            logger.warning(
                "Refusing to clean up managed disk outside disk dir: %s",
                managed_disk_path,
            )
            return
        with suppress(OSError):
            managed_disk_path.unlink()

    def _cleanup_unpersisted_firmware(self, vm_id: str, *, existed_before: bool) -> None:
        """Remove firmware state created before the VM row was persisted."""
        if existed_before:
            return
        firmware_state = self.data_dir / "firmware" / vm_id
        if firmware_state.exists():
            with suppress(OSError, shutil.Error):
                shutil.rmtree(firmware_state)

    def _backup_existing_managed_disk(self, managed_disk_path: Path) -> list[tuple[Path, Path]]:
        """Copy an existing managed disk so failed create-time resize can roll back."""
        paths = [managed_disk_path, *self._managed_disk_backing_sidecars(managed_disk_path)]
        backups: list[tuple[Path, Path]] = []
        for path in paths:
            if not path.exists():
                continue
            backup_path = path.with_name(f"{path.name}.create-backup-{uuid4().hex}")
            self._copy_with_reflink(path, backup_path)
            backups.append((path, backup_path))
        return backups

    @staticmethod
    def _restore_existing_managed_disk_backup(backups: list[tuple[Path, Path]]) -> None:
        """Restore managed disk backups created by :meth:`_backup_existing_managed_disk`."""
        for original_path, backup_path in backups:
            if backup_path.exists():
                os.replace(backup_path, original_path)

    @staticmethod
    def _discard_existing_managed_disk_backup(backups: list[tuple[Path, Path]]) -> None:
        """Remove no-longer-needed managed disk backups."""
        for _original_path, backup_path in backups:
            with suppress(OSError):
                backup_path.unlink()

    def _ensure_vm_id_available(self, vm_id: str) -> None:
        """Fail before disk work if a VM with this ID already exists."""
        try:
            self.state.get_vm(vm_id)
        except VMNotFoundError:
            return
        raise VMAlreadyExistsError(vm_id)

    def _acquire_operation_lock(
        self,
        lock_name: str,
        *,
        lock_dir: Path | None = None,
        blocking: bool = True,
        shared: bool = False,
    ) -> tuple[Any | None, TextIO | None]:
        """Acquire one named cross-process operation lock."""
        try:
            import fcntl
        except ImportError:
            if not blocking:
                raise CelestoError(
                    "This host lacks file locking support. Use a Linux or macOS host with fcntl."
                ) from None
            return None, None

        if lock_dir is None:
            lock_dir = self.data_dir / "locks"
        _mkdir_private(lock_dir)
        path = lock_dir / lock_name
        flags = os.O_RDWR | os.O_APPEND | os.O_NOFOLLOW
        try:
            fd = os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            fd = os.open(path, flags)
        else:
            # Only change the owner of a file this call created.
            try:
                owner = _get_sudo_user_info()
                if owner is not None:
                    os.fchown(fd, owner.pw_uid, owner.pw_gid)
            except BaseException:
                os.close(fd)
                raise
        lock_file = os.fdopen(fd, "a+")
        try:
            flags = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
            if not blocking:
                flags |= fcntl.LOCK_NB
            fcntl.flock(lock_file.fileno(), flags)
        except BaseException:
            lock_file.close()
            raise
        return fcntl, lock_file

    def _acquire_vm_create_lock(self, vm_id: str) -> tuple[Any | None, TextIO | None]:
        """Acquire the create-time disk lock for one VM ID."""
        return self._acquire_operation_lock(f"{vm_id}.create.lock")

    @staticmethod
    def _release_operation_lock(lock: tuple[Any | None, TextIO | None]) -> None:
        """Release a lock acquired by :meth:`_acquire_operation_lock`."""
        fcntl_module, lock_file = lock
        if lock_file is None:
            return
        try:
            if fcntl_module is not None:
                fcntl_module.flock(lock_file.fileno(), fcntl_module.LOCK_UN)
        finally:
            lock_file.close()

    @contextmanager
    def _vm_create_lock(self, vm_id: str) -> Iterator[None]:
        """Serialize create-time disk mutation for one VM ID."""
        lock = self._acquire_vm_create_lock(vm_id)
        try:
            yield
        finally:
            self._release_operation_lock(lock)

    @asynccontextmanager
    async def _async_vm_create_lock(self, vm_id: str) -> AsyncIterator[None]:
        """Async wrapper that acquires the file lock off the event loop."""
        lock = await asyncio.to_thread(self._acquire_vm_create_lock, vm_id)
        try:
            yield
        finally:
            await asyncio.to_thread(self._release_operation_lock, lock)

    @contextmanager
    def _snapshot_id_lock(self, snapshot_id: str) -> Iterator[None]:
        """Protect snapshot metadata and files across create, restore and delete."""
        lock = self._acquire_operation_lock(
            f"snapshot-{snapshot_id}.lock", lock_dir=self._inventory_lock_dir
        )
        try:
            yield
        finally:
            self._release_operation_lock(lock)

    @contextmanager
    def _snapshot_operation_locks(self, vm_id: str, snapshot_id: str) -> Iterator[None]:
        """Serialize snapshots by source VM and globally unique snapshot ID."""
        lock = self._acquire_operation_lock(
            f"{vm_id}.snapshot.lock", lock_dir=self._inventory_lock_dir
        )
        try:
            with self._snapshot_id_lock(snapshot_id):
                yield
        finally:
            self._release_operation_lock(lock)

    @staticmethod
    def _restore_staging_disk_path(managed_disk_path: Path) -> Path:
        """Return a unique temporary disk path used while restoring a snapshot."""
        return managed_disk_path.with_name(f"{managed_disk_path.name}.restore-{uuid4().hex}")

    @staticmethod
    def _restore_backup_disk_path(managed_disk_path: Path) -> Path:
        """Return a unique backup path for an existing managed disk during restore."""
        return managed_disk_path.with_name(f"{managed_disk_path.name}.backup-{uuid4().hex}")

    def _find_qemu_img_binary(self) -> Path | None:
        """Find an available ``qemu-img`` binary."""
        return which("qemu-img")

    def _convert_qemu_managed_disk(
        self,
        source_path: Path,
        target_path: Path,
        *,
        source_format: str | None = None,
    ) -> None:
        """Create a managed qcow2 disk for the QEMU backend (full copy)."""
        qemu_img = self._find_qemu_img_binary()
        if qemu_img is None:
            raise CelestoError("QEMU backend requires qemu-img to materialize managed disks")

        source_format = source_format or ("qcow2" if source_path.suffix == ".qcow2" else "raw")
        if source_format == "qcow2":
            _reject_external_qcow2_files(source_path)
        result = subprocess.run(
            [
                str(qemu_img),
                "convert",
                "-f",
                source_format,
                "-O",
                "qcow2",
                str(source_path),
                str(target_path),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            raise CelestoError(
                "qemu-img convert failed while creating a managed disk",
                {
                    "source_path": str(source_path),
                    "target_path": str(target_path),
                    "stderr": result.stderr.strip(),
                },
            )

    def _create_qemu_overlay_disk(
        self,
        base_path: Path,
        overlay_path: Path,
        *,
        backing_format: str | None = None,
        subclusters: bool = False,
    ) -> None:
        """Create a thin qcow2 overlay backed by a shared base image.

        The overlay file is near-instant to create and consumes negligible disk
        space until the guest writes data. Reads that miss the overlay fall
        through to the read-only base image.
        """
        qemu_img = self._find_qemu_img_binary()
        if qemu_img is None:
            raise CelestoError("QEMU backend requires qemu-img to create overlay disks")

        base_format = backing_format or ("qcow2" if base_path.suffix == ".qcow2" else "raw")
        if base_format == "qcow2":
            _reject_external_qcow2_files(base_path)
        result = subprocess.run(
            [
                str(qemu_img),
                "create",
                "-f",
                "qcow2",
                "-b",
                str(base_path.resolve()),
                "-F",
                base_format,
                *_qcow2_overlay_options(subclusters),
                str(overlay_path),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            raise CelestoError(
                "qemu-img create (overlay) failed",
                {
                    "base_path": str(base_path),
                    "overlay_path": str(overlay_path),
                    "stderr": result.stderr.strip(),
                },
            )
        logger.debug(
            "Created thin qcow2 overlay: %s -> base %s",
            overlay_path,
            base_path,
        )

    @staticmethod
    def _copy_with_reflink(source_path: Path, target_path: Path) -> None:
        """Copy a file using reflink (CoW) when the filesystem supports it.

        On btrfs and XFS with reflinks, this is near-instant regardless of
        file size. On other filesystems it falls back to a sparse-preserving
        Python copy.
        """
        from celesto.host.disk import clone_or_sparse_copy

        clone_or_sparse_copy(source_path, target_path)

    @staticmethod
    def _copy_sparse_preserving(
        source_path: Path,
        target_path: Path,
        *,
        chunk_size: int = 1024 * 1024,
    ) -> None:
        """Copy a file while keeping all-zero regions as sparse holes."""
        with source_path.open("rb") as src, target_path.open("wb") as dst:
            while chunk := src.read(chunk_size):
                if chunk.count(0) == len(chunk):
                    dst.seek(len(chunk), os.SEEK_CUR)
                else:
                    dst.write(chunk)
            dst.truncate(source_path.stat().st_size)
        shutil.copystat(source_path, target_path)

    @staticmethod
    def _ceil_mib(size_bytes: int) -> int:
        """Return bytes rounded up to MiB."""
        return (size_bytes + _MIB - 1) // _MIB

    @staticmethod
    def _resize_recovery(vm_id: str) -> str:
        """Return a cleanup command for disk resize errors."""
        return f"celesto computer delete {vm_id}"

    @staticmethod
    def _ensure_disk_can_be_resized(config: VMConfig) -> None:
        """Reject requests that would mutate a shared base image."""
        if (config.disk_size_mib is not None or config.grow_filesystem) and (
            config.disk_mode == "shared"
        ):
            raise CelestoError(
                f"Disk resizing needs an isolated disk for computer '{config.vm_id}'; set "
                f"disk_mode='isolated', or run '{CelestoManager._resize_recovery(config.vm_id)}'."
            )

    def _resize_materialized_rootfs(self, config: VMConfig) -> VMConfig:
        """Resize/grow the materialized per-VM disk before boot."""
        self._ensure_disk_can_be_resized(config)
        if config.disk_size_mib is None and not config.grow_filesystem:
            return config
        assert config.rootfs_path is not None  # VMConfig requires a disk for non-macOS guests.

        if config.effective_rootfs_format == "qcow2":
            if config.grow_filesystem:
                raise CelestoError(
                    f"Filesystem growth for qcow2 disks is not supported for computer "
                    f"'{config.vm_id}'; omit grow_filesystem, or run "
                    f"'{self._resize_recovery(config.vm_id)}'."
                )
            if config.disk_size_mib is not None:
                self._resize_qcow2_disk(config.rootfs_path, config.disk_size_mib, config.vm_id)
            return config

        self._resize_raw_ext4_disk(
            config.rootfs_path,
            target_mib=config.disk_size_mib,
            grow_filesystem=config.grow_filesystem,
            vm_id=config.vm_id,
        )
        return config

    def _resize_raw_ext4_disk(
        self,
        disk_path: Path,
        *,
        target_mib: int | None,
        grow_filesystem: bool,
        vm_id: str,
    ) -> None:
        """Resize a raw ext4 disk file and optionally grow its filesystem."""
        current_bytes = disk_path.stat().st_size
        if target_mib is not None:
            target_bytes = target_mib * _MIB
            if target_bytes < current_bytes:
                current_mib = self._ceil_mib(current_bytes)
                raise CelestoError(
                    f"Requested disk size is smaller than the current disk for computer "
                    f"'{vm_id}'; choose at least {current_mib} MiB, or run "
                    f"'{self._resize_recovery(vm_id)}'."
                )
            if target_bytes > current_bytes:
                logger.info(
                    "Resizing raw ext4 disk for VM %s: %d -> %d MiB",
                    vm_id,
                    self._ceil_mib(current_bytes),
                    target_mib,
                )
                with disk_path.open("r+b") as disk_file:
                    disk_file.truncate(target_bytes)

        if grow_filesystem:
            self._grow_raw_ext4_filesystem(disk_path, vm_id)

    @staticmethod
    def _find_ext4_tool(binary: str) -> Path | None:
        """Prefer PATH, then Homebrew's keg-only e2fsprogs on macOS."""
        found = which(binary)
        if found is not None:
            return found
        if sys.platform == "darwin":
            for prefix in ("/opt/homebrew", "/usr/local"):
                candidate = Path(prefix) / "opt/e2fsprogs/sbin" / binary
                if candidate.is_file() and os.access(candidate, os.X_OK):
                    return candidate
        return None

    def _grow_raw_ext4_filesystem(self, disk_path: Path, vm_id: str) -> None:
        """Run e2fsck + resize2fs on a raw ext4 disk file."""
        e2fsck = self._find_ext4_tool("e2fsck")
        resize2fs = self._find_ext4_tool("resize2fs")
        if e2fsck is None or resize2fs is None:
            install = (
                "run 'brew install e2fsprogs'"
                if sys.platform == "darwin"
                else "install e2fsprogs with your package manager"
            )
            raise CelestoError(
                f"Disk preparation tools are missing for computer '{vm_id}'; "
                f"{install}, or run '{self._resize_recovery(vm_id)}'."
            )
        self._run_resize_tool(
            [str(e2fsck), "-fy", str(disk_path)],
            "e2fsck",
            vm_id,
            allowed_returncodes={0, 1, 2, 3},
        )
        self._run_resize_tool([str(resize2fs), str(disk_path)], "resize2fs", vm_id)

    def _run_resize_tool(
        self,
        command: list[str],
        tool_name: str,
        vm_id: str,
        *,
        allowed_returncodes: set[int] | None = None,
    ) -> None:
        """Run one resize helper and convert failures to CelestoError."""
        result = subprocess.run(command, capture_output=True, text=True, check=False)
        allowed = allowed_returncodes or {0}
        if result.returncode not in allowed:
            stderr = result.stderr.strip() or result.stdout.strip() or "no output"
            raise CelestoError(
                f"{tool_name} failed while resizing the disk for computer '{vm_id}'; run "
                f"'{self._resize_recovery(vm_id)}'.",
                {"stderr": stderr, "returncode": result.returncode},
            )

    def _qcow2_virtual_size_bytes(self, disk_path: Path, vm_id: str) -> int:
        """Return qemu-img's virtual size for a qcow2/raw-backed overlay."""
        qemu_img = self._find_qemu_img_binary()
        if qemu_img is None:
            raise CelestoError(
                f"qemu-img is needed to resize the disk for computer '{vm_id}'; "
                f"{_qemu_install_hint()}"
            )
        result = subprocess.run(
            [str(qemu_img), "info", "--output=json", str(disk_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            raise CelestoError(
                f"qemu-img could not inspect the disk for computer '{vm_id}'; run "
                f"'{self._resize_recovery(vm_id)}'.",
                {"stderr": result.stderr.strip()},
            )
        try:
            info = json.loads(result.stdout)
            return int(info["virtual-size"])
        except (KeyError, TypeError, ValueError) as exc:
            raise CelestoError(
                f"qemu-img returned invalid disk info for computer '{vm_id}'; run "
                f"'{self._resize_recovery(vm_id)}'."
            ) from exc

    def _resize_qcow2_disk(self, disk_path: Path, target_mib: int, vm_id: str) -> None:
        """Resize a qcow2 disk's virtual size."""
        qemu_img = self._find_qemu_img_binary()
        if qemu_img is None:
            raise CelestoError(
                f"qemu-img is needed to resize the disk for computer '{vm_id}'; "
                f"{_qemu_install_hint()}"
            )
        current_bytes = self._qcow2_virtual_size_bytes(disk_path, vm_id)
        target_bytes = target_mib * _MIB
        if target_bytes < current_bytes:
            current_mib = self._ceil_mib(current_bytes)
            raise CelestoError(
                f"Requested disk size is smaller than the current disk for computer "
                f"'{vm_id}'; choose at least {current_mib} MiB, or run "
                f"'{self._resize_recovery(vm_id)}'."
            )
        if target_bytes == current_bytes:
            return
        result = subprocess.run(
            [str(qemu_img), "resize", str(disk_path), f"{target_mib}M"],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            raise CelestoError(
                f"qemu-img failed while resizing the disk for computer '{vm_id}'; run "
                f"'{self._resize_recovery(vm_id)}'.",
                {"stderr": result.stderr.strip()},
            )

    def _materialize_rootfs(self, config: VMConfig) -> VMConfig:
        """Materialize the effective rootfs path for a VM create request.

        In ``isolated`` mode, creates a per-VM disk under ``data_dir/disks``
        (or reuses an existing one for the same VM ID).

        **QEMU:** Creates a thin qcow2 overlay backed by the shared base image.
        Near-instant and consumes minimal disk — reads fall through to the
        shared base, writes go to the per-VM overlay.

        **Firecracker:** Copies the base image using ``cp --reflink=auto``.
        On btrfs/XFS this is instant copy-on-write; on other filesystems it
        falls back to a regular copy.

        In ``shared`` mode, uses ``rootfs_path`` directly.
        """
        assert config.rootfs_path is not None  # macOS uses _materialize_macos_bundle instead.
        if config.effective_rootfs_format == "qcow2":
            _reject_external_qcow2_files(config.rootfs_path)
        if config.disk_mode == "shared":
            return config

        backend = self._backend_for_config(config)
        materialized_format = self._materialized_rootfs_format(config, backend)
        instance_rootfs = self._instance_disk_path(config.vm_id, backend, materialized_format)
        if not instance_rootfs.exists():
            logger.info(
                "Creating isolated disk for VM %s from %s -> %s",
                config.vm_id,
                config.rootfs_path,
                instance_rootfs,
            )
            if backend == BACKEND_QEMU and materialized_format == "qcow2":
                self._create_qemu_overlay_disk(
                    config.rootfs_path,
                    instance_rootfs,
                    backing_format=config.qemu_rootfs_format,
                    subclusters=_qcow2_subclusters(config),
                )
            else:
                self._copy_with_reflink(config.rootfs_path, instance_rootfs)
        else:
            logger.info(
                "Reusing isolated disk for VM %s at %s",
                config.vm_id,
                instance_rootfs,
            )

        return config.model_copy(
            update={"rootfs_path": instance_rootfs, "rootfs_format": materialized_format}
        )

    def _materialize_macos_bundle(self, config: VMConfig) -> None:
        """Clone a local macOS base into this sandbox's managed storage."""
        machine = config.macos_machine
        if config.guest_os is not GuestOS.MACOS or machine is None:
            return
        if machine.bundle_path.name != config.vm_id:
            raise CelestoError(
                f"macOS computer bundle must end with '{config.vm_id}'; delete the computer with "
                f"'celesto computer delete {config.vm_id}' and create it again."
            )
        managed_root = (self.data_dir / "macos-vms").resolve()
        if machine.bundle_path.parent.resolve() != managed_root:
            raise CelestoError(
                f"macOS computer files must stay in '{managed_root}'; create computer "
                f"'{config.vm_id}' again without a custom bundle path."
            )
        machine.bundle_path.parent.mkdir(parents=True, exist_ok=True)
        if machine.bundle_path.is_symlink():
            raise CelestoError(
                f"macOS computer path '{machine.bundle_path}' is a link; remove it, then retry "
                f"'celesto computer create --os macos --name {config.vm_id}'."
            )
        if machine.bundle_path.exists():
            machine.bundle_path.chmod(0o700)
            logger.info("Reusing macOS bundle for VM %s", config.vm_id)
            return

        from celesto.host.lume import find_lume_binary, pinned_lume_ready
        from celesto.macos.lume import LumeDriver

        binary = find_lume_binary()
        if binary is None or not pinned_lume_ready():
            raise CelestoError(
                "The macOS desktop runtime isn't installed. Run 'celesto setup --macos', then "
                "'celesto doctor --backend vz' to confirm."
            )
        source_storage = machine.manifest_path.parent.parent
        try:
            LumeDriver(binary).clone(
                machine.base_image,
                config.vm_id,
                source_storage=source_storage,
                destination_storage=machine.bundle_path.parent,
            )
        except Exception:
            if machine.bundle_path.is_dir():
                shutil.rmtree(machine.bundle_path, ignore_errors=True)
            raise
        if not machine.bundle_path.is_dir():
            raise CelestoError(
                f"The macOS desktop runtime did not create '{machine.bundle_path}'; run "
                f"'celesto computer create --name {config.vm_id} --os macos' again."
            )
        machine.bundle_path.chmod(0o700)

    def _delete_macos_bundle(self, vm_info: VMInfo) -> None:
        """Delete one managed macOS instance without touching base images."""
        machine = vm_info.config.macos_machine
        if machine is None:
            return
        if machine.bundle_path.is_symlink():
            raise CelestoError(
                f"macOS computer path '{machine.bundle_path}' is a link; remove the link, then "
                f"retry 'celesto computer delete {vm_info.vm_id}'."
            )
        if not machine.bundle_path.exists():
            return
        managed_root = (self.data_dir / "macos-vms").resolve()
        try:
            machine.bundle_path.resolve().relative_to(managed_root)
        except ValueError as exc:
            raise CelestoError(
                f"Refusing to delete macOS files outside '{managed_root}'; remove "
                f"'{machine.bundle_path}' manually after deleting computer '{vm_info.vm_id}'."
            ) from exc

        from celesto.host.lume import find_lume_binary, pinned_lume_ready
        from celesto.macos.lume import LumeDriver

        binary = find_lume_binary()
        if binary is not None and pinned_lume_ready():
            LumeDriver(binary).delete(vm_info.vm_id, storage_path=machine.bundle_path.parent)
        elif machine.bundle_path.is_dir():
            shutil.rmtree(machine.bundle_path)

    def _materialize_firmware(self, config: VMConfig) -> None:
        """Create the per-VM OVMF NVRAM file for UEFI-firmware guests.

        For Windows guests (the only Phase 1 firmware-required platform),
        copies the system-wide ``OVMF_VARS.fd`` template to
        ``data_dir/firmware/{vm_id}/OVMF_VARS.fd``. Subsequent VM starts
        read and write the per-VM file directly — Secure Boot enrollment
        and UEFI boot order persist across reboots.

        No-op for Linux guests (no UEFI NVRAM needed). Idempotent: if
        the per-VM file already exists, it is preserved as-is so prior
        Secure Boot state isn't clobbered.
        """
        if config.guest_os is not GuestOS.WINDOWS:
            return

        # Resolving the spec also surfaces the macOS-host rejection and
        # the missing-OVMF install hint at create time, rather than at
        # start time when the user has already paid the cost of
        # materializing the rootfs.
        try:
            spec = get_guest_platform(
                config.guest_os,
                host_system=platform.system(),
                arch=platform.machine(),
            )
        except (NotImplementedError, ValueError) as exc:
            raise CelestoError(str(exc), {"vm_id": config.vm_id}) from exc

        if spec.firmware is None:
            return  # belt-and-braces; Windows spec always sets this

        vm_firmware_dir = self.data_dir / "firmware" / config.vm_id
        vm_firmware_dir.mkdir(parents=True, exist_ok=True)
        target = vm_firmware_dir / "OVMF_VARS.fd"

        if target.exists():
            logger.info(
                "Reusing per-VM OVMF NVRAM for VM %s at %s",
                config.vm_id,
                target,
            )
            return

        template = spec.firmware.vars_template_path
        logger.info(
            "Materializing per-VM OVMF NVRAM for VM %s: %s -> %s",
            config.vm_id,
            template,
            target,
        )
        shutil.copy2(template, target)
        # NVRAM holds the UEFI variable store including any Secure Boot
        # enrollment changes the guest makes. Lock down by-default to
        # the Celesto data-dir owner only.
        target.chmod(0o600)

    def _managed_disk_for_vm(self, vm_info: VMInfo | None) -> Path | None:
        """Return the managed isolated disk path for a VM if applicable."""
        if vm_info is None:
            return None
        if vm_info.config.guest_os is GuestOS.MACOS or vm_info.config.rootfs_path is None:
            return None
        if vm_info.config.disk_mode != "isolated":
            return None

        expected = self._instance_disk_path(
            vm_info.vm_id,
            self._backend_for_vm(vm_info),
            vm_info.config.effective_rootfs_format,
        ).resolve()
        actual = vm_info.config.rootfs_path.resolve()
        if actual != expected:
            return None
        return expected

    @staticmethod
    def _managed_disk_sidecars_for_root(root_path: Path) -> list[Path]:
        """Return sidecar backing files created for a managed disk root."""
        return sorted(root_path.parent.glob(f"{root_path.name}.backing-*"))

    @staticmethod
    def _is_managed_disk_sidecar(managed_disk: Path, candidate: Path) -> bool:
        """Return whether *candidate* is a sidecar for *managed_disk*."""
        name = candidate.name
        return name.startswith(f"{managed_disk.name}.backing-") or (
            name.startswith(f"{managed_disk.name}.restore-") and ".backing-" in name
        )

    def _managed_disk_backing_sidecars(self, managed_disk: Path) -> list[Path]:
        """Return local backing files that should be removed with a managed disk."""
        sidecars: list[Path] = []
        seen: set[Path] = set()
        current = managed_disk
        disk_dir = self.disk_dir.resolve()
        while True:
            backing = QemuRuntimeAdapter._qcow2_backing_file(current)
            if backing is None:
                return sidecars
            resolved = backing.resolve()
            if resolved in seen:
                return sidecars
            seen.add(resolved)
            try:
                resolved.relative_to(disk_dir)
            except ValueError:
                return sidecars
            if not self._is_managed_disk_sidecar(managed_disk, resolved):
                return sidecars
            sidecars.append(resolved)
            current = resolved

    def _enforce_macos_concurrency_limit(self, vm_id: str) -> None:
        """Fail clearly before Apple rejects a third running macOS guest."""
        running = [
            vm.vm_id
            for vm in self.state.list_vms()
            if vm.vm_id != vm_id
            and vm.config.guest_os is GuestOS.MACOS
            and vm.status is VMState.RUNNING
        ]
        if len(running) >= 2:
            first = sorted(running)[0]
            raise CelestoError(
                f"This Mac already has two running macOS computers; run "
                f"'celesto computer stop {first}', then retry 'celesto computer start {vm_id}'.",
                {"vm_id": vm_id, "running_macos_sandboxes": sorted(running)},
            )

    def _check_workspace_mounts(self, vm_info: VMInfo) -> None:
        """Verify each workspace mount's host folder is still usable.

        The Pydantic validator on ``WorkspaceMount.host_path`` runs at
        create time, but storage reads pass ``validate_paths=False`` so a
        config can reach start time after its host folder was deleted or
        replaced. Catch both cases here (missing path, or path that's no
        longer a directory) and raise a single friendly error, instead of
        letting QEMU fail later with a host-side message a first-time user
        cannot interpret.
        """
        bad_paths = [
            mount.host_path
            for mount in vm_info.config.workspace_mounts
            if not (mount.host_path.exists() and mount.host_path.is_dir())
        ]
        if not bad_paths:
            return
        paths = ", ".join(str(p) for p in bad_paths)
        raise CelestoError(
            f"Cannot start computer '{vm_info.vm_id}': shared folder is missing: "
            f"{paths}. Restore it, or run 'celesto computer delete {vm_info.vm_id}'.",
            {
                "vm_id": vm_info.vm_id,
                "missing_mounts": [str(p) for p in bad_paths],
            },
        )

    def _ensure_snapshot_supported(self, vm_info: VMInfo) -> None:
        """Validate whether snapshot operations are supported for a VM."""
        if (
            vm_info.config.internet_settings is not None
            and vm_info.config.internet_settings.mode == "public"
        ):
            raise CelestoError(
                f"Computer '{vm_info.vm_id}' uses a live public browsing connection; "
                "create a new computer instead of taking a snapshot."
            )
        if vm_info.config.guest_os is GuestOS.WINDOWS:
            # Snapshotting a Windows VM faithfully needs the qcow2, the OVMF
            # NVRAM, AND the swtpm state captured atomically; that's a
            # standalone design problem (multi-artifact snapshot atomicity)
            # and not in Phase 1 scope.
            raise CelestoError(
                "Snapshot and restore are not supported for Windows guests in this release.",
                {"vm_id": vm_info.vm_id},
            )
        if vm_info.config.disk_mode != "isolated":
            raise CelestoError("Snapshotting currently supports only isolated-disk computers")
        if (
            self._backend_for_vm(vm_info) == BACKEND_QEMU
            and vm_info.config.effective_rootfs_format != "qcow2"
        ):
            raise CelestoError(
                f"Snapshots are not supported for raw QEMU disks in computer "
                f"'{vm_info.vm_id}'; create it without grow_filesystem, or run "
                f"'celesto computer delete {vm_info.vm_id}'."
            )
        if vm_info.config.extra_drives:
            raise CelestoError(
                "Snapshotting currently supports only computers without extra drives"
            )
        if vm_info.config.workspace_mounts:
            raise CelestoError("Snapshotting is not supported for computers with workspace mounts")
        if vm_info.network is None:
            raise CelestoError("Computer has no network configuration", {"vm_id": vm_info.vm_id})

    def _warn_low_disk_space_for_snapshot(
        self, vm_info: VMInfo, snapshot_type: SnapshotType = SnapshotType.FULL
    ) -> None:
        """Warn when snapshot creation looks likely to exhaust local disk space."""
        assert vm_info.config.rootfs_path is not None  # Caller already requires a managed disk.
        rootfs_size = vm_info.config.rootfs_path.stat().st_size
        # DISK snapshots don't dump guest RAM, so the memory term doesn't apply.
        if snapshot_type == SnapshotType.DISK:
            required_bytes = rootfs_size
        else:
            mem_size = vm_info.config.memory * 1024 * 1024
            required_bytes = rootfs_size + (2 * mem_size)
        free_bytes = shutil.disk_usage(self.snapshot_dir).free
        if free_bytes < required_bytes:
            logger.warning(
                "Low disk space for snapshotting VM %s: free=%d required~=%d",
                vm_info.vm_id,
                free_bytes,
                required_bytes,
            )

    def _snapshot_root_for_id(self, snapshot_id: str) -> Path:
        """Return a validated snapshot directory path under ``self.snapshot_dir``."""
        if not snapshot_id:
            raise ValueError("snapshot_id cannot be empty")
        if not SNAPSHOT_ID_PATTERN.fullmatch(snapshot_id):
            raise ValueError(
                "snapshot_id must contain only lowercase letters, numbers, hyphens, or underscores"
            )

        snapshot_root = (self.snapshot_dir / snapshot_id).resolve(strict=False)
        snapshot_dir = self.snapshot_dir.resolve()
        try:
            snapshot_root.relative_to(snapshot_dir)
        except ValueError as exc:
            raise ValueError("snapshot_id must resolve within the snapshot directory") from exc
        return snapshot_root

    def _snapshot_manifest_path(self, snapshot_id: str) -> Path:
        return self._snapshot_root_for_id(snapshot_id) / "manifest.json"

    def _write_snapshot_manifest(self, snapshot: SnapshotInfo) -> None:
        """Atomically persist metadata beside snapshot artifacts."""
        manifest_path = self._snapshot_manifest_path(snapshot.snapshot_id)
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = manifest_path.with_suffix(".json.tmp")
        temporary.write_text(snapshot.model_dump_json(indent=2), encoding="utf-8")
        os.replace(temporary, manifest_path)

    def _read_snapshot_manifest(self, snapshot_id: str) -> SnapshotInfo:
        """Read snapshot metadata without consulting CLI inventory."""
        manifest_path = self._snapshot_manifest_path(snapshot_id)
        try:
            raw = manifest_path.read_text(encoding="utf-8")
        except OSError:
            raise SnapshotNotFoundError(snapshot_id) from None
        try:
            return SnapshotInfo.model_validate_json(raw, context={"validate_paths": False})
        except Exception as exc:
            raise CelestoError(
                f"Snapshot '{snapshot_id}' metadata is unreadable; delete and recreate it.",
                {"snapshot_id": snapshot_id, "manifest_path": str(manifest_path)},
            ) from exc

    def _ensure_tap_network_for_restore(
        self,
        vm_id: str,
        network: NetworkConfig,
        vm_config: VMConfig | None = None,
    ) -> None:
        """Prepare owned TAP resources and policy before a restored guest can run."""
        # Bridge mode: reserve, validate, and repair the owned TAP only.
        if network.mode == "bridge":
            if vm_config is None:
                raise CelestoError(
                    f"Snapshot network settings are incomplete for computer '{vm_id}'; run "
                    f"'celesto computer delete {vm_id}' to remove the restore attempt."
                )
            self._ensure_bridge_ready(
                vm_id,
                network,
                config=vm_config,
                backend=self._backend_for_config(vm_config),
            )
            return

        assert network.guest_ip is not None  # NetworkConfig requires an address in NAT mode.
        user = os.environ.get("USER", "root")
        self.network.prepare_tap_device(
            network.tap_device,
            user=user,
            host_ip=network.gateway_ip,
            netmask="32",
        )
        self.network.add_route(network.guest_ip, network.tap_device)
        if vm_config is None:
            self.network.apply_network_policy(network.tap_device, None, guest_ip=network.guest_ip)
            self.network.setup_nat(network.tap_device)
        else:
            self._validate_network_policy(vm_config, self._backend_for_config(vm_config))
            self._setup_policy_network(vm_config, network.tap_device, network.guest_ip)

        if network.ssh_host_port is not None:
            self.network.setup_ssh_port_forward(
                vm_id=vm_id,
                guest_ip=network.guest_ip,
                host_port=network.ssh_host_port,
            )

    def _teardown_tap_network_for_restore(self, vm_id: str, network: NetworkConfig) -> None:
        """Best-effort teardown for host networking provisioned during restore."""
        if network.ssh_host_port is not None:
            assert network.guest_ip is not None  # Bridge configurations cannot have SSH forwards.
            with suppress(Exception):
                self.network.cleanup_ssh_port_forward(
                    vm_id=vm_id,
                    guest_ip=network.guest_ip,
                    host_port=network.ssh_host_port,
                )
        with suppress(Exception):
            self.network.cleanup_all_local_port_forwards(vm_id)
        with suppress(Exception):
            self.network.remove_egress_rules(network.tap_device)
        with suppress(Exception):
            self.network.cleanup_nat_rules(network.tap_device)
        with suppress(Exception):
            self.network.cleanup_tap(network.tap_device)
        with suppress(Exception):
            self.network.remove_network_policy(network.tap_device)

    def _qemu_binary_candidates(self) -> list[str]:
        """Return architecture-aware qemu-system binary candidates."""
        arch = platform.machine().lower()
        if arch in {"arm64", "aarch64"}:
            return ["qemu-system-aarch64", "qemu-system-x86_64"]
        if arch in {"x86_64", "amd64"}:
            return ["qemu-system-x86_64", "qemu-system-aarch64"]
        return ["qemu-system-aarch64", "qemu-system-x86_64"]

    def _find_qemu_binary(self) -> Path | None:
        """Find an available qemu-system binary."""
        for candidate in self._qemu_binary_candidates():
            path = which(candidate)
            if path is not None:
                return path
        return None

    def _qemu_version(self, qemu_bin: Path) -> tuple[int, int, int] | None:
        """Return the parsed qemu-system version."""
        try:
            result = subprocess.run(
                [str(qemu_bin), "--version"],
                capture_output=True,
                text=True,
                check=False,
                timeout=5,
            )
        except Exception:
            logger.debug("Could not probe qemu version", exc_info=True)
            return None

        match = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", f"{result.stdout}\n{result.stderr}")
        if match is None:
            return None
        major, minor, micro = match.groups()
        return int(major), int(minor), int(micro or 0)

    def _check_qemu_prerequisites(self) -> list[str]:
        """Check host prerequisites for the qemu backend."""
        errors: list[str] = []

        qemu_bin = self._find_qemu_binary()
        if qemu_bin is None:
            errors.append(f"QEMU not found. {_qemu_install_hint()}")
        elif platform.system() == "Darwin":
            try:
                result = subprocess.run(
                    [str(qemu_bin), "-accel", "help"],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=5,
                )
                accel_text = f"{result.stdout}\n{result.stderr}".lower()
                if "hvf" not in accel_text:
                    errors.append(
                        "QEMU binary does not report Hypervisor.framework (hvf) acceleration. "
                        "Install/upgrade Homebrew qemu."
                    )
            except Exception:
                logger.debug("Could not probe qemu accelerators", exc_info=True)

        if qemu_bin is not None:
            version = self._qemu_version(qemu_bin)
            if version is None:
                errors.append("Could not determine QEMU version.")
            elif version < (6, 0, 0):
                errors.append(
                    f"QEMU {version[0]}.{version[1]}.{version[2]} is too old. "
                    "Install QEMU 6.0 or newer."
                )

        if self._find_qemu_img_binary() is None:
            errors.append("'qemu-img' command not found (install qemu)")

        if which("ssh") is None:
            errors.append("'ssh' command not found (install openssh-client)")

        return errors

    def _check_libkrun_prerequisites(self) -> list[str]:
        """Check host prerequisites for the libkrun backend."""
        errors: list[str] = []

        if not self._find_libkrun_library():
            errors.append(
                "libkrun is not installed;"
                " run 'celesto doctor --backend libkrun' for setup guidance."
            )

        if which("ssh") is None:
            errors.append("'ssh' command not found (install openssh-client)")

        return errors

    def check_prerequisites(self) -> list[str]:
        """Check if all prerequisites are met.

        Uses backend-specific validation:
        - firecracker: KVM + Linux networking + Firecracker binary
        - qemu: qemu-system binary + SSH client

        Returns:
            List of error messages (empty if all good).
        """
        if self.backend == BACKEND_QEMU:
            return self._check_qemu_prerequisites()
        if self.backend == BACKEND_LIBKRUN:
            return self._check_libkrun_prerequisites()

        errors = []

        host_info = self.host.validate()

        # KVM check
        if not host_info.capabilities.get(HostCapability.KVM, False):
            errors.append("/dev/kvm not available. Try: sudo usermod -aG kvm $USER")

        # Firecracker check
        if not host_info.capabilities.get(HostCapability.FIRECRACKER, False):
            errors.append("'firecracker' binary not found in PATH or ~/.celesto/bin/")

        # Dependency checks
        errors.extend(host_info.missing_deps)

        # Network prerequisites
        errors.extend(check_network_prerequisites())

        return errors

    def _resolve_control_channel_for_config(
        self,
        config: VMConfig,
        backend: str,
    ) -> ChannelResolution:
        """Resolve the create-time control channel for *config*."""
        try:
            return resolve_comm_channel(
                requested=None,
                config_channel=config.comm_channel,
                backend=backend,
                guest_os=config.guest_os,
            )
        except VsockNotSupportedError as exc:
            recovery_command = _vsock_recovery_command(config.vm_id, backend)
            raise CelestoError(
                _vsock_not_supported_message(
                    config.vm_id,
                    exc,
                    recovery_command=recovery_command,
                ),
                {"vm_id": config.vm_id, "recovery_command": recovery_command},
            ) from exc

    def _should_reserve_ssh_forward(
        self,
        config: VMConfig,
        backend: str,
        *,
        resolution: ChannelResolution | None = None,
    ) -> bool:
        """Return whether create-time networking must expose guest SSH."""
        if config.workspace_mounts:
            return True

        resolution = resolution or self._resolve_control_channel_for_config(config, backend)
        return resolution.kind == "ssh"

    def _validate_network_policy(self, config: VMConfig, backend: str) -> None:
        """Validate after configuration merges and before any resources are allocated."""
        settings = config.internet_settings
        if settings is None:
            return
        settings = parse_network_policy(settings)
        validate_network_policy_options(
            settings,
            backend=backend,
            guest_os=config.guest_os,
            comm_channel=config.comm_channel,
            has_mounts=bool(config.workspace_mounts),
            has_forwards=bool(config.port_forwards),
            network_mode=config.network_attachment.mode,
            qemu_network=config.qemu_network,
            recovery_command=f"celesto computer create --name {config.vm_id} --help",
        )

    def _check_pending_launch(self, vm_id: str) -> None:
        if vm_id in self._unrecorded_public_launches:
            raise CelestoError(
                f"Computer '{vm_id}' is still stopping; "
                f"run 'celesto computer stop {vm_id}' before retrying."
            )

    @staticmethod
    def _runtime_needs_stop(vm_info: VMInfo) -> bool:
        return vm_info.status in (VMState.RUNNING, VMState.PAUSED) or (
            vm_info.status == VMState.ERROR and vm_info.pid is not None and vm_info.pid > 0
        )

    def _prepare_public_egress(self, vm_info: VMInfo) -> VMInfo:
        settings = vm_info.config.internet_settings
        if settings is None or settings.mode != "public":
            return vm_info
        self._check_pending_launch(vm_info.vm_id)
        self._stop_public_egress(vm_info.vm_id)
        if vm_info.network is None:
            raise CelestoError(f"Computer '{vm_info.vm_id}' has no network; create it again.")
        session = PublicEgressSession(
            vm_info.vm_id,
            guest_network="qemu-slirp",
            network=vm_info.network,
        )
        self._public_egress[vm_info.vm_id] = session
        if not self._public_egress_exit_registered:
            atexit.register(self.close)
            self._public_egress_exit_registered = True
        return self.state.update_vm(vm_info.vm_id, network=session.prepare())

    @contextmanager
    def _vm_operation_guard(
        self,
        vm_id: str,
        action: str | None,
        *,
        target: str | None = None,
        live_snapshot: bool = False,
        during_close: bool = False,
        recovery_command: str | None = None,
    ) -> Iterator[None]:
        """Claim a computer across inventory users before reading its saved state."""
        _validate_cleanup_id(vm_id)
        repair = action is None
        # A live disk backup and a network repair are independent. Repairs
        # serialize with each other, and both exclude lifecycle mutations.
        key = f"{vm_id}.repair" if repair else vm_id
        command = recovery_command or (
            f"celesto computer {action} {target or vm_id}" if action else None
        )
        retry = f"retry '{command}'" if command else "retry the operation"
        details = {"vm_id": vm_id}
        if command:
            details["recovery_command"] = command

        def busy() -> _VMOperationBusyError:
            return _VMOperationBusyError(
                f"Computer '{vm_id}' is busy. Wait for the current operation to finish, "
                f"then {retry}.",
                details,
            )

        with self._vm_operation_lock:
            if self._closed or (self._close_requested and not during_close):
                status = "closed" if self._closed else "closing"
                raise CelestoError(
                    f"This session is {status}. Create a new session, then {retry}.", details
                )
            if key in self._active_vm_operations:
                raise busy()
            self._active_vm_operations.add(key)
        try:
            # The inventory can be shared by managers with different runtime paths.
            # Never wait on an owner that may need this same event loop.
            with ExitStack() as locks:

                def claim(kind: str, *, shared: bool = False) -> None:
                    try:
                        lock = self._acquire_operation_lock(
                            f"{vm_id}.{kind}.lock",
                            lock_dir=self._inventory_lock_dir,
                            blocking=False,
                            shared=shared,
                        )
                    except BlockingIOError:
                        raise busy() from None
                    except OSError as exc:
                        raise CelestoError(
                            f"Could not lock computer '{vm_id}'. Check access to the Celesto data "
                            f"directory, then {retry}.",
                            details,
                        ) from exc
                    locks.callback(self._release_operation_lock, lock)

                claim("lifecycle", shared=repair or live_snapshot)
                if repair:
                    claim("repair")
                yield
        finally:
            with self._vm_operation_lock:
                self._active_vm_operations.remove(key)
                finish_close = (
                    self._close_requested and not self._closing and not self._active_vm_operations
                )
            if finish_close:
                self.close()

    def _stop_public_egress(self, vm_id: str) -> None:
        session = self._public_egress.get(vm_id)
        if session is not None:
            session.delete()
            del self._public_egress[vm_id]

    @staticmethod
    def _policy_destinations(config: VMConfig) -> list[str] | None:
        settings = config.internet_settings
        if settings is not None and settings.has_explicit_restrictions:
            return list(settings.allowed_cidrs)
        return None

    @staticmethod
    def _legacy_domain_allowlist(config: VMConfig) -> tuple[str, ...] | None:
        settings = config.internet_settings
        if settings is not None and settings.mode is None and not settings.is_allow_all_domains:
            return settings.allowed_domains
        return None

    def _setup_policy_network(self, config: VMConfig, tap_device: str, guest_ip: str) -> None:
        destinations = self._policy_destinations(config)
        domains = self._legacy_domain_allowlist(config)
        allowed_ips = resolve_domains_to_ips(domains) if domains is not None else None
        if destinations is None or self._backend_for_config(config) == BACKEND_QEMU:
            self.network.apply_network_policy(tap_device, destinations, guest_ip=guest_ip)
        else:
            self.network.apply_network_policy(tap_device, destinations)
        if destinations is None and allowed_ips is None:
            self.network.setup_nat(tap_device)
        else:
            self.network.setup_nat(tap_device, allow_outbound=False)
        if allowed_ips is not None:
            self.network.apply_egress_allowlist(tap_device, allowed_ips)

    async def _async_setup_policy_network(
        self, config: VMConfig, tap_device: str, guest_ip: str
    ) -> None:
        destinations = self._policy_destinations(config)
        domains = self._legacy_domain_allowlist(config)
        allowed_ips = (
            await asyncio.to_thread(resolve_domains_to_ips, domains)
            if domains is not None
            else None
        )
        if destinations is None or self._backend_for_config(config) == BACKEND_QEMU:
            await self.network.async_apply_network_policy(
                tap_device, destinations, guest_ip=guest_ip
            )
        else:
            await self.network.async_apply_network_policy(tap_device, destinations)
        if destinations is None and allowed_ips is None:
            await self.network.async_setup_nat(tap_device)
        else:
            await self.network.async_setup_nat(tap_device, allow_outbound=False)
        if allowed_ips is not None:
            await self.network.async_apply_egress_allowlist(tap_device, allowed_ips)

    def _prepare_execution_policy(self, vm_info: VMInfo, backend: str) -> None:
        """Refresh saved policies before allowing a stopped or paused guest to run."""
        config = vm_info.config
        self._validate_network_policy(config, backend)
        settings = config.internet_settings
        if settings is not None and settings.has_explicit_restrictions:
            self._ensure_network_connectivity_claimed(vm_info)
        elif self._is_nat_attachment(config) and self._uses_host_tap_networking(config, backend):
            network = vm_info.network
            if network is None or network.guest_ip is None:
                recovery = f"celesto computer create --name {vm_info.vm_id[:60]}-new"
                raise CelestoError(
                    f"Computer '{vm_info.vm_id}' has incomplete network settings. "
                    f"Create a replacement with '{recovery}'.",
                    {"vm_id": vm_info.vm_id, "recovery_command": recovery},
                )
            if self._legacy_domain_allowlist(config) is not None:
                # A saved machine cannot rely on host forwarding rules surviving a reboot.
                self._setup_policy_network(config, network.tap_device, network.guest_ip)
            else:
                self.network.apply_network_policy(
                    network.tap_device, None, guest_ip=network.guest_ip
                )

    def ensure_network_connectivity(
        self, vm_info: VMInfo, *, timeout: float = 30.0, recovery_command: str | None = None
    ) -> None:
        """Wait for repair ownership without blocking unrelated networking modes."""
        if vm_info.network is None:
            return
        if not self._uses_host_tap_networking(vm_info.config, self._backend_for_vm(vm_info)):
            # Public sessions still require a readiness check, even without a TAP.
            self._ensure_network_connectivity_claimed(vm_info)
            return
        if not math.isfinite(timeout) or timeout < 0:
            raise ValueError("The network repair timeout must be finite and non-negative.")
        deadline = time.monotonic() + timeout
        with ExitStack() as claim:
            while True:
                try:
                    claim.enter_context(
                        self._vm_operation_guard(
                            vm_info.vm_id, None, recovery_command=recovery_command
                        )
                    )
                    break
                except _VMOperationBusyError as busy:
                    # Only retry acquisition, never a partially completed repair.
                    if not timeout:
                        raise
                    try:
                        asyncio.get_running_loop()
                    except RuntimeError:
                        pass
                    else:
                        # A synchronous caller must not stall its own event loop.
                        raise busy
                    remaining = deadline - time.monotonic()
                    if remaining > 0:
                        time.sleep(min(0.05, remaining))
                    if time.monotonic() >= deadline:
                        error = OperationTimeoutError(
                            f"Waiting for network repair on '{vm_info.vm_id}'",
                            timeout,
                            recovery_command=recovery_command,
                        )
                        error.details["vm_id"] = vm_info.vm_id
                        raise error from None
            current = self.state.get_vm(vm_info.vm_id)
            self._ensure_network_connectivity_claimed(current)

    def _ensure_network_connectivity_claimed(self, vm_info: VMInfo) -> None:
        """Repair the current network while its lifecycle claim is held."""
        if vm_info.network is None:
            return

        backend = self._backend_for_vm(vm_info)
        self._validate_network_policy(vm_info.config, backend)
        if (
            vm_info.config.internet_settings is not None
            and vm_info.config.internet_settings.mode == "public"
        ):
            if vm_info.status in {VMState.RUNNING, VMState.PAUSED}:
                session = self._public_egress.get(vm_info.vm_id)
                if session is None:
                    raise CelestoError(
                        f"Public browsing for '{vm_info.vm_id}' belongs to another session; "
                        f"run 'celesto sandbox delete {vm_info.vm_id}' and create it again."
                    )
                session.require_ready()
            return
        if not self._uses_host_tap_networking(vm_info.config, backend):
            return

        network = vm_info.network

        # Bridge mode has no host route or NAT to repair.
        if network.mode == "bridge":
            self._ensure_bridge_ready(
                vm_info.vm_id,
                network,
                config=vm_info.config,
                backend=backend,
            )
            return

        if backend == BACKEND_QEMU:
            # QEMU holds the TAP open while running or paused. Recreating it
            # then returns EBUSY; reconfiguring it would flush live addresses.
            try:
                socket.if_nametoindex(network.tap_device)
            except OSError:
                self.network.prepare_tap_device(
                    network.tap_device,
                    user=os.environ.get("USER", "root"),
                    host_ip=network.gateway_ip,
                    netmask="32",
                )
        assert network.guest_ip is not None  # Bridge mode returned above.
        self.network.add_route(network.guest_ip, network.tap_device)
        self._setup_policy_network(vm_info.config, network.tap_device, network.guest_ip)

        if network.ssh_host_port is not None:
            self.network.setup_ssh_port_forward(
                vm_id=vm_info.vm_id,
                guest_ip=network.guest_ip,
                host_port=network.ssh_host_port,
            )

    def _maybe_enable_vsock(self, config: VMConfig, backend: str, vm_info: VMInfo) -> VMInfo:
        """Reserve a vsock CID and persist ``config.vsock`` when needed.

        Auto/explicit vsock control channels need a reserved CID. QEMU uses the
        CID directly from the host. Firecracker exposes the same guest CID via a
        host-side Unix socket, so the generated UDS path is also persisted in
        ``config.vsock`` for the facade to dial.
        """
        resolution = self._resolve_control_channel_for_config(config, backend)
        requested_vsock = config.vsock
        should_reserve_device = (
            backend in {BACKEND_QEMU, BACKEND_FIRECRACKER} and requested_vsock is not None
        )
        if resolution.kind != "vsock" and not should_reserve_device:
            return vm_info

        cid = self._reserve_vsock_cid_for_backend(
            config.vm_id,
            backend,
            requested_vsock.guest_cid if requested_vsock is not None else None,
        )
        uds_path = requested_vsock.uds_path if requested_vsock is not None else None
        if backend == BACKEND_FIRECRACKER and uds_path is None:
            uds_path = str(self.socket_dir / f"vsock-{config.vm_id}.sock")
        updated = config.model_copy(
            update={
                "vsock": VsockConfig(
                    guest_cid=cid,
                    uds_path=uds_path,
                )
            }
        )
        if resolution.kind == "vsock":
            logger.info("VM %s will use vsock control channel (CID %d)", config.vm_id, cid)
        else:
            logger.info("VM %s reserved explicit vsock CID %d", config.vm_id, cid)
        return self.state.update_vm(config.vm_id, config=updated)

    def _reserve_vsock_cid_for_backend(
        self,
        vm_id: str,
        backend: str,
        requested_cid: int | None,
    ) -> int:
        """Reserve a CID, avoiding live QEMU CIDs missing from local state."""
        if backend != BACKEND_QEMU:
            return self.state.reserve_vsock_cid(vm_id, requested_cid)

        live_cids = self._live_qemu_vsock_cids()
        if not live_cids:
            return self.state.reserve_vsock_cid(vm_id, requested_cid)

        if requested_cid is not None:
            cid = self.state.reserve_vsock_cid(vm_id, requested_cid)
            if cid in live_cids:
                self.state.release_vsock_cid(vm_id)
                raise NetworkError(
                    f"Vsock CID {cid} is already in use by another running QEMU computer; "
                    f"run 'celesto computer delete {vm_id}' to remove this computer, then create "
                    "it "
                    "again without that explicit CID."
                )
            return cid

        existing_cid = self.state.get_vsock_cid(vm_id)
        if existing_cid is not None:
            return existing_cid

        for candidate_cid in range(VSOCK_CID_START, VSOCK_CID_END + 1):
            if candidate_cid in live_cids:
                continue
            try:
                return self.state.reserve_vsock_cid(vm_id, candidate_cid)
            except NetworkError:
                continue
        raise NetworkError("No vsock CIDs available in pool")

    @staticmethod
    def _live_qemu_vsock_cids(proc_dir: Path = Path("/proc")) -> set[int]:
        """Return QEMU vhost-vsock CIDs visible in local process arguments."""
        if platform.system() != "Linux":
            return set()

        try:
            entries = list(proc_dir.iterdir())
        except OSError:
            return set()

        live_cids: set[int] = set()
        for entry in entries:
            if not entry.name.isdigit():
                continue
            try:
                cmdline = (entry / "cmdline").read_bytes()
            except OSError:
                continue
            text = cmdline.replace(b"\0", b" ").decode(errors="replace")
            live_cids.update(int(match.group(1)) for match in _QEMU_VSOCK_CID_RE.finditer(text))
        return live_cids

    @staticmethod
    def _uses_host_tap_networking(config: VMConfig, backend: str) -> bool:
        """Whether a VM is wired to a host TAP device (vs userspace slirp).

        Firecracker always uses a host TAP. QEMU uses one only when the
        config opts in via ``qemu_network='tap'`` — the default stays slirp
        so the macOS/dev path is unchanged. libkrun never uses a host TAP.
        TAP-mode VMs get a real routable IP and fall under the shared
        nftables NAT/isolation rules (egress masquerade, cross-sandbox drop,
        IMDS block); slirp VMs rely on QEMU userspace NAT + host port
        forwards instead.

        Bridge-mode VMs also use a host TAP, but the TAP is attached to a
        user-owned bridge rather than Celesto's private NAT network.
        """
        if backend == BACKEND_FIRECRACKER:
            return True
        if backend == BACKEND_QEMU:
            return config.qemu_network == "tap" or config.network_attachment.mode == "bridge"
        return False

    @staticmethod
    def _is_bridge_attachment(config: VMConfig) -> bool:
        """Whether a VM uses bridge-mode networking."""
        return config.network_attachment.mode == "bridge"

    @staticmethod
    def _is_nat_attachment(config: VMConfig) -> bool:
        """Whether a VM uses NAT-mode networking (the default)."""
        return config.network_attachment.mode == "nat"

    def _validate_bridge_mode(
        self,
        config: VMConfig,
        backend: str,
        resolution: ChannelResolution | None = None,
    ) -> None:
        """Validate every bridge invariant before changing host networking."""
        import platform

        nat_command = f"celesto computer create --name {config.vm_id} --network nat"
        if platform.system() != "Linux":
            raise CelestoError(
                f"Bridged networking is unavailable on {platform.system()}; run '{nat_command}'.",
                {"vm_id": config.vm_id, "host_os": platform.system()},
            )
        if backend not in (BACKEND_FIRECRACKER, BACKEND_QEMU):
            raise CelestoError(
                f"Bridged networking is unavailable with backend '{backend}'; run '{nat_command}'.",
                {"vm_id": config.vm_id, "backend": backend},
            )
        if config.guest_os is GuestOS.WINDOWS:
            raise CelestoError(
                f"Bridged networking is unavailable for Windows computer '{config.vm_id}'; "
                f"run '{nat_command}'.",
                {"vm_id": config.vm_id, "guest_os": config.guest_os.value},
            )
        if not config.guest_managed_networking:
            bridge_name = config.network_attachment.bridge
            raise CelestoError(
                f"The image for computer '{config.vm_id}' cannot configure bridged networking; "
                f"run 'celesto computer create --name {config.vm_id} --os alpine --backend "
                f"{backend} --network bridge --bridge {bridge_name}'.",
                {"vm_id": config.vm_id, "backend": backend},
            )

        resolution = resolution or self._resolve_control_channel_for_config(config, backend)
        if resolution.kind != "vsock":
            bridge_name = config.network_attachment.bridge
            raise CelestoError(
                f"Bridged computer '{config.vm_id}' needs fast shell support; run "
                f"'celesto computer create --name {config.vm_id} --network bridge "
                f"--bridge {bridge_name} --comm-channel vsock', or run '{nat_command}'.",
                {"vm_id": config.vm_id, "resolved_channel": resolution.kind},
            )
        if config.workspace_mounts:
            raise CelestoError(
                f"Bridged computer '{config.vm_id}' cannot share host folders yet; run "
                f"'{nat_command}'.",
                {"vm_id": config.vm_id},
            )
        if config.port_forwards:
            raise CelestoError(
                f"Bridged computer '{config.vm_id}' cannot use launch-time port forwarding; "
                f"run '{nat_command}'.",
                {"vm_id": config.vm_id},
            )
        if (
            config.internet_settings is not None
            and not config.internet_settings.is_allow_all_domains
        ):
            raise CelestoError(
                f"Domain controls do not apply to bridged computer '{config.vm_id}'; run "
                f"'{nat_command}'.",
                {"vm_id": config.vm_id},
            )

        bridge_name = config.network_attachment.bridge
        if not bridge_name:
            raise CelestoError(
                f"Bridged computer '{config.vm_id}' has no bridge; run '{nat_command}'.",
                {"vm_id": config.vm_id},
            )
        inspection = self.network.inspect_bridge(bridge_name)
        if not inspection.ok:
            raise CelestoError(inspection.reason, {"vm_id": config.vm_id, "bridge": bridge_name})

    def _ensure_bridge_ready(
        self,
        vm_id: str,
        network: NetworkConfig,
        *,
        config: VMConfig,
        backend: str,
    ) -> None:
        """Validate persisted bridge settings and repair this sandbox's owned TAP."""
        bridge_name = network.bridge or ""
        if bridge_name != config.network_attachment.bridge:
            raise CelestoError(
                f"Computer '{vm_id}' has inconsistent bridge settings; run "
                f"'celesto computer delete {vm_id}' to remove it.",
                {"vm_id": vm_id},
            )
        self._validate_bridge_mode(config, backend)
        self.state.reserve_tap_name(
            vm_id,
            mode="bridge",
            bridge_name=bridge_name,
            requested_tap=network.tap_device,
        )
        self._repair_bridged_tap(vm_id, network.tap_device, bridge_name)

    def _repair_bridged_tap(self, vm_id: str, tap_name: str, bridge_name: str) -> None:
        """Create or reattach this sandbox's owned bridge TAP."""
        user = os.environ.get("USER", "root")
        self.network.prepare_bridged_tap(tap_name, bridge_name, vm_id, user=user)
        logger.info("Ensured bridged TAP %s on bridge %s for VM %s", tap_name, bridge_name, vm_id)

    @staticmethod
    def _local_tcp_port_is_available(host: str, port: int) -> bool:
        """Return whether a local TCP forward target can be bound."""
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                # Match QEMU's listener: completed connections in TIME_WAIT do
                # not prevent restart, but an active listener still owns its port.
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.bind((host, port))
        except (OSError, OverflowError):
            return False
        return True

    @classmethod
    def _local_ssh_port_is_available(cls, port: int) -> bool:
        """Return whether the localhost SSH forward port can be bound."""
        return cls._local_tcp_port_is_available("127.0.0.1", port)

    def _reserve_available_ssh_port(self, vm_id: str) -> int:
        """Reserve an SSH host port that is free in state and on localhost."""
        excluded_ports: set[int] = set()
        pool_size = SSH_PORT_END - SSH_PORT_START + 1

        while len(excluded_ports) < pool_size:
            port = self.state.reserve_ssh_port(
                vm_id,
                excluded_host_ports=excluded_ports,
            )
            if self._local_ssh_port_is_available(port):
                if excluded_ports:
                    logger.info(
                        "Skipped %d busy SSH ports while creating sandbox '%s'; using port %d",
                        len(excluded_ports),
                        vm_id,
                        port,
                    )
                return port

            self.state.release_ssh_port(vm_id)
            excluded_ports.add(port)

        raise NetworkError(
            f"No local SSH port is available for computer '{vm_id}'. "
            f"Free a port in {SSH_PORT_START}-{SSH_PORT_END}, then retry."
        )

    def _check_qemu_slirp_host_forward_ports(self, vm_info: VMInfo) -> None:
        """Fail before QEMU starts if any slirp host-forward port is busy."""
        if vm_info.config.qemu_network == "tap" or vm_info.network is None:
            return

        # This is an early, user-friendly guard. QEMU still owns the final bind,
        # so a process that grabs the port after this check can still win the race.
        ssh_port = vm_info.network.ssh_host_port
        if ssh_port is not None and not self._local_ssh_port_is_available(ssh_port):
            raise CelestoError(
                f"Local SSH port {ssh_port} is already in use. Free that port, or run "
                f"'celesto computer delete {vm_info.vm_id}' to remove the computer.",
                {"vm_id": vm_info.vm_id, "ssh_host_port": ssh_port},
            )

        for forward in vm_info.config.port_forwards:
            if self._local_tcp_port_is_available(forward.host_address, forward.host_port):
                continue
            raise CelestoError(
                f"Local port {forward.host_address}:{forward.host_port} is already in use. "
                f"Free that port, or run 'celesto computer delete {vm_info.vm_id}' "
                "to remove the computer.",
                {
                    "vm_id": vm_info.vm_id,
                    "host_address": forward.host_address,
                    "host_port": forward.host_port,
                    "guest_port": forward.guest_port,
                },
            )

    def create(self, config: VMConfig) -> VMInfo:
        """Create a new microVM.

        This allocates resources (IP, TAP device) and persists state,
        but does not start the VM.

        Args:
            config: VM configuration.

        Returns:
            VMInfo for the created VM.

        Raises:
            VMAlreadyExistsError: If VM ID already exists.
            NetworkError: If network setup fails.
            ValidationError: If config is invalid.
        """
        if config is None:
            raise ValueError("config cannot be None")

        backend = self._backend_for_config(config)
        effective_config = config
        if effective_config.backend != backend:
            effective_config = effective_config.model_copy(update={"backend": backend})
        if (
            effective_config.network_attachment.mode == "bridge"
            and backend == BACKEND_QEMU
            and effective_config.qemu_network != "tap"
        ):
            effective_config = effective_config.model_copy(update={"qemu_network": "tap"})

        if effective_config.workspace_mounts and backend not in {BACKEND_QEMU, BACKEND_VZ}:
            raise CelestoError(
                "Shared folders are only supported with the QEMU backend or macOS computers; "
                "re-run without '--backend' so Celesto can select a compatible runtime.",
                {"vm_id": effective_config.vm_id, "backend": backend},
            )
        if self._is_bridge_attachment(effective_config):
            resolution = self._resolve_control_channel_for_config(effective_config, backend)
            self._validate_bridge_mode(effective_config, backend, resolution)

        self._validate_network_policy(effective_config, backend)

        with self._vm_operation_guard(effective_config.vm_id, "create --name"):
            return self._create_claimed(effective_config, backend)

    def _create_claimed(self, effective_config: VMConfig, backend: str) -> VMInfo:
        """Keep creation, network setup and rollback under one lifecycle claim."""
        with self._vm_create_lock(effective_config.vm_id):
            self._ensure_vm_id_available(effective_config.vm_id)
            managed_disk_path = self._managed_disk_path_for_create(effective_config, backend)
            managed_disk_existed = (
                managed_disk_path.exists() if managed_disk_path is not None else False
            )
            managed_disk_was_saved = managed_disk_existed and (
                managed_disk_path is not None
                and self._retained_marker_path(managed_disk_path).exists()
            )
            if (
                managed_disk_existed
                and not managed_disk_was_saved
                and not self._disk_owner_gone_and_kept(managed_disk_path)
            ):
                # An unmarked disk still belongs to a computer, possibly one
                # tracked only in another SDK process's in-memory inventory.
                # Only a disk kept on purpose may be picked up again.
                raise VMAlreadyExistsError(effective_config.vm_id)
            previous_owner = self._read_disk_owner_bytes(managed_disk_path)
            firmware_state = self.data_dir / "firmware" / effective_config.vm_id
            firmware_existed = firmware_state.exists()
            macos_bundle = (
                effective_config.macos_machine.bundle_path
                if effective_config.macos_machine is not None
                else None
            )
            macos_bundle_existed = macos_bundle.exists() if macos_bundle is not None else False
            vm_record_created = False
            managed_disk_backup: list[tuple[Path, Path]] = []
            if managed_disk_existed and (
                effective_config.disk_size_mib is not None or effective_config.grow_filesystem
            ):
                assert managed_disk_path is not None
                managed_disk_backup = self._backup_existing_managed_disk(managed_disk_path)
            try:
                if effective_config.guest_os is GuestOS.MACOS:
                    self._materialize_macos_bundle(effective_config)
                else:
                    effective_config = self._materialize_rootfs(effective_config)

                logger.info(
                    "Creating VM: %s (backend=%s, disk_mode=%s)",
                    effective_config.vm_id,
                    backend,
                    effective_config.disk_mode,
                )

                # Create VM record while still holding the create lock so a
                # concurrent same-ID create cannot resize the same disk first.
                # Resize/grow after persistence so a persistence failure cannot
                # mutate a retained managed disk without a VM row.
                self.state.create_vm(effective_config)
                vm_record_created = True
                self._write_disk_owner(managed_disk_path, effective_config)
                # A row owns this disk again, so it is no longer a kept
                # leftover. Only now: a create that fails after reusing a
                # saved disk has to leave it marked as saved.
                if managed_disk_path is not None:
                    self._clear_retained_marker(managed_disk_path)
                if effective_config.guest_os is not GuestOS.MACOS:
                    effective_config = self._resize_materialized_rootfs(effective_config)
                    self._materialize_firmware(effective_config)
                self._discard_existing_managed_disk_backup(managed_disk_backup)
            except BaseException:
                # BaseException, not Exception: a Ctrl-C here lands between the
                # disk being written and the VM row existing, and a disk with no
                # row can never be found again.
                self._restore_existing_managed_disk_backup(managed_disk_backup)
                if vm_record_created:
                    with suppress(Exception):
                        self.state.delete_vm(effective_config.vm_id)
                self._cleanup_unpersisted_managed_disk(
                    managed_disk_path,
                    existed_before=managed_disk_existed,
                )
                self._restore_retained_marker(managed_disk_path, managed_disk_was_saved)
                self._restore_disk_owner(managed_disk_path, previous_owner)
                self._cleanup_unpersisted_firmware(
                    effective_config.vm_id,
                    existed_before=firmware_existed,
                )
                if macos_bundle is not None and not macos_bundle_existed and macos_bundle.is_dir():
                    shutil.rmtree(macos_bundle, ignore_errors=True)
                raise

        try:
            if backend == BACKEND_VZ:
                logger.info("VM created: %s (backend=vz)", effective_config.vm_id)
                return self.state.get_vm(effective_config.vm_id)

            channel_resolution = self._resolve_control_channel_for_config(effective_config, backend)

            if self._is_bridge_attachment(effective_config):
                self._validate_bridge_mode(effective_config, backend, channel_resolution)
                bridge_name = effective_config.network_attachment.bridge
                assert bridge_name is not None
                tap_name = self.state.reserve_tap_name(
                    effective_config.vm_id,
                    mode="bridge",
                    bridge_name=bridge_name,
                )
                network_config = NetworkConfig(
                    mode="bridge",
                    bridge=bridge_name,
                    tap_device=tap_name,
                    guest_mac=self.network.generate_bridge_mac(tap_name),
                )
                vm_info = self.state.update_vm(
                    effective_config.vm_id,
                    network=network_config,
                )
                vm_info = self._maybe_enable_vsock(effective_config, backend, vm_info)
                user = os.environ.get("USER", "root")
                self.network.prepare_bridged_tap(
                    tap_name,
                    bridge_name,
                    effective_config.vm_id,
                    user=user,
                )
                logger.info(
                    "VM created (bridge): %s (bridge=%s, TAP=%s)",
                    effective_config.vm_id,
                    bridge_name,
                    tap_name,
                )
                return vm_info

            ssh_forward_required = self._should_reserve_ssh_forward(
                effective_config,
                backend,
                resolution=channel_resolution,
            )
            ssh_host_port = (
                self._reserve_available_ssh_port(effective_config.vm_id)
                if ssh_forward_required
                else None
            )

            if not self._uses_host_tap_networking(effective_config, backend):
                mac_seed = ((ssh_host_port or SSH_PORT_START) % 65534) + 1
                guest_mac = self.network.generate_mac(mac_seed)
                guest_ip, gateway_ip, netmask = _usernet_addresses(backend, effective_config.vm_id)
                network_config = NetworkConfig(
                    guest_ip=guest_ip,
                    gateway_ip=gateway_ip,
                    netmask=netmask,
                    tap_device="usernet",
                    guest_mac=guest_mac,
                    ssh_host_port=ssh_host_port,
                )
                vm_info = self.state.update_vm(effective_config.vm_id, network=network_config)
                vm_info = self._maybe_enable_vsock(effective_config, backend, vm_info)
                if ssh_host_port is not None:
                    logger.info(
                        "VM created: %s (backend=%s, ssh localhost:%d)",
                        effective_config.vm_id,
                        backend,
                        ssh_host_port,
                    )
                else:
                    logger.info(
                        "VM created: %s (backend=%s, ssh forwarding disabled)",
                        effective_config.vm_id,
                        backend,
                    )
                return vm_info

            # --- NAT TAP mode (Firecracker or QEMU tap) ---
            # Firecracker networking: allocate an IP first, then derive
            # a unique TAP name from its pool index within 172.16.0.0/16.
            guest_ip = self.state.allocate_ip(effective_config.vm_id, "pending")
            vm_number = ip_to_pool_index(guest_ip)
            tap_name = f"tap{vm_number}"

            # Update the lease with the real TAP name
            self.state.update_ip_lease_tap(effective_config.vm_id, tap_name)

            # Create and configure TAP device
            user = os.environ.get("USER", "root")
            # Use /32 mask to avoid subnet conflicts between multiple TAPs.
            self.network.prepare_tap_device(tap_name, user=user, netmask="32")

            self.network.add_route(guest_ip, tap_name)
            self._setup_policy_network(effective_config, tap_name, guest_ip)

            if ssh_host_port is not None:
                self.network.setup_ssh_port_forward(
                    vm_id=effective_config.vm_id,
                    guest_ip=guest_ip,
                    host_port=ssh_host_port,
                )

            # Generate MAC address from pool index
            guest_mac = self.network.generate_mac(vm_number)

            # Create network config
            network_config = NetworkConfig(
                guest_ip=guest_ip,
                gateway_ip=self.network.host_ip,
                tap_device=tap_name,
                guest_mac=guest_mac,
                ssh_host_port=ssh_host_port,
            )

            # Update VM with network info
            vm_info = self.state.update_vm(effective_config.vm_id, network=network_config)

            vm_info = self._maybe_enable_vsock(effective_config, backend, vm_info)

            logger.info(
                "VM created: %s (IP: %s, TAP: %s)",
                effective_config.vm_id,
                guest_ip,
                tap_name,
            )
            return vm_info

        except BaseException as e:
            # Rollback on failure, including Ctrl-C: the VM row is about to go,
            # so its disk has to go with it.
            logger.error("Failed to create VM %s: %s", effective_config.vm_id, e)
            self._cleanup_resources(
                effective_config.vm_id,
                preserve_managed_disk=managed_disk_existed,
            )
            self._restore_retained_marker(managed_disk_path, managed_disk_was_saved)
            self._restore_disk_owner(managed_disk_path, previous_owner)
            # Delete the VM record that was created
            with suppress(Exception):
                self.state.delete_vm(effective_config.vm_id)
            raise

    def start(
        self,
        vm_id: str,
        boot_timeout: float = 30.0,
    ) -> VMInfo:
        """Start a microVM.

        Args:
            vm_id: The VM identifier.
            boot_timeout: Maximum seconds to wait for boot.

        Returns:
            Updated VMInfo.

        Raises:
            VMNotFoundError: If VM doesn't exist.
            CelestoError: If VM is not in CREATED or STOPPED state.
            TimeoutError: If boot times out.
        """
        if not vm_id:
            raise ValueError("vm_id cannot be empty")

        with self._vm_operation_guard(vm_id, "start"):
            return self._start_claimed(vm_id, boot_timeout)

    def _start_claimed(self, vm_id: str, boot_timeout: float) -> VMInfo:
        """Start after claiming the VM, including its state check and rollback."""
        logger.info("Starting VM: %s", vm_id)

        # Get current state
        vm_info = self.state.get_vm(vm_id)
        self._check_pending_launch(vm_id)

        if vm_info.status not in (VMState.CREATED, VMState.STOPPED):
            raise CelestoError(
                f"Cannot start computer in state '{vm_info.status.value}'",
                {"vm_id": vm_id, "current_status": vm_info.status.value},
            )

        if vm_info.network is None and vm_info.config.guest_os is not GuestOS.MACOS:
            raise CelestoError(
                "Computer has no network configuration",
                {"vm_id": vm_id},
            )

        self._check_workspace_mounts(vm_info)

        backend = self._backend_for_vm(vm_info)
        if backend == BACKEND_QEMU and vm_id in self._qemu_console_relays:
            # This is preflight, not a failed launch: preserve the stopped state.
            self._close_runtime_log(vm_id, backend, vm_info.control_socket_path)
        self._prepare_execution_policy(vm_info, backend)

        if backend == BACKEND_VZ:
            self._enforce_macos_concurrency_limit(vm_id)

        # Bridge mode: revalidate every dependency and repair the owned TAP.
        if vm_info.network is not None and vm_info.network.mode == "bridge":
            self._ensure_bridge_ready(
                vm_id,
                vm_info.network,
                config=vm_info.config,
                backend=backend,
            )

        if backend == BACKEND_QEMU:
            self._check_qemu_slirp_host_forward_ports(vm_info)
        log_path = self.data_dir / f"{vm_id}.log"
        adapter = self._runtime_adapter_for_backend(backend)
        try:
            vm_info = self._prepare_public_egress(vm_info)
            launch = adapter.start(vm_info, log_path=log_path, boot_timeout=boot_timeout)
            if vm_id in self._public_egress:
                self._unrecorded_public_launches[vm_id] = vm_info.model_copy(
                    update={
                        "status": launch.status,
                        "pid": launch.pid,
                        "control_socket_path": launch.control_socket_path,
                        "display": launch.display,
                    }
                )
            vm_info = self.state.update_vm(
                vm_id,
                status=launch.status,
                pid=launch.pid,
                control_socket_path=launch.control_socket_path,
                display=launch.display,
            )
            self._clear_pending_launch(vm_id)
            logger.info(
                "VM started: %s (backend=%s, PID: %d)",
                vm_id,
                backend,
                launch.pid,
            )
            return vm_info
        except BaseException as e:
            logger.error("Failed to start VM %s: %s", vm_id, e)
            pending = self._unrecorded_public_launches.get(vm_id)
            try:
                if pending is not None:
                    adapter.stop(pending, timeout=10.0)
                    self._unrecorded_public_launches[vm_id] = pending.model_copy(
                        update={"status": VMState.ERROR, "pid": None, "control_socket_path": None}
                    )
                self._stop_public_egress(vm_id)
                self.state.update_vm(
                    vm_id,
                    status=VMState.ERROR,
                    clear_pid=True,
                    clear_socket_path=True,
                    clear_display=True,
                )
                self._close_runtime_log(vm_id, backend, vm_info.control_socket_path)
                self._clear_pending_launch(vm_id)
            except BaseException as cleanup_error:
                _note_cleanup_failure(e, cleanup_error)
            raise

    def stop(self, vm_id: str, timeout: float = 10.0) -> VMInfo:
        """Stop a running microVM.

        Args:
            vm_id: The VM identifier.
            timeout: Seconds to wait for graceful shutdown before killing.

        Returns:
            Updated VMInfo.

        Raises:
            VMNotFoundError: If VM doesn't exist.
        """
        if not vm_id:
            raise ValueError("vm_id cannot be empty")

        with self._vm_operation_guard(vm_id, "stop"):
            return self._stop_claimed(vm_id, timeout)

    def _stop_claimed(self, vm_id: str, timeout: float) -> VMInfo:
        logger.info("Stopping VM: %s", vm_id)

        # A launched process may be newer than its inventory row if persistence
        # and the first rollback both failed. Preserve its proxy until it stops.
        pending = self._unrecorded_public_launches.get(vm_id)
        vm_info = pending or self.state.get_vm(vm_id)

        needs_stop = self._runtime_needs_stop(vm_info)
        if not needs_stop and pending is None:
            if vm_info.status == VMState.STOPPED or (
                vm_info.status == VMState.ERROR and vm_id in self._qemu_console_relays
            ):
                self._close_runtime_log(
                    vm_id, self._backend_for_vm(vm_info), vm_info.control_socket_path
                )
            logger.warning("VM %s is not running (status: %s)", vm_id, vm_info.status)
            return vm_info

        backend = self._backend_for_vm(vm_info)
        stopped_status = VMState.ERROR if vm_info.status == VMState.ERROR else VMState.STOPPED
        if needs_stop or (
            backend == BACKEND_QEMU
            and pending is not None
            and pending.control_socket_path is not None
        ):
            self._runtime_adapter_for_backend(backend).stop(vm_info, timeout=timeout)
        if pending is not None:
            # Keep start blocked until inventory records the recovery state;
            # a persistence retry must not signal an already exited process.
            self._unrecorded_public_launches[vm_id] = vm_info.model_copy(
                update={"status": stopped_status, "pid": None, "control_socket_path": None}
            )
        self._stop_public_egress(vm_id)
        control_socket_path = vm_info.control_socket_path
        try:
            vm_info = self.state.update_vm(
                vm_id,
                status=stopped_status,
                clear_pid=True,
                clear_socket_path=True,
                clear_display=True,
            )
        except Exception as persistence_error:
            try:
                self._close_runtime_log(vm_id, backend, control_socket_path)
            except Exception as cleanup_error:
                _note_cleanup_failure(persistence_error, cleanup_error)
            raise
        self._close_runtime_log(vm_id, backend, control_socket_path)
        self._clear_pending_launch(vm_id)
        logger.info("VM stopped: %s (backend=%s)", vm_id, backend)
        return vm_info

    def pause(self, vm_id: str) -> VMInfo:
        """Pause a running VM."""
        if not vm_id:
            raise ValueError("vm_id cannot be empty")

        with self._vm_operation_guard(vm_id, "pause"):
            return self._pause_claimed(vm_id)

    def _pause_claimed(self, vm_id: str) -> VMInfo:
        vm_info = self.state.get_vm(vm_id)

        if vm_info.status != VMState.RUNNING:
            self._raise_crashed_or_state_error(vm_info, action="pause")

        try:
            self._runtime_adapter_for_vm(vm_info).pause(vm_info)
        except Exception:
            self._raise_if_crashed(vm_info)
            raise
        return self.state.update_vm(vm_id, status=VMState.PAUSED)

    def resume(self, vm_id: str) -> VMInfo:
        """Resume a paused VM."""
        if not vm_id:
            raise ValueError("vm_id cannot be empty")

        with self._vm_operation_guard(vm_id, "resume"):
            return self._resume_claimed(vm_id)

    def _resume_claimed(self, vm_id: str) -> VMInfo:
        vm_info = self.state.get_vm(vm_id)

        if vm_info.status != VMState.PAUSED:
            self._raise_crashed_or_state_error(vm_info, action="resume")

        self._prepare_execution_policy(vm_info, self._backend_for_vm(vm_info))
        try:
            self._runtime_adapter_for_vm(vm_info).resume(vm_info)
        except Exception:
            self._raise_if_crashed(vm_info)
            raise
        return self.state.update_vm(vm_id, status=VMState.RUNNING)

    def get_qemu_dirty_bitmap(
        self,
        vm_id: str,
        bitmap_name: str,
    ) -> QemuDirtyBitmapStatus | None:
        """Inspect one named persistent bitmap on a running QEMU root disk."""
        vm_info, adapter = self._qemu_bitmap_operation(vm_id, bitmap_name)
        return adapter.get_dirty_bitmap(vm_info, bitmap_name)

    def remove_qemu_dirty_bitmap(self, vm_id: str, bitmap_name: str) -> bool:
        """Remove one named persistent bitmap from a running QEMU root disk."""
        vm_info, adapter = self._qemu_bitmap_operation(vm_id, bitmap_name)
        return adapter.remove_dirty_bitmap(vm_info, bitmap_name)

    def _qemu_bitmap_operation(
        self,
        vm_id: str,
        bitmap_name: str,
    ) -> tuple[VMInfo, QemuRuntimeAdapter]:
        if not vm_id:
            raise ValueError("vm_id cannot be empty")
        if not bitmap_name:
            raise ValueError("bitmap_name cannot be empty")
        vm_info = self.state.get_vm(vm_id)
        if vm_info.status != VMState.RUNNING:
            self._raise_crashed_or_state_error(vm_info, action="manage a dirty bitmap for")
        adapter = self._runtime_adapter_for_vm(vm_info)
        if not isinstance(adapter, QemuRuntimeAdapter):
            backend = self._backend_for_vm(vm_info)
            raise CelestoError(
                f"Dirty bitmaps require a QEMU computer; '{vm_id}' uses {backend}",
                {"vm_id": vm_id, "backend": backend},
            )
        managed_disk = self._managed_disk_for_vm(vm_info)
        if managed_disk is None or managed_disk.suffix != ".qcow2":
            raise CelestoError(
                f"Dirty bitmaps require a managed qcow2 root disk for computer '{vm_id}'",
                {
                    "vm_id": vm_id,
                    "disk_path": str(managed_disk) if managed_disk else None,
                },
            )
        return vm_info, adapter

    def _raise_crashed_or_state_error(self, vm_info: VMInfo, *, action: str) -> None:
        """Raise the state error, replacing it with a 'crashed' message if stale.

        A VM whose DB row says RUNNING/PAUSED but whose process is gone shows
        up here as a state-guard failure (e.g. resume rejecting a "running"
        VM). Translate that into an actionable crash message instead of the
        misleading "Cannot resume VM in state 'running'".
        """
        refreshed = self.refresh_status(vm_info)
        if refreshed.status == VMState.ERROR and vm_info.status in (
            VMState.RUNNING,
            VMState.PAUSED,
        ):
            raise CelestoError(
                _crashed_message(vm_info.vm_id),
                {"vm_id": vm_info.vm_id, "current_status": refreshed.status.value},
            )
        # State-appropriate recovery: STOPPED/CREATED → start, ERROR → delete.
        # PAUSED/RUNNING (already in a compatible state) needs no recovery —
        # the status string itself is the explanation.
        recovery = ""
        if vm_info.status == VMState.ERROR:
            recovery = f"; run 'celesto computer delete {vm_info.vm_id}' to clear it"
        elif vm_info.status in (VMState.STOPPED, VMState.CREATED):
            recovery = f"; run 'celesto computer start {vm_info.vm_id}' to start it"
        raise CelestoError(
            f"Cannot {action} computer in state '{vm_info.status.value}'{recovery}.",
            {"vm_id": vm_info.vm_id, "current_status": vm_info.status.value},
        )

    def _raise_if_crashed(self, vm_info: VMInfo) -> None:
        """Re-raise as a crash error if the VM's process is gone, otherwise no-op."""
        refreshed = self.refresh_status(vm_info)
        if refreshed.status == VMState.ERROR:
            raise CelestoError(
                _crashed_message(vm_info.vm_id),
                {"vm_id": vm_info.vm_id, "current_status": refreshed.status.value},
            ) from None

    def create_snapshot(
        self,
        vm_id: str,
        snapshot_id: str | None = None,
        *,
        snapshot_type: SnapshotType = SnapshotType.FULL,
        resume_source: bool = False,
        capture_policy: SnapshotCapturePolicy = SnapshotCapturePolicy.ALLOW_PAUSE,
        timeout_seconds: float = 600.0,
        max_bytes_per_second: int | None = None,
        qemu_dirty_bitmap_backup: QemuDirtyBitmapBackup | None = None,
    ) -> SnapshotInfo:
        """Create a snapshot for a paused or running VM.

        ``snapshot_type`` controls how the disk is stored. ``FULL`` (the
        default) writes a self-contained copy that always restores on its own.
        ``DIFF`` stores only what changed since the shared base image, which is
        much smaller but depends on that base image still being present.
        ``DISK`` is self-contained like ``FULL`` but stores only the disk (no
        guest RAM), so it is much faster and lighter; restoring it boots the
        guest fresh from the disk instead of resuming the running state.

        ``capture_policy=LIVE_ONLY`` fails instead of pausing a running guest.
        It requires a running QEMU VM, ``snapshot_type=DISK``, and
        ``resume_source=True``. ``timeout_seconds`` must be positive and bounds
        live disk capture; ``max_bytes_per_second`` may optionally apply a
        positive bandwidth limit. ``qemu_dirty_bitmap_backup`` starts a new
        persistent QEMU bitmap chain or captures its next incremental disk
        artifact; it requires a live-only running QEMU ``DISK`` snapshot.
        """
        if not vm_id:
            raise ValueError("vm_id cannot be empty")
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be a finite number greater than zero")
        if max_bytes_per_second is not None and max_bytes_per_second <= 0:
            raise ValueError("max_bytes_per_second must be greater than zero when set")

        snapshot_id = snapshot_id or f"snap-{vm_id}-{int(time.time())}"
        snapshot_root = self._snapshot_root_for_id(snapshot_id)
        retry = (
            f"celesto computer snapshot create {vm_id} --snapshot-id {snapshot_id} "
            f"--snapshot-type {SnapshotType(snapshot_type).value}"
        )
        if resume_source:
            retry += " --resume-source"
        if capture_policy == SnapshotCapturePolicy.LIVE_ONLY:
            retry += " --live-only"
        with (
            self._vm_operation_guard(
                vm_id,
                "snapshot create",
                live_snapshot=capture_policy == SnapshotCapturePolicy.LIVE_ONLY,
                recovery_command=retry,
            ),
            self._snapshot_operation_locks(vm_id, snapshot_id),
        ):
            return self._create_snapshot_locked(
                vm_id=vm_id,
                snapshot_id=snapshot_id,
                snapshot_root=snapshot_root,
                snapshot_type=snapshot_type,
                resume_source=resume_source,
                capture_policy=capture_policy,
                timeout_seconds=timeout_seconds,
                max_bytes_per_second=max_bytes_per_second,
                qemu_dirty_bitmap_backup=qemu_dirty_bitmap_backup,
            )

    def _create_snapshot_locked(
        self,
        *,
        vm_id: str,
        snapshot_id: str,
        snapshot_root: Path,
        snapshot_type: SnapshotType,
        resume_source: bool,
        capture_policy: SnapshotCapturePolicy,
        timeout_seconds: float,
        max_bytes_per_second: int | None,
        qemu_dirty_bitmap_backup: QemuDirtyBitmapBackup | None,
    ) -> SnapshotInfo:
        """Create one snapshot while its VM and snapshot-ID locks are held."""

        vm_info = self.state.get_vm(vm_id)
        self._ensure_snapshot_supported(vm_info)
        if vm_info.status not in (VMState.RUNNING, VMState.PAUSED):
            raise CelestoError(
                f"Cannot snapshot computer in state '{vm_info.status.value}'",
                {"vm_id": vm_id, "current_status": vm_info.status.value},
            )

        original_status = vm_info.status
        backend = self._backend_for_vm(vm_info)
        disk_command = (
            f"celesto computer snapshot create {vm_id} --snapshot-id {snapshot_id} "
            "--snapshot-type disk --resume-source"
        )
        live_command = f"{disk_command} --live-only"
        if capture_policy == SnapshotCapturePolicy.LIVE_ONLY:
            if original_status != VMState.RUNNING:
                raise CelestoError(
                    f"Computer '{vm_id}' must be running for a live snapshot; run "
                    f"'celesto computer start {vm_id}'.",
                    {"vm_id": vm_id, "current_status": original_status.value},
                )
            if backend != BACKEND_QEMU:
                raise CelestoError(
                    f"Computer '{vm_id}' cannot stay available during this snapshot; run "
                    f"'celesto computer snapshot create {vm_id} --snapshot-id {snapshot_id} "
                    "--snapshot-type disk --resume-source' to allow a brief pause.",
                    {
                        "vm_id": vm_id,
                        "backend": backend,
                        "snapshot_type": snapshot_type.value,
                    },
                )
            if snapshot_type != SnapshotType.DISK:
                raise CelestoError(
                    f"Live snapshots of computer '{vm_id}' save disk state only; run "
                    f"'{live_command}'.",
                    {
                        "vm_id": vm_id,
                        "backend": backend,
                        "snapshot_type": snapshot_type.value,
                    },
                )
            if not resume_source:
                raise CelestoError(
                    f"A live snapshot keeps computer '{vm_id}' running; run '{live_command}'.",
                    {"vm_id": vm_id},
                )
        if qemu_dirty_bitmap_backup is not None:
            if backend != BACKEND_QEMU:
                raise CelestoError(
                    f"Computer '{vm_id}' does not use QEMU; run '{disk_command}' "
                    "to create a regular disk snapshot.",
                    {
                        "vm_id": vm_id,
                        "backend": backend,
                        "recovery_command": disk_command,
                    },
                )
            if (
                original_status != VMState.RUNNING
                or snapshot_type != SnapshotType.DISK
                or capture_policy != SnapshotCapturePolicy.LIVE_ONLY
            ):
                if original_status != VMState.RUNNING:
                    start_command = f"celesto computer start {vm_id}"
                    fact = (
                        f"Computer '{vm_id}' must be running for this disk capture; run "
                        f"'{start_command}', then '{live_command}'."
                    )
                    recovery_command = start_command
                else:
                    fact = (
                        f"This disk capture for computer '{vm_id}' must stay live; run "
                        f"'{live_command}'."
                    )
                    recovery_command = live_command
                raise CelestoError(
                    fact,
                    {
                        "vm_id": vm_id,
                        "current_status": original_status.value,
                        "snapshot_type": snapshot_type.value,
                        "capture_policy": capture_policy.value,
                        "recovery_command": recovery_command,
                    },
                )
            if not resume_source:
                raise CelestoError(
                    f"This disk capture must leave computer '{vm_id}' running; run "
                    f"'{live_command}'.",
                    {"vm_id": vm_id, "recovery_command": live_command},
                )
            if not qemu_dirty_bitmap_backup.bitmap_name:
                raise ValueError("bitmap_name cannot be empty")

        managed_disk_path = self._managed_disk_for_vm(vm_info)
        if managed_disk_path is None:
            raise CelestoError("Snapshotting requires a managed isolated disk", {"vm_id": vm_id})
        if qemu_dirty_bitmap_backup is not None and managed_disk_path.suffix != ".qcow2":
            raise CelestoError(
                f"Computer '{vm_id}' does not use a compatible disk file; run "
                f"'{disk_command}' to create a regular disk snapshot.",
                {
                    "vm_id": vm_id,
                    "disk_path": str(managed_disk_path),
                    "recovery_command": disk_command,
                },
            )

        adapter = self._runtime_adapter_for_backend(backend)
        if isinstance(adapter, QemuRuntimeAdapter):
            persisted_snapshots = self.state.list_snapshots(vm_id=vm_id)
            if not persisted_snapshots:
                # A fresh in-memory manager may know snapshots only through
                # artifact manifests left by an earlier process.
                persisted_snapshots = self.list_snapshots(vm_id=vm_id)
            adapter.reconcile_live_backups(
                vm_info,
                snapshot_dir=self.snapshot_dir,
                locked_snapshot_id=snapshot_id,
                persisted_snapshot_ids={snapshot.snapshot_id for snapshot in persisted_snapshots},
                timeout_seconds=timeout_seconds,
            )

        with suppress(SnapshotNotFoundError):
            self.state.get_snapshot(snapshot_id)
            raise SnapshotAlreadyExistsError(snapshot_id)

        if snapshot_root.exists():
            manifest_path = snapshot_root / "live-backup.json"
            if manifest_path.exists():
                try:
                    manifest = json.loads(manifest_path.read_text())
                except (OSError, json.JSONDecodeError):
                    manifest = {}
                manifest_vm_id = manifest.get("vm_id")
                if manifest_vm_id not in (None, vm_id):
                    raise SnapshotAlreadyExistsError(snapshot_id)
                raise CelestoError(
                    f"A previous live snapshot of computer '{vm_id}' is still cleaning up; "
                    f"retry with '{live_command}'.",
                    {
                        "vm_id": vm_id,
                        "snapshot_id": snapshot_id,
                        "cleanup_pending": True,
                    },
                )
            shutil.rmtree(snapshot_root)

        if (
            original_status == VMState.RUNNING
            and capture_policy == SnapshotCapturePolicy.ALLOW_PAUSE
            and self._policy_destinations(vm_info.config) is None
            and self._is_nat_attachment(vm_info.config)
            and self._uses_host_tap_networking(vm_info.config, backend)
        ):
            # Both successful capture and rollback can resume the source.
            self._prepare_execution_policy(vm_info, backend)

        snapshot_persisted = False

        try:
            snapshot_root.mkdir(mode=0o700, parents=True, exist_ok=False)
            self._warn_low_disk_space_for_snapshot(vm_info, snapshot_type)
            result = adapter.create_snapshot(
                SnapshotCreateRequest(
                    vm_info=vm_info,
                    snapshot_id=snapshot_id,
                    snapshot_root=snapshot_root,
                    managed_disk_path=managed_disk_path,
                    resume_source=resume_source,
                    original_status=original_status,
                    snapshot_type=snapshot_type,
                    capture_policy=capture_policy,
                    timeout_seconds=timeout_seconds,
                    max_bytes_per_second=max_bytes_per_second,
                    qemu_dirty_bitmap_backup=qemu_dirty_bitmap_backup,
                )
            )
            if snapshot_type != SnapshotType.DISK:
                save_snapshot_host_key(self.data_dir, vm_id, snapshot_root)

            assert vm_info.network is not None  # _ensure_snapshot_supported checks this.
            snapshot_info = SnapshotInfo(
                snapshot_id=snapshot_id,
                vm_id=vm_info.vm_id,
                # macOS cannot reach this point: it has no managed rootfs disk.
                backend=cast(Literal["firecracker", "qemu", "libkrun"], backend),
                artifacts=result.artifacts,
                vm_config=vm_info.config,
                network_config=vm_info.network,
                created_at=result.captured_at,
                snapshot_type=snapshot_type,
                artifact_kind=result.artifact_kind,
                virtual_size_bytes=result.virtual_size_bytes,
                changed_bytes=result.changed_bytes,
                bitmap_granularity_bytes=result.bitmap_granularity_bytes,
                bitmap_name=result.bitmap_name,
            )
            self.state.create_snapshot(snapshot_info)
            self._write_snapshot_manifest(snapshot_info)
            snapshot_persisted = True
            if result.operation_manifest_path is not None:
                with suppress(OSError):
                    result.operation_manifest_path.unlink()
            source_status = result.source_status
            if (
                source_status == VMState.PAUSED
                and original_status == VMState.RUNNING
                and resume_source
            ):
                try:
                    adapter.resume(vm_info)
                except Exception:
                    logger.exception(
                        "Snapshot %s was created, but sandbox %s could not be resumed; "
                        "leaving it paused",
                        snapshot_id,
                        vm_id,
                    )
                else:
                    source_status = VMState.RUNNING
            self.state.update_vm(vm_id, status=source_status)
            return snapshot_info
        except Exception as original_error:
            snapshot_dir_removed = False
            rollback_error: Exception | None = None
            cleanup_pending = bool(
                getattr(original_error, "details", {}).get("cleanup_pending", False)
            )
            if not cleanup_pending:
                try:
                    shutil.rmtree(snapshot_root)
                    snapshot_dir_removed = True
                except FileNotFoundError:
                    snapshot_dir_removed = True
                except Exception as cleanup_error:
                    logger.warning(
                        "Failed to remove snapshot directory during rollback for %s: %s",
                        snapshot_id,
                        cleanup_error,
                    )
                    rollback_error = cleanup_error
            if snapshot_persisted and snapshot_dir_removed:
                with suppress(Exception):
                    self.state.delete_snapshot(snapshot_id)
            if (
                original_status == VMState.RUNNING
                and capture_policy == SnapshotCapturePolicy.ALLOW_PAUSE
            ):
                with suppress(Exception):
                    adapter.resume(vm_info)
                    self.state.update_vm(vm_id, status=VMState.RUNNING)
            if rollback_error is not None:
                raise rollback_error from original_error
            raise

    def restore_snapshot(
        self,
        snapshot_id: str,
        *,
        resume_vm: bool = False,
        force: bool = False,
    ) -> VMInfo:
        """Restore a snapshot back into its original VM identity."""
        self._snapshot_root_for_id(snapshot_id)
        snapshot = self.get_snapshot(snapshot_id)
        with (
            self._vm_operation_guard(snapshot.vm_id, "snapshot restore", target=snapshot_id),
            self._snapshot_operation_locks(snapshot.vm_id, snapshot_id),
        ):
            current = self.get_snapshot(snapshot_id)
            if current.vm_id != snapshot.vm_id:
                raise CelestoError(
                    f"Snapshot '{snapshot_id}' changed; retry "
                    f"'celesto computer snapshot restore {snapshot_id}'."
                )
            return self._restore_snapshot_claimed(current, resume_vm=resume_vm, force=force)

    def _restore_snapshot_claimed(
        self, snapshot: SnapshotInfo, *, resume_vm: bool, force: bool
    ) -> VMInfo:
        snapshot_id = snapshot.snapshot_id
        if (
            snapshot.vm_config.internet_settings is not None
            and snapshot.vm_config.internet_settings.mode == "public"
        ):
            raise CelestoError(
                "Public browsing cannot restore an old connection; create a new computer instead."
            )
        if snapshot.restored and not force:
            raise CelestoError("Snapshot already restored", {"snapshot_id": snapshot_id})

        restore_vm_id = snapshot.vm_id
        existing_vm: VMInfo | None = None
        with suppress(VMNotFoundError):
            existing_vm = self.state.get_vm(restore_vm_id)

        if snapshot.restored and snapshot.restored_vm_id:
            with suppress(VMNotFoundError):
                restored_vm = self.state.get_vm(snapshot.restored_vm_id)
                if restored_vm.status in (VMState.RUNNING, VMState.PAUSED):
                    raise CelestoError(
                        "Snapshot is already backing an active restored computer",
                        {
                            "snapshot_id": snapshot_id,
                            "restored_vm_id": snapshot.restored_vm_id,
                        },
                    )

        if existing_vm is not None and existing_vm.config != snapshot.vm_config:
            raise CelestoError(
                "Snapshot restore requires the original computer identity and config",
                {"snapshot_id": snapshot_id, "vm_id": restore_vm_id},
            )

        if (
            snapshot.vm_config.kernel_path is not None
            and not snapshot.vm_config.kernel_path.exists()
        ):
            raise CelestoError(
                "Snapshot restore requires the original kernel path to exist",
                {
                    "snapshot_id": snapshot_id,
                    "kernel_path": str(snapshot.vm_config.kernel_path),
                },
            )
        required_artifacts: list[tuple[Path | None, str]] = [
            (snapshot.artifacts.disk_path, "disk_path"),
            (snapshot.artifacts.state_path, "snapshot_path"),
            (snapshot.artifacts.memory_path, "mem_file_path"),
        ]
        for required_path, label in required_artifacts:
            if snapshot.snapshot_type == SnapshotType.DISK and label != "disk_path":
                continue
            if required_path is None:
                if snapshot.backend == BACKEND_QEMU and label != "disk_path":
                    continue
                raise CelestoError(
                    f"Snapshot restore requires {label} to exist",
                    {"snapshot_id": snapshot_id, label: None},
                )
            if not required_path.exists():
                raise CelestoError(
                    f"Snapshot restore requires {label} to exist",
                    {"snapshot_id": snapshot_id, label: str(required_path)},
                )

        if restore_vm_id in self._unrecorded_public_launches or (
            existing_vm is not None and self._runtime_needs_stop(existing_vm)
        ):
            self._stop_claimed(restore_vm_id, 10.0)
            existing_vm = self.state.get_vm(restore_vm_id)

        if restore_vm_id in self._qemu_console_relays:
            self._close_runtime_log(restore_vm_id, BACKEND_QEMU)

        managed_disk_path = self._instance_disk_path(
            restore_vm_id,
            snapshot.backend,
            snapshot.vm_config.effective_rootfs_format,
        )
        persisted_vm_config = snapshot.vm_config.model_copy(
            update={
                "rootfs_path": managed_disk_path,
                "rootfs_format": snapshot.vm_config.effective_rootfs_format,
                "backend": snapshot.backend,
            }
        )
        restore_disk_path = managed_disk_path
        if snapshot.backend == BACKEND_QEMU:
            restore_disk_path = self._restore_staging_disk_path(managed_disk_path)
        restore_vm_config = persisted_vm_config
        if restore_disk_path != managed_disk_path:
            restore_vm_config = persisted_vm_config.model_copy(
                update={"rootfs_path": restore_disk_path}
            )
        effective_snapshot = snapshot.model_copy(update={"vm_config": restore_vm_config})
        self._validate_network_policy(effective_snapshot.vm_config, effective_snapshot.backend)
        adapter = self._runtime_adapter_for_snapshot(effective_snapshot)
        if effective_snapshot.network_config.mode == "bridge":
            configured_bridge = effective_snapshot.vm_config.network_attachment.bridge
            restored_bridge = effective_snapshot.network_config.bridge
            if configured_bridge != restored_bridge:
                raise CelestoError(
                    f"Snapshot '{snapshot_id}' has inconsistent bridge settings; delete the "
                    f"snapshot with 'celesto computer snapshot delete {snapshot_id}'.",
                    {"snapshot_id": snapshot_id, "vm_id": restore_vm_id},
                )
            resolution = self._resolve_control_channel_for_config(
                effective_snapshot.vm_config,
                effective_snapshot.backend,
            )
            self._validate_bridge_mode(
                effective_snapshot.vm_config,
                effective_snapshot.backend,
                resolution,
            )
        created_vm_record = False
        existing_disk_backup_path: Path | None = None
        existing_disk_sidecars: list[Path] = []
        created_managed_placeholder = False
        launch = None
        previous_owner = self._read_disk_owner_bytes(managed_disk_path)

        try:
            managed_disk_path.parent.mkdir(parents=True, exist_ok=True)
            if restore_disk_path != managed_disk_path:
                restore_disk_path.parent.mkdir(parents=True, exist_ok=True)
                if restore_disk_path.exists():
                    restore_disk_path.unlink()
            if managed_disk_path.exists():
                existing_disk_sidecars = self._managed_disk_backing_sidecars(managed_disk_path)
                existing_disk_backup_path = self._restore_backup_disk_path(managed_disk_path)
                os.replace(managed_disk_path, existing_disk_backup_path)
            else:
                created_managed_placeholder = True
            managed_disk_path.touch(exist_ok=True)

            if existing_vm is None:
                self.state.create_vm(persisted_vm_config)
                created_vm_record = True
            # This computer owns the disk now; a stale record from an exited
            # script would let another create adopt it once it is stopped.
            self._write_disk_owner(managed_disk_path, persisted_vm_config)
            bridge_restore = effective_snapshot.network_config.mode == "bridge"
            tap_restore = self._uses_host_tap_networking(
                persisted_vm_config, effective_snapshot.backend
            )
            if bridge_restore:
                bridge_name = effective_snapshot.network_config.bridge
                assert bridge_name is not None
                self.state.reserve_tap_name(
                    restore_vm_id,
                    mode="bridge",
                    bridge_name=bridge_name,
                    requested_tap=effective_snapshot.network_config.tap_device,
                )
            elif tap_restore:
                self.state.allocate_ip(
                    restore_vm_id,
                    effective_snapshot.network_config.tap_device,
                    requested_ip=effective_snapshot.network_config.guest_ip,
                )
            if effective_snapshot.network_config.ssh_host_port is not None:
                self.state.reserve_ssh_port(
                    restore_vm_id,
                    host_port=effective_snapshot.network_config.ssh_host_port,
                )
            if effective_snapshot.backend == BACKEND_QEMU and persisted_vm_config.vsock is not None:
                try:
                    self._reserve_vsock_cid_for_backend(
                        restore_vm_id,
                        effective_snapshot.backend,
                        persisted_vm_config.vsock.guest_cid,
                    )
                except NetworkError as exc:
                    raise NetworkError(
                        f"Vsock CID {persisted_vm_config.vsock.guest_cid} is already in use; "
                        f"run 'celesto computer delete {restore_vm_id}' "
                        "to remove this restore attempt."
                    ) from exc
            self.state.update_vm(restore_vm_id, network=effective_snapshot.network_config)
            if tap_restore:
                self._ensure_tap_network_for_restore(
                    restore_vm_id,
                    effective_snapshot.network_config,
                    vm_config=effective_snapshot.vm_config,
                )
            log_path = self.data_dir / f"{restore_vm_id}.log"
            launch = adapter.restore_snapshot(
                SnapshotRestoreRequest(
                    snapshot=effective_snapshot,
                    managed_disk_path=restore_disk_path,
                    log_path=log_path,
                    resume_vm=resume_vm,
                    boot_timeout=30.0,
                    ssh_host_key=(
                        snapshot_host_key(self._snapshot_root_for_id(snapshot_id))
                        if snapshot.snapshot_type != SnapshotType.DISK
                        else None
                    ),
                )
            )
            if restore_disk_path != managed_disk_path:
                os.replace(restore_disk_path, managed_disk_path)
            vm_info = self.state.update_vm(
                restore_vm_id,
                status=launch.status,
                pid=launch.pid,
                control_socket_path=launch.control_socket_path,
            )
            if launch.vsock_uds_path is not None:
                vm_info = vm_info.model_copy(update={"vsock_uds_path": launch.vsock_uds_path})
            restored_snapshot = self.state.mark_snapshot_restored(snapshot_id, restore_vm_id)
            self._write_snapshot_manifest(restored_snapshot)
            if existing_disk_backup_path is not None and existing_disk_backup_path.exists():
                with suppress(Exception):
                    existing_disk_backup_path.unlink()
            for sidecar in existing_disk_sidecars:
                with suppress(Exception):
                    sidecar.unlink()
            self._clear_pending_launch(restore_vm_id)
            return vm_info
        except BaseException as restore_error:
            recovery_complete = True
            if launch is not None and restore_vm_id not in self._unrecorded_public_launches:
                self._unrecorded_public_launches[restore_vm_id] = VMInfo(
                    vm_id=restore_vm_id,
                    status=launch.status,
                    config=persisted_vm_config,
                    network=effective_snapshot.network_config,
                    pid=launch.pid,
                    control_socket_path=launch.control_socket_path,
                    vsock_uds_path=launch.vsock_uds_path,
                )
            pending = self._unrecorded_public_launches.get(restore_vm_id)
            if pending is not None:
                stop_failed = False
                try:
                    adapter.stop(pending, timeout=5.0)
                except BaseException as stop_error:
                    stop_failed = True
                    _note_cleanup_failure(restore_error, stop_error)
                    pending = self._unrecorded_public_launches.get(restore_vm_id, pending)
                    pending = pending.model_copy(update={"status": VMState.ERROR})
                    self._unrecorded_public_launches[restore_vm_id] = pending
                    try:
                        self.state.update_vm(
                            restore_vm_id,
                            status=pending.status,
                            pid=pending.pid,
                            clear_pid=pending.pid is None,
                            control_socket_path=pending.control_socket_path,
                        )
                    except BaseException as persistence_error:
                        _note_cleanup_failure(restore_error, persistence_error)
                if stop_failed:
                    raise
                self._unrecorded_public_launches[restore_vm_id] = pending.model_copy(
                    update={"status": VMState.ERROR, "pid": None, "control_socket_path": None}
                )
            if created_vm_record:
                cleanup_failed = False
                try:
                    self._cleanup_resources(restore_vm_id)
                except Exception as cleanup_error:
                    cleanup_failed = True
                    _note_cleanup_failure(restore_error, cleanup_error)
                    with suppress(Exception):
                        self.state.update_vm(
                            restore_vm_id,
                            status=VMState.ERROR,
                            clear_pid=True,
                            clear_socket_path=True,
                        )
                if cleanup_failed:
                    raise
                try:
                    self.state.delete_vm(restore_vm_id)
                except BaseException as persistence_error:
                    recovery_complete = False
                    _note_cleanup_failure(restore_error, persistence_error)
            elif existing_vm is not None:
                try:
                    self.state.update_vm(
                        restore_vm_id,
                        status=VMState.ERROR,
                        clear_pid=True,
                        clear_socket_path=True,
                    )
                except BaseException as persistence_error:
                    recovery_complete = False
                    _note_cleanup_failure(restore_error, persistence_error)
                try:
                    self._close_runtime_log(
                        restore_vm_id,
                        effective_snapshot.backend,
                        existing_vm.control_socket_path,
                    )
                except BaseException as cleanup_error:
                    recovery_complete = False
                    _note_cleanup_failure(restore_error, cleanup_error)
            if restore_disk_path != managed_disk_path and restore_disk_path.exists():
                with suppress(Exception):
                    restore_disk_path.unlink()
            for sidecar in self._managed_disk_sidecars_for_root(restore_disk_path):
                with suppress(Exception):
                    sidecar.unlink()
            if created_managed_placeholder and managed_disk_path.exists():
                with suppress(Exception):
                    managed_disk_path.unlink()
            if existing_disk_backup_path is not None and existing_disk_backup_path.exists():
                with suppress(Exception):
                    if managed_disk_path.exists():
                        managed_disk_path.unlink()
                    os.replace(existing_disk_backup_path, managed_disk_path)
            self._restore_disk_owner(managed_disk_path, previous_owner)
            if recovery_complete:
                self._clear_pending_launch(restore_vm_id)
            raise

    def delete_snapshot(self, snapshot_id: str) -> None:
        """Delete snapshot files and metadata, including adopted recovery artifacts."""
        snapshot_root = self._snapshot_root_for_id(snapshot_id)
        with self._snapshot_id_lock(snapshot_id):
            self._delete_snapshot_locked(snapshot_id, snapshot_root)

    def _delete_snapshot_locked(self, snapshot_id: str, snapshot_root: Path) -> None:
        try:
            snapshot = self.get_snapshot(snapshot_id)
        except SnapshotNotFoundError as missing_snapshot:
            manifest_path = snapshot_root / "live-backup.json"
            if manifest_path.is_symlink():
                raise missing_snapshot
            try:
                manifest = json.loads(manifest_path.read_text())
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                raise missing_snapshot from None
            artifact_filename = (
                "increment.qcow2" if manifest.get("backup_mode") == "incremental" else "disk.qcow2"
            )
            if (
                manifest.get("schema_version") != 2
                or manifest.get("snapshot_id") != snapshot_id
                or manifest.get("phase") != "artifact-published"
                or manifest.get("final_path") != str(snapshot_root / artifact_filename)
                or not (snapshot_root / artifact_filename).is_file()
            ):
                raise missing_snapshot
            shutil.rmtree(snapshot_root)
            return
        if snapshot.restored and snapshot.restored_vm_id:
            with suppress(VMNotFoundError):
                restored_vm = self.state.get_vm(snapshot.restored_vm_id)
                if restored_vm.status in (VMState.RUNNING, VMState.PAUSED):
                    raise CelestoError(
                        "Cannot delete snapshot while restored computer is active",
                        {
                            "snapshot_id": snapshot_id,
                            "restored_vm_id": snapshot.restored_vm_id,
                        },
                    )

        with suppress(FileNotFoundError):
            shutil.rmtree(snapshot_root)
        self.state.delete_snapshot(snapshot_id)

    def delete(self, vm_id: str) -> None:
        """Delete a VM and all its resources.

        Args:
            vm_id: The VM identifier.

        Raises:
            VMNotFoundError: If VM doesn't exist.
        """
        _validate_cleanup_id(vm_id)

        with self._vm_operation_guard(vm_id, "delete"):
            self._delete_claimed(vm_id)

    def _delete_claimed(self, vm_id: str) -> None:
        logger.info("Deleting VM: %s", vm_id)

        if vm_id in self._unrecorded_public_launches:
            self._stop_claimed(vm_id, 10.0)
        # Stop if running
        try:
            vm_info = self.state.get_vm(vm_id)
        except VMNotFoundError:
            # Best-effort cleanup of leaked artifacts, then propagate the lookup error.
            self._cleanup_resources(vm_id)
            raise

        if self._runtime_needs_stop(vm_info):
            self._stop_claimed(vm_id, 10.0)

        self._stop_public_egress(vm_id)
        self._delete_macos_bundle(vm_info)

        # Cleanup all resources. Bridge deletion is strict so an owned host
        # interface never outlives the state needed to retry its cleanup.
        require_bridge_cleanup = (
            vm_info.network is not None and vm_info.network.mode == "bridge"
        ) or (
            (tap_alloc := self.state.get_tap_allocation(vm_id)) is not None
            and tap_alloc[1] == "bridge"
        )
        self._cleanup_resources(
            vm_id,
            require_bridge_cleanup=require_bridge_cleanup,
        )

        # Delete from database
        self.state.delete_vm(vm_id)

        logger.info("VM deleted: %s", vm_id)

    def get(self, vm_id: str) -> VMInfo:
        """Get VM information.

        Args:
            vm_id: The VM identifier.

        Returns:
            VMInfo for the VM.

        Raises:
            VMNotFoundError: If VM doesn't exist.
        """
        return self.state.get_vm(vm_id)

    def list_vms(self, status: VMState | None = None) -> list[VMInfo]:
        """List all VMs.

        Args:
            status: Filter by status (optional).

        Returns:
            List of VMInfo objects.
        """
        return self.state.list_vms(status)

    def get_snapshot(self, snapshot_id: str) -> SnapshotInfo:
        """Get snapshot metadata from memory/CLI inventory or its sidecar."""
        try:
            return self.state.get_snapshot(snapshot_id)
        except SnapshotNotFoundError:
            snapshot = self._read_snapshot_manifest(snapshot_id)
            with suppress(SnapshotAlreadyExistsError):
                self.state.create_snapshot(snapshot)
            return snapshot

    def list_snapshots(self, vm_id: str | None = None) -> list[SnapshotInfo]:
        """List snapshots from inventory plus artifact-side manifests."""
        snapshots = {item.snapshot_id: item for item in self.state.list_snapshots(vm_id=vm_id)}
        for manifest_path in self.snapshot_dir.glob("*/manifest.json"):
            snapshot_id = manifest_path.parent.name
            if snapshot_id in snapshots:
                continue
            with suppress(CelestoError, SnapshotNotFoundError, ValueError):
                snapshot = self._read_snapshot_manifest(snapshot_id)
                if vm_id is None or snapshot.vm_id == vm_id:
                    snapshots[snapshot_id] = snapshot
        return sorted(snapshots.values(), key=lambda item: item.created_at)

    def refresh_status(self, vm_info: VMInfo) -> VMInfo:
        """Detect a dead VM process and demote the DB row to ERROR.

        Cheap per-row liveness check (one ``os.kill(pid, 0)`` syscall) for
        callers that already have a ``VMInfo`` in hand and don't want the
        full reconcile sweep. Returns ``vm_info`` unchanged if the VM is
        not in a status that should track a process, or if the process is
        still alive.
        """
        if vm_info.status not in (VMState.RUNNING, VMState.PAUSED):
            return vm_info
        if vm_info.pid is None:
            return vm_info
        if self._is_process_running(vm_info.pid):
            return vm_info
        logger.warning("VM %s pid %d is gone; marking ERROR.", vm_info.vm_id, vm_info.pid)
        return self.state.update_vm(vm_info.vm_id, status=VMState.ERROR, clear_pid=True)

    def reconcile(self) -> list[str]:
        """Reconcile state with actual system state.

        Detects and marks stale VMs (marked running but process dead).

        Returns:
            List of VM IDs that were marked as ERROR.
        """
        stale_vm_ids = self.state.reconcile()

        # If a VM was marked stale, remove any SSH forwarding rules so host
        # ports do not continue to route into dead guests.
        for vm_id in stale_vm_ids:
            with suppress(Exception):
                vm_info = self.state.get_vm(vm_id)
                if vm_info.network and vm_info.network.ssh_host_port is not None:
                    assert vm_info.network.guest_ip is not None
                    self.network.cleanup_ssh_port_forward(
                        vm_id=vm_id,
                        guest_ip=vm_info.network.guest_ip,
                        host_port=vm_info.network.ssh_host_port,
                    )

        return stale_vm_ids

    def get_ssh_commands(
        self,
        vm_id: str,
        *,
        ssh_user: str = "root",
        key_path: str | Path | None = None,
        public_host: str | None = None,
    ) -> dict[str, str]:
        """Return ready-to-run SSH commands for a VM.

        Returns a dictionary containing:
        - ``private_ip``: connect directly to guest IP from host
        - ``localhost_port``: connect via reserved forwarded host port
        - ``public``: connect from internet (only when ``public_host`` given)
        """
        if not vm_id:
            raise ValueError("vm_id cannot be empty")
        if not ssh_user:
            raise ValueError("ssh_user cannot be empty")

        vm_info = self.state.get_vm(vm_id)
        if vm_info.network is None:
            raise CelestoError("Computer has no network configuration", {"vm_id": vm_id})
        if vm_info.network.mode == "bridge":
            raise CelestoError(
                f"The host has no SSH path to bridged computer '{vm_id}'; use "
                f"'celesto computer shell {vm_id}', or connect from its bridged network.",
                {"vm_id": vm_id, "network_mode": "bridge"},
            )

        key_opt = ""
        if key_path is not None:
            key_opt = f"-i {shlex.quote(str(key_path))} "

        commands = {
            "private_ip": f"ssh {key_opt}{ssh_user}@{vm_info.network.guest_ip}".strip(),
        }

        if vm_info.network.ssh_host_port is not None:
            commands["localhost_port"] = (
                f"ssh {key_opt}-p {vm_info.network.ssh_host_port} {ssh_user}@127.0.0.1"
            ).strip()
            if public_host:
                commands["public"] = (
                    f"ssh {key_opt}-p {vm_info.network.ssh_host_port} {ssh_user}@{public_host}"
                ).strip()

        return commands

    def _qemu_smbios_files(self, vm_info: VMInfo) -> tuple[Path, Path] | None:
        """Write the SMBIOS fw_cfg files for this VM's hardware identity, if it sets one.

        The files are named by their content, so every VM with the same
        identity shares one pair and nothing needs cleaning up on delete. Each
        is replaced atomically, so a concurrent launch never reads a partial
        file.
        """
        identity = vm_info.config.qemu_identity
        if identity is None or not identity.has_smbios:
            return None
        anchor, tables = build_smbios_tables(identity)
        digest = hashlib.sha256(anchor + tables).hexdigest()[:32]
        directory = self.data_dir / "smbios"
        directory.mkdir(parents=True, exist_ok=True)
        # Under sudo, keep it the real user's so a later launch without sudo
        # can still write the tables for another identity.
        owner = _get_sudo_user_info()
        if owner is not None:
            self._ensure_path_owner(directory, owner.pw_uid, owner.pw_gid)
        paths = (directory / f"{digest}.anchor", directory / f"{digest}.tables")
        for path, data in zip(paths, (anchor, tables), strict=True):
            with suppress(FileNotFoundError):
                if path.read_bytes() == data:
                    continue
            with tempfile.NamedTemporaryFile(dir=directory, delete=False) as handle:
                handle.write(data)
            Path(handle.name).chmod(0o644)
            os.replace(handle.name, path)
        return paths

    def _start_qemu(
        self,
        vm_info: VMInfo,
        log_path: Path,
        *,
        control_socket_path: Path | None = None,
        start_paused: bool = False,
        root_node_name: str = QEMU_ROOT_NODE_NAME,
        firmware_vars_path: Path | None = None,
        swtpm_socket: Path | None = None,
        ssh_host_key: str | None = None,
        _track_pending_restore: bool = False,
    ) -> subprocess.Popen[bytes]:
        """Start a QEMU process for the qemu backend.

        Thin shim: resolves the QEMU binary, the per-guest platform spec,
        and pre-computes boot args, then delegates argv assembly to
        :func:`celesto.runtime.qemu_args.build_qemu_argv`. Spawning and
        process-tracking stay here.

        Args:
            vm_info: VM info with persisted configuration/network.
            log_path: Path for combined stdout/stderr log output.
            control_socket_path: Optional QMP control socket path.
            start_paused: Whether to start QEMU paused.
            root_node_name: QEMU block graph node name for the primary disk.
            firmware_vars_path: Per-VM OVMF NVRAM path; required for
                Windows guests. Passed in by the runtime adapter.
            swtpm_socket: Per-VM swtpm data-channel socket path; required
                for Windows guests. Spawned by the runtime adapter
                before invoking this shim.

        Returns:
            The started QEMU process.

        Raises:
            CelestoError: If qemu binary or required config is missing.
        """
        qemu_bin = self._find_qemu_binary()
        if qemu_bin is None:
            raise CelestoError(f"qemu-system binary is missing; {_qemu_install_hint()}")

        boot_args = self._resolve_boot_args(vm_info)
        host_system = platform.system()
        profile = self._qemu_apparmor_profile
        if profile and host_system != "Linux":
            raise CelestoError("QEMU AppArmor confinement requires Linux.")
        platform_spec = get_guest_platform(
            vm_info.config.guest_os,
            host_system=host_system,
            arch=platform.machine(),
        )

        tap_fd = None
        if (
            self._qemu_per_vm_confinement or self._qemu_cgroup_root is not None
        ) and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", vm_info.vm_id):
            raise CelestoError("Invalid QEMU computer identity.")
        if vm_info.vm_id in self._qemu_console_relays:
            self._close_runtime_log(vm_info.vm_id, BACKEND_QEMU)
        if self._qemu_per_vm_confinement:
            if not profile or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", profile):
                raise CelestoError("Invalid QEMU confinement profile identity.")
            if vm_info.network is None or not (
                vm_info.config.qemu_network == "tap" or vm_info.network.mode == "bridge"
            ):
                raise CelestoError(
                    f"Computer '{vm_info.vm_id}' needs a prepared network interface for QEMU "
                    "confinement; recreate it with qemu_network='tap' in its VMConfig."
                )
            profile = f"{profile}-{vm_info.vm_id}"
            tap_fd = open_qemu_tap(vm_info.network.tap_device)

        try:
            cmd = build_qemu_argv(
                vm_info,
                qemu_bin=qemu_bin,
                boot_args=boot_args,
                platform_spec=platform_spec,
                control_socket_path=control_socket_path,
                firmware_vars_path=firmware_vars_path,
                swtpm_socket=swtpm_socket,
                start_paused=start_paused,
                root_node_name=root_node_name,
                allow_egress_relay=not profile,
                tap_fd=tap_fd,
                smbios_files=self._qemu_smbios_files(vm_info),
            )

            # The Linux pool sets this in the host service, outside guest configuration.
            # Keep the QEMU process on the same PID so QMP, stop and the watchdog
            # continue to use the existing lifecycle. aa-exec replaces itself.
            environment = None
            if profile:
                cmd = [
                    "/usr/bin/aa-exec",
                    "-p",
                    profile,
                    "--",
                    *cmd,
                    "-sandbox",
                    "on,obsolete=deny,elevateprivileges=deny,spawn=deny,resourcecontrol=deny",
                ]
                # Do not inherit service secrets or loader overrides from the agent.
                environment = {"PATH": os.defpath, "LANG": "C.UTF-8"}

            group = (
                self._qemu_cgroup_root / vm_info.vm_id
                if self._qemu_cgroup_root is not None
                else None
            )
            if group is not None:
                shim = Path(__file__).resolve().parent / "runtime" / "_qemu_launch.py"
                cmd = [
                    sys.executable,
                    "-I",
                    str(shim),
                    str(group),
                    str(self._qemu_deadline_epoch)
                    if self._qemu_deadline_epoch is not None
                    else "none",
                    "--",
                    *cmd,
                ]

            logger.debug("Starting QEMU: %s", " ".join(cmd))

            key = f"qemu:{vm_info.vm_id}"
            pending_launch = vm_info.model_copy(
                update={
                    "status": VMState.PAUSED if start_paused else VMState.RUNNING,
                    "control_socket_path": control_socket_path,
                }
            )
            process = None

            def record_process() -> None:
                assert process is not None
                self._unrecorded_public_launches[vm_info.vm_id] = pending_launch.model_copy(
                    update={"pid": process.pid}
                )
                self._pending_process_handles[vm_info.vm_id] = process
                self._process_handles[process.pid] = process
                self._log_files[key] = log_file
                if console_relay is not None:
                    self._qemu_console_relays[vm_info.vm_id] = console_relay

            log_file = _open_runtime_log(
                log_path,
                ssh_host_key=ssh_host_key,
                read_write=self._qemu_log_limit_bytes is not None,
            )
            console_relay = None
            try:
                if self._qemu_log_limit_bytes is not None:
                    console_relay = _start_bounded_console(
                        log_file,
                        self._qemu_log_limit_bytes,
                        group=group,
                        deadline_epoch=self._qemu_deadline_epoch,
                        log_path=log_path,
                    )
                process = subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=console_relay.stdin if console_relay is not None else log_file,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                    env=environment,
                    close_fds=True,
                    pass_fds=(tap_fd,) if tap_fd is not None else (),
                )
                # Record ownership before descriptor cleanup can be interrupted.
                record_process()
            except BaseException:
                if process is not None:
                    # A failed registration must still give caller rollback the
                    # live child and its console, without closing either here.
                    record_process()
                    raise
                log_file.close()
                if console_relay is not None:
                    if console_relay.stdin is not None:
                        console_relay.stdin.close()
                    if console_relay.poll() is None:
                        console_relay.terminate()
                    try:
                        console_relay.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        console_relay.kill()
                        console_relay.wait(timeout=1)
                raise
            finally:
                if console_relay is not None and console_relay.stdin is not None:
                    console_relay.stdin.close()

        finally:
            if tap_fd is not None:
                os.close(tap_fd)

        logger.debug("Started QEMU: PID=%d, vm_id=%s", process.pid, vm_info.vm_id)
        return process

    def _start_firecracker(
        self,
        socket_path: Path,
        log_path: Path,
        *,
        ssh_host_key: str | None = None,
    ) -> subprocess.Popen[bytes]:
        """Start the Firecracker process.

        Args:
            socket_path: Path for the API socket.
            log_path: Path for log output.

        Returns:
            The Popen process object.

        Raises:
            CelestoError: If firecracker binary is not found.
        """
        fc_path = self.host.find_firecracker()
        if fc_path is None:
            raise CelestoError(
                "Firecracker isn't installed; run 'celesto setup', then start the computer again."
            )

        cmd = [str(fc_path), "--api-sock", str(socket_path)]

        log_file = _open_runtime_log(log_path, ssh_host_key=ssh_host_key)

        try:
            process = subprocess.Popen(
                cmd,
                # Detach child stdin from caller TTY so Firecracker cannot
                # mutate terminal/file flags seen by interactive REPL sessions.
                stdin=subprocess.DEVNULL,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except Exception:
            log_file.close()
            raise

        # Derive a key from the socket path so we can close the handle later
        key = str(socket_path)
        self._log_files[key] = log_file
        self._process_handles[process.pid] = process

        logger.debug("Started Firecracker: PID=%d, socket=%s", process.pid, socket_path)
        return process

    def _find_libkrun_library(self) -> bool:
        """Check whether libkrun is loadable on this host."""
        from celesto.runtime._libkrun_ffi import is_available

        return is_available()

    def _build_libkrun_config(self, vm_info: VMInfo) -> dict[str, Any]:
        import platform

        from celesto.runtime._libkrun_ffi import KERNEL_FORMAT_ELF, KERNEL_FORMAT_RAW

        cfg = vm_info.config
        # macOS Hypervisor.framework requires the ARM64 Image format; Linux KVM accepts ELF
        kernel_format = KERNEL_FORMAT_RAW if platform.system() == "Darwin" else KERNEL_FORMAT_ELF
        payload: dict[str, Any] = {
            "vcpus": cfg.vcpu_count,
            "memory_mib": cfg.memory,
            "kernel_path": str(cfg.kernel_path),
            "kernel_format": kernel_format,
            "cmdline": self._resolve_boot_args(vm_info),
            "rootfs_path": str(cfg.rootfs_path) if cfg.rootfs_path else None,
            "initrd_path": str(cfg.initrd_path) if cfg.initrd_path else None,
            "extra_disks": [
                {"block_id": f"data{i}", "path": str(p), "read_only": False}
                for i, p in enumerate(cfg.extra_drives)
            ],
            "vsock_ports": [],
            "ssh_host_port": vm_info.network.ssh_host_port if vm_info.network else None,
        }
        if cfg.vsock is not None:
            uds_path = cfg.vsock.uds_path or str(self.socket_dir / f"vsock-{vm_info.vm_id}.sock")
            payload["vsock_ports"].append({"port": 1024, "uds_path": uds_path})
        return payload

    def _write_libkrun_config(self, vm_info: VMInfo, payload: dict[str, Any]) -> Path:
        config_path = self.socket_dir / f"libkrun-{vm_info.vm_id}-{uuid4().hex}.json"
        config_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(config_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as config_file:
            json.dump(payload, config_file)
        return config_path

    def _start_libkrun(
        self,
        vm_info: VMInfo,
        log_path: Path,
    ) -> subprocess.Popen[bytes]:
        """Start a libkrun VM via the in-tree FFI launcher subprocess."""
        if not self._find_libkrun_library():
            raise CelestoError(
                f"Cannot start computer '{vm_info.vm_id}' because libkrun is not ready; "
                f"run 'celesto doctor --backend libkrun', then run "
                f"'celesto computer start {vm_info.vm_id}'."
            )

        config_path = self._write_libkrun_config(vm_info, self._build_libkrun_config(vm_info))
        cmd = [sys.executable, "-m", "celesto.runtime._libkrun_launcher", str(config_path)]

        logger.debug("Starting libkrun: %s", " ".join(shlex.quote(p) for p in cmd))
        log_file = _open_runtime_log(log_path)

        try:
            process = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except Exception:
            log_file.close()
            raise

        key = f"libkrun:{vm_info.vm_id}"
        self._log_files[key] = log_file
        self._process_handles[process.pid] = process
        logger.debug("Started libkrun: PID=%d, vm_id=%s", process.pid, vm_info.vm_id)
        return process

    def _unlink_socket(self, socket_path: Path) -> None:
        """Best-effort socket cleanup with sudo fallback for stale root-owned sockets."""
        try:
            socket_path.unlink()
            return
        except FileNotFoundError:
            return
        except PermissionError:
            # Old versions launched firecracker via sudo, producing root-owned sockets.
            # Try non-interactive sudo cleanup so retries can proceed.
            result = subprocess.run(
                ["sudo", "-n", "rm", "-f", str(socket_path)],
                check=False,
                capture_output=True,
                text=True,
            )
            if result.returncode != 0:
                stderr = (result.stderr or "").strip()
                raise CelestoError(
                    "Failed to remove stale Firecracker socket.\n"
                    f"Path: {socket_path}\n"
                    "Run one of the following:\n"
                    f"  sudo rm -f {socket_path}\n"
                    f"  {RUNTIME_PRIVILEGE_SETUP_HINT}\n"
                    f"sudo stderr: {stderr}"
                ) from None

    def _kill_process(self, pid: int) -> None:
        """Kill a process.

        Args:
            pid: Process ID to kill.
        """
        try:
            os.kill(pid, signal.SIGKILL)
            logger.debug("Killed process: %d", pid)
        except ProcessLookupError:
            pass  # Already dead
        except PermissionError:
            # Try with sudo
            try:
                subprocess.run(["sudo", "-n", "kill", "-9", str(pid)], check=False)
            except Exception:
                logger.warning("Failed to kill process %d", pid)

        handle = self._process_handles.get(pid)
        if handle is not None:
            with suppress(subprocess.TimeoutExpired):
                handle.wait(timeout=0.1)
                self._process_handles.pop(pid, None)

    @staticmethod
    def _is_zombie_process(pid: int) -> bool:
        """Return whether an existing process has exited but is not yet reaped."""
        try:
            result = subprocess.run(
                ["ps", "-o", "state=", "-p", str(pid)],
                check=False,
                capture_output=True,
                text=True,
                timeout=1.0,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return result.returncode == 0 and result.stdout.strip().startswith("Z")

    def _is_process_running(self, pid: int) -> bool:
        """Check if a process is running.

        Args:
            pid: Process ID to check.

        Returns:
            True if running.
        """
        # Reap any zombie via the retained Popen handle so os.kill(pid, 0) below
        # cannot mistake a not-yet-reaped corpse for a live process.
        handle = self._process_handles.get(pid)
        if handle is not None and handle.poll() is not None:
            self._process_handles.pop(pid, None)
            return False
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            pass
        if self._is_zombie_process(pid):
            return False
        # Starting ps can reap a detached Popen child via subprocess._cleanup.
        # A now-missing process is not a live one merely because ps saw no Z.
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            pass
        return True

    def _wait_for_process(self, pid: int, timeout: float) -> None:
        """Wait for a process to exit.

        Args:
            pid: Process ID to wait for.
            timeout: Maximum seconds to wait.
        """
        handle = self._process_handles.get(pid)
        if handle is not None:
            with suppress(subprocess.TimeoutExpired):
                handle.wait(timeout=timeout)
                self._process_handles.pop(pid, None)
            return

        # Monotonic: a wall-clock step forward would abandon the wait on a VM
        # that is shutting down cleanly (the caller then escalates to SIGKILL),
        # and a step backward would stall the wait well past *timeout*.
        start = time.monotonic()
        while time.monotonic() - start < timeout:
            if not self._is_process_running(pid):
                return
            time.sleep(0.1)

    def _close_runtime_log(
        self,
        vm_id: str,
        backend: str,
        control_socket_path: Path | None = None,
    ) -> None:
        """Close tracked runtime log handles for a VM."""
        keys: list[str] = []
        if backend == BACKEND_FIRECRACKER:
            socket_path = control_socket_path or (self.socket_dir / f"fc-{vm_id}.sock")
            keys.append(str(socket_path))
        elif backend == BACKEND_QEMU:
            keys.append(f"qemu:{vm_id}")
        elif backend == BACKEND_LIBKRUN:
            keys.append(f"libkrun:{vm_id}")

        if backend == BACKEND_QEMU:
            relay = self._qemu_console_relays.get(vm_id)
            if relay is not None:
                try:
                    relay.wait(timeout=5)
                except subprocess.TimeoutExpired as exc:
                    raise CelestoError(
                        f"Console cleanup is still pending for '{vm_id}'; "
                        f"retry 'celesto computer stop {vm_id}'."
                    ) from exc
                self._qemu_console_relays.pop(vm_id, None)

        for key in keys:
            fh = self._log_files.pop(key, None)
            if fh is not None:
                with suppress(Exception):
                    fh.close()

    async def _async_close_runtime_log(
        self,
        vm_id: str,
        backend: str,
        control_socket_path: Path | None = None,
    ) -> None:
        """Retain the lifecycle claim until the blocking cleanup has finished."""
        if backend != BACKEND_QEMU or vm_id not in self._qemu_console_relays:
            self._close_runtime_log(vm_id, backend, control_socket_path)
            return
        await _await_claimed_worker(
            asyncio.to_thread(self._close_runtime_log, vm_id, backend, control_socket_path)
        )

    def _resolve_boot_args(self, vm_info: VMInfo) -> str:
        """Resolve final boot args, injecting static IP config and SSH key when absent."""
        args = vm_info.config.boot_args.strip()
        parts = args.split()

        backend = self._backend_for_vm(vm_info)
        if backend in {BACKEND_QEMU, BACKEND_LIBKRUN}:
            # Firecracker defaults include pci=off, which breaks PCI-based desktop backends.
            parts = [part for part in parts if part != "pci=off"]
            if not any(part.startswith("root=") for part in parts):
                parts.extend(["root=/dev/vda", "rw"])
            args = " ".join(parts).strip()
            parts = args.split()

        ssh_public_key = vm_info.config.ssh_public_key
        if ssh_public_key:
            # Base64-encode so the value is a single space-free token — SSH
            # public keys contain spaces ("ssh-ed25519 AAAA... user@host") that
            # would otherwise split into separate cmdline params.
            encoded = base64.b64encode(ssh_public_key.strip().encode("utf-8")).decode("ascii")
            key_params = ("celesto.authorized_key_b64", "smolvm.authorized_key_b64")
            missing_params = [
                param
                for param in key_params
                if not any(part.startswith(f"{param}=") for part in parts)
            ]
            # Existing published images still read the legacy parameter. Send
            # both names until all published images have been rebuilt.
            if missing_params:
                args = " ".join([args, *(f"{param}={encoded}" for param in missing_params)]).strip()
                parts = args.split()

        if vm_info.network is None:
            return args

        # Bridge mode: no Celesto-managed IP; add guest-managed marker.
        if vm_info.network.mode == "bridge":
            if not any(part.startswith("ip=") for part in parts):
                network_params = ("celesto.network=guest", "smolvm.network=guest")
                missing_params = [param for param in network_params if param not in parts]
                if missing_params:
                    args = " ".join([args, *missing_params]).strip()
            return args

        if any(part.startswith("ip=") for part in parts):
            return args

        ip_arg = (
            f"ip={vm_info.network.guest_ip}::"
            f"{vm_info.network.gateway_ip}:{vm_info.network.netmask}::eth0:off"
        )
        return f"{args} {ip_arg}".strip()

    def _cleanup_resources(
        self,
        vm_id: str,
        *,
        preserve_managed_disk: bool = False,
        require_bridge_cleanup: bool = False,
    ) -> None:
        """Clean up resources for a VM.

        Host teardown and artifact removal are separate steps. Required bridge
        teardown or pending console cleanup retains the row and disk for retry;
        unrelated host cleanup failures do not prevent independent releases.

        Args:
            vm_id: The VM identifier.
            preserve_managed_disk: Keep the managed disk during create rollback
                when it existed before this create attempt.
            require_bridge_cleanup: Abort deletion and retain state when an owned
                bridge interface cannot be removed.
        """
        _validate_cleanup_id(vm_id)
        vm_info = self._vm_info_for_cleanup(vm_id)
        try:
            self._cleanup_host_resources(
                vm_id,
                vm_info,
                require_bridge_cleanup=require_bridge_cleanup,
            )
        except Exception as e:
            logger.warning("Error during cleanup for %s: %s", vm_id, e)
            if require_bridge_cleanup or vm_id in self._qemu_console_relays:
                # The VM row and its disk must survive so a later delete can
                # retry bridge teardown or pending console cleanup.
                raise
        self._cleanup_vm_artifacts(
            vm_id,
            vm_info,
            preserve_managed_disk=preserve_managed_disk,
        )

    @contextmanager
    def _cleanup_step(self, vm_id: str, description: str) -> Iterator[None]:
        """Run one teardown step, logging and continuing when it fails.

        Cleanup is a list of independent releases. One that fails must not
        skip the others, because the caller drops the VM row regardless and
        nothing else knows to retry them.
        """
        try:
            yield
        except Exception as exc:  # noqa: BLE001 - one failed step must not skip the rest
            logger.warning("Could not %s for %s: %s", description, vm_id, exc)

    def _vm_info_for_cleanup(self, vm_id: str) -> VMInfo | None:
        """Return the VM row to clean up, or None when it is already gone."""
        try:
            return self.state.get_vm(vm_id)
        except VMNotFoundError:
            return None
        except Exception as exc:  # noqa: BLE001 - inventory faults must not block cleanup
            logger.warning("Could not read the VM row for %s during cleanup: %s", vm_id, exc)
            return None

    def _cleanup_host_resources(
        self,
        vm_id: str,
        vm_info: VMInfo | None,
        *,
        require_bridge_cleanup: bool = False,
    ) -> None:
        """Release host-side resources: network, leases, sockets, log handles."""
        backend = self.backend
        if vm_info is not None:
            with suppress(CelestoError):
                backend = self._backend_for_vm(vm_info)

        if vm_id in self._qemu_console_relays:
            self._close_runtime_log(vm_id, BACKEND_QEMU)
        lease = self.state.get_ip_lease(vm_id)

        # Check for a bridge-mode TAP allocation (no IP lease).
        tap_alloc = self.state.get_tap_allocation(vm_id)

        ssh_host_port: int | None = None
        guest_ip: str | None = lease[0] if lease else None
        if vm_info and vm_info.network:
            ssh_host_port = vm_info.network.ssh_host_port
            guest_ip = vm_info.network.guest_ip
        else:
            ssh_host_port = self.state.get_ssh_port(vm_id)

        # Determine if this is a bridge-mode VM.
        is_bridge = (
            vm_info is not None and vm_info.network is not None and vm_info.network.mode == "bridge"
        ) or (tap_alloc is not None and tap_alloc[1] == "bridge")

        # Firecracker and QEMU-on-TAP both provision host TAP/NAT/ssh-forward
        # resources; slirp-mode QEMU and libkrun do not. When vm_info is gone
        # (early-failure cleanup) the IP lease or TAP allocation is the
        # definitive tell that a TAP existed.
        if vm_info is not None:
            uses_tap = self._uses_host_tap_networking(vm_info.config, backend)
        else:
            uses_tap = lease is not None or tap_alloc is not None

        # Bridge mode: clean up TAP and TAP allocation only.
        # No NAT, route, SSH forward, or egress rules to remove.
        if is_bridge:
            tap_device = tap_alloc[0] if tap_alloc else None
            if tap_device is None and vm_info is not None and vm_info.network is not None:
                tap_device = vm_info.network.tap_device
            if tap_device:
                try:
                    self.network.cleanup_bridged_tap(tap_device, vm_id)
                except BridgeTapOwnershipError as exc:
                    # The reservation is stale and the foreign replacement
                    # must survive. It is safe to forget only this stale name.
                    logger.warning(
                        "Did not remove foreign bridge interface %s for %s: %s",
                        tap_device,
                        vm_id,
                        exc,
                    )
                    if tap_alloc:
                        self.state.release_tap_name(vm_id)
                except Exception:
                    # Keep both the VM row and allocation so a later delete
                    # can retry ownership-checked cleanup.
                    if require_bridge_cleanup:
                        raise
                    logger.warning(
                        "Could not remove owned bridge interface %s for %s; "
                        "retaining its reservation",
                        tap_device,
                        vm_id,
                    )
                else:
                    if tap_alloc:
                        self.state.release_tap_name(vm_id)
        else:
            # NAT mode cleanup
            if uses_tap and ssh_host_port is not None and guest_ip:
                with suppress(Exception):
                    self.network.cleanup_ssh_port_forward(
                        vm_id=vm_id,
                        guest_ip=guest_ip,
                        host_port=ssh_host_port,
                    )

            # Reconnect flows may not have in-memory local-forward state.
            # Always remove any persisted localhost forwarding rules by vm_id.
            with suppress(Exception):
                self.network.cleanup_all_local_port_forwards(vm_id)

            # Get IP lease info
            if lease:
                _, tap_device = lease

                if uses_tap:
                    # Tear down host TAP/NAT for backends that provisioned it.
                    with suppress(Exception):
                        self.network.remove_egress_rules(tap_device)
                    with self._cleanup_step(vm_id, "remove host network rules"):
                        self.network.cleanup_nat_rules(tap_device)
                    with self._cleanup_step(vm_id, "remove the host network device"):
                        self.network.cleanup_tap(tap_device)
                    with self._cleanup_step(vm_id, "remove network policy"):
                        self.network.remove_network_policy(tap_device)

                # Release IP lease regardless of backend.
                with self._cleanup_step(vm_id, "release the IP address"):
                    self.state.release_ip(vm_id)

        if ssh_host_port is not None and not is_bridge:
            with self._cleanup_step(vm_id, "release the SSH port"):
                self.state.release_ssh_port(vm_id)

        for socket_path in (
            self.socket_dir / f"fc-{vm_id}.sock",
            self.socket_dir / f"qmp-{vm_id}.sock",
        ):
            if socket_path.exists():
                with self._cleanup_step(vm_id, "remove the control socket"):
                    self._unlink_socket(socket_path)

        self._close_runtime_log(vm_id, BACKEND_FIRECRACKER)
        self._close_runtime_log(vm_id, BACKEND_QEMU)
        self._close_runtime_log(vm_id, BACKEND_LIBKRUN)
        self._close_runtime_log(vm_id, BACKEND_VZ)

    def _cleanup_vm_artifacts(
        self,
        vm_id: str,
        vm_info: VMInfo | None,
        *,
        preserve_managed_disk: bool = False,
    ) -> None:
        """Remove the on-disk artifacts a VM owns: disk, firmware, runtime log.

        Each artifact is removed independently so one failure cannot strand
        the rest. Safe to call for a VM whose row is already gone: the disk
        path is derivable from the VM ID, which is what makes
        ``celesto sandbox delete <id>`` able to reclaim a leaked disk.
        """
        _validate_cleanup_id(vm_id)
        retain_requested = vm_info is not None and vm_info.config.retain_disk_on_delete

        for managed_disk in self._managed_disks_for_cleanup(vm_id, vm_info):
            if not managed_disk.exists():
                continue
            if retain_requested:
                self._mark_disk_retained(managed_disk)
                logger.info("Retaining isolated disk for VM %s at %s", vm_id, managed_disk)
            elif preserve_managed_disk or self._retained_marker_path(managed_disk).exists():
                logger.info("Retaining isolated disk for VM %s at %s", vm_id, managed_disk)
            else:
                self._remove_managed_disk(vm_id, managed_disk)

        # Per-VM firmware state (OVMF NVRAM + swtpm). Coupled to the
        # disk lifecycle - kept iff retain_disk_on_delete is set so
        # Secure Boot enrollment persists for a later VM with the
        # same ID.
        firmware_state = self.data_dir / "firmware" / vm_id
        firmware_root = (self.data_dir / "firmware").resolve()
        firmware_target = firmware_state.resolve()
        if (
            firmware_state.is_symlink()
            or not firmware_target.is_relative_to(firmware_root)
            or firmware_target == firmware_root
        ):
            raise CelestoError(
                f"Saved firmware for '{vm_id}' points outside its folder; "
                f"remove the link at '{firmware_state}', then run 'celesto sandbox delete {vm_id}'."
            )
        if firmware_state.exists():
            if retain_requested:
                logger.info(
                    "Retaining per-VM firmware state for VM %s at %s",
                    vm_id,
                    firmware_state,
                )
            else:
                with suppress(Exception):
                    shutil.rmtree(firmware_state)
                    logger.info(
                        "Removed per-VM firmware state for VM %s: %s",
                        vm_id,
                        firmware_state,
                    )

        # The runtime log belongs to this VM alone and nothing else reads it
        # once the VM is gone.
        with suppress(Exception):
            runtime_log = self.data_dir / f"{vm_id}.log"
            if runtime_log.is_file():
                runtime_log.unlink()
                logger.info("Removed runtime log for VM %s: %s", vm_id, runtime_log)

    def _managed_disks_for_cleanup(self, vm_id: str, vm_info: VMInfo | None) -> list[Path]:
        """Return the managed disks that cleanup owns for this VM."""
        if vm_info is not None:
            managed_disk = self._managed_disk_for_vm(vm_info)
            return [managed_disk] if managed_disk else []
        # No row: fall back to the deterministic per-VM disk names so a disk
        # orphaned by a crash or a failed teardown is still reclaimable.
        return self._instance_disk_paths_for_id(vm_id)

    def _instance_disk_paths_for_id(self, vm_id: str) -> list[Path]:
        """Return existing managed disks named after *vm_id*, whatever the format."""
        paths = []
        for suffix in (".qcow2", ".ext4"):
            candidate = self.disk_dir / f"{vm_id}{suffix}"
            if candidate.is_file():
                paths.append(candidate)
        return paths

    @staticmethod
    def _retained_marker_path(managed_disk: Path) -> Path:
        """Return the marker that flags a disk as deliberately kept."""
        return managed_disk.with_name(f"{managed_disk.name}{RETAINED_DISK_MARKER_SUFFIX}")

    def _mark_disk_retained(self, managed_disk: Path) -> None:
        """Record that this disk outlives its VM row on purpose.

        Without the marker a retained disk is indistinguishable from a leaked
        one, so the reclaim sweep would delete state the user asked to keep.
        """
        with suppress(OSError):
            self._retained_marker_path(managed_disk).touch()

    def _restore_retained_marker(self, managed_disk: Path | None, was_saved: bool) -> None:
        """Re-mark a saved disk that a failed create preserved.

        A create clears the mark once a row owns the disk. If that create then
        fails, the disk survives without its row, so the mark has to come back
        or the reclaim sweep would treat saved state as a leftover.
        """
        if not was_saved or managed_disk is None or not managed_disk.exists():
            return
        self._mark_disk_retained(managed_disk)

    @staticmethod
    def _disk_owner_path(managed_disk: Path) -> Path:
        """Return the record naming the computer that owns this disk."""
        return managed_disk.with_name(f"{managed_disk.name}{DISK_OWNER_RECORD_SUFFIX}")

    def _read_disk_owner_bytes(self, managed_disk: Path | None) -> bytes | None:
        """Return the raw owner record, so a failed create can put it back."""
        if managed_disk is None:
            return None
        try:
            return self._disk_owner_path(managed_disk).read_bytes()
        except OSError:
            return None

    def _write_disk_owner(self, managed_disk: Path | None, config: VMConfig) -> None:
        """Record which process owns this disk, durably and across processes.

        An SDK script keeps its inventory in memory, so after it dies only this
        record says whether the disk was meant to outlive it.
        """
        if managed_disk is None:
            return
        record = {
            "vm_id": config.vm_id,
            "pid": os.getpid(),
            # The runtime this script starts runs as this user.
            "uid": os.geteuid(),
            "keep": bool(config.retain_disk_on_delete),
            "in_memory_inventory": isinstance(self.state, MemoryStateManager),
        }
        # No suppress: a create that cannot record its ownership must roll
        # back, or another script could adopt the disk from the stale record.
        self._publish_disk_owner(managed_disk, json.dumps(record).encode())

    def _restore_disk_owner(self, managed_disk: Path | None, previous: bytes | None) -> None:
        """Put back the owner record a failed create overwrote."""
        if managed_disk is None:
            return
        with suppress(OSError):
            if previous is None or not managed_disk.exists():
                self._disk_owner_path(managed_disk).unlink(missing_ok=True)
            else:
                self._publish_disk_owner(managed_disk, previous)

    def _publish_disk_owner(self, managed_disk: Path, content: bytes) -> None:
        """Replace the owner record in one step.

        Prune reads it without the create lock, so it must never see a
        half-written record and mistake a kept disk for a leftover.
        """
        owner_path = self._disk_owner_path(managed_disk)
        temporary = owner_path.with_name(f"{owner_path.name}.tmp-{uuid4().hex}")
        try:
            temporary.write_bytes(content)
            os.replace(temporary, owner_path)
        finally:
            temporary.unlink(missing_ok=True)

    def _kept_by_crashed_script(self, managed_disk: Path) -> dict[str, Any] | None:
        """Return the owner record if it marks this disk as kept by an SDK script.

        An SDK script keeps its inventory in memory and only writes the
        ``.retained`` marker on a clean delete, so after a crash this record is
        the only sign that the user asked to keep the disk.
        """
        try:
            record = json.loads(self._disk_owner_path(managed_disk).read_text())
        except (OSError, ValueError):
            return None
        if (
            not isinstance(record, dict)
            or record.get("vm_id") != managed_disk.name.rsplit(".", 1)[0]
            or record.get("keep") is not True
            or record.get("in_memory_inventory") is not True
            or not isinstance(record.get("pid"), int)
        ):
            return None
        return record

    def _disk_owner_gone_and_kept(self, managed_disk: Path | None) -> bool:
        """Return whether an unmarked disk may be adopted by a new create.

        True only for a disk kept on purpose by an SDK script whose inventory
        lived in memory, when that script's process has exited and no running
        process still uses the disk. A shared inventory keeps its own row, so
        its disks are never adopted this way. The script's exit alone does not
        free the disk: its runtime can outlive it.
        """
        if managed_disk is None:
            return False
        record = self._kept_by_crashed_script(managed_disk)
        if record is None or _process_alive(record["pid"]):
            return False
        process_args = self._running_process_args()
        if process_args is None or self._path_in_use(managed_disk, process_args):
            return False
        # Firecracker and libkrun never name the disk in their arguments, so
        # also ask which processes hold the file open.
        runtime_uids = {managed_disk.stat().st_uid}
        if isinstance(record.get("uid"), int):
            runtime_uids.add(record["uid"])
        return _file_open_by_any_process(managed_disk, runtime_uids=runtime_uids) is False

    def _clear_retained_marker(self, managed_disk: Path) -> None:
        """Drop the retention marker once a VM row owns this disk again."""
        with suppress(OSError):
            self._retained_marker_path(managed_disk).unlink(missing_ok=True)

    def _managed_disk_companions(self, managed_disk: Path) -> list[Path]:
        """Return files that exist only to serve *managed_disk*.

        Backing sidecars, restore staging copies, create-time backups and the
        retention marker are all named after the disk itself, so they are the
        disk's to remove.
        """
        companions = dict.fromkeys(self._managed_disk_backing_sidecars(managed_disk))
        with suppress(OSError):
            for path in sorted(managed_disk.parent.glob(f"{managed_disk.name}.*")):
                if path.is_file():
                    companions[path] = None
        return list(companions)

    # ------------------------------------------------------------------
    # Reclaiming leftovers
    # ------------------------------------------------------------------

    def find_leftover_artifacts(self) -> list[LeftoverArtifact]:
        """Return disks and logs whose sandbox no longer exists.

        A per-VM disk is only reachable through its row in the inventory, so
        one that outlived its row can never be found by name again. This walks
        the data directory instead and reports what is safe to delete.
        """
        live_ids = {vm.vm_id for vm in self.state.list_vms()}
        with suppress(Exception):
            # Browser sandboxes are tracked in their own table; their VMs must
            # not look like leftovers while a session still owns them.
            for session in self.state.list_browser_sessions():
                live_ids.add(session.session_id)
                if session.vm_id:
                    live_ids.add(session.vm_id)

        in_use = self._running_process_args()
        if in_use is None:
            raise CelestoError(
                "Cannot check which computers are running right now, so nothing "
                "was deleted. Retry 'celesto computer prune' in a moment."
            )

        leftovers: list[LeftoverArtifact] = []
        for managed_disk in self._all_managed_disks():
            vm_id = managed_disk.name.rsplit(".", 1)[0]
            if vm_id in live_ids:
                continue
            if self._path_in_use(managed_disk, in_use):
                # A sandbox started from an SDK script keeps its inventory in
                # memory, so the disk of a live VM can look unreferenced here.
                logger.debug("Skipping in-use disk %s", managed_disk)
                continue
            retained = (
                self._retained_marker_path(managed_disk).exists()
                or self._kept_by_crashed_script(managed_disk) is not None
            )
            for path in (managed_disk, *self._managed_disk_companions(managed_disk)):
                leftovers.append(
                    LeftoverArtifact(
                        vm_id=vm_id,
                        path=path,
                        size_bytes=_file_size(path),
                        kind="disk",
                        retained=retained,
                    )
                )
            log_path = self.data_dir / f"{vm_id}.log"
            if log_path.is_file():
                leftovers.append(
                    LeftoverArtifact(
                        vm_id=vm_id,
                        path=log_path,
                        size_bytes=_file_size(log_path),
                        kind="log",
                        retained=retained,
                    )
                )

        seen = {leftover.path for leftover in leftovers}
        for log_path in sorted(self.data_dir.glob("*.log")):
            vm_id = log_path.name[: -len(".log")]
            if not log_path.is_file() or log_path in seen or vm_id in live_ids:
                continue
            leftovers.append(
                LeftoverArtifact(
                    vm_id=vm_id,
                    path=log_path,
                    size_bytes=_file_size(log_path),
                    kind="log",
                )
            )

        return sorted(leftovers, key=lambda leftover: (leftover.vm_id, str(leftover.path)))

    def leftover_paths_for_vm(self, vm_id: str) -> list[Path]:
        """Return files a deleted sandbox would leave behind, by name.

        Cheap enough to call before a delete: it only checks the handful of
        paths a VM ID can own.
        """
        paths = list(self._instance_disk_paths_for_id(vm_id))
        for managed_disk in list(paths):
            paths.extend(self._managed_disk_companions(managed_disk))
        runtime_log = self.data_dir / f"{vm_id}.log"
        if runtime_log.is_file():
            paths.append(runtime_log)
        return paths

    def prune_leftover_artifacts(
        self,
        *,
        include_retained: bool = False,
        dry_run: bool = False,
        approved_paths: set[Path] | None = None,
    ) -> list[LeftoverArtifact]:
        """Delete leftover disks and logs, and return what was removed.

        Disks kept on purpose (``retain_disk_on_delete``) are skipped unless
        *include_retained* is set. When supplied, *approved_paths* limits
        deletion to files from the preview that are still safe to remove.
        """
        removable = [
            leftover
            for leftover in self.find_leftover_artifacts()
            if (approved_paths is None or leftover.path in approved_paths)
            and (include_retained or not leftover.retained)
        ]
        if dry_run:
            return removable

        removed: list[LeftoverArtifact] = []
        for leftover in removable:
            try:
                leftover.path.unlink()
            except FileNotFoundError:
                continue
            except OSError as exc:
                logger.warning("Could not remove leftover file %s: %s", leftover.path, exc)
                continue
            logger.info(
                "Removed leftover %s for %s: %s", leftover.kind, leftover.vm_id, leftover.path
            )
            removed.append(leftover)
        return removed

    @staticmethod
    def _path_in_use(path: Path, process_args: str) -> bool:
        """Return whether a running process names this exact file."""
        candidates = {str(path)}
        with suppress(OSError):
            candidates.add(str(path.resolve()))
        return any(candidate in process_args for candidate in candidates)

    def _running_process_args(self) -> str | None:
        """Return the command lines of running processes, or None on failure.

        Sandboxes started from an SDK script keep their inventory in memory,
        so their disks are not in the CLI database. Matching against live
        hypervisor command lines keeps the reclaim sweep off those disks, so
        failing to read the list has to stop the sweep rather than widen it.
        """
        try:
            result = subprocess.run(
                ["ps", "-Awwo", "args="],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("Could not list running processes: %s", exc)
            return None
        if result.returncode != 0:
            logger.warning("Could not list running processes: %s", (result.stderr or "").strip())
            return None
        return result.stdout

    def _all_managed_disks(self) -> list[Path]:
        """Return every per-VM disk in the disk directory.

        Sidecars are named after their disk (``sbx-a.qcow2.backing-1.qcow2``)
        and VM IDs never contain a dot, so a single dot marks a real disk.
        """
        disks: list[Path] = []
        with suppress(OSError):
            for path in sorted(self.disk_dir.iterdir()):
                if not path.is_file():
                    continue
                stem, dot, suffix = path.name.partition(".")
                if dot and stem and suffix in {"qcow2", "ext4"}:
                    disks.append(path)
        return disks

    def _remove_managed_disk(self, vm_id: str, managed_disk: Path) -> None:
        """Remove a managed disk and every file that only serves it."""
        companions = self._managed_disk_companions(managed_disk)
        with suppress(Exception):
            managed_disk.unlink()
            logger.info("Removed isolated disk for VM %s: %s", vm_id, managed_disk)
        for companion in companions:
            with suppress(Exception):
                companion.unlink()
                logger.info(
                    "Removed isolated disk sidecar for VM %s: %s",
                    vm_id,
                    companion,
                )

    # Each async method mirrors its sync counterpart, replacing blocking
    # subprocess calls and time.sleep() with asyncio equivalents.
    # ==================================================================

    async def async_create(self, config: VMConfig) -> VMInfo:
        """Async version of :meth:`create`."""
        if config is None:
            raise ValueError("config cannot be None")

        backend = self._backend_for_config(config)
        effective_config = config
        if effective_config.backend != backend:
            effective_config = effective_config.model_copy(update={"backend": backend})
        if (
            effective_config.network_attachment.mode == "bridge"
            and backend == BACKEND_QEMU
            and effective_config.qemu_network != "tap"
        ):
            effective_config = effective_config.model_copy(update={"qemu_network": "tap"})

        if effective_config.workspace_mounts and backend not in {BACKEND_QEMU, BACKEND_VZ}:
            raise CelestoError(
                "Shared folders are only supported with the QEMU backend or macOS computers; "
                "re-run without '--backend' so Celesto can select a compatible runtime.",
                {"vm_id": effective_config.vm_id, "backend": backend},
            )
        if self._is_bridge_attachment(effective_config):
            resolution = self._resolve_control_channel_for_config(effective_config, backend)
            await asyncio.to_thread(
                self._validate_bridge_mode,
                effective_config,
                backend,
                resolution,
            )

        self._validate_network_policy(effective_config, backend)

        with self._vm_operation_guard(effective_config.vm_id, "create --name"):
            return await self._async_create_claimed(effective_config, backend)

    async def _async_create_claimed(self, effective_config: VMConfig, backend: str) -> VMInfo:
        """Keep creation, network setup and rollback under one lifecycle claim."""
        async with self._async_vm_create_lock(effective_config.vm_id):
            self._ensure_vm_id_available(effective_config.vm_id)
            managed_disk_path = self._managed_disk_path_for_create(effective_config, backend)
            managed_disk_existed = (
                managed_disk_path.exists() if managed_disk_path is not None else False
            )
            managed_disk_was_saved = managed_disk_existed and (
                managed_disk_path is not None
                and self._retained_marker_path(managed_disk_path).exists()
            )
            if (
                managed_disk_existed
                and not managed_disk_was_saved
                and not await asyncio.to_thread(self._disk_owner_gone_and_kept, managed_disk_path)
            ):
                # An unmarked disk still belongs to a computer, possibly one
                # tracked only in another SDK process's in-memory inventory.
                # Only a disk kept on purpose may be picked up again.
                raise VMAlreadyExistsError(effective_config.vm_id)
            previous_owner = self._read_disk_owner_bytes(managed_disk_path)
            firmware_state = self.data_dir / "firmware" / effective_config.vm_id
            firmware_existed = firmware_state.exists()
            macos_bundle = (
                effective_config.macos_machine.bundle_path
                if effective_config.macos_machine is not None
                else None
            )
            macos_bundle_existed = macos_bundle.exists() if macos_bundle is not None else False
            vm_record_created = False
            managed_disk_backup: list[tuple[Path, Path]] = []
            if managed_disk_existed and (
                effective_config.disk_size_mib is not None or effective_config.grow_filesystem
            ):
                assert managed_disk_path is not None
                managed_disk_backup = await asyncio.to_thread(
                    self._backup_existing_managed_disk,
                    managed_disk_path,
                )
            try:
                if effective_config.guest_os is GuestOS.MACOS:
                    await asyncio.to_thread(self._materialize_macos_bundle, effective_config)
                else:
                    effective_config = await self._async_materialize_rootfs(effective_config)

                logger.info(
                    "Creating VM (async): %s (backend=%s, disk_mode=%s)",
                    effective_config.vm_id,
                    backend,
                    effective_config.disk_mode,
                )

                self.state.create_vm(effective_config)
                vm_record_created = True
                self._write_disk_owner(managed_disk_path, effective_config)
                # See create(): clear the mark only once a row owns the disk.
                if managed_disk_path is not None:
                    self._clear_retained_marker(managed_disk_path)
                if effective_config.guest_os is not GuestOS.MACOS:
                    effective_config = await asyncio.to_thread(
                        self._resize_materialized_rootfs,
                        effective_config,
                    )
                    # Firmware materialization is a small file copy — synchronous is fine.
                    self._materialize_firmware(effective_config)
                await asyncio.to_thread(
                    self._discard_existing_managed_disk_backup,
                    managed_disk_backup,
                )
            except BaseException:
                # See create(): Ctrl-C must not strand an unreferenced disk.
                await asyncio.to_thread(
                    self._restore_existing_managed_disk_backup,
                    managed_disk_backup,
                )
                if vm_record_created:
                    with suppress(Exception):
                        self.state.delete_vm(effective_config.vm_id)
                self._cleanup_unpersisted_managed_disk(
                    managed_disk_path,
                    existed_before=managed_disk_existed,
                )
                self._restore_retained_marker(managed_disk_path, managed_disk_was_saved)
                self._restore_disk_owner(managed_disk_path, previous_owner)
                self._cleanup_unpersisted_firmware(
                    effective_config.vm_id,
                    existed_before=firmware_existed,
                )
                if macos_bundle is not None and not macos_bundle_existed and macos_bundle.is_dir():
                    await asyncio.to_thread(shutil.rmtree, macos_bundle, True)
                raise

        try:
            if backend == BACKEND_VZ:
                logger.info("VM created (async): %s (backend=vz)", effective_config.vm_id)
                return self.state.get_vm(effective_config.vm_id)

            channel_resolution = self._resolve_control_channel_for_config(effective_config, backend)

            if self._is_bridge_attachment(effective_config):
                await asyncio.to_thread(
                    self._validate_bridge_mode,
                    effective_config,
                    backend,
                    channel_resolution,
                )
                bridge_name = effective_config.network_attachment.bridge
                assert bridge_name is not None
                tap_name = self.state.reserve_tap_name(
                    effective_config.vm_id,
                    mode="bridge",
                    bridge_name=bridge_name,
                )
                network_config = NetworkConfig(
                    mode="bridge",
                    bridge=bridge_name,
                    tap_device=tap_name,
                    guest_mac=self.network.generate_bridge_mac(tap_name),
                )
                vm_info = self.state.update_vm(
                    effective_config.vm_id,
                    network=network_config,
                )
                vm_info = self._maybe_enable_vsock(effective_config, backend, vm_info)
                user = os.environ.get("USER", "root")
                await self.network.async_prepare_bridged_tap(
                    tap_name,
                    bridge_name,
                    effective_config.vm_id,
                    user=user,
                )
                logger.info(
                    "VM created (bridge, async): %s (bridge=%s, TAP=%s)",
                    effective_config.vm_id,
                    bridge_name,
                    tap_name,
                )
                return vm_info

            ssh_forward_required = self._should_reserve_ssh_forward(
                effective_config,
                backend,
                resolution=channel_resolution,
            )
            ssh_host_port = (
                self._reserve_available_ssh_port(effective_config.vm_id)
                if ssh_forward_required
                else None
            )

            if not self._uses_host_tap_networking(effective_config, backend):
                mac_seed = ((ssh_host_port or SSH_PORT_START) % 65534) + 1
                guest_mac = self.network.generate_mac(mac_seed)
                guest_ip, gateway_ip, netmask = _usernet_addresses(backend, effective_config.vm_id)
                network_config = NetworkConfig(
                    guest_ip=guest_ip,
                    gateway_ip=gateway_ip,
                    netmask=netmask,
                    tap_device="usernet",
                    guest_mac=guest_mac,
                    ssh_host_port=ssh_host_port,
                )
                vm_info = self.state.update_vm(effective_config.vm_id, network=network_config)
                vm_info = self._maybe_enable_vsock(effective_config, backend, vm_info)
                return vm_info

            # --- NAT TAP mode (async) ---
            # Firecracker networking (async)
            guest_ip = self.state.allocate_ip(effective_config.vm_id, "pending")
            vm_number = ip_to_pool_index(guest_ip)
            tap_name = f"tap{vm_number}"
            self.state.update_ip_lease_tap(effective_config.vm_id, tap_name)
            user = os.environ.get("USER", "root")
            await self.network.async_prepare_tap_device(tap_name, user=user, netmask="32")
            await self.network.async_add_route(guest_ip, tap_name)
            await self._async_setup_policy_network(effective_config, tap_name, guest_ip)

            if ssh_host_port is not None:
                await self.network.async_setup_ssh_port_forward(
                    vm_id=effective_config.vm_id,
                    guest_ip=guest_ip,
                    host_port=ssh_host_port,
                )

            guest_mac = self.network.generate_mac(vm_number)
            network_config = NetworkConfig(
                guest_ip=guest_ip,
                gateway_ip=self.network.host_ip,
                tap_device=tap_name,
                guest_mac=guest_mac,
                ssh_host_port=ssh_host_port,
            )
            vm_info = self.state.update_vm(effective_config.vm_id, network=network_config)

            vm_info = self._maybe_enable_vsock(effective_config, backend, vm_info)

            return vm_info

        except BaseException as e:
            # See create(): roll back on Ctrl-C too.
            logger.error("Failed to create VM %s: %s", effective_config.vm_id, e)
            await self._async_cleanup_resources(
                effective_config.vm_id,
                preserve_managed_disk=managed_disk_existed,
            )
            self._restore_retained_marker(managed_disk_path, managed_disk_was_saved)
            self._restore_disk_owner(managed_disk_path, previous_owner)
            with suppress(Exception):
                self.state.delete_vm(effective_config.vm_id)
            raise

    async def async_start(
        self,
        vm_id: str,
        boot_timeout: float = 30.0,
    ) -> VMInfo:
        """Async version of :meth:`start`."""
        if not vm_id:
            raise ValueError("vm_id cannot be empty")

        with self._vm_operation_guard(vm_id, "start"):
            return await self._async_start_claimed(vm_id, boot_timeout)

    async def _async_start_claimed(self, vm_id: str, boot_timeout: float) -> VMInfo:
        """Async launch under the same claim used by synchronous callers."""
        logger.info("Starting VM (async): %s", vm_id)

        vm_info = self.state.get_vm(vm_id)
        self._check_pending_launch(vm_id)

        if vm_info.status not in (VMState.CREATED, VMState.STOPPED):
            raise CelestoError(
                f"Cannot start computer in state '{vm_info.status.value}'",
                {"vm_id": vm_id, "current_status": vm_info.status.value},
            )

        if vm_info.network is None and vm_info.config.guest_os is not GuestOS.MACOS:
            raise CelestoError("Computer has no network configuration", {"vm_id": vm_id})

        self._check_workspace_mounts(vm_info)

        backend = self._backend_for_vm(vm_info)
        if backend == BACKEND_QEMU and vm_id in self._qemu_console_relays:
            await self._async_close_runtime_log(vm_id, backend, vm_info.control_socket_path)
        await _await_claimed_worker(
            asyncio.to_thread(self._prepare_execution_policy, vm_info, backend)
        )

        if backend == BACKEND_VZ:
            self._enforce_macos_concurrency_limit(vm_id)

        # Bridge mode: revalidate every dependency and repair the owned TAP.
        if vm_info.network is not None and vm_info.network.mode == "bridge":
            await asyncio.to_thread(
                self._ensure_bridge_ready,
                vm_id,
                vm_info.network,
                config=vm_info.config,
                backend=backend,
            )

        if backend == BACKEND_QEMU:
            self._check_qemu_slirp_host_forward_ports(vm_info)
        log_path = self.data_dir / f"{vm_id}.log"
        adapter = self._runtime_adapter_for_backend(backend)
        try:
            vm_info = self._prepare_public_egress(vm_info)
            cancelled = False
            # Runtime startup can outlive cancellation of its caller. Keep the
            # operation claim until its result is recorded and cleanup finishes.
            launch_task = asyncio.create_task(
                adapter.async_start(vm_info, log_path=log_path, boot_timeout=boot_timeout)
            )
            while True:
                try:
                    launch = await asyncio.shield(launch_task)
                    break
                except asyncio.CancelledError:
                    if launch_task.cancelled():
                        raise
                    cancelled = True
            if vm_id in self._public_egress:
                self._unrecorded_public_launches[vm_id] = vm_info.model_copy(
                    update={
                        "status": launch.status,
                        "pid": launch.pid,
                        "control_socket_path": launch.control_socket_path,
                        "display": launch.display,
                    }
                )
            vm_info = self.state.update_vm(
                vm_id,
                status=launch.status,
                pid=launch.pid,
                control_socket_path=launch.control_socket_path,
                display=launch.display,
            )
        except Exception as e:
            logger.error("Failed to start VM %s: %s", vm_id, e)
            pending = self._unrecorded_public_launches.get(vm_id)
            try:
                if pending is not None:
                    await adapter.async_stop(pending, timeout=10.0)
                    self._unrecorded_public_launches[vm_id] = pending.model_copy(
                        update={"status": VMState.ERROR, "pid": None, "control_socket_path": None}
                    )
                self._stop_public_egress(vm_id)
                self.state.update_vm(
                    vm_id,
                    status=VMState.ERROR,
                    clear_pid=True,
                    clear_socket_path=True,
                    clear_display=True,
                )
                await self._async_close_runtime_log(vm_id, backend, vm_info.control_socket_path)
                self._clear_pending_launch(vm_id)
            except Exception as cleanup_error:
                _note_cleanup_failure(e, cleanup_error)
            raise

        if cancelled:
            # A failed stop must retain the recorded PID so cleanup can be retried.
            stop_task = asyncio.create_task(self._async_stop_claimed(vm_id, 10.0))
            while True:
                try:
                    await asyncio.shield(stop_task)
                    break
                except asyncio.CancelledError:
                    if stop_task.cancelled():
                        raise
            raise asyncio.CancelledError
        self._clear_pending_launch(vm_id)
        logger.info(
            "VM started (async): %s (backend=%s, PID: %d)",
            vm_id,
            backend,
            launch.pid,
        )
        return vm_info

    async def async_stop(self, vm_id: str, timeout: float = 10.0) -> VMInfo:
        """Async version of :meth:`stop`."""
        if not vm_id:
            raise ValueError("vm_id cannot be empty")

        with self._vm_operation_guard(vm_id, "stop"):
            return await self._async_stop_claimed(vm_id, timeout)

    async def _async_stop_claimed(self, vm_id: str, timeout: float) -> VMInfo:
        logger.info("Stopping VM (async): %s", vm_id)

        pending = self._unrecorded_public_launches.get(vm_id)
        vm_info = pending or self.state.get_vm(vm_id)

        needs_stop = self._runtime_needs_stop(vm_info)
        if not needs_stop and pending is None:
            if vm_info.status == VMState.STOPPED or (
                vm_info.status == VMState.ERROR and vm_id in self._qemu_console_relays
            ):
                await self._async_close_runtime_log(
                    vm_id, self._backend_for_vm(vm_info), vm_info.control_socket_path
                )
            logger.warning("VM %s is not running (status: %s)", vm_id, vm_info.status)
            return vm_info

        backend = self._backend_for_vm(vm_info)
        stopped_status = VMState.ERROR if vm_info.status == VMState.ERROR else VMState.STOPPED
        if needs_stop or (
            backend == BACKEND_QEMU
            and pending is not None
            and pending.control_socket_path is not None
        ):
            await self._runtime_adapter_for_backend(backend).async_stop(vm_info, timeout=timeout)
        if pending is not None:
            self._unrecorded_public_launches[vm_id] = vm_info.model_copy(
                update={"status": stopped_status, "pid": None, "control_socket_path": None}
            )
        self._stop_public_egress(vm_id)
        control_socket_path = vm_info.control_socket_path
        try:
            vm_info = self.state.update_vm(
                vm_id,
                status=stopped_status,
                clear_pid=True,
                clear_socket_path=True,
                clear_display=True,
            )
        except Exception as persistence_error:
            try:
                await self._async_close_runtime_log(vm_id, backend, control_socket_path)
            except Exception as cleanup_error:
                _note_cleanup_failure(persistence_error, cleanup_error)
            raise
        await self._async_close_runtime_log(vm_id, backend, control_socket_path)
        self._clear_pending_launch(vm_id)
        logger.info("VM stopped (async): %s (backend=%s)", vm_id, backend)
        return vm_info

    async def async_delete(self, vm_id: str) -> None:
        """Async version of :meth:`delete`."""
        _validate_cleanup_id(vm_id)

        with self._vm_operation_guard(vm_id, "delete"):
            await self._async_delete_claimed(vm_id)

    async def _async_delete_claimed(self, vm_id: str) -> None:
        logger.info("Deleting VM (async): %s", vm_id)

        if vm_id in self._unrecorded_public_launches:
            await self._async_stop_claimed(vm_id, 10.0)
        try:
            vm_info = self.state.get_vm(vm_id)
        except VMNotFoundError:
            await self._async_cleanup_resources(vm_id)
            raise

        if self._runtime_needs_stop(vm_info):
            await self._async_stop_claimed(vm_id, 10.0)

        self._stop_public_egress(vm_id)
        await asyncio.to_thread(self._delete_macos_bundle, vm_info)

        require_bridge_cleanup = (
            vm_info.network is not None and vm_info.network.mode == "bridge"
        ) or (
            (tap_alloc := self.state.get_tap_allocation(vm_id)) is not None
            and tap_alloc[1] == "bridge"
        )
        await self._async_cleanup_resources(
            vm_id,
            require_bridge_cleanup=require_bridge_cleanup,
        )
        self.state.delete_vm(vm_id)
        logger.info("VM deleted (async): %s", vm_id)

    # ------------------------------------------------------------------
    # Async private helpers
    # ------------------------------------------------------------------

    async def _async_materialize_rootfs(self, config: VMConfig) -> VMConfig:
        """Async version of :meth:`_materialize_rootfs`."""
        assert config.rootfs_path is not None  # macOS materializes its machine bundle instead.
        if config.effective_rootfs_format == "qcow2":
            _reject_external_qcow2_files(config.rootfs_path)
        if config.disk_mode == "shared":
            return config

        backend = self._backend_for_config(config)
        materialized_format = self._materialized_rootfs_format(config, backend)
        instance_rootfs = self._instance_disk_path(config.vm_id, backend, materialized_format)
        if not instance_rootfs.exists():
            logger.info(
                "Creating isolated disk (async) for VM %s from %s -> %s",
                config.vm_id,
                config.rootfs_path,
                instance_rootfs,
            )
            if backend == BACKEND_QEMU and materialized_format == "qcow2":
                await self._async_create_qemu_overlay_disk(
                    config.rootfs_path,
                    instance_rootfs,
                    backing_format=config.qemu_rootfs_format,
                    subclusters=_qcow2_subclusters(config),
                )
            else:
                await self._async_copy_with_reflink(config.rootfs_path, instance_rootfs)

        return config.model_copy(
            update={"rootfs_path": instance_rootfs, "rootfs_format": materialized_format}
        )

    async def _async_create_qemu_overlay_disk(
        self,
        base_path: Path,
        overlay_path: Path,
        *,
        backing_format: str | None = None,
        subclusters: bool = False,
    ) -> None:
        """Async version of :meth:`_create_qemu_overlay_disk`."""
        from celesto.utils import async_run_command

        qemu_img = self._find_qemu_img_binary()
        if qemu_img is None:
            raise CelestoError("QEMU backend requires qemu-img to create overlay disks")

        overlay_path.parent.mkdir(parents=True, exist_ok=True)
        base_format = backing_format or ("qcow2" if base_path.suffix == ".qcow2" else "raw")
        if base_format == "qcow2":
            _reject_external_qcow2_files(base_path)
        await async_run_command(
            [
                str(qemu_img),
                "create",
                "-f",
                "qcow2",
                "-b",
                str(base_path.resolve()),
                "-F",
                base_format,
                *_qcow2_overlay_options(subclusters),
                str(overlay_path),
            ],
            use_sudo=False,
        )

    async def _async_copy_with_reflink(self, source_path: Path, target_path: Path) -> None:
        """Async version of :meth:`_copy_with_reflink`."""
        await asyncio.to_thread(self._copy_with_reflink, source_path, target_path)

    async def _async_unlink_socket(self, socket_path: Path) -> None:
        """Async version of :meth:`_unlink_socket`."""
        from celesto.utils import async_run_command

        try:
            socket_path.unlink()
            return
        except FileNotFoundError:
            return
        except PermissionError:
            result = await async_run_command(
                ["rm", "-f", str(socket_path)],
                check=False,
            )
            if result.returncode != 0:
                raise CelestoError(f"Failed to remove stale socket: {socket_path}") from None

    async def _async_start_libkrun(
        self,
        vm_info: VMInfo,
        log_path: Path,
    ) -> asyncio.subprocess.Process:
        """Async version of :meth:`_start_libkrun`."""
        if not self._find_libkrun_library():
            raise CelestoError(
                f"Cannot start computer '{vm_info.vm_id}' because libkrun is not ready; "
                f"run 'celesto doctor --backend libkrun', then run "
                f"'celesto computer start {vm_info.vm_id}'."
            )

        config_path = self._write_libkrun_config(vm_info, self._build_libkrun_config(vm_info))
        cmd = [sys.executable, "-m", "celesto.runtime._libkrun_launcher", str(config_path)]

        logger.debug("Async starting libkrun: %s", " ".join(shlex.quote(part) for part in cmd))
        log_file = _open_runtime_log(log_path)

        try:
            process = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=log_file,
                stderr=asyncio.subprocess.STDOUT,
                start_new_session=True,
            )
        except Exception:
            log_file.close()
            raise

        key = f"libkrun:{vm_info.vm_id}"
        self._log_files[key] = log_file
        logger.debug("Async started libkrun: PID=%d, vm_id=%s", process.pid, vm_info.vm_id)

        async def _close_log_when_done() -> None:
            try:
                await process.wait()
            finally:
                try:
                    log_file.close()
                finally:
                    self._log_files.pop(key, None)

        task = asyncio.create_task(_close_log_when_done())
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return process

    async def _async_cleanup_resources(
        self,
        vm_id: str,
        *,
        preserve_managed_disk: bool = False,
        require_bridge_cleanup: bool = False,
    ) -> None:
        """Async version of :meth:`_cleanup_resources`."""
        _validate_cleanup_id(vm_id)
        vm_info = self._vm_info_for_cleanup(vm_id)
        try:
            await self._async_cleanup_host_resources(
                vm_id,
                vm_info,
                require_bridge_cleanup=require_bridge_cleanup,
            )
        except Exception as e:
            logger.warning("Error during async cleanup for %s: %s", vm_id, e)
            if require_bridge_cleanup or vm_id in self._qemu_console_relays:
                # See :meth:`_cleanup_resources`: the row and disk must
                # survive so a later delete can retry pending cleanup.
                raise
        await asyncio.to_thread(
            self._cleanup_vm_artifacts,
            vm_id,
            vm_info,
            preserve_managed_disk=preserve_managed_disk,
        )

    async def _async_cleanup_host_resources(
        self,
        vm_id: str,
        vm_info: VMInfo | None,
        *,
        require_bridge_cleanup: bool = False,
    ) -> None:
        """Async version of :meth:`_cleanup_host_resources`."""
        backend = self.backend
        if vm_info is not None:
            with suppress(CelestoError):
                backend = self._backend_for_vm(vm_info)

        if vm_id in self._qemu_console_relays:
            await self._async_close_runtime_log(vm_id, BACKEND_QEMU)
        lease = self.state.get_ip_lease(vm_id)

        tap_alloc = self.state.get_tap_allocation(vm_id)

        ssh_host_port: int | None = None
        guest_ip: str | None = lease[0] if lease else None
        if vm_info and vm_info.network:
            ssh_host_port = vm_info.network.ssh_host_port
            guest_ip = vm_info.network.guest_ip
        else:
            ssh_host_port = self.state.get_ssh_port(vm_id)

        is_bridge = (
            vm_info is not None and vm_info.network is not None and vm_info.network.mode == "bridge"
        ) or (tap_alloc is not None and tap_alloc[1] == "bridge")

        # See the sync cleanup path for the TAP-vs-slirp rationale.
        if vm_info is not None:
            uses_tap = self._uses_host_tap_networking(vm_info.config, backend)
        else:
            uses_tap = lease is not None or tap_alloc is not None

        if is_bridge:
            tap_device = tap_alloc[0] if tap_alloc else None
            if tap_device is None and vm_info is not None and vm_info.network is not None:
                tap_device = vm_info.network.tap_device
            if tap_device:
                try:
                    await self.network.async_cleanup_bridged_tap(tap_device, vm_id)
                except BridgeTapOwnershipError as exc:
                    logger.warning(
                        "Did not remove foreign bridge interface %s for %s: %s",
                        tap_device,
                        vm_id,
                        exc,
                    )
                    if tap_alloc:
                        self.state.release_tap_name(vm_id)
                except Exception:
                    if require_bridge_cleanup:
                        raise
                    logger.warning(
                        "Could not remove owned bridge interface %s for %s; "
                        "retaining its reservation",
                        tap_device,
                        vm_id,
                    )
                else:
                    if tap_alloc:
                        self.state.release_tap_name(vm_id)
        else:
            if uses_tap and ssh_host_port is not None and guest_ip:
                with suppress(Exception):
                    await self.network.async_cleanup_ssh_port_forward(
                        vm_id=vm_id,
                        guest_ip=guest_ip,
                        host_port=ssh_host_port,
                    )

            with suppress(Exception):
                await self.network.async_cleanup_all_local_port_forwards(vm_id)

            if lease:
                _, tap_device = lease

                if uses_tap:
                    with suppress(Exception):
                        await self.network.async_remove_egress_rules(tap_device)
                    with self._cleanup_step(vm_id, "remove host network rules"):
                        await self.network.async_cleanup_nat_rules(tap_device)
                    with self._cleanup_step(vm_id, "remove the host network device"):
                        await self.network.async_cleanup_tap(tap_device)
                    with self._cleanup_step(vm_id, "remove network policy"):
                        await self.network.async_remove_network_policy(tap_device)

                with self._cleanup_step(vm_id, "release the IP address"):
                    self.state.release_ip(vm_id)

        if ssh_host_port is not None and not is_bridge:
            with self._cleanup_step(vm_id, "release the SSH port"):
                self.state.release_ssh_port(vm_id)

        for socket_path in (
            self.socket_dir / f"fc-{vm_id}.sock",
            self.socket_dir / f"qmp-{vm_id}.sock",
        ):
            if socket_path.exists():
                with self._cleanup_step(vm_id, "remove the control socket"):
                    await self._async_unlink_socket(socket_path)

        self._close_runtime_log(vm_id, BACKEND_FIRECRACKER)
        await self._async_close_runtime_log(vm_id, BACKEND_QEMU)
        self._close_runtime_log(vm_id, BACKEND_LIBKRUN)
        self._close_runtime_log(vm_id, BACKEND_VZ)
