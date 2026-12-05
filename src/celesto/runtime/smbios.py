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

"""SMBIOS tables for the QEMU x86_64 microvm machine.

QEMU builds SMBIOS tables only for its PC machines (pc, q35): on microvm
``-smbios`` is accepted and ignored, and SeaBIOS falls back to legacy tables
that name the vendor "Bochs". SeaBIOS first looks for the two fw_cfg files
QEMU's PC machines provide, ``etc/smbios/smbios-anchor`` and
``etc/smbios/smbios-tables``. This module builds those two files, so a microvm
guest reads the vendor its ``QemuIdentityOptions`` names. SeaBIOS places the
tables in guest memory and fixes up the entry point's address and checksum.

Only the structures Linux exposes under ``/sys/class/dmi/id`` are built
(BIOS, system, baseboard, chassis), one processor record (``lscpu`` prints its
manufacturer as "BIOS Vendor ID" whenever any SMBIOS exists), the System Boot
record and the end-of-table marker. Memory structures are left out: the kernel
sizes memory from e820, not SMBIOS.
"""

from __future__ import annotations

import struct

from celesto.types import QemuIdentityOptions

# SMBIOS 3.0 (64-bit) entry point, SMBIOS spec DSP0134 section 5.2.2.
_ENTRY_POINT_LENGTH = 0x18
_SMBIOS_MAJOR, _SMBIOS_MINOR = 3, 0
# Fixed, so one identity always yields the same bytes (and the same files).
BIOS_RELEASE_DATE = "01/01/2026"
# Handles follow QEMU's numbering for the same structures.
_CHASSIS_HANDLE = 0x0300


def _structure(kind: int, handle: int, formatted: bytes, strings: list[str]) -> bytes:
    """One structure: its formatted area, then its string set."""
    header = struct.pack("<BBH", kind, 4 + len(formatted), handle)
    if not strings:
        return header + formatted + b"\0\0"
    return header + formatted + b"".join(s.encode("ascii") + b"\0" for s in strings) + b"\0"


class _Strings:
    """A structure's string set: each non-empty value gets the next 1-based index."""

    def __init__(self) -> None:
        self.values: list[str] = []

    def ref(self, value: str | None) -> int:
        if not value:
            return 0
        self.values.append(value)
        return len(self.values)


def _bios(identity: QemuIdentityOptions) -> bytes:
    s = _Strings()
    formatted = struct.pack(
        "<BBHBBQBBBBBB",
        s.ref(identity.smbios_manufacturer),  # vendor
        s.ref(identity.smbios_version),  # BIOS version
        0xE800,  # BIOS starting address segment
        s.ref(BIOS_RELEASE_DATE),
        0,  # ROM size
        1 << 3,  # BIOS characteristics are not supported
        0,  # characteristics extension byte 1
        1 << 4,  # extension byte 2: the tables describe a virtual machine
        0xFF,  # system BIOS major release: not supported
        0xFF,  # system BIOS minor release
        0xFF,  # embedded controller major release: none
        0xFF,  # embedded controller minor release
    )
    return _structure(0, 0x0000, formatted, s.values)


def _system(identity: QemuIdentityOptions) -> bytes:
    s = _Strings()
    manufacturer = s.ref(identity.smbios_manufacturer)
    product = s.ref(identity.smbios_product)
    version = s.ref(identity.smbios_version)
    formatted = struct.pack(
        "<BBBB16sBBB",
        manufacturer,
        product,
        version,
        0,  # serial number: unset
        bytes(16),  # UUID: all zero, "present but not set", as QEMU gives without -uuid
        0x06,  # wake-up type: power switch
        0,  # SKU: unset
        s.ref(identity.smbios_manufacturer),  # family
    )
    return _structure(1, 0x0100, formatted, s.values)


def _baseboard(identity: QemuIdentityOptions) -> bytes:
    s = _Strings()
    formatted = struct.pack(
        "<BBBBBBBHBB",
        s.ref(identity.smbios_manufacturer),
        s.ref(identity.smbios_product),
        s.ref(identity.smbios_version),
        0,  # serial number
        0,  # asset tag
        0x01,  # feature flags: hosting board
        0,  # location in chassis
        _CHASSIS_HANDLE,
        0x0A,  # board type: motherboard
        0,  # contained object handles
    )
    return _structure(2, 0x0200, formatted, s.values)


def _chassis(identity: QemuIdentityOptions) -> bytes:
    s = _Strings()
    manufacturer = s.ref(identity.smbios_manufacturer)
    formatted = struct.pack(
        "<BBBBBBBBBIBBBBB",
        manufacturer,
        0x01,  # chassis type: other
        s.ref(identity.smbios_version),
        0,  # serial number
        0,  # asset tag
        0x03,  # boot-up state: safe
        0x03,  # power supply state: safe
        0x03,  # thermal state: safe
        0x02,  # security status: unknown
        0,  # OEM-defined
        0,  # height
        0,  # power cords
        0,  # contained elements
        0,  # contained element record length
        0,  # SKU
    )
    return _structure(3, _CHASSIS_HANDLE, formatted, s.values)


def _processor(identity: QemuIdentityOptions) -> bytes:
    """One processor record. Speeds and counts are 0, which SMBIOS defines as unknown."""
    s = _Strings()
    formatted = struct.pack(
        "<BBBB8sBBHHHBBHHHBBBBBBHH",
        s.ref("CPU 0"),  # socket designation
        0x03,  # processor type: central processor
        0x01,  # processor family: other
        s.ref(identity.smbios_manufacturer),  # lscpu "BIOS Vendor ID"
        bytes(8),  # processor ID (CPUID): unset; the guest reads the real CPUID
        s.ref(identity.cpu_model_id),  # version: lscpu "BIOS Model name"
        0,  # voltage
        0,  # external clock
        0,  # max speed
        0,  # current speed
        0x41,  # status: socket populated, CPU enabled
        0x01,  # upgrade: other
        0xFFFF,  # L1 cache handle: none
        0xFFFF,  # L2 cache handle: none
        0xFFFF,  # L3 cache handle: none
        0,  # serial number
        0,  # asset tag
        0,  # part number
        0,  # core count
        0,  # cores enabled
        0,  # thread count
        0x02,  # characteristics: unknown
        0x01,  # processor family 2: other
    )
    return _structure(4, 0x0400, formatted, s.values)


def build_smbios_tables(identity: QemuIdentityOptions) -> tuple[bytes, bytes]:
    """Return the ``(anchor, tables)`` fw_cfg files for *identity*.

    The anchor is an SMBIOS 3.0 entry point whose table address is zero;
    SeaBIOS fills it in when it copies the tables into guest memory.
    """
    if not identity.has_smbios:
        raise ValueError("identity names no SMBIOS vendor")
    tables = b"".join(
        (
            _bios(identity),
            _system(identity),
            _baseboard(identity),
            _chassis(identity),
            _processor(identity),
            _structure(32, 0x2000, bytes(6) + b"\0", []),  # System Boot: no errors
            _structure(127, 0x7F00, b"", []),  # end of table
        )
    )
    anchor = bytearray(
        struct.pack(
            "<5sBBBBBBBIQ",
            b"_SM3_",
            0,  # checksum, set below
            _ENTRY_POINT_LENGTH,
            _SMBIOS_MAJOR,
            _SMBIOS_MINOR,
            0,  # docrev
            1,  # entry point revision: SMBIOS 3.0
            0,  # reserved
            len(tables),  # structure table maximum size
            0,  # structure table address, set by the firmware
        )
    )
    anchor[5] = -sum(anchor) % 256
    return bytes(anchor), tables
