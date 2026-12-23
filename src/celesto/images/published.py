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

"""Published pre-built VM images for Celesto presets.

Images are built and signed in CI, hosted on GitHub Releases, and pinned
to a content release tag such as ``images-2026.06.14.0``. This tag is
intentionally independent of the Celesto package version because image and
rootfs rebuilds have their own cadence. The ``MANIFEST`` below is the
bundled catalog the CLI ships with — entries are appended as CI publishes
them.

Resolution flow: ``ensure_published_image(preset, arch, vmm)`` looks up the
matching entry, converts it to an :class:`ImageSource`, delegates to
:class:`ImageManager` for caching + SHA-256-verified download, and
decompresses the rootfs if the URL ends in ``.zst``.

Why ``vmm`` is a separate dimension: the kernel must be tuned for the
hypervisor it runs under (Firecracker uses MMIO virtio + 8250 UART; QEMU
uses PCI virtio + PL011 UART on aarch64). The same rootfs works for both
since it's just a filesystem, but different kernels are required. The
caller (typically the CLI) decides which ``vmm`` to request — this module
is policy-free.
"""

from __future__ import annotations

import contextlib
import os
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict

from celesto import __version__
from celesto.exceptions import ImageError
from celesto.images.manager import ImageManager, ImageSource, LocalImage

Arch = Literal["amd64", "arm64"]
Preset = Literal[
    "ubuntu",
    "linux-desktop",
]
# ``libkrun`` is reserved here for a future spike — manifest accepts the type
# but the CLI never resolves a host to it until libkrun support is wired.
Vmm = Literal["firecracker", "qemu", "libkrun"]
# Guest OS the rootfs was built from. Ubuntu 24.04 is the historical default;
# Alpine 3.20 is the smaller-footprint opt-in (~half the size, faster boot)
# rolled out on a per-preset basis — see issue #264.
Os = Literal["ubuntu", "alpine"]
# Kernel binary format. Firecracker requires "elf" (uncompressed ELF
# vmlinux); QEMU on aarch64 virt only boots "image" (the Linux ARM64 boot
# protocol — bzImage on x86, Image on arm64). Same kernel source build
# produces both as a side effect, so we ship both per arch.
KernelFormat = Literal["elf", "image"]

# Manifest key: ``(preset, arch, vmm, os)``. The OS dimension was added in
# the Alpine rollout — same kernel boots both flavours, only the rootfs
# differs, so no extra kernel artifacts ship per OS.
ManifestKey = tuple[Preset, Arch, Vmm, Os]


class PublishedImage(BaseModel):
    """One row of the published-image manifest."""

    preset: Preset
    arch: Arch
    vmm: Vmm
    os: Os
    kernel_url: str
    kernel_sha256: str
    rootfs_url: str
    rootfs_sha256: str

    # ``extra="forbid"`` rejects unknown fields at construction so a typo
    # in a manifest row (e.g. ``kernel_shaa256=...``) fails loudly instead
    # of being silently ignored and shipping an unverified image.
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)


class BaseKernel(BaseModel):
    """Per-arch Celesto-built microvm kernels — two formats from one build.

    The ``kernel/microvm/build.sh`` recipe produces both an ELF and a boot-wrapper
    artifact in a single make invocation. We ship both because:

    - Firecracker requires the ELF (``elf_url``) — its kernel loader rejects
      bzImage/Image with ``Invalid Elf magic number``.
    - QEMU on aarch64 ``virt`` empirically refuses to boot a Linux ELF
      vmlinux (silent hang, no console output). It boots Image fine.
      We standardise on the boot-wrapper format (``image_url``) for QEMU
      on both archs.

    Same kernel sources, same Kconfig, same boot behavior — just different
    container format on the wire. Replaces the previously-fetched
    Firecracker-CI kernel (S3) and Ubuntu cloud-image kernel.
    """

    arch: Arch
    elf_url: str
    elf_sha256: str
    image_url: str
    image_sha256: str

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    def url_for(self, fmt: KernelFormat) -> str:
        return self.elf_url if fmt == "elf" else self.image_url

    def sha256_for(self, fmt: KernelFormat) -> str:
        return self.elf_sha256 if fmt == "elf" else self.image_sha256


