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

"""Tests for Celesto image builder module."""

import re
import shutil
import subprocess
import tarfile
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest

from celesto.exceptions import CelestoError, ImageError
from celesto.images import builder as builder_mod
from celesto.images.builder import ImageBuilder
from celesto.images.published import BASE_KERNELS
from celesto.runtime.boot_profiles import KernelBootProfile


def _ok_subprocess_run(
    cmd: list[str], *args: object, **kwargs: object
) -> subprocess.CompletedProcess[str]:
    image_id = "sha256:" + "a" * 64
    if cmd[:2] == ["docker", "build"]:
        assert "-t" not in cmd
        Path(cmd[cmd.index("--iidfile") + 1]).write_text(image_id + "\n")
    if cmd[:2] == ["docker", "create"]:
        # The shared tag may already point at another same-name build.
        assert cmd[2] == image_id
        return subprocess.CompletedProcess(cmd, 0, stdout="container-id\n", stderr="")
    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")


def _fake_guest_agent_binary(tmp_path: Path) -> Path:
    binary = tmp_path / "celesto-guest-agent"
    binary.write_bytes(b"rust-agent")
    binary.chmod(0o755)
    return binary


def test_check_docker_retries_one_transient_failure(tmp_path: Path) -> None:
    docker = tmp_path / "docker"
    first_failure = subprocess.CalledProcessError(1, [str(docker), "info"])
    success: subprocess.CompletedProcess[str] = subprocess.CompletedProcess(
        [str(docker), "info"], 0
    )

    with (
        patch("celesto.images.builder.shutil.which", return_value=str(docker)),
        patch("celesto.images.builder.subprocess.run", side_effect=[first_failure, success]) as run,
    ):
        assert ImageBuilder(cache_dir=tmp_path / "images").check_docker() is True

    assert run.call_count == 2


def test_cargo_binary_uses_cargo_home_when_path_is_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cargo = tmp_path / "cargo-home" / "bin" / "cargo"
    cargo.parent.mkdir(parents=True)
    cargo.write_text("#!/bin/sh\n")
    cargo.chmod(0o755)

    monkeypatch.delenv("CARGO", raising=False)
    monkeypatch.setenv("CARGO_HOME", str(cargo.parent.parent))
    monkeypatch.setattr(shutil, "which", lambda _name: None)

    assert builder_mod._cargo_binary() == str(cargo)


def test_base_init_script_uses_cmdline_netmask_and_gateway_dns() -> None:
    script = ImageBuilder()._default_init_script()

    assert "netmask_to_prefix()" in script
    assert 'NETMASK=$(echo "$IP_FIELDS" | cut -d: -f4)' in script
    assert 'PREFIX=$(netmask_to_prefix "$NETMASK") || PREFIX=24' in script
    assert 'ip addr add "${GUEST_IP}/${PREFIX}" dev eth0' in script
    assert 'if [ -n "$GATEWAY" ]; then' in script
    assert 'echo "nameserver ${GATEWAY}" > /etc/resolv.conf' in script
    assert 'ip addr add "${GUEST_IP}/24"' not in script


def test_preset_init_script_uses_cmdline_netmask_and_gateway_dns() -> None:
    script = Path("scripts/ci/preset-init.sh").read_text()

    assert "netmask_to_prefix()" in script
    assert 'NETMASK=$(echo "$IP_FIELDS" | cut -d: -f4)' in script
    assert 'PREFIX=$(netmask_to_prefix "$NETMASK") || PREFIX=24' in script
    assert 'ip addr add "${GUEST_IP}/${PREFIX}" dev eth0' in script
    assert 'if [ -n "$GATEWAY" ]; then' in script
    assert 'echo "nameserver ${GATEWAY}" > /etc/resolv.conf' in script
    assert 'ip addr add "${GUEST_IP}/24"' not in script


@pytest.mark.parametrize(
    "script",
    [
        ImageBuilder()._default_init_script(),
        Path("scripts/ci/preset-init.sh").read_text(),
    ],
)
def test_init_script_honors_guest_network_hook_then_dhcp(script: str) -> None:
    assert "^(celesto|smolvm)\\.network=guest" in script
    assert "/etc/celesto/network.sh eth0" in script
    assert "ifup eth0" in script
    assert "udhcpc -q -n -t 5 -i eth0" in script
    assert "dhclient -1 eth0" in script
    assert 'log_ts "net-config-failed"' in script
    assert "if configure_guest_managed_network; then" in script
    assert script.index("/etc/celesto/network.sh eth0") < script.index("udhcpc -q -n")


@pytest.mark.parametrize(
    "script",
    [
        ImageBuilder()._default_init_script(),
        Path("scripts/ci/preset-init.sh").read_text(),
    ],
)
def test_guest_network_setup_returns_failure_when_no_configuration_works(
    script: str,
    tmp_path: Path,
) -> None:
    start = script.index("configure_guest_managed_network()")
    end = script.index('\n}\n\nif [ -n "$GUEST_MANAGED" ]', start) + 3
    function = script[start:end]
    fake_ip = tmp_path / "ip"
    fake_ip.write_text("#!/bin/sh\nexit 0\n")
    fake_ip.chmod(0o755)

    result = subprocess.run(
        ["/bin/sh", "-c", f"{function}\nconfigure_guest_managed_network"],
        check=False,
        capture_output=True,
        text=True,
        env={"PATH": str(tmp_path)},
    )

    assert result.returncode == 1
    assert "no guest network configuration" in result.stderr


