"""Own one detached Linux child, with Popen-compatible status and timed waits."""

from __future__ import annotations

import math
import os
import subprocess
import sys
from collections.abc import Mapping, Sequence
from typing import Any

from . import _ffi
from .errors import CoreUnavailableError


def available() -> bool:
    """Check wheel and kernel support before any launch side effects."""
    if sys.platform != "linux":
        return False
    probe = getattr(_ffi, "has_native_process", None)
    return bool(probe and probe())


class Process:
    """A single native child owner; dropping it leaves the child alive and reaped.

    No pipes, shell, Python child callbacks, communicate or context-manager kill
    policy. The caller owns its log/console and allowlisted descriptors. Native
    waits release the GIL. Another manager may recover by the existing PID.
    """

    args: list[str]
    _owner: Any

    def __init__(self) -> None:
        raise TypeError("Use Process.spawn() to create a process owner")

    @classmethod
    def spawn(
        cls,
        args: Sequence[str],
        *,
        output_fd: int,
        env: Mapping[str, str] | None = None,
        cwd: str | os.PathLike[str] | None = None,
        pass_fds: Sequence[int] = (),
    ) -> Process:
        """Launch exactly once with stdin EOF, merged output and a new session.

        Requires an absolute executable. All other descriptors close at exec
        except pass_fds. A launch error is final; never retry it with another owner.
        """
        if not available():
            raise CoreUnavailableError(
                "Native process launch is unavailable on this platform, kernel, or core wheel."
            )
        argv = list(args)
        result = object.__new__(cls)
        result.args = argv
        owner = _ffi._Process.spawn(
            argv,
            output_fd,
            None if env is None else list(env.items()),
            None if cwd is None else os.fspath(cwd),
            list(pass_fds),
        )
        result._owner = owner
        try:
            owner.check_launch()
        except OSError as error:
            raise ProcessLaunchError(error, result) from error
        return result

    @property
    def pid(self) -> int:
        return int(self._owner.pid)

    @property
    def returncode(self) -> int | None:
        code = self._owner.returncode
        return None if code is None else int(code)

    def poll(self) -> int | None:
        code = self._owner.poll()
        return None if code is None else int(code)

    def wait(self, timeout: float | None = None) -> int:
        """Wait without killing; timeout raises the standard TimeoutExpired."""
        if timeout is not None and not math.isfinite(timeout):
            raise ValueError("timeout must be finite")
        code = self._owner.wait(None if timeout is None else max(0.0, timeout))
        if code is None:
            assert timeout is not None
            raise subprocess.TimeoutExpired(self.args, timeout)
        return int(code)

    def terminate(self) -> None:
        self._owner.terminate()

    def kill(self) -> None:
        self._owner.kill()


class ProcessLaunchError(OSError):
    """Spawned child whose pidfd receipt failed; recover through ``process``.

    Do not relaunch. This exception retains the selected owner and PID, including
    the queued identity descriptor. Its operations retry receipt after capacity
    returns; dropping it detaches through the same native reaper.
    """

    def __init__(self, error: OSError, process: Process) -> None:
        super().__init__(*error.args)
        self.process = process


__all__ = ["Process", "ProcessLaunchError", "available"]