# Rootfs assets are released independently of the Python package and kernels.
# Build the image candidate, pin its actual rootfs hashes, and qualify it before
# publishing the immutable release. The image workflow reads this constant.
IMAGES_RELEASE_TAG = "images-2026.10.25.0"


def _images_release_tag() -> str:
    """Return the image release tag used when constructing download URLs.

    ``IMAGES_RELEASE_TAG`` remains the public source of truth. The environment
    override is for CI jobs that need to test a branch before the bumped image
    release has been published.
    """
    return os.environ.get("CELESTO_IMAGES_RELEASE_TAG") or IMAGES_RELEASE_TAG


def cache_name(
    preset: Preset, arch: Arch, vmm: Vmm, version: str = __version__, *, os: Os = "ubuntu"
) -> str:
    """Cache directory name under ``~/.celesto/images/``.

    Keyed on the **CLI** version (not the images tag) so a CLI upgrade
    invalidates local caches even when the images tag hasn't moved —
    avoids serving a stale ``.ext4`` decompressed from the prior CLI's
    decompression sidecar.

    OS suffix is omitted for Ubuntu so existing on-disk caches from before
    the OS dimension was added stay valid; Alpine adds an explicit suffix.
    ``os`` is keyword-only so existing positional callers (with ``version``
    as the 4th argument) keep working.
    """
    base = f"{preset}-v{version}-{arch}-{vmm}"
    return base if os == "ubuntu" else f"{base}-{os}"


def _release_asset_url(preset: Preset, arch: Arch, suffix: str, os: Os = "ubuntu") -> str:
    """Construct the post-publish GH Releases asset URL for one artifact.

    Once the draft at :data:`IMAGES_RELEASE_TAG` is published, GH Releases
    serves assets at this canonical URL (drafts use a temporary
    ``untagged-*`` slug — these URLs only resolve after publish).

    Naming asymmetry: Ubuntu assets keep the ``{preset}-{arch}-{suffix}``
    shape they had before the OS dimension landed, so the existing release
    artifacts stay reachable. Alpine assets carry an explicit ``-alpine-``
    segment. ``scripts/ci/build-preset.sh`` mirrors this on the upload side.
    """
    slug = f"{preset}-{arch}-{suffix}" if os == "ubuntu" else f"{preset}-{arch}-{os}-{suffix}"
    return f"https://github.com/CelestoAI/Celesto/releases/download/{_images_release_tag()}/{slug}"


# Kernels have an independent release cadence from preset root filesystems.
KERNELS_RELEASE_TAG = "kernels-2026.12.18.0"
# Keep the ARM pin independent so AMD64 candidate overrides do not affect it.
ARM_KERNELS_RELEASE_TAG = "kernels-2026.12.18.0"
KernelProfile = Literal["sandbox", "github-ci"]


def _release_kernel_url(
    arch: Arch, fmt: KernelFormat, profile: KernelProfile = "sandbox", *, tag: str | None = None
) -> str:
    """URL for a preset-independent kernel artifact.

    Asset naming: ``vmlinux-<arch>.{elf|image}``. Same Linux source build
    produces both formats (see ``kernel/microvm/build.sh``); the runtime picks
    by backend (Firecracker→elf, QEMU→image).
    """
    tag = tag or (
        ARM_KERNELS_RELEASE_TAG
        if arch == "arm64"
        else os.environ.get("CELESTO_KERNELS_RELEASE_TAG") or KERNELS_RELEASE_TAG
    )
    return (
        f"https://github.com/CelestoAI/Celesto/releases/download/"
        f"{tag}/"
        f"vmlinux-{'github-ci-' if profile == 'github-ci' else ''}{arch}.{fmt}"
    )


