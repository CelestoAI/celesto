"""Open an existing TAP before entering the per-VM QEMU role."""

from __future__ import annotations

import os
import re
import socket
import struct

from celesto.exceptions import CelestoError


def open_qemu_tap(name: str) -> int:
    """Attach the trusted launcher's handle to its existing Linux TAP.

    Opening by name remains outside the confined QEMU process. The pool creates
    the interface under its existing network ownership contract first; this
    function does not configure addresses, routes, persistence or ownership.
    """
    import fcntl

    if not re.fullmatch(r"[A-Za-z0-9_-]{1,15}", name):
        raise CelestoError("Invalid QEMU network interface identity.")
    original_index = socket.if_nametoindex(name)
    fd = os.open("/dev/net/tun", os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        if fd < 3:
            duplicate = fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, 3)
            os.close(fd)
            fd = duplicate
        flags = 0x0002 | 0x1000  # IFF_TAP | IFF_NO_PI
        try:
            features = struct.unpack("I", fcntl.ioctl(fd, 0x800454CF, struct.pack("I", 0)))[0]
        except OSError:
            features = 0  # Match QEMU's fallback for kernels without TUNGETFEATURES.
        flags |= features & 0x4000  # IFF_VNET_HDR, also needed by existing memory snapshots.
        # Linux TUNSETIFF. A nonprivileged pool user can
        # attach only to a persistent TAP whose existing owner permits it.
        request = struct.pack("16sH22x", name.encode("ascii"), flags)
        result = fcntl.ioctl(fd, 0x400454CA, request)
        actual_name = result[:16].split(b"\0", 1)[0].decode("ascii")
        if actual_name != name or socket.if_nametoindex(name) != original_index:
            raise CelestoError("QEMU network interface changed during launch.")
        return fd
    except BaseException:
        os.close(fd)
        raise
