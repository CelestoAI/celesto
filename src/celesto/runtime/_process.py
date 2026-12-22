"""The process operations shared by Python and guarded native QEMU owners."""

from __future__ import annotations

import sys
from typing import Protocol

# The foundation prepares ownership; QEMU routing and activation are follow-up work.
_NATIVE_PROCESS_ENABLED = False


class ProcessHandle(Protocol):
    @property
    def pid(self) -> int: ...

    @property
    def returncode(self) -> int | None: ...

    def poll(self) -> int | None: ...

    def wait(self, timeout: float | None = None) -> int: ...

    def terminate(self) -> None: ...

    def kill(self) -> None: ...


def native_available() -> bool:
    """Old compatible core wheels select Python before any process is launched."""
    if sys.platform != "linux":
        return False
    try:
        from celesto_core import process
    except ImportError:
        return False
    return process.available()


def use_native_process(*, eligible: bool, required: bool = False) -> bool:
    """Select before launch; required is for forced-native tests, never a retry.

    QEMU caller qualification must preserve the merged #733 contract. This helper
    does not yet route a production launch. No in-flight owner is switched.
    """
    if not eligible:
        if required:
            raise RuntimeError("This launch is not eligible for native process ownership")
        return False
    if not required and not _NATIVE_PROCESS_ENABLED:
        return False
    if not native_available():
        if required:
            raise RuntimeError(
                "Native process support is unavailable on this platform, kernel, or core wheel"
            )
        return False
    return True