# Per-arch Celesto-built kernels. Each :class:`BaseKernel` carries BOTH the
# ELF (Firecracker) and Image (QEMU) URLs+SHAs from the same source build.
# Source of truth for kernel URL+SHA: the MANIFEST rows below reference
# these entries via ``url_for(format)`` / ``sha256_for(format)``, so adding
# a future preset can't drift kernel SHAs across rows.
#
# SHAs come from the ``Build microvm Kernel`` workflow run that publishes
# ``vmlinux-<arch>.{elf,image}`` to :data:`KERNELS_RELEASE_TAG`; they're
# also visible in that workflow's step summary.
BASE_KERNELS: dict[Arch, BaseKernel] = {
    "amd64": BaseKernel(
        arch="amd64",
        elf_url=_release_kernel_url("amd64", "elf"),
        elf_sha256="9959835bb7e15f7c7c7bb966760a065652bd335a41e44056d9c2070673a0a605",
        image_url=_release_kernel_url("amd64", "image"),
        image_sha256="289ff78bc3e69a206f91e313eb0810b7e4f46ea72af60c60133899f9522d91b0",
    ),
    "arm64": BaseKernel(
        arch="arm64",
        elf_url=_release_kernel_url("arm64", "elf"),
        elf_sha256="ab78d1231bcea493fde0af810a7cde166098c054931ca7f0637a49ae47190c52",
        image_url=_release_kernel_url("arm64", "image"),
        image_sha256="9295b118bfec11d6bf314a3f11dff83715f49865f2699673d48ce6a26b661cae",
    ),
}


CI_KERNELS: dict[Arch, BaseKernel] = {
    "amd64": BaseKernel(
        arch="amd64",
        elf_url=_release_kernel_url("amd64", "elf", profile="github-ci"),
        elf_sha256="a96f3b5cfeebe5855632640beedd83ba61d95ef850a345a3ebd75095b4ad5264",
        image_url=_release_kernel_url("amd64", "image", profile="github-ci"),
        image_sha256="b497de26d15e98879ac8db8709e26cd5d7ea26b117b2f38c0031c80f3ea90136",
    ),
}


# 0.1.16 callers may still pass explicit published URLs. Keep their trust
# anchors independent of candidate overrides and out of the default catalog.
PREVIOUS_KERNEL_TAGS: dict[Arch, str] = {
    "amd64": "kernels-2026.11.24.0",
    "arm64": "kernels-arm64-2026.10.29.0",
}
_PREVIOUS_BASE_KERNELS: dict[Arch, BaseKernel] = {
    "amd64": BaseKernel(
        arch="amd64",
        elf_url=_release_kernel_url("amd64", "elf", tag=PREVIOUS_KERNEL_TAGS["amd64"]),
        elf_sha256="7b76732488158bfc5f21f17ee27ad48847efae5fca98aa137445110e7b2a6796",
        image_url=_release_kernel_url("amd64", "image", tag=PREVIOUS_KERNEL_TAGS["amd64"]),
        image_sha256="91ecb2b1403bdbf2cbf56598e7d78b762851ee3932e3cfe5e77bd12d93eed52b",
    ),
    "arm64": BaseKernel(
        arch="arm64",
        elf_url=_release_kernel_url("arm64", "elf", tag=PREVIOUS_KERNEL_TAGS["arm64"]),
        elf_sha256="ca73ff604c483f0206b469c37bf7d9622bde9625f4c5ab9a917045c21c61bdea",
        image_url=_release_kernel_url("arm64", "image", tag=PREVIOUS_KERNEL_TAGS["arm64"]),
        image_sha256="c6c9005b4c340c8c2b46922c33f56f064a580a650a31a7305ab9bbdcb117aa28",
    ),
}


_PREVIOUS_CI_KERNELS: dict[Arch, BaseKernel] = {
    "amd64": BaseKernel(
        arch="amd64",
        elf_url=_release_kernel_url(
            "amd64", "elf", profile="github-ci", tag=PREVIOUS_KERNEL_TAGS["amd64"]
        ),
        elf_sha256="5abc587425457105f0d59e04acb3ba32ef8434e5b0c6c61696ec85e9e4c37fe7",
        image_url=_release_kernel_url(
            "amd64", "image", profile="github-ci", tag=PREVIOUS_KERNEL_TAGS["amd64"]
        ),
        image_sha256="bc43c5da326f1ef4cdea5182d3cdcdd7bef3cb71fba2eb617a20c66487bb70e7",
    ),
}


# A candidate override can also point back to the previous published build.
# Keep its URLs and checksums together for both launchers and image builders.
if os.environ.get("CELESTO_KERNELS_RELEASE_TAG") == PREVIOUS_KERNEL_TAGS["amd64"]:
    BASE_KERNELS["amd64"] = _PREVIOUS_BASE_KERNELS["amd64"]
    CI_KERNELS["amd64"] = _PREVIOUS_CI_KERNELS["amd64"]