def test_base_init_script_keeps_tmp_on_root_disk() -> None:
    script = ImageBuilder()._default_init_script()

    assert "mount -t tmpfs tmpfs /run" in script
    assert "mount -t tmpfs tmpfs /tmp" not in script
    assert "mkdir -p /run/sshd /var/log /tmp" in script
    assert "chmod 1777 /tmp" in script


def test_base_init_script_mounts_cgroup_v2_for_user_installed_runtimes() -> None:
    script = ImageBuilder()._default_init_script()

    assert "mkdir -p /sys/fs/cgroup" in script
    assert "grep -q ' /sys/fs/cgroup cgroup2 ' /proc/mounts" in script
    assert "mount -t cgroup2 cgroup2 /sys/fs/cgroup" in script


def test_preset_init_script_keeps_tmp_on_root_disk() -> None:
    script = Path("scripts/ci/preset-init.sh").read_text()

    assert "mount -t tmpfs tmpfs /run" in script
    assert "mount -t tmpfs tmpfs /tmp" not in script
    assert "mkdir -p /run/sshd /var/log /tmp" in script
    assert "chmod 1777 /tmp" in script


def test_preset_init_script_mounts_cgroup_v2_for_user_installed_runtimes() -> None:
    script = Path("scripts/ci/preset-init.sh").read_text()

    assert "mkdir -p /sys/fs/cgroup" in script
    assert "grep -q ' /sys/fs/cgroup cgroup2 ' /proc/mounts" in script
    assert "mount -t cgroup2 cgroup2 /sys/fs/cgroup" in script


class TestDockerDiagnostics:
    """Tests for Docker availability diagnostics."""

    def test_docker_requirement_error_when_docker_missing(self, tmp_path: Path) -> None:
        builder = ImageBuilder(cache_dir=tmp_path / "images")

        with patch("celesto.images.builder.shutil.which", return_value=None):
            error = builder.docker_requirement_error()

        assert str(error) == (
            "Docker is required to build images. "
            "Install Docker Desktop (macOS) or docker.io (Linux)."
        )

    @patch("celesto.images.builder.subprocess.run")
    def test_docker_requirement_error_when_daemon_unreachable(
        self, mock_subprocess_run: MagicMock, tmp_path: Path
    ) -> None:
        builder = ImageBuilder(cache_dir=tmp_path / "images")
        mock_subprocess_run.side_effect = subprocess.CalledProcessError(
            1,
            ["docker", "info"],
            stderr=(
                "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. "
                "Is the docker daemon running?"
            ),
        )

        with patch("celesto.images.builder.shutil.which", return_value="/usr/bin/docker"):
            error = builder.docker_requirement_error()

        assert "could not reach the Docker daemon" in str(error)
        assert "Start Docker Desktop or the Docker service" in str(error)
        assert "Cannot connect to the Docker daemon" in str(error)

    @patch("celesto.images.builder.subprocess.run")
    def test_docker_requirement_error_when_socket_permission_denied(
        self, mock_subprocess_run: MagicMock, tmp_path: Path
    ) -> None:
        builder = ImageBuilder(cache_dir=tmp_path / "images")
        mock_subprocess_run.side_effect = subprocess.CalledProcessError(
            1,
            ["docker", "info"],
            stderr=(
                "error during connect: permission denied while trying to connect "
                "to the Docker daemon socket at unix:///var/run/docker.sock"
            ),
        )

        with patch("celesto.images.builder.shutil.which", return_value="/usr/bin/docker"):
            error = builder.docker_requirement_error()

        assert "cannot access the Docker daemon socket" in str(error)
        assert "docker.sock" in str(error)


