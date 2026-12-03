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
    """Probe current wheel, kernel and policy support without starting a child."""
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
        result._owner = None
        launch_error = None
        try:
            # Native code publishes a preallocated handle into result before
            # releasing the GIL, then installs its child before reacquiring it.
            _ffi._Process.spawn(
                argv,
                output_fd,
                None if env is None else list(env.items()),
                None if cwd is None else os.fspath(cwd),
                list(pass_fds),
                result,
            )
            # Native I/O failures are returned separately from Python exceptions
            # raised by signal/profile handlers, even when those are OSErrors.
            launch_error = result._owner.check_launch_error()
            if launch_error is not None:
                if result._owner.returncode is None:
                    raise ProcessLaunchError(launch_error, result) from launch_error
                raise launch_error
            return result
        except BaseException as error:
            if result._owner is not None and result._owner.started and error is not launch_error:
                # Keep KeyboardInterrupt/SystemExit (and the original instance)
                # without invoking custom exception attribute setters. The
                # recovery reference belongs to this exception, not a registry.
                BaseException.__dict__["__dict__"].__get__(error, BaseException)["process"] = result
            raise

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
    its atomic pidfd. Poll, wait and signal remain available even when descriptor
    receipt fails; dropping it detaches through the same native reaper.
    """

    def __init__(self, error: OSError, process: Process) -> None:
        super().__init__(*error.args)
        self.process = process


__all__ = ["Process", "ProcessLaunchError", "available"]