def published_kernel_for_url(url: str) -> tuple[KernelProfile, BaseKernel, KernelFormat] | None:
    """Resolve the same pin for cache selection and verified downloads."""
    catalogs: tuple[tuple[KernelProfile, dict[Arch, BaseKernel]], ...] = (
        ("sandbox", BASE_KERNELS),
        ("github-ci", CI_KERNELS),
        ("sandbox", _PREVIOUS_BASE_KERNELS),
        ("github-ci", _PREVIOUS_CI_KERNELS),
    )
    for profile, catalog in catalogs:
        for entry in catalog.values():
            if url == entry.elf_url:
                return profile, entry, "elf"
            if url == entry.image_url:
                return profile, entry, "image"
    return None


def _kernel_format_for_vmm(vmm: Vmm) -> KernelFormat:
    # libkrun on Linux (KVM) accepts ELF; on macOS (Hypervisor.framework) it
    # requires the ARM64 Image format — same as QEMU.
    import platform

    if vmm == "libkrun" and platform.system() == "Darwin":
        return "image"
    return "elf" if vmm in {"firecracker", "libkrun"} else "image"


# Bundled preset manifest. The kernel URL/SHA on each row mirrors the matching
# BASE_KERNELS entry's format-for-vmm so a single CI run is the source of
# truth for every kernel SHA. Rootfs SHAs come from build-published-images.yml
# CI for the matching tag.
def _manifest_row(
    preset: Preset, arch: Arch, vmm: Vmm, os: Os, rootfs_sha256: str
) -> PublishedImage:
    base = BASE_KERNELS[arch]
    fmt = _kernel_format_for_vmm(vmm)
    return PublishedImage(
        preset=preset,
        arch=arch,
        vmm=vmm,
        os=os,
        kernel_url=base.url_for(fmt),
        kernel_sha256=base.sha256_for(fmt),
        rootfs_url=_release_asset_url(preset, arch, "rootfs.ext4.zst", os=os),
        rootfs_sha256=rootfs_sha256,
    )


# Rootfs SHAs from the Build Published Images run for IMAGES_RELEASE_TAG.
# Captured by sha256sum'ing each ``<preset>-<arch>-rootfs.ext4.zst`` asset
# on the release page. Update together when artifacts are rebuilt.
# Complete Linux desktop image used by ``Celesto.computer()``.
_LINUX_DESKTOP_AMD64_ROOTFS_SHA = "32748a905844e4f6f4169ed7387e1a784f1ccef5cd3f6d4785363a8b7afb3a17"
_LINUX_DESKTOP_ARM64_ROOTFS_SHA = "0bae6680a2e1eb311a80a73fea3c4dbcb90f54b7025cd2096d48ac4171bd792e"
# Bare Ubuntu base image (no preset install) — raw-ext4, agent baked in.
_UBUNTU_AMD64_ROOTFS_SHA = "bc94d71d7bf822dd4a2a60e14bbf077fa3964850ebafb4bfa032716c541fd38d"
_UBUNTU_ARM64_ROOTFS_SHA = "7a31c1e88d0ad2d3b1fb457f56edbb9dc90c11c0a232934206949b0f73157185"


def _preset_rows(
    preset: Preset, amd64_sha: str, arm64_sha: str, *, os: Os = "ubuntu"
) -> dict[ManifestKey, PublishedImage]:
    """Generate all (preset, arch, vmm) manifest rows for a single preset.

    Each call produces 6 rows (2 archs × 3 vmms) for one OS flavour.
    Adding an Alpine variant for a preset means a second call with
    ``os="alpine"`` and the matching SHAs from CI.
    """
    vmms: tuple[Vmm, ...] = ("firecracker", "qemu", "libkrun")
    archs: tuple[Arch, ...] = ("amd64", "arm64")
    shas: dict[Arch, str] = {"amd64": amd64_sha, "arm64": arm64_sha}
    rows: dict[ManifestKey, PublishedImage] = {}
    for arch in archs:
        for vmm in vmms:
            rows[(preset, arch, vmm, os)] = _manifest_row(preset, arch, vmm, os, shas[arch])
    return rows


