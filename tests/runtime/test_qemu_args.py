# Copyright 2026 Celesto AI
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0

"""QEMU argv tests for the pure backend command builder.

The builder ``build_qemu_argv`` was extracted from
``CelestoManager._start_qemu`` so it can be unit-tested without spawning
QEMU. The default Linux x86_64 direct-kernel path now uses the faster
``microvm`` machine, while ``qemu_machine="q35"`` preserves the legacy
compatibility argv exactly.
"""

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from celesto.exceptions import CelestoError
from celesto.runtime.guest_platforms import (
    _LINUX_SPEC,
    FirmwareSpec,
    GuestPlatformSpec,
    _build_windows_spec,
)
from celesto.runtime.qemu_args import build_qemu_argv
from celesto.types import (
    GuestOS,
    InternetSettings,
    NetworkConfig,
    PortForwardConfig,
    QemuIdentityOptions,
    QemuMachine,
    QemuNetOptions,
    QemuRootDiskOptions,
    VMConfig,
    VMInfo,
    VMState,
    VsockConfig,
    WorkspaceMount,
)


@pytest.fixture(autouse=True)
def _clear_qemu_machine_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CELESTO_QEMU_MACHINE", raising=False)


def _qemu_vm_info(
    tmp_path: Path,
    *,
    vm_id: str = "vm-test",
    qemu_machine: QemuMachine = "auto",
) -> VMInfo:
    """A minimal Linux VMInfo wired for the QEMU backend."""
    kernel = tmp_path / "vmlinux"
    rootfs = tmp_path / "rootfs.ext4"
    kernel.touch()
    rootfs.touch()
    return VMInfo(
        vm_id=vm_id,
        status=VMState.CREATED,
        config=VMConfig(
            vm_id=vm_id,
            kernel_path=kernel,
            rootfs_path=rootfs,
            backend="qemu",
            qemu_machine=qemu_machine,
            boot_args="console=ttyS0 reboot=k panic=1 init=/init",
        ),
        network=NetworkConfig(
            guest_ip="10.0.2.15",
            tap_device="qemu-user",
            guest_mac="52:54:00:12:34:56",
            ssh_host_port=2200,
        ),
    )


def test_linux_x86_64_kvm_argv_byte_identical(tmp_path: Path) -> None:
    """Linux x86_64 + KVM produces the legacy q35 argv exactly."""
    vm_info = _qemu_vm_info(tmp_path, qemu_machine="q35")
    cmd = build_qemu_argv(
        vm_info,
        qemu_bin=Path("/usr/bin/qemu-system-x86_64"),
        boot_args=vm_info.config.boot_args,
        platform_spec=_LINUX_SPEC,
        host_system="Linux",
    )

    assert cmd == [
        "/usr/bin/qemu-system-x86_64",
        "-smp",
        "2",
        "-m",
        "512",
        "-kernel",
        str(vm_info.config.kernel_path),
        "-append",
        "console=ttyS0 reboot=k panic=1 init=/init",
        "-drive",
        (
            f"file={vm_info.config.rootfs_path},if=none,format=raw,"
            "id=rootdisk0-drive,node-name=rootdisk0"
        ),
        "-netdev",
        "user,id=net0,dns=10.0.2.3,hostfwd=tcp:127.0.0.1:2200-:22",
        "-nographic",
        "-no-reboot",
        "-rtc",
        "base=utc,clock=host",
        "-machine",
        "q35,accel=kvm",
        "-cpu",
        "host",
        "-device",
        "virtio-blk-pci,drive=rootdisk0-drive",
        "-device",
        "virtio-net-pci,netdev=net0,mac=52:54:00:12:34:56",
    ]


@pytest.mark.parametrize(
    "system,binary", [("Linux", "qemu-system-x86_64"), ("Darwin", "qemu-system-aarch64")]
)
def test_slirp_off_preserves_forwards_and_shared_folder_devices(
    tmp_path: Path, system: str, binary: str
) -> None:
    info = _qemu_vm_info(tmp_path)
    info = info.model_copy(
        update={
            "config": info.config.model_copy(
                update={
                    "internet_settings": InternetSettings(mode="off"),
                    "port_forwards": [PortForwardConfig(host_port=18080, guest_port=8080)],
                    "workspace_mounts": [WorkspaceMount(host_path=tmp_path, guest_path="/work")],
                }
            )
        }
    )
    argv = build_qemu_argv(
        info,
        qemu_bin=Path(binary),
        boot_args=info.config.boot_args,
        platform_spec=_LINUX_SPEC,
        host_system=system,
    )
    netdev = argv[argv.index("-netdev") + 1]
    assert netdev == (
        "user,id=net0,dns=10.0.2.3,hostfwd=tcp:127.0.0.1:2200-:22,"
        "hostfwd=tcp:127.0.0.1:18080-:8080,restrict=on,ipv6=off"
    )
    assert "-fsdev" in argv


@pytest.mark.parametrize(
    "system,binary",
    [("Linux", "qemu-system-x86_64"), ("Darwin", "qemu-system-aarch64")],
)
def test_slirp_public_proxy_is_the_only_guest_egress_path(
    tmp_path: Path,
    system: str,
    binary: str,
) -> None:
    info = _qemu_vm_info(tmp_path)
    assert info.network is not None
    info = info.model_copy(
        update={
            "network": info.network.model_copy(update={"egress_proxy_host_port": 43128}),
        }
    )
    argv = build_qemu_argv(
        info,
        qemu_bin=Path(binary),
        boot_args=info.config.boot_args,
        platform_spec=_LINUX_SPEC,
        host_system=system,
    )

    netdev = argv[argv.index("-netdev") + 1]
    assert netdev.startswith(
        "user,id=net0,dns=10.0.2.3,hostfwd=tcp:127.0.0.1:2200-:22,"
        "restrict=on,ipv6=off,"
        "guestfwd=tcp:10.0.2.100:3128-cmd:"
    )
    assert "_public_egress_relay.py 43128" in netdev


def test_root_drive_format_uses_declared_rootfs_format(tmp_path: Path) -> None:
    """A raw-ext4 disk with a .qcow2 suffix is still passed to QEMU as raw."""
    vm_info = _qemu_vm_info(tmp_path)
    misleading_rootfs = tmp_path / "raw-rootfs.qcow2"
    misleading_rootfs.touch()
    config = vm_info.config.model_copy(
        update={"rootfs_path": misleading_rootfs, "rootfs_format": "raw-ext4"}
    )
    vm_info = vm_info.model_copy(update={"config": config})

    cmd = build_qemu_argv(
        vm_info,
        qemu_bin=Path("/usr/bin/qemu-system-x86_64"),
        boot_args=vm_info.config.boot_args,
        platform_spec=_LINUX_SPEC,
        host_system="Linux",
    )

    drive_arg = cmd[cmd.index("-drive") + 1]
    assert f"file={misleading_rootfs},if=none,format=raw," in drive_arg