class TestImageBuilderLoopFs:
    """Tests for image builder loopfs helper integration."""

    def test_loopfs_helper_prefers_new_root_controlled_path(self, tmp_path: Path) -> None:
        preferred = tmp_path / "var" / "celesto-loopfs-helper"
        legacy = tmp_path / "usr-local" / "celesto-loopfs-helper"
        for helper in (preferred, legacy):
            helper.parent.mkdir(parents=True)
            helper.touch(mode=0o755)

        with (
            patch.object(builder_mod, "LOOPFS_HELPER_PATH", preferred),
            patch.object(builder_mod, "LEGACY_LOOPFS_HELPER_PATH", legacy),
            patch("celesto.images.builder.os.geteuid", return_value=0),
            patch.dict("os.environ", {"SUDO_UID": "0", "SUDO_USER": "root"}),
        ):
            assert ImageBuilder(cache_dir=tmp_path / "images")._loopfs_helper_path() == preferred

    def test_loopfs_helper_uses_legacy_path_during_migration(self, tmp_path: Path) -> None:
        preferred = tmp_path / "missing"
        legacy = tmp_path / "legacy" / "celesto-loopfs-helper"
        legacy.parent.mkdir()
        legacy.touch(mode=0o755)

        with (
            patch.object(builder_mod, "LOOPFS_HELPER_PATH", preferred),
            patch.object(builder_mod, "LEGACY_LOOPFS_HELPER_PATH", legacy),
            patch("celesto.images.builder.os.geteuid", return_value=0),
            patch.dict("os.environ", {"SUDO_UID": "0", "SUDO_USER": "root"}),
        ):
            assert ImageBuilder(cache_dir=tmp_path / "images")._loopfs_helper_path() == legacy

    def test_run_loopfs_missing_helper_raises(self, tmp_path: Path) -> None:
        builder = ImageBuilder(cache_dir=tmp_path / "images")

        with (
            patch.object(ImageBuilder, "_loopfs_helper_path", return_value=None),
            pytest.raises(ImageError, match="celesto setup"),
        ):
            builder._run_loopfs("mount", Path("/tmp/rootfs.ext4"), Path("/tmp/mnt"))

    @patch("celesto.images.builder.run_command")
    def test_run_loopfs_maps_runtime_error(
        self, mock_run_command: MagicMock, tmp_path: Path
    ) -> None:
        builder = ImageBuilder(cache_dir=tmp_path / "images")
        mock_run_command.side_effect = CelestoError("sudo: a password is required")

        with (
            patch.object(
                ImageBuilder,
                "_loopfs_helper_path",
                return_value=Path("/usr/local/libexec/celesto-loopfs-helper"),
            ),
            pytest.raises(ImageError, match="celesto setup"),
        ):
            builder._run_loopfs("mount", Path("/tmp/rootfs.ext4"), Path("/tmp/mnt"))

    @patch("celesto.images.builder.subprocess.run")
    @patch("celesto.images.builder.run_command")
    def test_do_build_uses_loopfs_helper(
        self, mock_run_command: MagicMock, mock_subprocess_run: MagicMock, tmp_path: Path
    ) -> None:
        builder = ImageBuilder(cache_dir=tmp_path / "images")

        def _subprocess_side_effect(
            cmd: list[str], *args: object, **kwargs: object
        ) -> subprocess.CompletedProcess[str]:
            if cmd[0] == "dd":
                Path(cmd[2].removeprefix("of=")).write_bytes(b"ext4")
            return _ok_subprocess_run(cmd, *args, **kwargs)

        mock_subprocess_run.side_effect = _subprocess_side_effect
        mock_run_command.return_value = subprocess.CompletedProcess(
            args=["sudo", "-n", "/usr/local/libexec/celesto-loopfs-helper"],
            returncode=0,
            stdout="",
            stderr="",
        )

        image_dir = tmp_path / "image"
        image_dir.mkdir()
        kernel_path = image_dir / "vmlinux.bin"
        rootfs_path = image_dir / "rootfs.ext4"

        with (
            patch.object(
                ImageBuilder,
                "_loopfs_helper_path",
                return_value=Path("/usr/local/libexec/celesto-loopfs-helper"),
            ),
            patch.object(ImageBuilder, "_download_kernel"),
            patch(
                "celesto.images.builder._guest_agent_binary",
                return_value=_fake_guest_agent_binary(tmp_path),
            ),
        ):
            builder._do_build(
                name="demo",
                dockerfile_content="FROM scratch\n",
                init_script="#!/bin/sh\n",
                image_dir=image_dir,
                kernel_path=kernel_path,
                rootfs_path=rootfs_path,
                rootfs_size_mb=8,
            )

        assert mock_run_command.call_count == 3


def _apk_installs_python3(dockerfile: str) -> bool:
    """Return True if python3 is an actual `apk add` package, not just text.

    Joins backslash-continued lines so a multi-line `apk add ... \\ python3`
    counts, but a bare comment mentioning python3 does not.
    """
    joined = dockerfile.replace("\\\n", " ")
    for line in joined.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        if "apk add" in stripped and "python3" in stripped.split("apk add", 1)[1]:
            return True
    return False


class TestAgentRuntimeBakedIntoImages:
    """Every SSH-capable recipe must start the standalone Rust guest agent."""

    @patch.object(ImageBuilder, "_host_arch_key", return_value="x86_64")
    @patch.object(ImageBuilder, "check_docker", return_value=True)
    @patch.object(ImageBuilder, "_do_build")
    def test_build_alpine_ssh_key_starts_rust_guest_agent(
        self,
        mock_do_build: MagicMock,
        _mock_check_docker: MagicMock,
        _mock_host_arch_key: MagicMock,
        tmp_path: Path,
    ) -> None:
        builder = ImageBuilder(cache_dir=tmp_path / "images")

        def _fake_do_build(
            name: str,
            dockerfile_content: str,
            *args: object,
            **kwargs: object,
        ) -> None:
            init_script = str(args[0])
            assert "/usr/local/bin/celesto-guest-agent --listen vsock://1024" in init_script
            assert "python3 /usr/local/bin/celesto-guest-agent" not in init_script
            cast(Path, args[2]).touch()  # kernel_path
            cast(Path, args[3]).touch()  # rootfs_path

        mock_do_build.side_effect = _fake_do_build

        builder.build_alpine_ssh_key("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMockKey user@test")

    @patch.object(ImageBuilder, "_host_arch_key", return_value="x86_64")
    @patch.object(ImageBuilder, "check_docker", return_value=True)
    @patch.object(ImageBuilder, "_do_build")
    def test_build_alpine_ssh_starts_rust_guest_agent(
        self,
        mock_do_build: MagicMock,
        _mock_check_docker: MagicMock,
        _mock_host_arch_key: MagicMock,
        tmp_path: Path,
    ) -> None:
        builder = ImageBuilder(cache_dir=tmp_path / "images")

        def _fake_do_build(
            name: str,
            dockerfile_content: str,
            *args: object,
            **kwargs: object,
        ) -> None:
            init_script = str(args[0])
            assert "/usr/local/bin/celesto-guest-agent --listen vsock://1024" in init_script
            assert "python3 /usr/local/bin/celesto-guest-agent" not in init_script
            cast(Path, args[2]).touch()
            cast(Path, args[3]).touch()

        mock_do_build.side_effect = _fake_do_build

        builder.build_alpine_ssh()


