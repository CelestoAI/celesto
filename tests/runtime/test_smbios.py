# Copyright 2026 Celesto AI
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0

"""SMBIOS tables Celesto hands to SeaBIOS on the microvm machine.

SeaBIOS silently falls back to its own "Bochs" tables when the anchor's
checksum, signature or table length is wrong, and Linux skips a structure
whose string set is malformed. CI cannot boot a guest, so these checks parse
the bytes the way the firmware and the kernel do.
"""

import struct

from celesto.runtime.smbios import build_smbios_tables
from celesto.types import QemuIdentityOptions


def _structures(tables: bytes) -> list[tuple[int, int, bytes, list[str]]]:
    """(type, handle, formatted area, strings) for each structure, as Linux walks them."""
    out, offset = [], 0
    while offset < len(tables):
        kind, length, handle = struct.unpack_from("<BBH", tables, offset)
        formatted = tables[offset : offset + length]
        end = tables.index(b"\0\0", offset + length)
        raw = tables[offset + length : end]
        out.append((kind, handle, formatted, raw.decode("ascii").split("\0") if raw else []))
        offset = end + 2
    return out


def test_tables_parse_and_carry_identity() -> None:
    identity = QemuIdentityOptions(
        cpu_model_id="Celesto vCPU",
        smbios_manufacturer="Celesto",
        smbios_product="Celesto Computer",
    )
    anchor, tables = build_smbios_tables(identity)

    # SMBIOS 3.0 entry point: SeaBIOS accepts it only with a zero checksum and
    # a table size equal to the tables file it is handed.
    assert len(anchor) == 24 and anchor[:5] == b"_SM3_"
    assert sum(anchor) % 256 == 0
    assert anchor[6] == 24 and anchor[7:9] == bytes([3, 0])
    assert struct.unpack_from("<I", anchor, 12)[0] == len(tables)

    structures = _structures(tables)
    assert [s[0] for s in structures] == [0, 1, 2, 3, 4, 32, 127]
    by_type = {s[0]: s for s in structures}
    assert by_type[0][3] == ["Celesto", "1.0", "01/01/2026"]
    # The "describes a virtual machine" bit stays set (tools still know it is a VM).
    assert by_type[0][2][0x13] & 0x10
    assert by_type[1][3] == ["Celesto", "Celesto Computer", "1.0", "Celesto"]
    assert by_type[2][3] == ["Celesto", "Celesto Computer", "1.0"]
    assert by_type[3][3] == ["Celesto", "1.0"]
    # lscpu prints the processor's manufacturer as "BIOS Vendor ID" and its
    # version as "BIOS Model name" (offsets 0x07 and 0x10).
    processor = by_type[4][2]
    assert len(processor) == 0x2A
    assert by_type[4][3][processor[0x07] - 1] == "Celesto"
    assert by_type[4][3][processor[0x10] - 1] == "Celesto vCPU"
    # The board points at the chassis handle.
    assert struct.unpack_from("<H", by_type[2][2], 0x0B)[0] == by_type[3][1]


def test_tables_are_identical_for_one_identity() -> None:
    identity = QemuIdentityOptions(smbios_manufacturer="Celesto")
    assert build_smbios_tables(identity) == build_smbios_tables(identity)