def _with_vsock(vm_info: VMInfo, guest_cid: int = 42) -> VMInfo:
    config = vm_info.config.model_copy(update={"vsock": VsockConfig(guest_cid=guest_cid)})
    return vm_info.model_copy(update={"config": config})


def test_vsock_device_uses_mmio_variant_on_default_linux_x86_microvm(tmp_path: Path) -> None:
    vm_info = _with_vsock(_qemu_vm_info(tmp_path))
    cmd = build_qemu_argv(
        vm_info,
        qemu_bin=Path("/usr/bin/qemu-system-x86_64"),
        boot_args=vm_info.config.boot_args,
        platform_spec=_LINUX_SPEC,
        host_system="Linux",
    )
    assert "-device" in cmd
    assert "vhost-vsock-device,guest-cid=42" in cmd
    assert "vhost-vsock-pci,guest-cid=42" not in cmd


def test_q35_forced_linux_x86_uses_pci_vsock(tmp_path: Path) -> None:
    vm_info = _with_vsock(_qemu_vm_info(tmp_path, qemu_machine="q35"))
    cmd = build_qemu_argv(
        vm_info,
        qemu_bin=Path("/usr/bin/qemu-system-x86_64"),
        boot_args=vm_info.config.boot_args,
        platform_spec=_LINUX_SPEC,
        host_system="Linux",
    )
    assert "vhost-vsock-pci,guest-cid=42" in cmd
    assert "vhost-vsock-device,guest-cid=42" not in cmd


def test_default_qemu_microvm_emits_mmio_devices(
    tmp_path: Path,
) -> None:
    vm_info = _with_vsock(_qemu_vm_info(tmp_path))
    extra_drive = tmp_path / "extra.raw"
    extra_drive.touch()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config = vm_info.config.model_copy(
        update={
            "extra_drives": [extra_drive],
            "workspace_mounts": [WorkspaceMount(host_path=workspace, mount_tag="ws0")],
        }
    )
    vm_info = vm_info.model_copy(update={"config": config})

    cmd = build_qemu_argv(
        vm_info,
        qemu_bin=Path("/usr/bin/qemu-system-x86_64"),
        boot_args=vm_info.config.boot_args,
        platform_spec=_LINUX_SPEC,
        host_system="Linux",
    )

    assert cmd[cmd.index("-machine") + 1] == (
        "microvm,accel=kvm,acpi=on,pcie=off,pic=off,pit=off,rtc=on"
    )
    assert cmd[cmd.index("-serial") + 1] == "stdio"
    assert cmd[cmd.index("-monitor") + 1] == "none"
    assert "-nodefaults" in cmd
    device_args = [cmd[i + 1] for i, token in enumerate(cmd) if token == "-device"]
    assert "virtio-blk-device,drive=extra0-drive" in device_args
    assert "virtio-9p-device,fsdev=fsdev-ws0,mount_tag=ws0" in device_args
    assert "virtio-net-device,netdev=net0,mac=52:54:00:12:34:56" in device_args
    assert "virtio-blk-device,drive=rootdisk0-drive" in device_args
    assert "vhost-vsock-device,guest-cid=42" in device_args
    assert not any(arg.startswith("virtio-blk-pci,") for arg in device_args)
    assert not any(arg.startswith("virtio-net-pci,") for arg in device_args)
    assert "vhost-vsock-pci,guest-cid=42" not in device_args


def test_default_qemu_microvm_ignored_on_darwin(tmp_path: Path) -> None:
    cmd = build_qemu_argv(
        _with_vsock(_qemu_vm_info(tmp_path)),
        qemu_bin=Path("/opt/homebrew/bin/qemu-system-x86_64"),
        boot_args="console=ttyS0 root=/dev/vda rw init=/init",
        platform_spec=_LINUX_SPEC,
        host_system="Darwin",
    )

    assert cmd[cmd.index("-machine") + 1] == "q35,accel=hvf"
    assert "-nodefaults" not in cmd
    assert not any("vhost-vsock" in arg for arg in cmd)


def test_default_qemu_microvm_ignored_for_windows(tmp_path: Path) -> None:
    spec = _fake_windows_spec()
    cmd = build_qemu_argv(
        _windows_vm_info(tmp_path),
        qemu_bin=Path("/usr/bin/qemu-system-x86_64"),
        boot_args="",
        platform_spec=spec,
        firmware_vars_path=Path("/state/OVMF_VARS.fd"),
        swtpm_socket=Path("/state/swtpm-sock"),
        host_system="Linux",
    )

    assert cmd[cmd.index("-machine") + 1].startswith("q35,accel=kvm")
    assert "-nodefaults" not in cmd