class TestBrowserImageBuilder:
    """Tests for browser image builder entrypoints."""

    @patch.object(ImageBuilder, "_host_arch_key", return_value="x86_64")
    @patch.object(ImageBuilder, "check_docker", return_value=True)
    @patch.object(ImageBuilder, "_do_build")
    def test_build_browser_rootfs_wires_guest_helpers(
        self,
        mock_do_build: MagicMock,
        _mock_check_docker: MagicMock,
        _mock_host_arch_key: MagicMock,
        tmp_path: Path,
    ) -> None:
        """Browser rootfs builds should include Chromium and guest helper scripts."""
        builder = ImageBuilder(cache_dir=tmp_path / "images")

        def _fake_do_build(
            name: str,
            dockerfile_content: str,
            init_script: str,
            image_dir: Path,
            kernel_path: Path,
            rootfs_path: Path,
            rootfs_size_mb: int,
            **kwargs: object,
        ) -> None:
            assert name == "browser-chromium"
            assert "chromium" in dockerfile_content
            assert "websockify" in dockerfile_content
            assert "x11vnc" in dockerfile_content
            assert init_script.startswith("#!/bin/sh")
            assert rootfs_size_mb == 4096
            # Post-0.0.14a0 the kernel URL resolves to the Celesto-built
            # base kernel. Builder default is the ELF format (Firecracker —
            # the typical Linux backend); QEMU callers thread an explicit
            # kernel_url override via _build_auto_config.
            assert kwargs["kernel_url"] == BASE_KERNELS["amd64"].elf_url
            assert (
                cast(dict[str, Any], kwargs["fingerprint_data"])["kernel_profile"]
                == "microvm_direct"
            )
            assert (
                cast(dict[str, Any], kwargs["fingerprint_data"])["image_type"]
                == "browser-chromium-v5"
            )
            assert "celesto-browser-runner" in cast(dict[str, str], kwargs["extra_files"])
            assert (
                "playwright-core"
                in cast(dict[str, str], kwargs["extra_files"])["celesto-browser-runner"]
            )
            assert (
                "process.exit(1)"
                in cast(dict[str, str], kwargs["extra_files"])["celesto-browser-runner"]
            )
            assert (
                "process.exitCode"
                not in cast(dict[str, str], kwargs["extra_files"])["celesto-browser-runner"]
            )
            helper_script = cast(dict[str, str], kwargs["extra_files"])["celesto-browser-session"]
            connections = cast(dict[str, str], kwargs["extra_files"])[
                "celesto-computer-connections.py"
            ]
            compile(connections, "guest_connections.py", "exec")
            assert "_connections_sha256" in cast(dict[str, Any], kwargs["fingerprint_data"])
            assert "connection-read_only-ws.pid" in helper_script
            ownership_command = helper_script.rsplit(
                'chown -R "${browser_user}:${browser_user}"', 1
            )[1].split("if [", 1)[0]
            assert '"$profile_dir" "$download_dir" "$artifacts_dir"' in ownership_command
            assert '"$RUNTIME_DIR"' not in ownership_command
            assert '"$LOG_DIR"' not in ownership_command
            assert "127.0.0.1:5900" in helper_script
            assert '"${mode}" = "computer"' in helper_script
            assert "start_cdp_proxy" in helper_script
            assert 'ThreadingServer(("127.0.0.1", listen_port)' in helper_script
            assert "--remote-debugging-address=127.0.0.1" in helper_script
            assert 'set -- "--proxy-server=${proxy_endpoint}"' in helper_script
            assert helper_script.count("--proxy-bypass-list='<-loopback>'") == 2
            assert 'proxy_endpoint="${8:-}"' in helper_script
            assert 'proxy_endpoint="${11:-}"' in helper_script
            assert '[ "$#" -ne 11 ] && [ "$#" -ne 12 ]' in helper_script
            assert '[ "$#" -ne 8 ] && [ "$#" -ne 9 ]' in helper_script
            assert "debug_port must be <= 65534" in helper_script
            syntax = subprocess.run(
                ["/bin/sh", "-n"],
                input=helper_script,
                capture_output=True,
                text=True,
                check=False,
            )
            assert syntax.returncode == 0, syntax.stderr
            kernel_path.touch()
            rootfs_path.touch()

        mock_do_build.side_effect = _fake_do_build

        kernel, rootfs = builder.build_browser_rootfs(
            "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMockKey user@test"
        )

        assert kernel.exists()
        assert rootfs.exists()
        extra_files = cast(dict[str, str], mock_do_build.call_args.kwargs["extra_files"])
        assert "celesto-browser-session" in extra_files
        assert "celesto-browser-wait-port" in extra_files

    @patch.object(ImageBuilder, "_host_arch_key", return_value="x86_64")
    @patch.object(ImageBuilder, "check_docker", return_value=True)
    @patch.object(ImageBuilder, "_do_build")
    def test_build_browser_rootfs_rebuilds_when_kernel_profile_changes(
        self,
        mock_do_build: MagicMock,
        _mock_check_docker: MagicMock,
        _mock_host_arch_key: MagicMock,
        tmp_path: Path,
    ) -> None:
        """Browser image cache keys should change when the internal boot profile changes."""
        builder = ImageBuilder(cache_dir=tmp_path / "images")

        def _fake_do_build(
            name: str,
            dockerfile_content: str,
            init_script: str,
            image_dir: Path,
            kernel_path: Path,
            rootfs_path: Path,
            rootfs_size_mb: int,
            **kwargs: object,
        ) -> None:
            del name, dockerfile_content, init_script, rootfs_size_mb
            kernel_path.touch()
            rootfs_path.touch()
            builder._write_fingerprint(image_dir, cast(dict[str, Any], kwargs["fingerprint_data"]))

        mock_do_build.side_effect = _fake_do_build

        with patch.object(builder, "_download_kernel"):
            builder.build_browser_rootfs("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMockKey user@test")
            builder.build_browser_rootfs("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMockKey user@test")
            builder.build_browser_rootfs(
                "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMockKey user@test",
                kernel_profile=KernelBootProfile.QEMU_DESKTOP_INITRAMFS,
            )

        assert mock_do_build.call_count == 2

    @patch.object(ImageBuilder, "_host_arch_key", return_value="x86_64")
    @patch.object(ImageBuilder, "check_docker", return_value=True)
    @patch.object(ImageBuilder, "_do_build")
    def test_build_computer_rootfs_adds_desktop_apps(
        self,
        mock_do_build: MagicMock,
        _mock_check_docker: MagicMock,
        _mock_host_arch_key: MagicMock,
        tmp_path: Path,
    ) -> None:
        """Computer images should add desktop applications without changing browser images."""
        builder = ImageBuilder(cache_dir=tmp_path / "images")

        def _fake_do_build(
            _name: str,
            dockerfile_content: str,
            _init_script: str,
            _image_dir: Path,
            kernel_path: Path,
            rootfs_path: Path,
            _rootfs_size_mb: int,
            **kwargs: object,
        ) -> None:
            assert "tint2 lxterminal pcmanfm mousepad" in dockerfile_content
            assert "xdotool" in dockerfile_content
            assert (
                cast(dict[str, Any], kwargs["fingerprint_data"])["image_type"]
                == "computer-linux-desktop-v1"
            )
            assert "computer-menu.xml" in cast(dict[str, str], kwargs["extra_files"])
            kernel_path.touch()
            rootfs_path.touch()

        mock_do_build.side_effect = _fake_do_build

        builder.build_browser_rootfs(
            "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMockKey user@test",
            name="computer-linux-desktop",
            desktop=True,
        )
        mock_do_build.assert_called_once()

    @pytest.mark.parametrize("runtime_uid,sudo_uid", [(1000, "1000"), (0, "1000")])
    @patch("celesto.images.builder.subprocess.run")
    @patch("celesto.images.builder.run_command")
    def test_runtime_image_build_uses_docker_even_with_installed_loopfs(
        self,
        mock_run_command: MagicMock,
        mock_subprocess_run: MagicMock,
        tmp_path: Path,
        runtime_uid: int,
        sudo_uid: str,
    ) -> None:
        builder = ImageBuilder(cache_dir=tmp_path / "images")
        helper = tmp_path / "celesto-loopfs-helper"
        helper.touch(mode=0o755)

        def _subprocess_side_effect(
            cmd: list[str], *args: object, **kwargs: object
        ) -> subprocess.CompletedProcess[str]:
            if cmd[:2] in (["docker", "build"], ["docker", "create"]):
                return _ok_subprocess_run(cmd, *args, **kwargs)

            if cmd[:2] == ["docker", "export"]:
                tar_index = cmd.index("-o") + 1
                tar_path = Path(cmd[tar_index])
                with tarfile.open(tar_path, "w"):
                    pass
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            if cmd[:2] == ["docker", "run"]:
                volumes = [cmd[i + 1] for i, token in enumerate(cmd) if token == "-v"]
                out_host = Path(volumes[1].split(":", 1)[0])
                rootfs_name = re.search(r"/work/out/(\S+)", cmd[-1])
                assert rootfs_name is not None
                (out_host / rootfs_name.group(1)).write_bytes(b"ext4")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        mock_subprocess_run.side_effect = _subprocess_side_effect

        image_dir = tmp_path / "image"
        image_dir.mkdir()
        kernel_path = image_dir / "vmlinux.bin"
        rootfs_path = image_dir / "rootfs.ext4"

        with (
            patch.object(builder_mod, "LOOPFS_HELPER_PATH", helper),
            patch.object(builder_mod, "LEGACY_LOOPFS_HELPER_PATH", helper),
            patch("celesto.images.builder.os.geteuid", return_value=runtime_uid),
            patch.dict("os.environ", {"SUDO_UID": sudo_uid}),
            patch.object(
                ImageBuilder,
                "_kernel_url_for_host",
                return_value="https://example.invalid/vmlinux",
            ),
            patch.object(ImageBuilder, "_download_kernel"),
            patch(
                "celesto.images.builder._guest_agent_binary",
                return_value=_fake_guest_agent_binary(tmp_path),
            ),
        ):
            builder._do_build(
                name="demo",
                dockerfile_content="FROM scratch\n",
                init_script="#!/bin/sh\n",
                image_dir=image_dir,
                kernel_path=kernel_path,
                rootfs_path=rootfs_path,
                rootfs_size_mb=8,
            )

        assert mock_run_command.call_count == 0
        docker_run_calls = [
            call
            for call in mock_subprocess_run.call_args_list
            if call.args[0][:2] == ["docker", "run"]
        ]
        assert len(docker_run_calls) == 1
        assert rootfs_path.exists()

    @patch("celesto.images.builder.subprocess.run")
    @patch("celesto.images.builder.run_command")
    def test_do_build_preserves_tar_error_when_unmount_fails(
        self, mock_run_command: MagicMock, mock_subprocess_run: MagicMock, tmp_path: Path
    ) -> None:
        builder = ImageBuilder(cache_dir=tmp_path / "images")

        def _subprocess_side_effect(
            cmd: list[str], *args: object, **kwargs: object
        ) -> subprocess.CompletedProcess[str]:
            if cmd[:2] in (["docker", "build"], ["docker", "create"]):
                return _ok_subprocess_run(cmd, *args, **kwargs)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        def _run_command_side_effect(
            cmd: list[str], **kwargs: object
        ) -> subprocess.CompletedProcess[str]:
            if len(cmd) > 1 and cmd[1] == "extract":
                raise CelestoError("extract failed")
            if len(cmd) > 1 and cmd[1] == "umount":
                raise CelestoError("umount failed")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        mock_subprocess_run.side_effect = _subprocess_side_effect
        mock_run_command.side_effect = _run_command_side_effect

        image_dir = tmp_path / "image"
        image_dir.mkdir()
        kernel_path = image_dir / "vmlinux.bin"
        rootfs_path = image_dir / "rootfs.ext4"

        with (
            patch.object(
                ImageBuilder,
                "_loopfs_helper_path",
                return_value=Path("/usr/local/libexec/celesto-loopfs-helper"),
            ),
            patch(
                "celesto.images.builder._guest_agent_binary",
                return_value=_fake_guest_agent_binary(tmp_path),
            ),
            pytest.raises(ImageError, match="extract"),
        ):
            builder._do_build(
                name="demo",
                dockerfile_content="FROM scratch\n",
                init_script="#!/bin/sh\n",
                image_dir=image_dir,
                kernel_path=kernel_path,
                rootfs_path=rootfs_path,
                rootfs_size_mb=8,
            )

        assert mock_run_command.call_count == 3