MANIFEST: dict[ManifestKey, PublishedImage] = {
    # Ubuntu rows — historical default, no naming change in URL.
    **_preset_rows(
        "linux-desktop",
        _LINUX_DESKTOP_AMD64_ROOTFS_SHA,
        _LINUX_DESKTOP_ARM64_ROOTFS_SHA,
    ),
    # Bare Ubuntu base image (raw-ext4, agent baked in) — powers
    # ``create --os ubuntu`` on every supported VMM. Same rootfs shared
    # across vmms; only the kernel differs.
    **_preset_rows("ubuntu", _UBUNTU_AMD64_ROOTFS_SHA, _UBUNTU_ARM64_ROOTFS_SHA),
}


def lookup(
    preset: Preset,
    arch: Arch,
    vmm: Vmm,
    os: Os = "ubuntu",
    *,
    manifest: dict[ManifestKey, PublishedImage] | None = None,
) -> PublishedImage:
    """Look up a manifest entry, raising :class:`ImageError` if missing."""
    catalog = MANIFEST if manifest is None else manifest
    entry = catalog.get((preset, arch, vmm, os))
    if entry is None:
        available = ", ".join(sorted(f"{p}/{a}/{v}/{o}" for (p, a, v, o) in catalog)) or "(none)"
        raise ImageError(
            f"No published image for preset '{preset}' on arch '{arch}' under "
            f"vmm '{vmm}' with os '{os}' (available: {available})."
        )
    return entry


def published_targets(
    arch: Arch,
    vmm: Vmm,
    *,
    manifest: dict[ManifestKey, PublishedImage] | None = None,
) -> list[tuple[Preset, Os]]:
    """Every ``(preset, os)`` combination published for one platform.

    Keeps the manifest key shape private to this module — callers (e.g.
    ``celesto image pull --all``) get the download targets without
    destructuring :data:`MANIFEST` themselves.
    """
    catalog = MANIFEST if manifest is None else manifest
    return sorted({(p, o) for (p, a, v, o) in catalog if a == arch and v == vmm})


def is_preset_published(
    preset: str,
    arch: Arch,
    vmm: Vmm,
    os: Os = "ubuntu",
    *,
    manifest: dict[ManifestKey, PublishedImage] | None = None,
) -> bool:
    """Return whether a published image is registered for ``(preset, arch, vmm, os)``.

    Used by the CLI dispatch to decide whether to take the fast published-image
    path or fall back to install-at-boot. Accepts an arbitrary preset string so
    callers don't need to coerce against the ``Preset`` literal — presets that
    don't appear in the manifest just return ``False``.
    """
    catalog = MANIFEST if manifest is None else manifest
    return (preset, arch, vmm, os) in catalog


def to_image_source(entry: PublishedImage, version: str = __version__) -> ImageSource:
    """Convert a manifest entry into an :class:`ImageSource` for the manager.

    When the rootfs URL is zstd-compressed (``*.zst``), the cache filename
    keeps the ``.zst`` suffix so :class:`ImageManager` verifies the SHA-256
    of the compressed bytes that ship over the wire. ``ensure_published_image``
    decompresses alongside afterward.
    """
    rootfs_filename = "rootfs.ext4.zst" if entry.rootfs_url.endswith(".zst") else "rootfs.ext4"
    return ImageSource(
        name=cache_name(entry.preset, entry.arch, entry.vmm, version, os=entry.os),
        kernel_url=entry.kernel_url,
        kernel_filename=f"vmlinux-{entry.kernel_sha256}.bin",
        kernel_sha256=entry.kernel_sha256,
        rootfs_url=entry.rootfs_url,
        rootfs_sha256=entry.rootfs_sha256,
        rootfs_filename=rootfs_filename,
    )


_SPARSE_DECOMPRESS_CHUNK_SIZE = 1024 * 1024
_DECOMPRESSED_ROOTFS_CACHE_VERSION = "sparse-v1"
# Sibling of the decompressed rootfs that records which compressed SHA it was
# produced from. ``celesto image save``/``load`` and ``image inspect`` spell
# the file through this constant so the cache key stays one definition.
DECOMPRESSED_ROOTFS_SIDECAR_SUFFIX = ".from-sha256"


def decompressed_rootfs_sidecar_path(decompressed_path: Path) -> Path:
    return decompressed_path.with_name(decompressed_path.name + DECOMPRESSED_ROOTFS_SIDECAR_SUFFIX)


