"""Inherited TAP capability regressions, designed before repair.

Failure inventory: supported virtio headers are dropped on attachment; an older
kernel's failed feature query prevents the existing TAP fallback; ioctl failure
leaks its descriptor. The snapshot compatibility journey runs in real-KVM E2E.
"""

import errno
import os
import struct
import sys

import pytest

from celesto.runtime._qemu_tap import open_qemu_tap

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux TAP ioctl contract")


@pytest.mark.parametrize("features", [0, 0x4000, None])
def test_tap_preserves_supported_vnet_headers_and_old_kernel_fallback(
    monkeypatch: pytest.MonkeyPatch, features: int | None
) -> None:
    import fcntl

    descriptor = os.open("/dev/null", os.O_RDWR | os.O_CLOEXEC)
    requests = []
    monkeypatch.setattr("celesto.runtime._qemu_tap.os.open", lambda *_args: descriptor)
    monkeypatch.setattr("celesto.runtime._qemu_tap.socket.if_nametoindex", lambda _name: 42)

    def ioctl(fd, operation, argument):
        assert fd == descriptor
        requests.append((operation, argument))
        if operation == 0x800454CF:  # TUNGETFEATURES
            if features is None:
                raise OSError(errno.EINVAL, "old kernel")
            return struct.pack("I", features)
        assert operation == 0x400454CA  # TUNSETIFF
        assert struct.unpack("16sH22x", argument) == (
            b"tap42" + b"\0" * 11,
            0x0002 | 0x1000 | (0x4000 if features else 0),
        )
        return argument

    monkeypatch.setattr(fcntl, "ioctl", ioctl)
    try:
        assert open_qemu_tap("tap42") == descriptor
        assert [op for op, _ in requests] == [0x800454CF, 0x400454CA]
        assert not os.get_inheritable(descriptor)
    finally:
        os.close(descriptor)
