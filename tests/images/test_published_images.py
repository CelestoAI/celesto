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

"""Tests for the published-image manifest and resolution path."""

import hashlib
import re
from collections import defaultdict
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import MagicMock, patch

import pytest

from celesto.exceptions import ImageError
from celesto.images import published as published_module
from celesto.images.manager import LocalImage
from celesto.images.published import (
    BASE_KERNELS,
    IMAGES_RELEASE_TAG,
    MANIFEST,
    Arch,
    BaseKernel,
    KernelFormat,
    KernelProfile,
    ManifestKey,
    Preset,
    PublishedImage,
    _decompress_zstd,
    _decompressed_rootfs_sidecar_value,
    cache_name,
    ensure_base_kernel,
    ensure_published_image,
    is_preset_published,
    lookup,
    to_image_source,
)


def test_published_ubuntu_manifest_shares_rootfs_for_qemu_and_firecracker() -> None:
    """The live manifest keeps QEMU and Firecracker on the same Ubuntu rootfs."""
    qemu = MANIFEST[("ubuntu", "amd64", "qemu", "ubuntu")]
    firecracker = MANIFEST[("ubuntu", "amd64", "firecracker", "ubuntu")]

    assert qemu.rootfs_url == firecracker.rootfs_url
    assert qemu.rootfs_sha256 == firecracker.rootfs_sha256


@pytest.fixture
def sample_entry() -> PublishedImage:
    """A manifest entry pointing at an UNCOMPRESSED rootfs.

    Most resolution tests don't care about the compression path; using an
    uncompressed URL keeps the fixture data simple. See ``compressed_entry``
    for the .zst-handling tests.
    """
    return PublishedImage(
        preset="ubuntu",
        arch="amd64",
        vmm="firecracker",
        os="ubuntu",
        kernel_url="https://example.com/ubuntu-amd64-vmlinux.bin",
        kernel_sha256=hashlib.sha256(b"fake-kernel").hexdigest(),
        rootfs_url="https://example.com/ubuntu-amd64-rootfs.ext4",
        rootfs_sha256=hashlib.sha256(b"fake-rootfs").hexdigest(),
    )


@pytest.fixture
def sample_manifest(
    sample_entry: PublishedImage,
) -> dict[ManifestKey, PublishedImage]:
    return {
        (sample_entry.preset, sample_entry.arch, sample_entry.vmm, sample_entry.os): sample_entry
    }