def read_rootfs_sidecar(sidecar_path: Path) -> str | None:
    """Return the sidecar's stamped value, or None when absent or unreadable.

    An unreadable or non-text sidecar (disk corruption, or a file planted
    beside the rootfs) is treated exactly like a missing one so the next
    start regenerates it instead of failing before the VM boots.
    """
    try:
        return sidecar_path.read_text().strip()
    except (OSError, UnicodeDecodeError):
        return None


def _remove_cache_entry_file(path: Path) -> None:
    """Remove whatever sits at a cache file's path, directory included."""
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path, ignore_errors=True)
    else:
        path.unlink(missing_ok=True)


def _decompressed_rootfs_sidecar_value(rootfs_sha256: str) -> str:
    return f"{_DECOMPRESSED_ROOTFS_CACHE_VERSION}:{rootfs_sha256}"


def _decompress_zstd(src: Path, dst: Path) -> None:
    """Stream-decompress a zstd file through a unique sibling staging path.

    Published raw ext4 images contain large zeroed regions. Keep those regions
    sparse in the local cache so Firecracker isolated-disk materialization does
    not copy gigabytes of zeros before every boot on filesystems without
    reflink support.
    """
    from celesto.host.disk import decompress_zstd_sparse

    staging = dst.with_name(f".{dst.name}.{uuid4().hex}.partial")
    try:
        try:
            decompress_zstd_sparse(src, staging, chunk_size=_SPARSE_DECOMPRESS_CHUNK_SIZE)
            staging.replace(dst)
        except OSError as exc:
            if _looks_like_zstd_decode_error(exc):
                import zstandard

                raise zstandard.ZstdError(str(exc)) from exc
            raise
    except BaseException:
        # Clean up on *any* failure, not just OSError. A corrupt archive
        # (ZstdError) or a Ctrl-C used to leave the multi-GB partial behind,
        # and every retry orphaned another copy of it.
        (staging.parent / (staging.name + ".tmp")).unlink(missing_ok=True)
        staging.unlink(missing_ok=True)
        raise


def _looks_like_zstd_decode_error(error: OSError) -> bool:
    message = str(error).lower()
    markers = ("zstd", "frame", "checksum", "corrupt")
    return any(marker in message for marker in markers)


def ensure_published_image(
    preset: Preset,
    arch: Arch,
    vmm: Vmm,
    os: Os = "ubuntu",
    *,
    cache_dir: Path | None = None,
    manifest: dict[ManifestKey, PublishedImage] | None = None,
    version: str = __version__,
    on_download: Callable[[str, int, int | None], None] | None = None,
) -> LocalImage:
    """Download (if needed) and return paths to a published preset image.

    Args:
        preset: Preset name (e.g. ``"ubuntu"``).
        arch: Guest CPU architecture (``"amd64"`` or ``"arm64"``).
        vmm: Hypervisor variant the image was built for (``"firecracker"``,
            ``"qemu"``, or ``"libkrun"``). Caller must pre-resolve this from
            host platform — this module is policy-free.
        os: Guest operating system flavour the rootfs was built from
            (``"ubuntu"`` or ``"alpine"``). Defaults to ``"ubuntu"``.
        cache_dir: Override the default cache directory (mainly for tests).
        manifest: Override the bundled manifest (mainly for tests).
        version: Override the CLI version used to compute the cache name.
        on_download: Optional callback invoked as published image assets
            are downloaded.

    Returns:
        :class:`LocalImage` with paths to the kernel and (decompressed)
        rootfs. When the manifest entry's rootfs URL is zstd-compressed,
        the compressed file stays in cache (so SHA verification can re-run
        on subsequent calls) and a sibling decompressed ``rootfs.ext4`` is
        produced lazily.

    Raises:
        ImageError: If no manifest entry exists for the (preset, arch, vmm,
            os) tuple, or if download / SHA-256 verification fails.
    """
    entry = lookup(preset, arch, vmm, os, manifest=manifest)
    source = to_image_source(entry, version=version)
    manager = ImageManager(cache_dir=cache_dir, registry={source.name: source})
    compressed = source.rootfs_filename.endswith(".zst")
    rootfs_path = manager.cache_dir / source.name / source.rootfs_filename
    decompressed_path = rootfs_path.with_suffix("")
    sidecar_path = decompressed_rootfs_sidecar_path(decompressed_path)

    sidecar_forgotten = False

    def _forget_decompressed(label: str, chunk: int, total: int | None) -> None:
        # The first downloaded byte means the cached assets are being
        # replaced: drop the sidecar before any file lands so a crash
        # mid-download can never leave a stale ``rootfs.ext4`` vouched for
        # by a sidecar that matches the pin. A failure here must not abort
        # the download; the rebuild below removes the sidecar again.
        nonlocal sidecar_forgotten
        if compressed and not sidecar_forgotten:
            sidecar_forgotten = True
            with contextlib.suppress(OSError):
                _remove_cache_entry_file(sidecar_path)
        if on_download is not None:
            on_download(label, chunk, total)

    local = manager.ensure_image(source.name, on_download=_forget_decompressed)

    # Wire-format short-circuit: nothing to decompress.
    if not compressed:
        return local

    # Decompress alongside. The sidecar stamps which source ``.zst`` SHA the
    # decompressed file came from, so a manifest version bump or in-place
    # rootfs republish invalidates it (without this, a refreshed ``.zst``
    # was silently served alongside a stale ``.ext4`` — first surfaced
    # while diagnosing the uid bake regression). The sidecar is a
    # writable cache key, not proof: whenever ensure_image replaced the
    # ``.zst`` the decompressed copy is rebuilt regardless of what the
    # sidecar claims (security audit run-1).
    expected_sha = _decompressed_rootfs_sidecar_value(entry.rootfs_sha256)
    sidecar_sha = read_rootfs_sidecar(sidecar_path) if sidecar_path.is_file() else None
    if local.downloaded or not decompressed_path.is_file() or sidecar_sha != expected_sha:
        _remove_cache_entry_file(sidecar_path)
        if decompressed_path.is_dir():
            _remove_cache_entry_file(decompressed_path)
        _decompress_zstd(local.rootfs_path, decompressed_path)
        sidecar_path.write_text(expected_sha)

    return local.model_copy(update={"rootfs_path": decompressed_path})