@pytest.mark.parametrize("method_name", ["build_alpine_ssh_key", "build_debian_ssh_key"])
def test_rebuild_preserves_cached_artifacts_when_docker_is_unavailable(
    method_name: str,
    tmp_path: Path,
) -> None:
    """Rebuild paths should not evict cached files before Docker is confirmed available."""
    builder = ImageBuilder(cache_dir=tmp_path / "images")
    image_name = "cached-image"
    image_dir = builder.cache_dir / image_name
    image_dir.mkdir(parents=True)
    kernel_path = image_dir / "vmlinux.bin"
    rootfs_path = image_dir / "rootfs.ext4"
    kernel_path.write_bytes(b"kernel")
    rootfs_path.write_bytes(b"rootfs")

    build_method = getattr(builder, method_name)

    with (
        patch.object(
            ImageBuilder,
            "_resolve_public_key",
            return_value="ssh-ed25519 AAAA user@test",
        ),
        patch.object(
            ImageBuilder,
            "_resolve_kernel_url",
            return_value="https://example.invalid/vmlinux",
        ),
        patch.object(ImageBuilder, "_check_fingerprint", return_value=False),
        patch.object(ImageBuilder, "check_docker", return_value=False),
        patch.object(
            ImageBuilder,
            "docker_requirement_error",
            return_value=ImageError("docker unavailable"),
        ),
        pytest.raises(ImageError, match="docker unavailable"),
    ):
        build_method("ignored", name=image_name)

    assert kernel_path.exists()
    assert rootfs_path.exists()