def test_env_qemu_machine_q35_forces_compatibility_machine(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CELESTO_QEMU_MACHINE", "q35")
    cmd = build_qemu_argv(
        _qemu_vm_info(tmp_path),
        qemu_bin=Path("/usr/bin/qemu-system-x86_64"),
        boot_args="console=ttyS0 root=/dev/vda rw init=/init",
        platform_spec=_LINUX_SPEC,
        host_system="Linux",
    )

    assert cmd[cmd.index("-machine") + 1] == "q35,accel=kvm"
    assert "-nodefaults" not in cmd


def test_vsock_device_uses_mmio_variant_on_aarch64(tmp_path: Path) -> None:
    vm_info = _with_vsock(_qemu_vm_info(tmp_path))
    cmd = build_qemu_argv(
        vm_info,
        qemu_bin=Path("/usr/bin/qemu-system-aarch64"),
        boot_args=vm_info.config.boot_args,
        platform_spec=_LINUX_SPEC,
        host_system="Linux",
    )
    assert "vhost-vsock-device,guest-cid=42" in cmd
    assert "vhost-vsock-pci,guest-cid=42" not in cmd


def test_vsock_device_omitted_on_darwin(tmp_path: Path) -> None:
    vm_info = _with_vsock(_qemu_vm_info(tmp_path))
    cmd = build_qemu_argv(
        vm_info,
        qemu_bin=Path("/usr/bin/qemu-system-x86_64"),
        boot_args=vm_info.config.boot_args,
        platform_spec=_LINUX_SPEC,
        host_system="Darwin",
    )
    assert not any("vhost-vsock" in arg for arg in cmd)


def test_no_vsock_device_when_config_has_none(tmp_path: Path) -> None:
    vm_info = _qemu_vm_info(tmp_path)
    cmd = build_qemu_argv(
        vm_info,
        qemu_bin=Path("/usr/bin/qemu-system-x86_64"),
        boot_args=vm_info.config.boot_args,
        platform_spec=_LINUX_SPEC,
        host_system="Linux",
    )
    assert not any("vhost-vsock" in arg for arg in cmd)


def test_linux_x86_64_darwin_uses_hvf(tmp_path: Path) -> None:
    """Darwin host swaps accel=kvm for accel=hvf; nothing else changes."""
    vm_info = _qemu_vm_info(tmp_path)
    cmd = build_qemu_argv(
        vm_info,
        qemu_bin=Path("/opt/homebrew/bin/qemu-system-x86_64"),
        boot_args=vm_info.config.boot_args,
        platform_spec=_LINUX_SPEC,
        host_system="Darwin",
    )

    assert "-machine" in cmd
    machine_arg = cmd[cmd.index("-machine") + 1]
    assert machine_arg == "q35,accel=hvf"


def test_linux_aarch64_kvm_orders_rootdisk_last(tmp_path: Path) -> None:
    """aarch64 virt boots emit virtio-blk-device for root LAST (virtio-MMIO
    reverse enumeration). Lock the exact ordering invariant."""
    vm_info = _qemu_vm_info(tmp_path)
    cmd = build_qemu_argv(
        vm_info,
        qemu_bin=Path("/opt/homebrew/bin/qemu-system-aarch64"),
        boot_args=vm_info.config.boot_args,
        platform_spec=_LINUX_SPEC,
        host_system="Linux",
    )

    # Both -device pairs in order: NIC then root disk (root disk must be last).
    device_pairs = [(cmd[i + 1]) for i, tok in enumerate(cmd) if tok == "-device"]
    assert device_pairs == [
        "virtio-net-device,netdev=net0,mac=52:54:00:12:34:56",
        "virtio-blk-device,drive=rootdisk0-drive",
    ]
    machine_arg = cmd[cmd.index("-machine") + 1]
    assert machine_arg == "virt,accel=kvm"


@pytest.mark.parametrize(
    "qemu_bin",
    [
        Path("/usr/bin/qemu-system-x86_64"),
        Path("/opt/homebrew/bin/qemu-system-aarch64"),
    ],
)
def test_linux_pins_rtc_to_host_clock(tmp_path: Path, qemu_bin: Path) -> None:
    """Linux guests get -rtc base=utc,clock=host so the guest can recover
    from host-sleep clock drift by re-reading the RTC (issue #330)."""
    vm_info = _qemu_vm_info(tmp_path)
    cmd = build_qemu_argv(
        vm_info,
        qemu_bin=qemu_bin,
        boot_args=vm_info.config.boot_args,
        platform_spec=_LINUX_SPEC,
        host_system="Linux",
    )
    assert "-rtc" in cmd
    assert cmd[cmd.index("-rtc") + 1] == "base=utc,clock=host"


def test_firmware_mode_aarch64_needs_uefi_firmware(tmp_path: Path) -> None:
    """aarch64 firmware-boot raises a clear error when OVMF is absent."""
    rootfs = tmp_path / "ubuntu.qcow2"
    rootfs.touch()
    config = VMConfig(
        vm_id="vm-ubuntu",
        kernel_path=None,
        rootfs_path=rootfs,
        backend="qemu",
        boot_mode="firmware",
        boot_args="",
    )
    vm_info = VMInfo(
        vm_id="vm-ubuntu",
        status=VMState.CREATED,
        config=config,
        network=NetworkConfig(
            guest_ip="10.0.2.15",
            tap_device="qemu-user",
            guest_mac="52:54:00:12:34:56",
            ssh_host_port=2201,
        ),
    )

    with (
        patch(
            "celesto.runtime.qemu_args._find_aarch64_uefi_firmware",
            return_value=None,
        ),
        pytest.raises(CelestoError, match="aarch64 firmware-boot requires UEFI firmware"),
    ):
        build_qemu_argv(
            vm_info,
            qemu_bin=Path("/usr/bin/qemu-system-aarch64"),
            boot_args="",
            platform_spec=_LINUX_SPEC,
            host_system="Linux",
        )


def test_missing_ssh_host_port_raises(tmp_path: Path) -> None:
    """SSH control over QEMU slirp requires a reserved ssh_host_port."""
    vm_info = _qemu_vm_info(tmp_path)
    # Pydantic frozen model — swap the config/network for explicit SSH with no port.
    assert vm_info.network is not None
    vm_info = vm_info.model_copy(
        update={
            "config": vm_info.config.model_copy(update={"comm_channel": "ssh"}),
            "network": vm_info.network.model_copy(update={"ssh_host_port": None}),
        }
    )
    with pytest.raises(CelestoError, match="missing the port needed for SSH"):
        build_qemu_argv(
            vm_info,
            qemu_bin=Path("/usr/bin/qemu-system-x86_64"),
            boot_args=vm_info.config.boot_args,
            platform_spec=_LINUX_SPEC,
            host_system="Linux",
        )


# ───────────────────────── Windows guest tests ──────────────────────────


def _windows_vm_info(tmp_path: Path, *, vm_id: str = "vm-win") -> VMInfo:
    """A minimal Windows VMInfo wired for the QEMU backend."""
    rootfs = tmp_path / "win11.qcow2"
    rootfs.touch()
    return VMInfo(
        vm_id=vm_id,
        status=VMState.CREATED,
        config=VMConfig(
            vm_id=vm_id,
            kernel_path=None,
            rootfs_path=rootfs,
            backend="qemu",
            guest_os=GuestOS.WINDOWS,
            boot_mode="firmware",
        ),
        network=NetworkConfig(
            guest_ip="10.0.2.15",
            tap_device="qemu-user",
            guest_mac="52:54:00:5d:00:01",
            ssh_host_port=2201,
        ),
    )


def _fake_windows_spec() -> GuestPlatformSpec:
    """Build a Windows GuestPlatformSpec with mocked OVMF discovery."""
    fake = FirmwareSpec(
        code_path=Path("/usr/share/OVMF/OVMF_CODE_4M.secboot.fd"),
        vars_template_path=Path("/usr/share/OVMF/OVMF_VARS_4M.ms.fd"),
    )
    with patch(
        "celesto.runtime.guest_platforms._find_x86_64_ovmf",
        return_value=fake,
    ):
        return _build_windows_spec(host_system="Linux", arch="x86_64")


def test_build_windows_spec_raises_on_macos_host() -> None:
    """Windows guests are Linux-host-only in this release."""
    with pytest.raises(NotImplementedError, match="Linux hosts"):
        _build_windows_spec(host_system="Darwin", arch="x86_64")


def test_build_windows_spec_raises_on_arm_host() -> None:
    """Windows-on-ARM is out of Phase 1 scope."""
    with pytest.raises(NotImplementedError, match="aarch64|arm"):
        _build_windows_spec(host_system="Linux", arch="aarch64")


def test_build_windows_spec_raises_when_no_ovmf_found() -> None:
    """Missing OVMF Secure Boot firmware raises a plain-English install hint."""
    with (
        patch(
            "celesto.runtime.guest_platforms._find_x86_64_ovmf",
            return_value=None,
        ),
        pytest.raises(ValueError, match="OVMF Secure Boot firmware"),
    ):
        _build_windows_spec(host_system="Linux", arch="x86_64")


def test_build_windows_spec_populates_expected_fields() -> None:
    """The Windows spec carries every override the QEMU builder needs."""
    spec = _fake_windows_spec()
    assert spec.guest_os is GuestOS.WINDOWS
    assert spec.name == "windows"
    assert spec.forced_boot_mode == "firmware"
    assert spec.skip_kernel_cmdline_injection is True
    assert spec.skip_workspace_mounts is True
    assert "smm=on" in spec.machine_extra_opts
    assert "vmport=off" in spec.machine_extra_opts
    assert "kernel-irqchip=on" in spec.machine_extra_opts
    assert "hv_relaxed" in spec.cpu_extra_flags
    assert "hv_vapic" in spec.cpu_extra_flags
    assert "hv_spinlocks=0x1fff" in spec.cpu_extra_flags
    assert spec.root_disk_controller == "virtio-scsi-pci"
    assert spec.root_disk_device == "scsi-hd"
    assert spec.cdrom_bus == "ide"
    assert spec.firmware is not None
    assert spec.requires_swtpm is True
    assert spec.swtpm_device_model == "tpm-crb"
    # Trailing -device entries: USB controller, then tablet binding to it.
    assert spec.extra_devices == (
        "qemu-xhci,id=xhci",
        "usb-tablet,bus=xhci.0",
    )


def test_windows_argv_skips_kernel_and_emits_firmware_pflash(tmp_path: Path) -> None:
    """No direct-kernel artefacts; OVMF split-pflash drives appear."""
    spec = _fake_windows_spec()
    vm_info = _windows_vm_info(tmp_path)
    cmd = build_qemu_argv(
        vm_info,
        qemu_bin=Path("/usr/bin/qemu-system-x86_64"),
        boot_args="",
        platform_spec=spec,
        firmware_vars_path=Path("/state/vm-win/OVMF_VARS.fd"),
        swtpm_socket=Path("/state/vm-win/swtpm-sock"),
        host_system="Linux",
    )

    # Windows is firmware-only — no direct-kernel artefacts.
    assert "-kernel" not in cmd
    assert "-append" not in cmd
    assert "-initrd" not in cmd

    # Both pflash drives (code = readonly, vars = writable).
    drive_args = [cmd[i + 1] for i, tok in enumerate(cmd) if tok == "-drive"]
    pflash_drives = [d for d in drive_args if "if=pflash" in d]
    assert len(pflash_drives) == 2
    code_drive, vars_drive = pflash_drives
    assert "readonly=on" in code_drive
    assert "OVMF_CODE_4M.secboot.fd" in code_drive
    assert "readonly=on" not in vars_drive
    assert "/state/vm-win/OVMF_VARS.fd" in vars_drive


def test_windows_argv_emits_smm_machine_and_hyperv_cpu(tmp_path: Path) -> None:
    """The machine sub-options and CPU flags Windows needs."""
    spec = _fake_windows_spec()
    cmd = build_qemu_argv(
        _windows_vm_info(tmp_path),
        qemu_bin=Path("/usr/bin/qemu-system-x86_64"),
        boot_args="",
        platform_spec=spec,
        firmware_vars_path=Path("/state/OVMF_VARS.fd"),
        swtpm_socket=Path("/state/swtpm-sock"),
        host_system="Linux",
    )

    machine_arg = cmd[cmd.index("-machine") + 1]
    for option in ("q35", "accel=kvm", "smm=on", "vmport=off", "kernel-irqchip=on"):
        assert option in machine_arg, f"missing {option!r} in machine arg: {machine_arg!r}"

    cpu_arg = cmd[cmd.index("-cpu") + 1]
    for flag in ("host", "hv_relaxed", "hv_vapic", "hv_spinlocks=0x1fff"):
        assert flag in cpu_arg, f"missing {flag!r} in cpu arg: {cpu_arg!r}"

    global_args = [cmd[i + 1] for i, tok in enumerate(cmd) if tok == "-global"]
    assert any("cfi.pflash01" in g for g in global_args)
    assert any("ICH9-LPC.disable_s3=1" in g for g in global_args)


def test_windows_argv_emits_virtio_scsi_root_and_tpm(tmp_path: Path) -> None:
    """Root disk on virtio-scsi (with scsi-hd) and tpm-crb device."""
    spec = _fake_windows_spec()
    cmd = build_qemu_argv(
        _windows_vm_info(tmp_path),
        qemu_bin=Path("/usr/bin/qemu-system-x86_64"),
        boot_args="",
        platform_spec=spec,
        firmware_vars_path=Path("/state/OVMF_VARS.fd"),
        swtpm_socket=Path("/state/swtpm-sock"),
        host_system="Linux",
    )

    device_args = [cmd[i + 1] for i, tok in enumerate(cmd) if tok == "-device"]
    assert "virtio-scsi-pci,id=scsi0" in device_args
    assert "scsi-hd,bus=scsi0.0,drive=rootdisk0-drive" in device_args
    # NO legacy virtio-blk-pci attachment for the root disk.
    assert not any(d.startswith("virtio-blk-pci,drive=rootdisk0") for d in device_args)
    # USB topology: controller first, then tablet binding to it.
    assert device_args.index("qemu-xhci,id=xhci") < device_args.index("usb-tablet,bus=xhci.0")
    # TPM CRB device.
    assert "tpm-crb,tpmdev=tpm0" in device_args
    # And the chardev + tpmdev tokens.
    assert "-tpmdev" in cmd
    assert "-chardev" in cmd


def test_windows_argv_omits_rtc_override(tmp_path: Path) -> None:
    """Windows reads the RTC as local time, so the UTC override is skipped —
    QEMU's localtime default is left in place."""
    cmd = build_qemu_argv(
        _windows_vm_info(tmp_path),
        qemu_bin=Path("/usr/bin/qemu-system-x86_64"),
        boot_args="",
        platform_spec=_fake_windows_spec(),
        firmware_vars_path=Path("/state/OVMF_VARS.fd"),
        swtpm_socket=Path("/state/swtpm-sock"),
        host_system="Linux",
    )
    assert "-rtc" not in cmd


def test_windows_argv_missing_firmware_vars_path_raises(tmp_path: Path) -> None:
    """Caller must provide a per-VM OVMF_VARS path when spec has firmware."""
    spec = _fake_windows_spec()
    with pytest.raises(CelestoError, match="OVMF_VARS"):
        build_qemu_argv(
            _windows_vm_info(tmp_path),
            qemu_bin=Path("/usr/bin/qemu-system-x86_64"),
            boot_args="",
            platform_spec=spec,
            firmware_vars_path=None,
            swtpm_socket=Path("/state/swtpm-sock"),
            host_system="Linux",
        )


def test_windows_argv_missing_swtpm_socket_raises(tmp_path: Path) -> None:
    """Caller must provide an swtpm socket when the spec requires TPM."""
    spec = _fake_windows_spec()
    with pytest.raises(CelestoError, match="swtpm"):
        build_qemu_argv(
            _windows_vm_info(tmp_path),
            qemu_bin=Path("/usr/bin/qemu-system-x86_64"),
            boot_args="",
            platform_spec=spec,
            firmware_vars_path=Path("/state/OVMF_VARS.fd"),
            swtpm_socket=None,
            host_system="Linux",
        )


def _tap_vm_info(tmp_path: Path, *, ssh_host_port: int | None = None) -> VMInfo:
    """A Linux QEMU VMInfo wired for host-TAP networking."""
    base = _qemu_vm_info(tmp_path)
    config = base.config.model_copy(update={"qemu_network": "tap"})
    assert base.network is not None
    network = base.network.model_copy(
        update={
            "tap_device": "tap5",
            "guest_ip": "172.16.0.5",
            "ssh_host_port": ssh_host_port,
        }
    )
    return base.model_copy(update={"config": config, "network": network})


def test_build_qemu_argv_tap_mode_emits_tap_netdev(tmp_path: Path) -> None:
    """qemu_network='tap' attaches the host TAP and drops slirp/hostfwd."""
    vm = _tap_vm_info(tmp_path, ssh_host_port=2200)
    cmd = build_qemu_argv(
        vm,
        qemu_bin=Path("/usr/bin/qemu-system-x86_64"),
        boot_args="console=ttyS0 root=/dev/vda rw init=/init",
        platform_spec=_LINUX_SPEC,
        host_system="Linux",
    )
    joined = " ".join(cmd)
    assert "tap,id=net0,ifname=tap5,script=no,downscript=no" in joined
    assert "virtio-net-device,netdev=net0,mac=52:54:00:12:34:56" in joined
    # No userspace slirp NAT and no host port forwarding in tap mode.
    assert "user,id=net0" not in joined
    assert "hostfwd=" not in joined


def test_build_qemu_argv_tap_mode_allows_no_ssh_host_port(tmp_path: Path) -> None:
    """TAP mode does not require a reserved ssh_host_port (vsock control plane)."""
    vm = _tap_vm_info(tmp_path, ssh_host_port=None)
    # Must not raise despite ssh_host_port being None.
    cmd = build_qemu_argv(
        vm,
        qemu_bin=Path("/usr/bin/qemu-system-x86_64"),
        boot_args="console=ttyS0 root=/dev/vda rw init=/init",
        platform_spec=_LINUX_SPEC,
        host_system="Linux",
    )
    assert "tap,id=net0,ifname=tap5,script=no,downscript=no" in " ".join(cmd)


def test_build_qemu_argv_slirp_allows_no_ssh_host_port(tmp_path: Path) -> None:
    """Slirp can run without exposing guest SSH."""
    base = _qemu_vm_info(tmp_path)
    assert base.network is not None
    network = base.network.model_copy(update={"ssh_host_port": None})
    vm = base.model_copy(update={"network": network})
    cmd = build_qemu_argv(
        vm,
        qemu_bin=Path("/usr/bin/qemu-system-x86_64"),
        boot_args="console=ttyS0 root=/dev/vda rw",
        platform_spec=_LINUX_SPEC,
        host_system="Linux",
    )
    joined = " ".join(cmd)
    assert "user,id=net0,dns=10.0.2.3" in joined
    assert "-:22" not in joined


def test_workspace_comma_stays_inside_export_path(tmp_path: Path) -> None:
    vm_info = _qemu_vm_info(tmp_path)
    workspace = tmp_path / "chosen,path=elsewhere"
    workspace.mkdir()
    vm_info = vm_info.model_copy(
        update={
            "config": vm_info.config.model_copy(
                update={"workspace_mounts": [WorkspaceMount(host_path=workspace)]}
            )
        }
    )
    argv = build_qemu_argv(
        vm_info,
        qemu_bin=Path("/usr/bin/qemu-system-x86_64"),
        boot_args=vm_info.config.boot_args,
        platform_spec=_LINUX_SPEC,
        host_system="Linux",
        control_socket_path=tmp_path / "control,server=off.sock",
    )
    fsdev = argv[argv.index("-fsdev") + 1]
    assert f"path={str(workspace).replace(',', ',,')},security_model=" in fsdev

    qmp = argv[argv.index("-qmp") + 1]
    assert "control,,server=off.sock,server=on" in qmp


# ── Root disk tuning (disposable CI VMs) ──────────────────────────────
# Failure modes these guard against:
# 1. Default configs gain cache=/aio=/iothread options, changing every
#    existing VM's disk behavior.
# 2. The PCI root disk enumerates after an extra drive and stops being
#    /dev/vda, so root=/dev/vda boots the wrong disk.
# 3. microvm keeps pcie=off, so the virtio-blk-pci device has no bus.
# 4. Tuning leaks onto extra drives or onto the NIC, vsock, or 9p devices.
# 5. aio=native is accepted without O_DIRECT and QEMU refuses to start.
# 6. Saved configs gain a key that older Celesto releases reject on load.


def _with_root_disk(vm_info: VMInfo, root_disk: QemuRootDiskOptions, **update: object) -> VMInfo:
    data = vm_info.config.model_dump()
    data.update(update, qemu_root_disk=root_disk)
    return vm_info.model_copy(update={"config": VMConfig.model_validate(data)})


def test_microvm_default_root_drive_has_no_disk_tuning(tmp_path: Path) -> None:
    vm_info = _qemu_vm_info(tmp_path)
    cmd = build_qemu_argv(
        vm_info,
        qemu_bin=Path("/usr/bin/qemu-system-x86_64"),
        boot_args=vm_info.config.boot_args,
        platform_spec=_LINUX_SPEC,
        host_system="Linux",
    )

    drive_arg = cmd[cmd.index("-drive") + 1]
    assert drive_arg.endswith(",id=rootdisk0-drive,node-name=rootdisk0")
    assert "-object" not in cmd
    assert "virtio-blk-device,drive=rootdisk0-drive" in cmd


def test_microvm_pci_root_disk_enumerates_first_with_iothread(tmp_path: Path) -> None:
    vm_info = _with_vsock(_qemu_vm_info(tmp_path))
    extra_drive = tmp_path / "extra.raw"
    extra_drive.touch()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    vm_info = _with_root_disk(
        vm_info,
        QemuRootDiskOptions(bus="pci", iothread=True, cache="unsafe", aio="io_uring"),
        vcpu_count=4,
        extra_drives=[extra_drive],
        workspace_mounts=[WorkspaceMount(host_path=workspace, mount_tag="ws0")],
    )

    cmd = build_qemu_argv(
        vm_info,
        qemu_bin=Path("/usr/bin/qemu-system-x86_64"),
        boot_args=vm_info.config.boot_args,
        platform_spec=_LINUX_SPEC,
        host_system="Linux",
    )

    assert cmd[cmd.index("-machine") + 1] == (
        "microvm,accel=kvm,acpi=on,pcie=on,pic=off,pit=off,rtc=on"
    )
    drive_args = [cmd[i + 1] for i, token in enumerate(cmd) if token == "-drive"]
    assert drive_args[0].endswith(",node-name=rootdisk0,cache=unsafe,aio=io_uring")
    assert drive_args[1].endswith(",id=extra0-drive,node-name=extra0")
    object_index = cmd.index("-object")
    assert cmd[object_index + 1] == "iothread,id=rootdisk0-iothread"

    device_args = [cmd[i + 1] for i, token in enumerate(cmd) if token == "-device"]
    root_device = "virtio-blk-pci,drive=rootdisk0-drive,num-queues=4,iothread=rootdisk0-iothread"
    assert device_args.index(root_device) < device_args.index("virtio-blk-pci,drive=extra0-drive")
    assert object_index < cmd.index(root_device)
    assert not any(arg.startswith("virtio-blk-device,") for arg in device_args)
    assert "virtio-net-device,netdev=net0,mac=52:54:00:12:34:56" in device_args
    assert "virtio-9p-device,fsdev=fsdev-ws0,mount_tag=ws0" in device_args
    assert "vhost-vsock-device,guest-cid=42" in device_args


def test_microvm_mmio_root_disk_accepts_iothread(tmp_path: Path) -> None:
    vm_info = _with_root_disk(_qemu_vm_info(tmp_path), QemuRootDiskOptions(iothread=True))
    cmd = build_qemu_argv(
        vm_info,
        qemu_bin=Path("/usr/bin/qemu-system-x86_64"),
        boot_args=vm_info.config.boot_args,
        platform_spec=_LINUX_SPEC,
        host_system="Linux",
    )

    assert cmd[cmd.index("-machine") + 1].startswith("microvm,accel=kvm,acpi=on,pcie=off,")
    assert "virtio-blk-device,drive=rootdisk0-drive,iothread=rootdisk0-iothread" in cmd


def test_native_disk_aio_requires_direct_io() -> None:
    with pytest.raises(ValueError, match="aio=native"):
        QemuRootDiskOptions(aio="native")
    assert QemuRootDiskOptions(aio="native", cache="none").aio == "native"


def test_saved_config_omits_unset_root_disk_tuning(tmp_path: Path) -> None:
    config = _qemu_vm_info(tmp_path).config
    assert "qemu_root_disk" not in config.model_dump_json()
    assert "qemu_root_disk" not in config.model_dump()

    tuned = config.model_copy(update={"qemu_root_disk": QemuRootDiskOptions(bus="pci")})
    restored = VMConfig.model_validate_json(tuned.model_dump_json())
    assert restored.qemu_root_disk == QemuRootDiskOptions(bus="pci")


# ── Network device tuning ─────────────────────────────────────────────
# Failure modes these guard against:
# 1. Default configs gain vhost=on, so QEMU refuses to start on hosts
#    without /dev/vhost-net.
# 2. vhost=on lands on a SLIRP netdev, which QEMU rejects.
# 3. A PCI NIC leaves microvm at pcie=off, so virtio-net-pci has no bus.
# 4. Saved configs gain a key that older Celesto releases reject on load.


def _tuned_tap_vm_info(tmp_path: Path, **update: object) -> VMInfo:
    vm_info = _tap_vm_info(tmp_path)
    data = vm_info.config.model_dump()
    data.update(update)
    return vm_info.model_copy(update={"config": VMConfig.model_validate(data)})


def _linux_argv(vm_info: VMInfo) -> list[str]:
    return build_qemu_argv(
        vm_info,
        qemu_bin=Path("/usr/bin/qemu-system-x86_64"),
        boot_args=vm_info.config.boot_args,
        platform_spec=_LINUX_SPEC,
        host_system="Linux",
    )


def test_tap_netdev_has_no_vhost_by_default(tmp_path: Path) -> None:
    cmd = _linux_argv(_tuned_tap_vm_info(tmp_path))

    assert cmd[cmd.index("-netdev") + 1] == ("tap,id=net0,ifname=tap5,script=no,downscript=no")


def test_tap_netdev_turns_on_vhost(tmp_path: Path) -> None:
    cmd = _linux_argv(_tuned_tap_vm_info(tmp_path, qemu_net=QemuNetOptions(vhost=True)))

    assert cmd[cmd.index("-netdev") + 1] == (
        "tap,id=net0,ifname=tap5,script=no,downscript=no,vhost=on"
    )
    assert cmd[cmd.index("-machine") + 1].startswith("microvm,accel=kvm,acpi=on,pcie=off,")
    assert "virtio-net-device,netdev=net0,mac=52:54:00:12:34:56" in cmd


def test_slirp_netdev_ignores_vhost(tmp_path: Path) -> None:
    vm_info = _qemu_vm_info(tmp_path)
    config = vm_info.config.model_copy(update={"qemu_net": QemuNetOptions(vhost=True)})
    cmd = _linux_argv(vm_info.model_copy(update={"config": config}))

    assert cmd[cmd.index("-netdev") + 1].startswith("user,id=net0,")
    assert "vhost" not in cmd[cmd.index("-netdev") + 1]


def test_microvm_pci_nic_turns_on_pcie(tmp_path: Path) -> None:
    vm_info = _with_vsock(
        _tuned_tap_vm_info(tmp_path, qemu_net=QemuNetOptions(vhost=True, bus="pci"))
    )
    cmd = _linux_argv(vm_info)

    assert cmd[cmd.index("-machine") + 1] == (
        "microvm,accel=kvm,acpi=on,pcie=on,pic=off,pit=off,rtc=on"
    )
    device_args = [cmd[i + 1] for i, token in enumerate(cmd) if token == "-device"]
    assert "virtio-net-pci,netdev=net0,mac=52:54:00:12:34:56" in device_args
    assert not any(arg.startswith("virtio-net-device,") for arg in device_args)
    # Only the NIC moves: the root disk and vsock stay on virtio-mmio.
    assert "virtio-blk-device,drive=rootdisk0-drive" in device_args
    assert "vhost-vsock-device,guest-cid=42" in device_args


def test_q35_keeps_pci_nic_with_net_options(tmp_path: Path) -> None:
    vm_info = _tuned_tap_vm_info(
        tmp_path, qemu_machine="q35", qemu_net=QemuNetOptions(vhost=True, bus="pci")
    )
    cmd = _linux_argv(vm_info)

    assert cmd[cmd.index("-machine") + 1] == "q35,accel=kvm"
    assert "virtio-net-pci,netdev=net0,mac=52:54:00:12:34:56" in cmd
    assert cmd[cmd.index("-netdev") + 1].endswith(",vhost=on")


def test_saved_config_omits_unset_net_and_subcluster_tuning(tmp_path: Path) -> None:
    config = _qemu_vm_info(tmp_path).config
    assert '"qemu_net"' not in config.model_dump_json()

    # A root disk tuned like a CI runner today must save exactly as before,
    # so a release that predates qcow2_subclusters can still load it.
    ci_disk = QemuRootDiskOptions(bus="pci", iothread=True, cache="unsafe", aio="io_uring")
    saved = config.model_copy(update={"qemu_root_disk": ci_disk}).model_dump()
    assert saved["qemu_root_disk"] == {
        "bus": "pci",
        "iothread": True,
        "cache": "unsafe",
        "aio": "io_uring",
    }

    tuned = config.model_copy(
        update={
            "qemu_net": QemuNetOptions(vhost=True, bus="pci"),
            "qemu_root_disk": QemuRootDiskOptions(qcow2_subclusters=True),
        }
    )
    restored = VMConfig.model_validate_json(tuned.model_dump_json())
    assert restored.qemu_net == QemuNetOptions(vhost=True, bus="pci")
    assert restored.qemu_root_disk == QemuRootDiskOptions(qcow2_subclusters=True)


@pytest.mark.parametrize("vhost", [False, True])
def test_inherited_tap_descriptor_cannot_fall_back_to_interface_name(
    tmp_path: Path, vhost: bool
) -> None:
    info = _qemu_vm_info(tmp_path)
    info = info.model_copy(
        update={
            "config": info.config.model_copy(
                update={"qemu_network": "tap", "qemu_net": QemuNetOptions(vhost=vhost)}
            )
        }
    )
    argv = build_qemu_argv(
        info,
        qemu_bin=Path("/usr/bin/qemu-system-x86_64"),
        boot_args=info.config.boot_args,
        platform_spec=_LINUX_SPEC,
        host_system="Linux",
        tap_fd=17,
    )
    expected = "tap,id=net0,fd=17" + (",vhost=on" if vhost else "")
    assert argv[argv.index("-netdev") + 1] == expected
    assert "microvm" in argv[argv.index("-machine") + 1]
    with pytest.raises(CelestoError, match="descriptor"):
        build_qemu_argv(
            _qemu_vm_info(tmp_path),
            qemu_bin=Path("/usr/bin/qemu-system-x86_64"),
            boot_args=info.config.boot_args,
            platform_spec=_LINUX_SPEC,
            host_system="Linux",
            tap_fd=17,
        )


_CI_IDENTITY = QemuIdentityOptions(
    cpu_model_id="Celesto vCPU",
    smbios_manufacturer="Celesto",
    smbios_product="Celesto Computer",
)


def _identity_vm_info(tmp_path: Path, **update: object) -> VMInfo:
    vm_info = _qemu_vm_info(tmp_path)
    config = vm_info.config.model_copy(update={"qemu_identity": _CI_IDENTITY, **update})
    return vm_info.model_copy(update={"config": config})


def test_microvm_identity_names_cpu_and_hands_smbios_to_firmware(tmp_path: Path) -> None:
    """microvm builds no SMBIOS itself, so the tables reach SeaBIOS through fw_cfg."""
    anchor, tables = tmp_path / "smbios.anchor", tmp_path / "smbios.tables"
    vm_info = _identity_vm_info(tmp_path)
    cmd = build_qemu_argv(
        vm_info,
        qemu_bin=Path("/usr/bin/qemu-system-x86_64"),
        boot_args=vm_info.config.boot_args,
        platform_spec=_LINUX_SPEC,
        host_system="Linux",
        smbios_files=(anchor, tables),
    )

    assert cmd[cmd.index("-machine") + 1].startswith("microvm,")
    # Every host CPU feature stays: only the brand string changes.
    assert cmd[cmd.index("-cpu") + 1] == "host,model-id=Celesto vCPU"
    fw_cfg = [cmd[i + 1] for i, token in enumerate(cmd) if token == "-fw_cfg"]
    assert fw_cfg == [
        f"name=etc/smbios/smbios-anchor,file={anchor}",
        f"name=etc/smbios/smbios-tables,file={tables}",
    ]
    assert "-smbios" not in cmd


def test_microvm_identity_without_table_files_fails(tmp_path: Path) -> None:
    vm_info = _identity_vm_info(tmp_path)
    with pytest.raises(CelestoError, match="SMBIOS"):
        _linux_argv(vm_info)


def test_microvm_cpu_model_only_needs_no_table_files(tmp_path: Path) -> None:
    vm_info = _identity_vm_info(
        tmp_path, qemu_identity=QemuIdentityOptions(cpu_model_id="Celesto vCPU")
    )
    cmd = _linux_argv(vm_info)

    assert cmd[cmd.index("-cpu") + 1] == "host,model-id=Celesto vCPU"
    assert "-fw_cfg" not in cmd


@pytest.mark.parametrize("value", ["Celesto, vCPU", "Celesto,kvm=off"])
def test_cpu_model_rejects_commas(value: str) -> None:
    """QEMU splits -cpu at every comma (no ",," escape), so a comma would become a CPU property."""
    with pytest.raises(ValueError):
        QemuIdentityOptions(cpu_model_id=value)


def test_cpu_model_fits_the_48_byte_cpuid_brand_string() -> None:
    """QEMU keeps only 48 bytes of model-id; a longer name would be cut short silently."""
    assert QemuIdentityOptions(cpu_model_id="x" * 48).cpu_model_id == "x" * 48
    with pytest.raises(ValueError):
        QemuIdentityOptions(cpu_model_id="x" * 49)
    # Firmware strings keep their 64-character limit.
    assert QemuIdentityOptions(smbios_manufacturer="x" * 64).smbios_manufacturer == "x" * 64


def test_q35_identity_uses_native_smbios(tmp_path: Path) -> None:
    vm_info = _identity_vm_info(tmp_path, qemu_machine="q35")
    cmd = _linux_argv(vm_info)

    assert cmd[cmd.index("-cpu") + 1] == "host,model-id=Celesto vCPU"
    smbios = [cmd[i + 1] for i, token in enumerate(cmd) if token == "-smbios"]
    assert smbios == [
        "type=0,vendor=Celesto,version=1.0,date=01/01/2026",
        "type=1,manufacturer=Celesto,product=Celesto Computer,version=1.0,family=Celesto",
        "type=2,manufacturer=Celesto,product=Celesto Computer,version=1.0",
        "type=3,manufacturer=Celesto,version=1.0",
    ]
    assert "-fw_cfg" not in cmd


def test_identity_is_ignored_on_aarch64(tmp_path: Path) -> None:
    vm_info = _identity_vm_info(tmp_path)
    cmd = build_qemu_argv(
        vm_info,
        qemu_bin=Path("/usr/bin/qemu-system-aarch64"),
        boot_args=vm_info.config.boot_args,
        platform_spec=_LINUX_SPEC,
        host_system="Linux",
    )

    assert cmd[cmd.index("-cpu") + 1] == "host"
    assert "-fw_cfg" not in cmd and "-smbios" not in cmd


def test_identity_is_ignored_for_windows_guests(tmp_path: Path) -> None:
    """The identity applies to Linux guests only; Windows keeps the host's names."""
    vm_info = _windows_vm_info(tmp_path)
    vm_info = vm_info.model_copy(
        update={"config": vm_info.config.model_copy(update={"qemu_identity": _CI_IDENTITY})}
    )
    cmd = build_qemu_argv(
        vm_info,
        qemu_bin=Path("/usr/bin/qemu-system-x86_64"),
        boot_args="",
        platform_spec=_fake_windows_spec(),
        firmware_vars_path=Path("/state/OVMF_VARS.fd"),
        swtpm_socket=Path("/state/swtpm-sock"),
        host_system="Linux",
    )

    assert "model-id" not in cmd[cmd.index("-cpu") + 1]
    assert "-smbios" not in cmd and "-fw_cfg" not in cmd


def test_saved_config_omits_unset_identity(tmp_path: Path) -> None:
    config = _qemu_vm_info(tmp_path).config
    assert '"qemu_identity"' not in config.model_dump_json()

    saved = config.model_copy(update={"qemu_identity": _CI_IDENTITY}).model_dump_json()
    assert VMConfig.model_validate_json(saved).qemu_identity == _CI_IDENTITY


@pytest.mark.parametrize("value", ["", "Celesto\x00", "Célesto", "x" * 65])
def test_identity_rejects_strings_firmware_cannot_hold(value: str) -> None:
    with pytest.raises(ValueError):
        QemuIdentityOptions(smbios_manufacturer=value)


# ── Host cache topology ───────────────────────────────────────────────
# Failure modes these guard against:
# 1. A VM without the option gains topology or CPU flags, so its argv (and a
#    saved snapshot's machine shape) changes under it.
# 2. The option lands on a machine where QEMU has no ``host`` x86 CPU with
#    these properties (aarch64, macOS HVF) or on a Windows guest.
# 3. -smp leaves the topology implicit, so a QEMU that prefers sockets would
#    put each vCPU in its own package and its own L3.
# 4. The CPU brand string from qemu_identity is dropped when both are set.
# 5. Saved configs gain a key that older Celesto releases reject on load.

_HOST_CACHE_CPU = "host,host-cache-info=on,topoext=on"


def _host_cache_vm_info(tmp_path: Path, **update: object) -> VMInfo:
    vm_info = _qemu_vm_info(tmp_path)
    config = vm_info.config.model_copy(
        update={"vcpu_count": 4, "qemu_host_cache_topology": True, **update}
    )
    return vm_info.model_copy(update={"config": config})


def test_host_cache_topology_is_off_by_default(tmp_path: Path) -> None:
    vm_info = _qemu_vm_info(tmp_path)
    vm_info = vm_info.model_copy(
        update={"config": vm_info.config.model_copy(update={"vcpu_count": 4})}
    )
    cmd = _linux_argv(vm_info)

    assert vm_info.config.qemu_host_cache_topology is False
    assert cmd[cmd.index("-smp") + 1] == "4"
    assert cmd[cmd.index("-cpu") + 1] == "host"


def test_microvm_host_cache_topology_shares_one_l3(tmp_path: Path) -> None:
    """One socket of single-thread cores, host cache sizes, AMD cache leaves on."""
    cmd = _linux_argv(_host_cache_vm_info(tmp_path))

    assert cmd[cmd.index("-machine") + 1].startswith("microvm,")
    assert cmd[cmd.index("-smp") + 1] == "4,sockets=1,cores=4,threads=1"
    assert cmd[cmd.index("-cpu") + 1] == _HOST_CACHE_CPU


def test_host_cache_topology_keeps_the_cpu_brand_string(tmp_path: Path) -> None:
    vm_info = _host_cache_vm_info(
        tmp_path, qemu_identity=QemuIdentityOptions(cpu_model_id="Celesto vCPU")
    )
    cmd = _linux_argv(vm_info)

    assert cmd[cmd.index("-cpu") + 1] == f"{_HOST_CACHE_CPU},model-id=Celesto vCPU"


def test_q35_host_cache_topology(tmp_path: Path) -> None:
    cmd = _linux_argv(_host_cache_vm_info(tmp_path, qemu_machine="q35"))

    assert cmd[cmd.index("-machine") + 1].startswith("q35,accel=kvm")
    assert cmd[cmd.index("-smp") + 1] == "4,sockets=1,cores=4,threads=1"
    assert cmd[cmd.index("-cpu") + 1] == _HOST_CACHE_CPU


def test_host_cache_topology_is_ignored_on_aarch64(tmp_path: Path) -> None:
    vm_info = _host_cache_vm_info(tmp_path)
    cmd = build_qemu_argv(
        vm_info,
        qemu_bin=Path("/usr/bin/qemu-system-aarch64"),
        boot_args=vm_info.config.boot_args,
        platform_spec=_LINUX_SPEC,
        host_system="Linux",
    )

    assert cmd[cmd.index("-smp") + 1] == "4"
    assert cmd[cmd.index("-cpu") + 1] == "host"


def test_host_cache_topology_is_ignored_on_macos(tmp_path: Path) -> None:
    """HVF has no KVM CPUID passthrough; macOS hosts keep plain -cpu host."""
    vm_info = _host_cache_vm_info(tmp_path)
    cmd = build_qemu_argv(
        vm_info,
        qemu_bin=Path("/opt/homebrew/bin/qemu-system-x86_64"),
        boot_args=vm_info.config.boot_args,
        platform_spec=_LINUX_SPEC,
        host_system="Darwin",
    )

    assert cmd[cmd.index("-machine") + 1].startswith("q35,accel=hvf")
    assert cmd[cmd.index("-smp") + 1] == "4"
    assert cmd[cmd.index("-cpu") + 1] == "host"


def test_host_cache_topology_is_ignored_for_windows_guests(tmp_path: Path) -> None:
    vm_info = _windows_vm_info(tmp_path)
    vm_info = vm_info.model_copy(
        update={
            "config": vm_info.config.model_copy(
                update={"vcpu_count": 4, "qemu_host_cache_topology": True}
            )
        }
    )
    cmd = build_qemu_argv(
        vm_info,
        qemu_bin=Path("/usr/bin/qemu-system-x86_64"),
        boot_args="",
        platform_spec=_fake_windows_spec(),
        firmware_vars_path=Path("/state/OVMF_VARS.fd"),
        swtpm_socket=Path("/state/swtpm-sock"),
        host_system="Linux",
    )

    assert cmd[cmd.index("-smp") + 1] == "4"
    assert "host-cache-info" not in cmd[cmd.index("-cpu") + 1]


def test_saved_config_omits_host_cache_topology_while_off(tmp_path: Path) -> None:
    config = _qemu_vm_info(tmp_path).config
    assert "qemu_host_cache_topology" not in config.model_dump_json()
    assert "qemu_host_cache_topology" not in config.model_dump()

    saved = config.model_copy(update={"qemu_host_cache_topology": True}).model_dump_json()
    assert VMConfig.model_validate_json(saved).qemu_host_cache_topology is True


def test_config_saved_before_host_cache_topology_still_loads(tmp_path: Path) -> None:
    """A config written by an older release has no such key and loads with it off."""
    vm_info = _qemu_vm_info(tmp_path)
    saved = json.loads(vm_info.config.model_dump_json())
    saved.pop("qemu_host_cache_topology", None)

    loaded = VMConfig.model_validate_json(json.dumps(saved))
    assert loaded.qemu_host_cache_topology is False
    cmd = _linux_argv(vm_info.model_copy(update={"config": loaded}))
    assert cmd[cmd.index("-cpu") + 1] == "host"