def ensure_base_kernel(
    arch: Arch,
    fmt: KernelFormat,
    *,
    profile: KernelProfile = "sandbox",
    cache_dir: Path | None = None,
    registry: dict[Arch, BaseKernel] | None = None,
    version: str = __version__,
) -> Path:
    """Download (if needed) and return the local path to the base kernel.

    The base kernel exists in two formats per arch (see :class:`BaseKernel`):
    ``elf`` for Firecracker (and libkrun), ``image`` for QEMU. Same source
    build, different container formats. All consumers — the auto-config
    flow, the preset image builder, the published-image launcher — funnel
    through this function so there is exactly one kernel binary cached on
    disk per profile, architecture, format, and content digest. Existing
    VM configurations therefore keep their original kernel across upgrades.

    Args:
        arch: Guest CPU architecture.
        fmt: Binary format the runtime expects (``"elf"`` for Firecracker,
            ``"image"`` for QEMU).
        cache_dir: Override the default cache directory (mainly for tests).
        profile: Controlled guest workload profile; defaults to sandbox.
        registry: Override the selected profile registry (mainly for tests).
        version: Override the CLI version used to compute the cache name.

    Returns:
        Absolute path to the cached, SHA-256-verified vmlinux file.

    Raises:
        ImageError: If no base kernel is registered for ``arch``, or if
            download / SHA verification fails.
    """
    if profile not in {"sandbox", "github-ci"}:
        raise ImageError(f"Unknown kernel profile '{profile}'.")
    catalog = (
        (BASE_KERNELS if profile == "sandbox" else CI_KERNELS) if registry is None else registry
    )
    entry = catalog.get(arch)
    if entry is None:
        available = ", ".join(sorted(catalog)) or "(none)"
        raise ImageError(f"No base kernel registered for arch '{arch}' (available: {available}).")
    manager = ImageManager(cache_dir=cache_dir)
    # Never replace bytes referenced by a saved VMConfig during a pin upgrade.
    return manager.ensure_rootfs_only(
        name=f"base-kernel-v{version}-{arch}",
        url=entry.url_for(fmt),
        filename=f"vmlinux-{profile}-{entry.sha256_for(fmt)}.{fmt}",
        sha256=entry.sha256_for(fmt),
    )