class TestFingerprintWithContent:
    """Tests for the cache-key augmentation that includes Dockerfile/init hashes.

    Without this, edits to the Dockerfile or init script don't invalidate the
    local cache — the user keeps getting the old image even though the recipe
    changed.
    """

    def test_dockerfile_change_invalidates_key(self, tmp_path: Path) -> None:
        builder = ImageBuilder(cache_dir=tmp_path)
        inputs = {"size_mb": 512}
        before = builder._fingerprint_with_content(inputs, "FROM alpine:3.19", "init")
        after = builder._fingerprint_with_content(inputs, "FROM alpine:3.20", "init")
        assert before["_dockerfile_sha256"] != after["_dockerfile_sha256"]

    def test_init_script_change_invalidates_key(self, tmp_path: Path) -> None:
        builder = ImageBuilder(cache_dir=tmp_path)
        inputs = {"size_mb": 512}
        before = builder._fingerprint_with_content(inputs, "FROM alpine", "echo old")
        after = builder._fingerprint_with_content(inputs, "FROM alpine", "echo new")
        assert before["_init_script_sha256"] != after["_init_script_sha256"]

    def test_inputs_passthrough(self, tmp_path: Path) -> None:
        """Augmentation must keep the original inputs alongside the content hashes."""
        builder = ImageBuilder(cache_dir=tmp_path)
        inputs = {"size_mb": 512, "ssh_password": "celesto", "extra_packages": ["git"]}
        result = builder._fingerprint_with_content(inputs, "df", "init")
        for key, value in inputs.items():
            assert result[key] == value

    def test_old_fingerprint_files_invalidate_after_dockerfile_change(self, tmp_path: Path) -> None:
        """End-to-end: a stored fingerprint becomes stale when the Dockerfile changes.

        This is the bug that motivated the helper — without it, a fingerprint
        written before a Dockerfile edit would still match after the edit.
        """
        builder = ImageBuilder(cache_dir=tmp_path)
        image_dir = tmp_path / "preset"
        image_dir.mkdir()

        original = builder._fingerprint_with_content(
            {"ssh_password": "celesto"}, "FROM alpine:3.19", "init"
        )
        builder._write_fingerprint(image_dir, original)
        assert builder._check_fingerprint(image_dir, original)

        # Dockerfile changes — same inputs, but the cache key shifts.
        edited = builder._fingerprint_with_content(
            {"ssh_password": "celesto"}, "FROM alpine:3.20", "init"
        )
        assert not builder._check_fingerprint(image_dir, edited)