class TestNaming:
    def test_release_tag_constant_format(self) -> None:
        # Image/rootfs releases use CalVer because they are content snapshots,
        # not Celesto package releases.
        assert re.fullmatch(r"images-\d{4}\.\d{2}\.\d{2}\.\d+", IMAGES_RELEASE_TAG)

    def test_previous_tag_override_preserves_amd64_checksums(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import runpy

        monkeypatch.setenv("CELESTO_KERNELS_RELEASE_TAG", "kernels-2026.11.24.0")
        module = runpy.run_path(str(published_module.__file__))
        for catalog in ("BASE_KERNELS", "CI_KERNELS"):
            entry = module[catalog]["amd64"]
            previous = module["_PREVIOUS_" + catalog]["amd64"]
            for fmt in ("elf", "image"):
                assert entry.url_for(fmt) == previous.url_for(fmt)
                assert entry.sha256_for(fmt) == previous.sha256_for(fmt)
                _, resolved, _ = module["published_kernel_for_url"](entry.url_for(fmt))
                assert resolved == previous
        assert module["BASE_KERNELS"]["arm64"].elf_url == BASE_KERNELS["arm64"].elf_url

    def test_release_url_uses_env_override_when_set(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CELESTO_IMAGES_RELEASE_TAG", "images-v0.0.16")

        assert published_module._images_release_tag() == "images-v0.0.16"
        assert "/images-v0.0.16/" not in published_module._release_kernel_url("amd64", "elf")
        monkeypatch.setenv("CELESTO_KERNELS_RELEASE_TAG", "")
        assert f"/{published_module.KERNELS_RELEASE_TAG}/" in published_module._release_kernel_url(
            "amd64", "elf"
        )
        monkeypatch.setenv("CELESTO_KERNELS_RELEASE_TAG", "kernels-candidate")
        assert "/kernels-candidate/" in published_module._release_kernel_url("amd64", "elf")
        assert (
            f"/{published_module.ARM_KERNELS_RELEASE_TAG}/"
            in published_module._release_kernel_url("arm64", "image")
        )
        assert "/images-v0.0.16/" in published_module._release_asset_url(
            "linux-desktop", "amd64", "rootfs.ext4.zst"
        )

    def test_empty_release_tag_env_uses_pinned_tag(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CELESTO_IMAGES_RELEASE_TAG", "")

        assert published_module._images_release_tag() == IMAGES_RELEASE_TAG

    def test_cache_name_includes_preset_version_arch_vmm(self) -> None:
        assert (
            cache_name("ubuntu", "amd64", "firecracker", version="0.0.13")
            == "ubuntu-v0.0.13-amd64-firecracker"
        )

    def test_cache_name_distinguishes_arches(self) -> None:
        amd = cache_name("ubuntu", "amd64", "firecracker", version="0.0.13")
        arm = cache_name("ubuntu", "arm64", "firecracker", version="0.0.13")
        assert amd != arm

    def test_cache_name_distinguishes_versions(self) -> None:
        v1 = cache_name("ubuntu", "amd64", "firecracker", version="0.0.13")
        v2 = cache_name("ubuntu", "amd64", "firecracker", version="0.0.14")
        assert v1 != v2

    def test_cache_name_distinguishes_vmms(self) -> None:
        """A user with both firecracker and qemu caches must not share a path."""
        fc = cache_name("linux-desktop", "amd64", "firecracker", version="0.0.13")
        qe = cache_name("linux-desktop", "amd64", "qemu", version="0.0.13")
        assert fc != qe

    def test_cache_name_ubuntu_omits_os_suffix(self) -> None:
        """Ubuntu cache names stay backward-compatible (no -ubuntu segment)
        so an existing on-disk cache from before the OS dimension landed
        is still picked up without forcing a re-download."""
        assert (
            cache_name("ubuntu", "amd64", "firecracker", version="0.0.13", os="ubuntu")
            == "ubuntu-v0.0.13-amd64-firecracker"
        )

    def test_cache_name_alpine_appends_os_suffix(self) -> None:
        """Alpine cache namespace is distinct from Ubuntu so users running
        both flavours don't share rootfs files."""
        assert (
            cache_name("ubuntu", "amd64", "firecracker", version="0.0.13", os="alpine")
            == "ubuntu-v0.0.13-amd64-firecracker-alpine"
        )


class TestLookup:
    def test_returns_matching_entry(
        self,
        sample_entry: PublishedImage,
        sample_manifest: dict[ManifestKey, PublishedImage],
    ) -> None:
        assert lookup("ubuntu", "amd64", "firecracker", manifest=sample_manifest) is sample_entry

    def test_missing_pair_raises_image_error(
        self,
        sample_manifest: dict[ManifestKey, PublishedImage],
    ) -> None:
        with pytest.raises(ImageError, match="No published image for preset 'ubuntu'"):
            lookup("ubuntu", "arm64", "firecracker", manifest=sample_manifest)

    def test_error_lists_available_tuples(
        self,
        sample_manifest: dict[ManifestKey, PublishedImage],
    ) -> None:
        with pytest.raises(ImageError, match="ubuntu/amd64/firecracker"):
            lookup("linux-desktop", "amd64", "firecracker", manifest=sample_manifest)

    def test_error_when_manifest_empty(self) -> None:
        with pytest.raises(ImageError, match=r"available: \(none\)"):
            lookup("ubuntu", "amd64", "firecracker", manifest={})

    def test_error_mentions_vmm_dimension(
        self,
        sample_manifest: dict[ManifestKey, PublishedImage],
    ) -> None:
        """Looking up a vmm that doesn't exist names it explicitly."""
        with pytest.raises(ImageError, match=r"vmm 'qemu'"):
            lookup("ubuntu", "amd64", "qemu", manifest=sample_manifest)

    def test_default_manifest_used_when_not_overridden(self) -> None:
        # Verify lookup against the default (bundled) manifest finds known
        # entries and rejects unknown ones with the standard error.
        if not MANIFEST:
            pytest.skip("default manifest is empty in this release")
        first_key = next(iter(MANIFEST))
        assert lookup(*first_key) is MANIFEST[first_key]
        # An invented preset name is guaranteed to be missing — using a real
        # preset risks silently passing once it ships rows.
        with pytest.raises(ImageError, match="No published image"):
            lookup("definitely-not-a-real-preset", "arm64", "firecracker")  # type: ignore[arg-type]

    def test_alpine_lookup_misses_when_only_ubuntu_published(
        self,
        sample_manifest: dict[ManifestKey, PublishedImage],
    ) -> None:
        """Asking for alpine when only ubuntu is in the manifest must
        raise — falls through to install-at-boot at the CLI layer."""
        with pytest.raises(ImageError, match=r"os 'alpine'"):
            lookup("ubuntu", "amd64", "firecracker", "alpine", manifest=sample_manifest)


class TestIsPresetPublished:
    def test_true_for_registered_entry(
        self,
        sample_manifest: dict[ManifestKey, PublishedImage],
    ) -> None:
        assert is_preset_published("ubuntu", "amd64", "firecracker", manifest=sample_manifest)

    def test_false_for_missing_arch(
        self,
        sample_manifest: dict[ManifestKey, PublishedImage],
    ) -> None:
        assert not is_preset_published("ubuntu", "arm64", "firecracker", manifest=sample_manifest)

    def test_false_for_missing_vmm(
        self,
        sample_manifest: dict[ManifestKey, PublishedImage],
    ) -> None:
        assert not is_preset_published("ubuntu", "amd64", "qemu", manifest=sample_manifest)

    def test_accepts_arbitrary_preset_string(
        self,
        sample_manifest: dict[ManifestKey, PublishedImage],
    ) -> None:
        # Presets that aren't in the Preset literal must just return False, not
        # raise — the CLI passes user-typed preset names straight through.
        assert not is_preset_published(
            "totally-made-up", "amd64", "firecracker", manifest=sample_manifest
        )

    def test_empty_manifest_returns_false(self) -> None:
        assert not is_preset_published("ubuntu", "amd64", "firecracker", manifest={})

    def test_default_manifest_used_when_not_overridden(self) -> None:
        # Cross-check against the bundled MANIFEST: at least one of its entries
        # must report True, and a guaranteed-missing tuple must report False.
        if not MANIFEST:
            pytest.skip("default manifest is empty in this release")
        preset, arch, vmm, os = next(iter(MANIFEST))
        assert is_preset_published(preset, arch, vmm, os)
        assert not is_preset_published("definitely-not-a-real-preset", arch, vmm, os)


class TestToImageSource:
    def test_propagates_urls_and_shas(self, sample_entry: PublishedImage) -> None:
        source = to_image_source(sample_entry, version="0.0.13")
        assert source.kernel_url == sample_entry.kernel_url
        assert source.kernel_sha256 == sample_entry.kernel_sha256
        assert source.rootfs_url == sample_entry.rootfs_url
        assert source.rootfs_sha256 == sample_entry.rootfs_sha256

    def test_name_uses_cache_name_for_alpine_entry(self) -> None:
        """Alpine entries must round-trip through cache_name with os='alpine'
        so the on-disk cache namespace matches what to_image_source produces."""
        entry = PublishedImage(
            preset="ubuntu",
            arch="amd64",
            vmm="firecracker",
            os="alpine",
            kernel_url="https://example.com/ubuntu-amd64-vmlinux.bin",
            kernel_sha256=hashlib.sha256(b"fake-kernel").hexdigest(),
            rootfs_url="https://example.com/ubuntu-amd64-alpine-rootfs.ext4",
            rootfs_sha256=hashlib.sha256(b"fake-rootfs").hexdigest(),
        )
        source = to_image_source(entry, version="0.0.13")
        assert source.name == cache_name(
            entry.preset,
            entry.arch,
            entry.vmm,
            version="0.0.13",
            os="alpine",
        )
        # And the alpine and ubuntu cache names must differ for the same
        # (preset, arch, vmm) — otherwise running both flavours would
        # silently share rootfs files on disk.
        assert source.name != cache_name(
            entry.preset, entry.arch, entry.vmm, version="0.0.13", os="ubuntu"
        )


class TestEnsurePublishedImage:
    def test_returns_cached_without_download(
        self,
        tmp_path: Path,
        sample_manifest: dict[ManifestKey, PublishedImage],
        sample_entry: PublishedImage,
    ) -> None:
        version = "0.0.13"
        image_dir = tmp_path / cache_name("ubuntu", "amd64", "firecracker", version=version)
        image_dir.mkdir(parents=True)
        (image_dir / f"vmlinux-{sample_entry.kernel_sha256}.bin").write_bytes(b"fake-kernel")
        (image_dir / "rootfs.ext4").write_bytes(b"fake-rootfs")

        with patch("celesto.images.manager.requests.get") as mock_get:
            local = ensure_published_image(
                "ubuntu",
                "amd64",
                "firecracker",
                cache_dir=tmp_path,
                manifest=sample_manifest,
                version=version,
            )
            mock_get.assert_not_called()

        assert isinstance(local, LocalImage)
        assert local.kernel_path == image_dir / f"vmlinux-{sample_entry.kernel_sha256}.bin"
        assert local.rootfs_path == image_dir / "rootfs.ext4"

    @patch("celesto.images.manager.requests.get")
    def test_downloads_when_missing(
        self,
        mock_get: MagicMock,
        tmp_path: Path,
        sample_manifest: dict[ManifestKey, PublishedImage],
    ) -> None:
        version = "0.0.13"
        bodies = [b"fake-kernel", b"fake-rootfs"]
        call = {"i": 0}

        def factory(*_args: object, **_kwargs: object) -> MagicMock:
            body = bodies[call["i"]]
            call["i"] += 1
            resp = MagicMock()
            resp.raise_for_status = MagicMock()
            resp.headers.get.return_value = None
            resp.iter_content = lambda chunk_size, body=body: iter([body])
            return resp

        mock_get.side_effect = factory

        local = ensure_published_image(
            "ubuntu",
            "amd64",
            "firecracker",
            cache_dir=tmp_path,
            manifest=sample_manifest,
            version=version,
        )

        assert local.kernel_path.read_bytes() == b"fake-kernel"
        assert local.rootfs_path.read_bytes() == b"fake-rootfs"
        assert mock_get.call_count == 2

    @patch("celesto.images.manager.requests.get")
    def test_download_progress_callback_receives_asset_labels(
        self,
        mock_get: MagicMock,
        tmp_path: Path,
        sample_manifest: dict[ManifestKey, PublishedImage],
    ) -> None:
        """First-run published downloads should report visible asset progress."""
        version = "0.0.13"
        bodies = [b"fake-kernel", b"fake-rootfs"]
        call = {"i": 0}

        def factory(*_args: object, **_kwargs: object) -> MagicMock:
            body = bodies[call["i"]]
            call["i"] += 1
            resp = MagicMock()
            resp.raise_for_status = MagicMock()
            resp.headers.get.return_value = str(len(body))
            resp.iter_content = lambda chunk_size, body=body: iter([body])
            return resp

        events: list[tuple[str, int, int | None]] = []
        mock_get.side_effect = factory

        ensure_published_image(
            "ubuntu",
            "amd64",
            "firecracker",
            cache_dir=tmp_path,
            manifest=sample_manifest,
            version=version,
            on_download=lambda label, chunk, total: events.append((label, chunk, total)),
        )

        assert events == [
            ("kernel", len(b"fake-kernel"), len(b"fake-kernel")),
            ("rootfs", len(b"fake-rootfs"), len(b"fake-rootfs")),
        ]

    def test_unknown_tuple_raises_before_touching_filesystem(
        self,
        tmp_path: Path,
        sample_manifest: dict[ManifestKey, PublishedImage],
    ) -> None:
        with pytest.raises(ImageError, match="No published image"):
            ensure_published_image(
                "ubuntu",
                "arm64",
                "firecracker",
                cache_dir=tmp_path,
                manifest=sample_manifest,
            )
        # No cache directory should have been created for the missing entry.
        assert list(tmp_path.iterdir()) == []

    def test_different_vmms_get_different_cache_dirs(
        self,
        tmp_path: Path,
    ) -> None:
        """Same (preset, arch) but different vmms must NOT share cache state.

        A user who runs both firecracker and qemu variants gets two cache
        directories. They share nothing — different kernels, possibly
        different rootfs URLs. Even if the rootfs is identical bytes, the
        cache layout keeps them isolated to avoid cross-vmm cache poisoning.
        """
        version = "0.0.13"
        # Pre-populate two distinct caches at the expected paths.
        for vmm in ("firecracker", "qemu"):
            image_dir = tmp_path / cache_name("ubuntu", "amd64", vmm, version=version)
            image_dir.mkdir(parents=True)
            (
                image_dir / f"vmlinux-{hashlib.sha256(f'kernel-{vmm}'.encode()).hexdigest()}.bin"
            ).write_bytes(f"kernel-{vmm}".encode())
            (image_dir / "rootfs.ext4").write_bytes(b"shared-rootfs")

        # Build a manifest with both vmm rows pointing at distinct kernel URLs.
        manifest: dict[ManifestKey, PublishedImage] = {}
        for vmm in ("firecracker", "qemu"):
            manifest[("ubuntu", "amd64", vmm, "ubuntu")] = PublishedImage(  # type: ignore[index]
                preset="ubuntu",
                arch="amd64",
                vmm=vmm,  # type: ignore[arg-type]
                os="ubuntu",
                kernel_url=f"https://example.com/ubuntu-{vmm}-kernel",
                kernel_sha256=hashlib.sha256(f"kernel-{vmm}".encode()).hexdigest(),
                rootfs_url="https://example.com/ubuntu-rootfs.ext4",
                rootfs_sha256=hashlib.sha256(b"shared-rootfs").hexdigest(),
            )

        with patch("celesto.images.manager.requests.get") as mock_get:
            fc_local = ensure_published_image(
                "ubuntu",
                "amd64",
                "firecracker",
                cache_dir=tmp_path,
                manifest=manifest,
                version=version,
            )
            qe_local = ensure_published_image(
                "ubuntu",
                "amd64",
                "qemu",
                cache_dir=tmp_path,
                manifest=manifest,
                version=version,
            )
            mock_get.assert_not_called()

        # Distinct paths, distinct kernel bytes.
        assert fc_local.kernel_path != qe_local.kernel_path
        assert fc_local.kernel_path.read_bytes() == b"kernel-firecracker"
        assert qe_local.kernel_path.read_bytes() == b"kernel-qemu"


class TestZstdDecompression:
    """Tests for the .zst rootfs decompression path.

    Published images ship as zstd-compressed rootfs files (~5-7x smaller
    on the wire). ImageManager downloads + SHA-verifies the compressed
    bytes; ensure_published_image then decompresses alongside.
    """

    @pytest.fixture
    def compressed_entry(self) -> tuple[PublishedImage, bytes, bytes, bytes]:
        """A manifest entry whose rootfs SHA matches a real zstd payload.

        Returns ``(entry, kernel_bytes, rootfs_zst, rootfs_plain)`` so each
        test can both feed the right wire bytes to the mock HTTP handler
        AND assert on the decompressed payload.
        """
        import zstandard

        kernel_bytes = b"fake-kernel-bytes"
        rootfs_plain = b"this is the plaintext rootfs content for testing"
        rootfs_zst = zstandard.ZstdCompressor(level=3).compress(rootfs_plain)

        entry = PublishedImage(
            preset="ubuntu",
            arch="amd64",
            vmm="firecracker",
            os="ubuntu",
            kernel_url="https://example.com/ubuntu-amd64-vmlinux.bin",
            kernel_sha256=hashlib.sha256(kernel_bytes).hexdigest(),
            rootfs_url="https://example.com/ubuntu-amd64-rootfs.ext4.zst",
            rootfs_sha256=hashlib.sha256(rootfs_zst).hexdigest(),
        )
        return entry, kernel_bytes, rootfs_zst, rootfs_plain

    @patch("celesto.images.manager.requests.get")
    def test_compressed_rootfs_is_decompressed_after_download(
        self,
        mock_get: MagicMock,
        compressed_entry: tuple[PublishedImage, bytes, bytes, bytes],
        tmp_path: Path,
    ) -> None:
        entry, kernel_bytes, rootfs_zst, rootfs_plain = compressed_entry
        manifest = {(entry.preset, entry.arch, entry.vmm, entry.os): entry}
        bodies = [kernel_bytes, rootfs_zst]
        call = {"i": 0}

        def factory(*_args: object, **_kwargs: object) -> MagicMock:
            body = bodies[call["i"]]
            call["i"] += 1
            resp = MagicMock()
            resp.raise_for_status = MagicMock()
            resp.headers.get.return_value = None
            resp.iter_content = lambda chunk_size, body=body: iter([body])
            return resp

        mock_get.side_effect = factory

        local = ensure_published_image(
            entry.preset,
            entry.arch,
            entry.vmm,
            cache_dir=tmp_path,
            manifest=manifest,
            version="0.0.13",
        )

        assert local.rootfs_path.name == "rootfs.ext4"  # decompressed sibling
        assert local.rootfs_path.read_bytes() == rootfs_plain
        # The compressed file is kept alongside so SHA verification can
        # re-run on subsequent calls without re-downloading.
        assert (local.rootfs_path.parent / "rootfs.ext4.zst").is_file()

    @patch("celesto.images.manager.requests.get")
    def test_decompression_skipped_on_subsequent_call(
        self,
        mock_get: MagicMock,
        compressed_entry: tuple[PublishedImage, bytes, bytes, bytes],
        tmp_path: Path,
    ) -> None:
        """Second call must not re-download AND not re-decompress."""
        entry, kernel_bytes, rootfs_zst, rootfs_plain = compressed_entry
        manifest = {(entry.preset, entry.arch, entry.vmm, entry.os): entry}

        # Pre-populate the cache: compressed file + decompressed sibling +
        # the SHA sidecar that keys the decompressed file to the .zst's
        # SHA. Without the sidecar matching the manifest's rootfs_sha256,
        # ensure_published_image re-decompresses (intended behavior — see
        # the cache-invalidation comment in published.py).
        image_dir = tmp_path / cache_name(entry.preset, entry.arch, entry.vmm, "0.0.13")
        image_dir.mkdir(parents=True)
        (image_dir / f"vmlinux-{entry.kernel_sha256}.bin").write_bytes(kernel_bytes)
        (image_dir / "rootfs.ext4.zst").write_bytes(rootfs_zst)
        (image_dir / "rootfs.ext4").write_bytes(rootfs_plain)
        (image_dir / "rootfs.ext4.from-sha256").write_text(
            _decompressed_rootfs_sidecar_value(entry.rootfs_sha256)
        )

        with patch("celesto.images.published._decompress_zstd") as mock_decompress:
            local = ensure_published_image(
                entry.preset,
                entry.arch,
                entry.vmm,
                cache_dir=tmp_path,
                manifest=manifest,
                version="0.0.13",
            )
            mock_decompress.assert_not_called()
            mock_get.assert_not_called()

        assert local.rootfs_path.read_bytes() == rootfs_plain

    @patch("celesto.images.manager.requests.get")
    def test_decompression_reruns_when_zst_sha_changes(
        self,
        mock_get: MagicMock,
        compressed_entry: tuple[PublishedImage, bytes, bytes, bytes],
        tmp_path: Path,
    ) -> None:
        """A refreshed .zst (different SHA) must re-decompress, not silently
        serve the stale .ext4 from the previous SHA. The bug this guards
        against: the linux-desktop rootfs uid bake regression hid behind a
        cached decompressed .ext4 even after the .zst was re-fetched."""
        entry, kernel_bytes, rootfs_zst, rootfs_plain = compressed_entry
        manifest = {(entry.preset, entry.arch, entry.vmm, entry.os): entry}

        image_dir = tmp_path / cache_name(entry.preset, entry.arch, entry.vmm, "0.0.13")
        image_dir.mkdir(parents=True)
        (image_dir / f"vmlinux-{entry.kernel_sha256}.bin").write_bytes(kernel_bytes)
        (image_dir / "rootfs.ext4.zst").write_bytes(rootfs_zst)
        (image_dir / "rootfs.ext4").write_bytes(rootfs_plain)
        # Versioned sidecar from a PREVIOUS rootfs SHA (not the one in `entry`).
        (image_dir / "rootfs.ext4.from-sha256").write_text(
            _decompressed_rootfs_sidecar_value("0" * 64)
        )

        with patch("celesto.images.published._decompress_zstd") as mock_decompress:
            ensure_published_image(
                entry.preset,
                entry.arch,
                entry.vmm,
                cache_dir=tmp_path,
                manifest=manifest,
                version="0.0.13",
            )
            mock_decompress.assert_called_once()
            mock_get.assert_not_called()

        assert (image_dir / "rootfs.ext4.from-sha256").read_text().strip() == (
            _decompressed_rootfs_sidecar_value(entry.rootfs_sha256)
        )

    @patch("celesto.images.manager.requests.get")
    def test_decompression_reruns_when_cached_zst_is_replaced(
        self,
        mock_get: MagicMock,
        compressed_entry: tuple[PublishedImage, bytes, bytes, bytes],
        tmp_path: Path,
    ) -> None:
        """A sidecar that already equals the pin must not keep a stale
        rootfs.ext4 alive once ensure_image re-downloads the .zst: the
        writable sidecar is a cache key, not proof of provenance (security
        audit run-1)."""
        entry, kernel_bytes, rootfs_zst, rootfs_plain = compressed_entry
        manifest = {(entry.preset, entry.arch, entry.vmm, entry.os): entry}

        import zstandard

        tampered_plain = b"tampered rootfs content"
        image_dir = tmp_path / cache_name(entry.preset, entry.arch, entry.vmm, "0.0.13")
        image_dir.mkdir(parents=True)
        (image_dir / f"vmlinux-{entry.kernel_sha256}.bin").write_bytes(kernel_bytes)
        (image_dir / "rootfs.ext4.zst").write_bytes(zstandard.compress(tampered_plain))
        (image_dir / "rootfs.ext4").write_bytes(tampered_plain)
        (image_dir / "rootfs.ext4.from-sha256").write_text(
            _decompressed_rootfs_sidecar_value(entry.rootfs_sha256)
        )

        bodies = [kernel_bytes, rootfs_zst]
        call = {"i": 0}

        def factory(*_args: object, **_kwargs: object) -> MagicMock:
            body = bodies[call["i"]]
            call["i"] += 1
            resp = MagicMock()
            resp.raise_for_status = MagicMock()
            resp.headers.get.return_value = None
            resp.iter_content = lambda chunk_size, body=body: iter([body])
            return resp

        mock_get.side_effect = factory

        local = ensure_published_image(
            entry.preset,
            entry.arch,
            entry.vmm,
            cache_dir=tmp_path,
            manifest=manifest,
            version="0.0.13",
        )

        assert mock_get.call_count == 2
        assert local.rootfs_path.read_bytes() == rootfs_plain
        assert (image_dir / "rootfs.ext4.from-sha256").read_text().strip() == (
            _decompressed_rootfs_sidecar_value(entry.rootfs_sha256)
        )

    @patch("celesto.images.manager.requests.get")
    def test_interrupted_redownload_drops_stale_sidecar(
        self,
        mock_get: MagicMock,
        compressed_entry: tuple[PublishedImage, bytes, bytes, bytes],
        tmp_path: Path,
    ) -> None:
        """A re-download that dies after its first byte must leave no
        pin-matching sidecar beside the stale rootfs.ext4, or the next
        start (whose .zst may by then verify) would serve it."""
        entry, kernel_bytes, _rootfs_zst, _ = compressed_entry
        manifest = {(entry.preset, entry.arch, entry.vmm, entry.os): entry}
        image_dir = tmp_path / cache_name(entry.preset, entry.arch, entry.vmm, "0.0.13")
        image_dir.mkdir(parents=True)
        (image_dir / f"vmlinux-{entry.kernel_sha256}.bin").write_bytes(kernel_bytes)
        (image_dir / "rootfs.ext4.zst").write_bytes(b"not the pinned zst")
        (image_dir / "rootfs.ext4").write_bytes(b"tampered")
        sidecar = image_dir / "rootfs.ext4.from-sha256"
        sidecar.write_text(_decompressed_rootfs_sidecar_value(entry.rootfs_sha256))

        def chunks() -> Iterator[bytes]:
            yield kernel_bytes[:4]
            raise ConnectionError("link dropped")

        resp = MagicMock()
        resp.raise_for_status = MagicMock()
        resp.headers.get.return_value = None
        resp.iter_content = lambda chunk_size: chunks()
        mock_get.return_value = resp

        with pytest.raises(Exception):  # noqa: B017 — any failure shape, the sidecar is what matters
            ensure_published_image(
                entry.preset,
                entry.arch,
                entry.vmm,
                cache_dir=tmp_path,
                manifest=manifest,
                version="0.0.13",
            )
        assert not sidecar.exists()
        assert (image_dir / "rootfs.ext4.zst").read_bytes() == b"not the pinned zst"

    def test_unreadable_sidecar_is_treated_as_missing(
        self,
        compressed_entry: tuple[PublishedImage, bytes, bytes, bytes],
        tmp_path: Path,
    ) -> None:
        """Garbage bytes in the sidecar must regenerate, not crash every start."""
        entry, kernel_bytes, rootfs_zst, rootfs_plain = compressed_entry
        manifest = {(entry.preset, entry.arch, entry.vmm, entry.os): entry}
        image_dir = tmp_path / cache_name(entry.preset, entry.arch, entry.vmm, "0.0.13")
        image_dir.mkdir(parents=True)
        (image_dir / f"vmlinux-{entry.kernel_sha256}.bin").write_bytes(kernel_bytes)
        (image_dir / "rootfs.ext4.zst").write_bytes(rootfs_zst)
        (image_dir / "rootfs.ext4").write_bytes(b"stale")
        (image_dir / "rootfs.ext4.from-sha256").write_bytes(b"\xff\xfe garbage")

        with patch("celesto.images.manager.requests.get") as mock_get:
            local = ensure_published_image(
                entry.preset,
                entry.arch,
                entry.vmm,
                cache_dir=tmp_path,
                manifest=manifest,
                version="0.0.13",
            )
            mock_get.assert_not_called()
        assert local.rootfs_path.read_bytes() == rootfs_plain
        assert (image_dir / "rootfs.ext4.from-sha256").read_text().strip() == (
            _decompressed_rootfs_sidecar_value(entry.rootfs_sha256)
        )

    def test_directory_at_decompressed_path_is_replaced(
        self,
        compressed_entry: tuple[PublishedImage, bytes, bytes, bytes],
        tmp_path: Path,
    ) -> None:
        """A directory squatting on rootfs.ext4 must not make every start
        fail; the rebuild replaces it."""
        entry, kernel_bytes, rootfs_zst, rootfs_plain = compressed_entry
        manifest = {(entry.preset, entry.arch, entry.vmm, entry.os): entry}
        image_dir = tmp_path / cache_name(entry.preset, entry.arch, entry.vmm, "0.0.13")
        image_dir.mkdir(parents=True)
        (image_dir / f"vmlinux-{entry.kernel_sha256}.bin").write_bytes(kernel_bytes)
        (image_dir / "rootfs.ext4.zst").write_bytes(rootfs_zst)
        (image_dir / "rootfs.ext4").mkdir()
        (image_dir / "rootfs.ext4" / "x").write_bytes(b"x")

        with patch("celesto.images.manager.requests.get") as mock_get:
            local = ensure_published_image(
                entry.preset,
                entry.arch,
                entry.vmm,
                cache_dir=tmp_path,
                manifest=manifest,
                version="0.0.13",
            )
            mock_get.assert_not_called()
        assert local.rootfs_path.read_bytes() == rootfs_plain

    @patch("celesto.images.manager.requests.get")
    def test_decompression_reruns_when_sidecar_format_is_old(
        self,
        mock_get: MagicMock,
        compressed_entry: tuple[PublishedImage, bytes, bytes, bytes],
        tmp_path: Path,
    ) -> None:
        """Old bare-SHA sidecars must re-decompress into sparse cache files."""
        entry, kernel_bytes, rootfs_zst, rootfs_plain = compressed_entry
        manifest = {(entry.preset, entry.arch, entry.vmm, entry.os): entry}

        image_dir = tmp_path / cache_name(entry.preset, entry.arch, entry.vmm, "0.0.13")
        image_dir.mkdir(parents=True)
        (image_dir / f"vmlinux-{entry.kernel_sha256}.bin").write_bytes(kernel_bytes)
        (image_dir / "rootfs.ext4.zst").write_bytes(rootfs_zst)
        (image_dir / "rootfs.ext4").write_bytes(rootfs_plain)
        (image_dir / "rootfs.ext4.from-sha256").write_text(entry.rootfs_sha256)

        with patch("celesto.images.published._decompress_zstd") as mock_decompress:
            ensure_published_image(
                entry.preset,
                entry.arch,
                entry.vmm,
                cache_dir=tmp_path,
                manifest=manifest,
                version="0.0.13",
            )
            mock_decompress.assert_called_once()
            mock_get.assert_not_called()

        assert (image_dir / "rootfs.ext4.from-sha256").read_text().strip() == (
            _decompressed_rootfs_sidecar_value(entry.rootfs_sha256)
        )

    @patch("celesto.images.manager.requests.get")
    def test_uncompressed_rootfs_url_skips_decompression_path(
        self,
        mock_get: MagicMock,
        sample_entry: PublishedImage,
        sample_manifest: dict[ManifestKey, PublishedImage],
        tmp_path: Path,
    ) -> None:
        """A non-.zst rootfs URL must not invoke the decompressor."""
        bodies = [b"fake-kernel", b"fake-rootfs"]
        call = {"i": 0}

        def factory(*_args: object, **_kwargs: object) -> MagicMock:
            body = bodies[call["i"]]
            call["i"] += 1
            resp = MagicMock()
            resp.raise_for_status = MagicMock()
            resp.headers.get.return_value = None
            resp.iter_content = lambda chunk_size, body=body: iter([body])
            return resp

        mock_get.side_effect = factory

        with patch("celesto.images.published._decompress_zstd") as mock_decompress:
            local = ensure_published_image(
                sample_entry.preset,
                sample_entry.arch,
                sample_entry.vmm,
                cache_dir=tmp_path,
                manifest=sample_manifest,
                version="0.0.13",
            )
            mock_decompress.assert_not_called()

        assert local.rootfs_path.name == "rootfs.ext4"
        assert local.rootfs_path.read_bytes() == b"fake-rootfs"


class TestBaseKernels:
    """Sanity checks for the Celesto-built kernels (BASE_KERNELS).

    Each entry carries TWO formats — ELF for Firecracker, Image for QEMU —
    from a single source build. See :class:`BaseKernel` docstring.
    """

    def test_amd64_entry_shape(self) -> None:
        entry = BASE_KERNELS.get("amd64")
        assert entry is not None
        assert isinstance(entry, BaseKernel)
        assert entry.arch == "amd64"
        assert len(entry.elf_sha256) == 64
        assert len(entry.image_sha256) == 64
        assert entry.elf_url.endswith("vmlinux-amd64.elf")
        assert entry.image_url.endswith("vmlinux-amd64.image")
        assert "kernels-" in entry.elf_url

    def test_arm64_entry_shape(self) -> None:
        entry = BASE_KERNELS.get("arm64")
        assert entry is not None
        assert entry.arch == "arm64"
        assert entry.elf_url.endswith("vmlinux-arm64.elf")
        assert entry.image_url.endswith("vmlinux-arm64.image")

    def test_url_for_format_dispatches(self) -> None:
        amd = BASE_KERNELS["amd64"]
        assert amd.url_for("elf") == amd.elf_url
        assert amd.url_for("image") == amd.image_url
        assert amd.sha256_for("elf") == amd.elf_sha256
        assert amd.sha256_for("image") == amd.image_sha256

    def test_amd64_and_arm64_have_distinct_urls(self) -> None:
        """Sanity: per-arch URLs are distinct (catches copy-paste regressions)."""
        amd = BASE_KERNELS["amd64"]
        arm = BASE_KERNELS["arm64"]
        assert amd.elf_url != arm.elf_url
        assert amd.image_url != arm.image_url

    def test_elf_and_image_urls_are_distinct(self) -> None:
        """Format URLs must point at different artifacts."""
        for arch in ("amd64", "arm64"):
            entry = BASE_KERNELS[arch]
            assert entry.elf_url != entry.image_url

    def test_manifest_rows_reuse_base_kernel_shas(self) -> None:
        """Every MANIFEST row's kernel must mirror the matching BASE_KERNELS
        entry's URL+SHA for the format implied by its vmm.

        BASE_KERNELS is the source of truth — if a manifest row drifts
        (e.g. someone hand-edits a SHA), SHA verification at download
        time would fail.
        """
        from celesto.images.published import _kernel_format_for_vmm

        for key, row in MANIFEST.items():
            _preset, arch, vmm, _os = key
            base = BASE_KERNELS[arch]
            fmt = _kernel_format_for_vmm(vmm)
            assert row.kernel_url == base.url_for(fmt), f"{key} kernel_url drift"
            assert row.kernel_sha256 == base.sha256_for(fmt), f"{key} kernel_sha256 drift"

    def test_ensure_base_kernel_unknown_arch_raises(self, tmp_path: Path) -> None:
        with pytest.raises(ImageError, match="No base kernel registered"):
            ensure_base_kernel("riscv64", "elf", cache_dir=tmp_path, registry={})  # type: ignore[arg-type]

    @pytest.mark.parametrize("fmt", ["elf", "image"])
    def test_kernel_upgrade_preserves_previously_returned_bytes(
        self, tmp_path: Path, fmt: KernelFormat
    ) -> None:
        """A saved VM must keep its kernel when the release pin advances."""
        from functools import partial
        from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
        from threading import Thread

        assets = tmp_path / "assets"
        assets.mkdir()
        server = ThreadingHTTPServer(
            ("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=str(assets))
        )
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            paths = []
            cases: list[tuple[KernelProfile, bytes]] = [
                ("sandbox", b"old"),
                ("github-ci", b"ci"),
                ("sandbox", b"new"),
            ]
            for profile, content in cases:
                (assets / "kernel").write_bytes(content)
                digest = hashlib.sha256(content).hexdigest()
                url = f"http://127.0.0.1:{server.server_port}/kernel"
                entry = BaseKernel(
                    arch="amd64", elf_url=url, image_url=url, elf_sha256=digest, image_sha256=digest
                )
                paths.append(
                    ensure_base_kernel(
                        "amd64",
                        fmt,
                        profile=profile,
                        registry={"amd64": entry},
                        cache_dir=tmp_path / "cache",
                    )
                )
            assert len(set(paths)) == 3
            assert [path.read_bytes() for path in paths] == [b"old", b"ci", b"new"]
            # A corrupt candidate cannot silently reuse a prior profile/release.
            bad = entry.model_copy(update={f"{fmt}_sha256": "0" * 64})
            with pytest.raises(ImageError, match="mismatch"):
                ensure_base_kernel(
                    "amd64",
                    fmt,
                    profile="sandbox",
                    registry={"amd64": bad},
                    cache_dir=tmp_path / "cache",
                )
            assert [path.read_bytes() for path in paths] == [b"old", b"ci", b"new"]
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_published_kernel_upgrade_preserves_saved_vm_path(
        self, tmp_path: Path, sample_entry: PublishedImage
    ) -> None:
        paths = []
        for content in (b"old-kernel", b"new-kernel"):
            entry = sample_entry.model_copy(
                update={"kernel_sha256": hashlib.sha256(content).hexdigest()}
            )
            manifest: dict[ManifestKey, PublishedImage] = {
                ("ubuntu", "amd64", "firecracker", "ubuntu"): entry
            }

            def response(url: str, content: bytes = content, **kwargs: object) -> MagicMock:
                result = MagicMock()
                result.iter_content.return_value = [content if "vmlinux" in url else b"fake-rootfs"]
                result.headers = {}
                return result

            with patch("celesto.images.manager.requests.get", side_effect=response):
                paths.append(
                    ensure_published_image(
                        "ubuntu", "amd64", "firecracker", manifest=manifest, cache_dir=tmp_path
                    ).kernel_path
                )
        assert paths[0] != paths[1]
        assert [path.read_bytes() for path in paths] == [b"old-kernel", b"new-kernel"]

    def test_unknown_kernel_profile_fails_closed(self, tmp_path: Path) -> None:
        with pytest.raises(ImageError, match="profile"):
            ensure_base_kernel("amd64", "image", profile="typo", cache_dir=tmp_path)  # type: ignore[arg-type]


class TestBundledManifest:
    """Sanity checks for the entries hand-populated in MANIFEST."""

    def test_linux_desktop_amd64_firecracker_entry_shape(self) -> None:
        entry = MANIFEST.get(("linux-desktop", "amd64", "firecracker", "ubuntu"))
        assert entry is not None, "linux-desktop/amd64/firecracker/ubuntu must be in MANIFEST"
        assert len(entry.rootfs_sha256) == 64  # SHA-256 hex
        assert len(entry.kernel_sha256) == 64
        assert entry.rootfs_url.endswith("linux-desktop-amd64-rootfs.ext4.zst")
        # Firecracker rows get the ELF-format kernel.
        assert entry.kernel_url.endswith("vmlinux-amd64.elf")
        assert "images-" in entry.rootfs_url

    def test_linux_desktop_arm64_firecracker_entry_shape(self) -> None:
        entry = MANIFEST.get(("linux-desktop", "arm64", "firecracker", "ubuntu"))
        assert entry is not None
        assert len(entry.rootfs_sha256) == 64
        assert entry.rootfs_url.endswith("linux-desktop-arm64-rootfs.ext4.zst")
        assert entry.kernel_url.endswith("vmlinux-arm64.elf")

    def test_linux_desktop_qemu_rows_use_image_format(self) -> None:
        """QEMU rows must use the Image-format kernel — see _kernel_format_for_vmm."""
        amd_qemu = MANIFEST[("linux-desktop", "amd64", "qemu", "ubuntu")]
        arm_qemu = MANIFEST[("linux-desktop", "arm64", "qemu", "ubuntu")]
        assert amd_qemu.kernel_url.endswith("vmlinux-amd64.image")
        assert arm_qemu.kernel_url.endswith("vmlinux-arm64.image")

    def test_linux_desktop_entries_cover_both_architectures(self) -> None:
        """The computer API should have a downloadable desktop for each host architecture."""
        amd = MANIFEST[("linux-desktop", "amd64", "firecracker", "ubuntu")]
        arm = MANIFEST[("linux-desktop", "arm64", "firecracker", "ubuntu")]

        assert amd.rootfs_url.endswith("linux-desktop-amd64-rootfs.ext4.zst")
        assert arm.rootfs_url.endswith("linux-desktop-arm64-rootfs.ext4.zst")
        assert len(amd.rootfs_sha256) == 64
        assert len(arm.rootfs_sha256) == 64
        assert amd.rootfs_sha256 != arm.rootfs_sha256

    def test_arches_have_distinct_rootfs_shas(self) -> None:
        """Sanity: copy-paste error would give both arches the same rootfs SHA."""
        amd = MANIFEST[("linux-desktop", "amd64", "firecracker", "ubuntu")]
        arm = MANIFEST[("linux-desktop", "arm64", "firecracker", "ubuntu")]
        assert amd.rootfs_sha256 != arm.rootfs_sha256
        assert amd.rootfs_url != arm.rootfs_url

    def test_all_entries_use_release_tag_in_url(self) -> None:
        """Every entry's URL must reference the pinned release tag."""
        expected_segment = f"/{IMAGES_RELEASE_TAG}/"
        for key, entry in MANIFEST.items():
            assert expected_segment in entry.rootfs_url, (
                f"{key} rootfs_url doesn't reference {expected_segment}"
            )
            kernel_tag = (
                published_module.KERNELS_RELEASE_TAG
                if entry.arch == "amd64"
                else "kernels-2026.12.18.0"
            )
            assert f"/{kernel_tag}/" in entry.kernel_url, (
                f"{key} kernel_url doesn't reference /{kernel_tag}/"
            )

    def test_entry_field_matches_manifest_key(self) -> None:
        """The fields on each row must match the (preset, arch, vmm, os) tuple it lives under."""
        for key, entry in MANIFEST.items():
            preset, arch, vmm, os = key
            assert entry.preset == preset, f"row at {key} has preset={entry.preset!r}"
            assert entry.arch == arch, f"row at {key} has arch={entry.arch!r}"
            assert entry.vmm == vmm, f"row at {key} has vmm={entry.vmm!r}"
            assert entry.os == os, f"row at {key} has os={entry.os!r}"

    def test_rootfs_sha_is_consistent_across_vmm_variants(self) -> None:
        """For any (preset, arch, os), all vmm rows must share the same rootfs SHA.

        Rationale: the rootfs is filesystem-format only — VMM-agnostic. Different
        vmm rows for the same (preset, arch, os) point at the SAME rootfs file. If
        someone updates only the firecracker row's SHA after a rootfs rebuild
        and forgets the qemu row, downloads silently 404 (or worse, mismatch).
        This test catches that.

        The check is conservative: if a future need actually requires
        per-vmm rootfs differences (unlikely — the rootfs doesn't see the
        VMM), this assertion needs revisiting along with the "shared rootfs"
        design assumption.
        """
        from celesto.images.published import Os

        by_preset_arch_os: dict[tuple[Preset, Arch, Os], list[PublishedImage]] = defaultdict(list)
        for key, entry in MANIFEST.items():
            preset, arch, _vmm, os = key
            by_preset_arch_os[(preset, arch, os)].append(entry)

        for (preset, arch, os), entries in by_preset_arch_os.items():
            if len(entries) < 2:
                continue  # nothing to compare
            shas = {e.rootfs_sha256 for e in entries}
            urls = {e.rootfs_url for e in entries}
            assert len(shas) == 1, (
                f"{preset}/{arch}/{os}: rootfs SHAs differ across vmm rows: {sorted(shas)}. "
                f"Likely one row was updated after a rootfs rebuild and another wasn't."
            )
            assert len(urls) == 1, (
                f"{preset}/{arch}/{os}: rootfs URLs differ across vmm rows: {sorted(urls)}."
            )


class TestDecompressZstd:
    """Direct tests for the streaming decompressor."""

    def test_decompress_zstd_delegates_to_host_disk_helper(self, tmp_path: Path) -> None:
        """Published image decompression should go through the disk switchboard."""
        src = tmp_path / "rootfs.ext4.zst"
        dst = tmp_path / "rootfs.ext4"
        staging = tmp_path / ".rootfs.ext4.test-uuid.partial"

        def write_staging(_src: Path, target: Path, *, chunk_size: int) -> None:
            assert chunk_size == published_module._SPARSE_DECOMPRESS_CHUNK_SIZE
            target.write_bytes(b"decompressed")

        with (
            patch("celesto.images.published.uuid4") as mock_uuid4,
            patch(
                "celesto.host.disk.decompress_zstd_sparse",
                side_effect=write_staging,
            ) as mock_decompress,
        ):
            mock_uuid4.return_value.hex = "test-uuid"
            _decompress_zstd(src, dst)

        mock_decompress.assert_called_once_with(
            src,
            staging,
            chunk_size=published_module._SPARSE_DECOMPRESS_CHUNK_SIZE,
        )
        assert dst.read_bytes() == b"decompressed"
        assert not staging.exists()

    def test_concurrent_decompression_uses_independent_staging_files(self, tmp_path: Path) -> None:
        """Concurrent cold-cache callers must not share helper temp files."""
        src = tmp_path / "rootfs.ext4.zst"
        dst = tmp_path / "rootfs.ext4"
        callers = 4
        ready = Barrier(callers)

        def decompress(_src: Path, target: Path, *, chunk_size: int) -> None:
            assert chunk_size == published_module._SPARSE_DECOMPRESS_CHUNK_SIZE
            helper_tmp = target.with_name(target.name + ".tmp")
            helper_tmp.write_bytes(target.name.encode())
            ready.wait(timeout=5)
            helper_tmp.replace(target)

        with (
            patch("celesto.host.disk.decompress_zstd_sparse", side_effect=decompress),
            ThreadPoolExecutor(max_workers=callers) as executor,
        ):
            list(executor.map(lambda _: _decompress_zstd(src, dst), range(callers)))

        assert dst.exists()
        assert not list(tmp_path.glob("*.partial"))
        assert not list(tmp_path.glob("*.partial.tmp"))

    def test_decompress_zstd_preserves_sparse_zero_ranges(
        self,
        tmp_path: Path,
        sparse_test_config: tuple[int, bool],
    ) -> None:
        """Published raw ext4 caches should keep large zero regions sparse."""
        import zstandard

        hole_bytes, supports_sparse_allocation = sparse_test_config
        plain = b"start" + (b"\0" * hole_bytes) + b"end"
        src = tmp_path / "rootfs.ext4.zst"
        src.write_bytes(zstandard.ZstdCompressor(level=3).compress(plain))
        dst = tmp_path / "rootfs.ext4"

        _decompress_zstd(src, dst)

        assert dst.read_bytes() == plain
        if supports_sparse_allocation:
            assert dst.stat().st_blocks * 512 < dst.stat().st_size

    def test_corrupted_input_cleans_up_tmp_file(self, tmp_path: Path) -> None:
        """A failed decompress must not leave a half-written ``.tmp`` behind."""
        import zstandard

        src = tmp_path / "corrupt.ext4.zst"
        src.write_bytes(b"this is definitely not a valid zstd stream")
        dst = tmp_path / "corrupt.ext4"

        with pytest.raises(zstandard.ZstdError):
            _decompress_zstd(src, dst)

        # Neither the destination nor the .tmp sibling should remain.
        assert not dst.exists()
        assert not (dst.parent / (dst.name + ".tmp")).exists()

    def test_native_decode_error_matches_zstandard_contract(self, tmp_path: Path) -> None:
        """Rust zstd decode failures should match the Python decompressor API."""
        import zstandard

        src = tmp_path / "corrupt.ext4.zst"
        dst = tmp_path / "corrupt.ext4"
        staging = tmp_path / ".corrupt.ext4.test-uuid.partial"
        helper_tmp = staging.with_name(staging.name + ".tmp")
        helper_tmp.write_bytes(b"partial")

        with (
            patch("celesto.images.published.uuid4") as mock_uuid4,
            patch(
                "celesto.host.disk.decompress_zstd_sparse",
                side_effect=OSError("Unknown frame descriptor"),
            ),
            pytest.raises(zstandard.ZstdError, match="Unknown frame descriptor"),
        ):
            mock_uuid4.return_value.hex = "test-uuid"
            _decompress_zstd(src, dst)

        assert not dst.exists()
        assert not staging.exists()
        assert not helper_tmp.exists()

    def test_non_oserror_failure_removes_staging_file(self, tmp_path: Path) -> None:
        """Cleanup must not be limited to ``OSError``.

        The staging file is a full-size rootfs. Only cleaning up on ``OSError``
        meant a decoder that raised anything else orphaned a multi-GB partial —
        and every retry orphaned another one.
        """
        import zstandard

        src = tmp_path / "rootfs.ext4.zst"
        src.write_bytes(zstandard.ZstdCompressor().compress(b"payload"))
        dst = tmp_path / "rootfs.ext4"

        def _fail_after_creating_staging(_src: object, target: Path, **_kwargs: object) -> str:
            """Create the staging file, then fail with a non-OSError."""
            Path(target).write_bytes(b"\0" * 4096)
            raise zstandard.ZstdError("corrupt frame")

        for _ in range(3):
            with (
                patch(
                    "celesto.host.disk.decompress_zstd_sparse",
                    side_effect=_fail_after_creating_staging,
                ),
                pytest.raises(zstandard.ZstdError),
            ):
                _decompress_zstd(src, dst)

        assert not dst.exists()
        assert not list(tmp_path.glob("*.partial"))

    def test_keyboard_interrupt_removes_staging_file(self, tmp_path: Path) -> None:
        """Ctrl-C mid-decompress must not orphan the staging file either."""
        import zstandard

        src = tmp_path / "rootfs.ext4.zst"
        src.write_bytes(zstandard.ZstdCompressor().compress(b"payload"))
        dst = tmp_path / "rootfs.ext4"

        def _interrupt(_src: object, target: Path, **_kwargs: object) -> str:
            """Create the staging file, then raise KeyboardInterrupt."""
            Path(target).write_bytes(b"\0" * 4096)
            raise KeyboardInterrupt

        with (
            patch("celesto.host.disk.decompress_zstd_sparse", side_effect=_interrupt),
            pytest.raises(KeyboardInterrupt),
        ):
            _decompress_zstd(src, dst)

        assert not list(tmp_path.glob("*.partial"))