@pytest.mark.parametrize(
    "recipe",
    ["build_alpine_ssh", "build_alpine_ssh_key", "build_debian_ssh_key", "build_browser_rootfs"],
)
@pytest.mark.parametrize("legacy", [True, False])
@pytest.mark.parametrize("machine", ["x86_64", "aarch64"])
def test_recipe_kernel_pin_upgrade_preserves_saved_vm_kernel(
    recipe: str, legacy: bool, machine: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Legacy recipe builders must not overwrite a saved VM's kernel either."""
    import hashlib

    from celesto.images import published

    builder = ImageBuilder(cache_dir=tmp_path)
    monkeypatch.setattr(builder, "check_docker", lambda: True)
    monkeypatch.setattr(
        builder_mod, "_guest_agent_binary", lambda *args: _fake_guest_agent_binary(tmp_path)
    )
    monkeypatch.setattr(builder, "_host_arch_key", lambda: machine)
    arch: published.Arch = "amd64" if machine == "x86_64" else "arm64"
    old_tag = "kernels-2026.11.24.0" if arch == "amd64" else "kernels-arm64-2026.10.29.0"
    content = b"before"
    fail_build = False

    def build(
        name: str,
        dockerfile_content: str,
        init_script: str,
        image_dir: Path,
        kernel_path: Path,
        rootfs_path: Path,
        rootfs_size_mb: int,
        **kwargs: Any,
    ) -> None:
        if fail_build:
            raise ImageError("rootfs build failed")
        kernel_path.write_bytes(content)
        rootfs_path.write_bytes(b"rootfs")
        data = kwargs["fingerprint_data"]
        if legacy:
            # 0.1.16 hashed the complete published URL with the recipe.
            data = {**data, "kernel_url": kwargs["kernel_url"]}
        builder._write_fingerprint(image_dir, data)

    monkeypatch.setattr(builder, "_do_build", build)
    paths: list[Path] = []
    download = tmp_path / "download"
    monkeypatch.setattr(published, "ensure_base_kernel", lambda *a, **kw: download)
    for tag, content in [(old_tag, b"before"), ("kernels-next", b"after")]:
        download.write_bytes(content)
        # Exercise a URL change on upgrade and a digest-only refresh thereafter.
        prefix = (
            f"https://github.com/CelestoAI/Celesto/releases/download/{tag if legacy else 'fixed'}"
        )
        digest = hashlib.sha256(content).hexdigest()
        monkeypatch.setattr(
            published,
            "BASE_KERNELS",
            {
                arch: published.BaseKernel(
                    arch=arch,
                    elf_url=f"{prefix}/vmlinux-{arch}.elf",
                    image_url=f"{prefix}/vmlinux-{arch}.image",
                    elf_sha256=digest,
                    image_sha256=digest,
                )
                for arch in ("amd64", "arm64")
            },
        )
        args = (
            ()
            if recipe == "build_alpine_ssh"
            else ("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMockKey user@test",)
        )
        with patch.object(builder, "check_docker", return_value=not paths):
            kernel, rootfs = getattr(builder, recipe)(*args, name="upgrade-proof")
        if not paths:
            rootfs.write_bytes(b"saved VM data")
            previous = tmp_path / "upgrade-proof" / "rootfs.ext4"
            if legacy:
                # Reproduce 0.1.16's flat on-disk layout.
                rootfs.replace(previous)
                (rootfs.parent / ".fingerprint").replace(previous.parent / ".fingerprint")
            else:
                # A parallel 0.1.16 build writes only to the old location.
                previous.write_bytes(b"rebuilt by older SDK")
        paths.append(kernel)
    assert rootfs.read_bytes() == b"saved VM data"
    assert paths[0] != paths[1]
    assert [path.read_bytes() for path in paths] == [b"before", b"after"]

    with patch("tempfile.TemporaryDirectory", side_effect=PermissionError("read-only cache")):
        assert getattr(builder, recipe)(*args, name="upgrade-proof") == (kernel, rootfs)

    # Never share a writable Firecracker disk with a fresh QEMU recipe.
    image_url = published.BASE_KERNELS[arch].image_url
    _, other_disk = getattr(builder, recipe)(*args, name="upgrade-proof", kernel_url=image_url)
    assert other_disk != rootfs
    assert other_disk.read_bytes() == b"rootfs"
    assert rootfs.read_bytes() == b"saved VM data"

    fail_build = True
    with pytest.raises(ImageError, match="rootfs build failed"):
        getattr(builder, recipe)(*args, name="upgrade-proof", rootfs_size_mb=2049)
    assert [path.read_bytes() for path in paths] == [b"before", b"after"]
    assert rootfs.read_bytes() == b"saved VM data"


@pytest.mark.parametrize("asset", ["amd64", "arm64", "github-ci-amd64"])
@pytest.mark.parametrize("fmt", ["elf", "image"])
def test_explicit_previous_kernel_rejects_bad_bytes(tmp_path: Path, asset: str, fmt: str) -> None:
    tag = "kernels-arm64-2026.10.29.0" if asset == "arm64" else "kernels-2026.11.24.0"
    url = f"https://github.com/CelestoAI/Celesto/releases/download/{tag}/vmlinux-{asset}.{fmt}"
    builder = ImageBuilder(cache_dir=tmp_path)
    dest, _ = builder._kernel_cache_inputs(tmp_path, url)
    bad = tmp_path / "unchecked"
    bad.write_bytes(b"wrong kernel")
    with (
        patch("celesto.images.published.ensure_base_kernel", return_value=bad),
        patch("urllib.request.urlopen", side_effect=AssertionError("unverified download")),
        pytest.raises(ImageError, match="SHA-256 mismatch"),
    ):
        builder._download_kernel(url, dest)
    assert not dest.exists()
    assert dest.name.startswith("vmlinux-")


class TestDoBuildReplacesRootfsOnlyAfterSuccess:
    """Shared-disk VMs boot from the cached rootfs, so a failed rebuild must keep it.

    Ways this could fail, and which test catches each:
    - ext4 creation fails after clobbering the old file: ``test_ext4_failure``.
    - The kernel download fails after the rootfs was swapped: ``test_kernel_failure``.
    - A failed build leaves a partial temp file behind: both failure tests.
    - A successful build never reaches the cache path: ``test_success``.
    """

    @staticmethod
    def _build(builder: ImageBuilder, image_dir: Path, *, preserve: bool = False) -> None:
        with (
            patch("celesto.images.builder.subprocess.run", side_effect=_ok_subprocess_run),
            patch.object(ImageBuilder, "_loopfs_helper_path", return_value=None),
            patch(
                "celesto.images.builder._guest_agent_binary",
                return_value=_fake_guest_agent_binary(image_dir.parent),
            ),
        ):
            builder._do_build(
                name="demo",
                dockerfile_content="FROM scratch\n",
                init_script="#!/bin/sh\n",
                image_dir=image_dir,
                kernel_path=image_dir / "vmlinux.bin",
                rootfs_path=image_dir / "rootfs.ext4",
                rootfs_size_mb=8,
                kernel_url="https://example.invalid/vmlinux",
                fingerprint_data={"recipe": "new"},
                preserve_existing_rootfs=preserve,
            )

    @staticmethod
    def _cached_image(tmp_path: Path) -> tuple[ImageBuilder, Path]:
        image_dir = tmp_path / "image"
        image_dir.mkdir()
        (image_dir / "rootfs.ext4").write_bytes(b"old")
        return ImageBuilder(cache_dir=tmp_path / "images"), image_dir

    @staticmethod
    def _write_new_rootfs(_tar: Path, rootfs_path: Path, _size: int, _tmp: Path) -> None:
        rootfs_path.write_bytes(b"new")

    def test_first_completed_recipe_disk_survives_a_second_builder(self, tmp_path: Path) -> None:
        builder = ImageBuilder(cache_dir=tmp_path / "images")
        image_dir = tmp_path / "recipe"
        image_dir.mkdir()
        disk = image_dir / "rootfs.ext4"
        with (
            patch.object(
                ImageBuilder, "_create_ext4_with_docker", side_effect=self._write_new_rootfs
            ),
            patch.object(ImageBuilder, "_download_kernel"),
            # Docker can produce a root-owned ext4 file on Linux.
            patch.object(Path, "hardlink_to", side_effect=PermissionError("protected hardlinks")),
        ):
            self._build(builder, image_dir, preserve=True)
            assert disk.read_bytes() == b"new"
            disk.write_bytes(b"saved VM data")
            self._build(builder, image_dir, preserve=True)
        assert disk.read_bytes() == b"saved VM data"

    def test_ext4_failure(self, tmp_path: Path) -> None:
        builder, image_dir = self._cached_image(tmp_path)

        def partial_then_fail(_tar: Path, rootfs_path: Path, _size: int, _tmp: Path) -> None:
            rootfs_path.write_bytes(b"partial")
            raise ImageError("ext4 failed")

        with (
            patch.object(ImageBuilder, "_create_ext4_with_docker", side_effect=partial_then_fail),
            pytest.raises(ImageError, match="ext4 failed"),
        ):
            self._build(builder, image_dir)

        assert (image_dir / "rootfs.ext4").read_bytes() == b"old"
        assert [path.name for path in image_dir.iterdir()] == ["rootfs.ext4"]

    def test_kernel_failure(self, tmp_path: Path) -> None:
        builder, image_dir = self._cached_image(tmp_path)

        with (
            patch.object(
                ImageBuilder, "_create_ext4_with_docker", side_effect=self._write_new_rootfs
            ),
            patch.object(ImageBuilder, "_download_kernel", side_effect=ImageError("kernel failed")),
            pytest.raises(ImageError, match="kernel failed"),
        ):
            self._build(builder, image_dir)

        assert (image_dir / "rootfs.ext4").read_bytes() == b"old"
        assert [path.name for path in image_dir.iterdir()] == ["rootfs.ext4"]

    def test_success(self, tmp_path: Path) -> None:
        builder, image_dir = self._cached_image(tmp_path)

        with (
            patch.object(
                ImageBuilder, "_create_ext4_with_docker", side_effect=self._write_new_rootfs
            ),
            patch.object(ImageBuilder, "_download_kernel"),
        ):
            self._build(builder, image_dir)

        assert (image_dir / "rootfs.ext4").read_bytes() == b"new"
        assert builder._check_fingerprint(image_dir, {"recipe": "new"})
