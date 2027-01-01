# Changelog

## Unreleased

### Fixed

- Commands that leave a process in the background, such as `npm run dev &`, now return about one second after the shell ends. Before, the command failed with a timeout because the process kept its output open. The process keeps running, and output that it prints after the command returns is thrown away. Send the output to a file to keep it, for example `nohup npm run dev >/tmp/app.log 2>&1 &`. This needs a computer from an image that is newer than this release; existing computers do not change.

## 0.1.21 — 2026-12-29

### Changed

- The Python SDK and `celesto computer create --cloud` now retry when no host has room for the requested size (HTTP 503 `capacity_unavailable`). The retry window defaults to 30 seconds. In Python, use `capacity_retry_timeout` to shorten or extend it, or set it to `0` to disable retries. Retries reuse the same request and idempotency key and respect `Retry-After`. No new attempt starts after the startup deadline, though an in-flight request can finish later. Pass a `threading.Event` as `create_cancel_event` to cancel a pending retry.

## 0.1.20 — 2026-12-25

### Added

- Run [T3 Code](https://t3.codes) chats in the cloud with `celesto t3 hub`. Pair your T3 Code app or a browser once, and every new chat gets its own cloud computer. It stops when idle, wakes on your next message, and is deleted with the chat. Chats run Claude for now.

## 0.1.19 — 2026-12-24

### Added

- See billed CI runtime and estimated cost by repository with `celesto ci usage`. The default range is this UTC month so far; `--from` and `--to` pick other UTC days. `--json` adds daily figures and the runners working on a job now.
- See a finished CI job's peak memory with `celesto ci jobs show`. `--json` adds it under `usage`, in MiB.

### Changed

- Generate a new SSH host key on each cold boot of Linux images you build locally. Restoring a running snapshot keeps its key. If you customize these images, remove explicit `HostKey` entries from the SSH server configuration, or SSH stays off. Published images are unchanged in this release.

### Fixed

- Reconnect over SSH after a sandbox is restarted from another process or handle.

## 0.1.18 — 2026-12-21

### Added

- Check prepaid credit, hourly rates and automatic top-up settings with Python `Billing` or `celesto billing balance`, `rates` and `auto-topup`. Each command supports `--json`.

## 0.1.17 — 2026-12-18

### Changed

- Update new AMD64 and ARM64 sandboxes and AMD64 GitHub CI guests to Linux 7.3.9. Existing saved VMs keep their original kernels.
- Update the dashboard build to Vite 8.3.7.

### Fixed

- Keep saved VM disks intact when building Alpine, Debian and browser images with a new published kernel. The first local recipe build after upgrading requires Docker and space for a separate disk. Later builds of the same recipe and kernel use that disk. Custom kernel URLs still use a shared disk path.
- Honor the selected image cache when fetching kernels and retain checksum verification for explicit 0.1.16 kernel URLs.

## 0.1.16 — 2026-12-15

### Added

- Add `celesto bazel setup` to read your organization's Celesto Bazel cache from a laptop. Bazel reads the cache through a local proxy at `127.0.0.1` that streams objects from storage with a short-lived, read-only cache token from your `celesto auth login`. Bazel never sees the API key, and a build never fails because of the cache. `celesto bazel status`, `start`, `stop` and `serve` manage the proxy, which stops after 30 minutes without requests.
- Prepare a bounded native execution transport for Firecracker computers. Python remains the default while compatibility and hardware validation continue.
- Add opt-in `VMConfig.qemu_identity` for Linux x86_64 QEMU guests: a CPU brand string (`-cpu host,model-id=...`, keeping every host CPU feature and the CPUID vendor) and an SMBIOS vendor and product the guest reads in `lscpu` and `/sys/class/dmi/id`. The microvm machine builds no SMBIOS tables, so Celesto writes them under `<data_dir>/smbios/` and hands them to SeaBIOS through fw_cfg; q35 uses QEMU's `-smbios`. Saved configs omit the field while it is unset.

### Changed

- Allow `httpx` 0.29 while retaining support for versions 0.27 and 0.28.
- Local computer lifecycle commands now report conflicting operations as busy. Network repair waits for access within the SSH timeout and can run during live-only backups.
- Update the free-trial messages in the Cloud SDK and CLI: a trial that rejects a size now asks for a size the trial covers, and the retained-sandbox limit counts failed sandboxes as well as stopped ones.

### Fixed

- Show RAM and disk sizes in decimal GB in `celesto ci runners list` and the Cloud computer list and detail commands. JSON output keeps the exact allocations.

### Security

- Firecracker and QEMU computers on managed Linux NAT TAP networks now block guest-initiated connections to host services by default, even with open internet access. Start, resume and pausing snapshots now require non-interactive nftables access and kernel support for inet rejection in open and legacy domain modes. If you rely on a host DNS resolver, proxy, or other host service, [configure an alternative before upgrading](docs/guides/networking.md#after-upgrading). QEMU slirp and bridged networks are unchanged.
- Add opt-in QEMU launch and console controls for prepared Linux pools: per-computer AppArmor policies, an inherited TAP descriptor, cgroup placement before launch, launch deadlines, and bounded console output. Defaults are unchanged; local SDK users see no difference.

## 0.1.15 — 2026-11-25

### Added

- Enable Landlock in the GitHub CI kernel, so CI tools that sandbox themselves, such as `setpriv --landlock-access`, work on Celesto runners. Tools that skipped their sandbox because Landlock was missing will now enforce it. Sandbox kernels are unchanged. Ships in the `kernels-2026.11.24.0` kernel release.
- Add opt-in QEMU disk and network tuning for local sandboxes, including PCI devices, vhost-net, and smaller allocation units for qcow2 overlays.

### Changed

- Run the end-to-end CI suite in three QEMU jobs and two Firecracker jobs, and reuse Chromium already installed on the CI runner.

### Removed

- Drop the retired Celesto Cloud endpoints from the bundled private API client: the agent builder, managed agents and their runs, sessions, end users, credentials, MCP servers and settings, conversation threads, Telegram bots, model providers, traces and agent deployments. The service no longer serves them. The public `Computer` interface is unchanged.

### Fixed

- Stop computers created at the same time from sharing a disk. A computer created without a name now gets a unique one with a random ending, such as `sbx-volta-k3x9p2`. Earlier, names came from a short list of scientists, so two computers could get the same name and the same disk.
- Stop sandbox creates failing with "database is locked" when many start at once on a busy disk. Celesto's saved VM data now uses SQLite write-ahead logging, so reads no longer wait for writes and commits no longer wait on several disk flushes each.
- Preserve existing files when a download fails or is canceled.

## 0.1.14 — 2026-11-14

### Security

- Enforce size limits on guest agent replies before parsing them, including command output, file transfers, and terminal data.
- Add opt-in AppArmor and seccomp confinement for QEMU in the Celesto Cloud pool. Confined QEMU processes inherit only the environment variables they need.

### Fixed

- Align cloud computer creation with the current API. The CLI and Python SDK support named sizes, template selection, and a choice of internet policy.

## 0.1.13 — 2026-11-06

### Security

- Require the fixed `openssh-server` in Alpine images built on your machine, so a rebuild can't reuse a package open to the password bypass CVE-2026-123158. Cached Alpine images rebuild once the next time they're used, which needs Docker and network access. Published images use Ubuntu and aren't affected.

### Fixed

- Keep the existing image when a rebuild fails, so saved shared-disk sandboxes can still start. A failed rebuild used to delete it.
- Handle email invitations when adding an organization member through the bundled client. Adding someone who gets an invitation used to raise `KeyError` after the invitation had already been sent.

## 0.1.10 — 2026-10-25

### Security

- Make Celesto 0.1.10 require `celesto-core 2026.10.25` so new installs and upgrades receive the native hardening for disk-image staging, bounded decompression and Firecracker responses, and sysctl key validation.

### Fixed

- Restore dashboard builds after the Tailwind 4 dependency update by using its separate PostCSS plugin and retaining the dashboard's custom theme configuration.

## 0.1.9 — 2026-10-25

### Security

- Release the security hardening for local APIs, guest connections, SSH host-key verification, archive and image handling, and privileged setup.
- Restrict supported browser sessions to public websites and replace raw VNC access with authenticated capability URLs.
- Publish rebuilt kernels, root filesystems, and standalone guest-agent binaries for AMD64 and ARM64 with verified SHA-256 pins.

## 0.1.8 — 2026-10-22

### Fixed

- Cloud creates send an `X-Celesto-Client` header, `cli` from the `celesto` command and `sdk` from Python code, so Celesto Cloud can tell CLI-created computers apart from SDK-created ones. Until Celesto Cloud supports the `cli` value, CLI-created computers are still recorded as `sdk`; creates succeed either way.

## 0.1.7 — 2026-10-21

### Fixed

- Free-trial sandbox limits explain that stopped sandboxes still count, with options to reuse the sandbox, delete it, or add prepaid credit. Running-sandbox limits report the allowed count when available.
- Stop/resume errors tell you to inspect the computer's state rather than delete it or check published ports.
- Browser and display connection errors retain recognized permission guidance while keeping connection credentials private.
- Unreadable creation responses warn that creation may have succeeded and include the creation request's support reference.
- Validation errors identify safe field names and recognized constraints instead of discarding them behind a generic HTTP 422.

### Added

- Cloud HTTP errors expose stable codes, operation and computer context, safe request references, and recovery fields. `CloudOperationError` identifies transport, unreadable-response, and lifecycle-timeout failures and remains catchable as `CelestoError`. Existing `CloudAPIError` and HTTP status handling remain compatible.
- Document structured error handling and operation-specific recovery. State-changing requests are never automatically replayed.

## 0.1.6 — 2026-10-21

### Fixed

- Cloud API errors explain missing API key permissions, organization access, and recognized billing restrictions instead of showing the same message for every HTTP 403.
- Document the named API key permissions needed to create, use, and clean up cloud computers.

### Added

- Build custom templates for Celesto Cloud with `Template`. Create one from a built-in template and a setup script with `Template.create()`, follow its build with `wait(on_log=print)`, and start computers from it with `create_computer()`. `Template.get()`, `Template.list()`, `Template.lint()`, `edit()`, `rebuild()`, `logs()` and `delete()` manage templates. A failed build raises `TemplateBuildError`, which names the failing script line and its exit code.

### Changed

- Refreshed the Celesto Cloud API snapshot that the SDK's private client is generated from.

## 0.1.5 — 2026-10-17

### Added

- Show CPU and memory sizes in cloud computer list output.

### Changed

- CLI help, output, and errors say "computer" instead of "sandbox", "VM", or "instance", matching the new [glossary](GLOSSARY.md). Browser sessions keep their name, and `celesto sandbox ...` still works.
- The `next.*_command` values in `--json` output from `create` and agent preset `start` now print `celesto computer ...` instead of `celesto sandbox ...`. The keys are unchanged.
- `celesto computer open` and `celesto computer desktop` name the right command when you pass the other kind of computer.

### Fixed

- `celesto browser stop`, `open`, and `logs` say when a browser session does not exist and point to `celesto browser list`, instead of suggesting a retry.

## 0.1.4 — 2026-10-06

### Added

- Start and manage ephemeral GitHub Actions runners from the SDK.
- Run Docker with CPU limits and virtual networks inside sandboxes with the updated guest kernel.
- `celesto doctor` warns when the e2fsprogs tools are missing.

### Fixed

- Paste multiline commands from Ghostty and Kitty into sandbox SSH sessions using a compatible terminal profile. Direct sandbox shells use the same profile fallback.
- Reject invalid inputs earlier with clearer messages: disk sizes below the minimum, out-of-range ports, empty image directory paths, non-positive log tail counts, and allowed-domain entries without a hostname.
- Report timeouts, aborted commands, oversized files and computer create failures with their own error codes, and carry recovery guidance into JSON output.
- Keep custom image builds inside the custom cache directory.
- Stop the swtpm helper process when it fails to start.
- Improve browser search-field detection and stale-reference recovery.

## 0.1.3.post1 — 2026-09-28

- Re-publish the 0.1.3 package after PyPI omitted its files from the installer index. Runtime behavior and image pins are unchanged.

## 0.1.3 — 2026-09-28

### Added

- Run user-installed Docker inside Ubuntu sandboxes with the updated guest kernel and agent.
- Use up to 32 GiB of memory with QEMU sandboxes.
- Resolve cloud computer locations with GeoIP.

### Fixed

- Resolve the sandbox's own hostname so `sudo` no longer warns about `celesto`.
- Align cloud command events with the compute pool API.
- Reject incomplete preset images before they are published.

## 0.1.2 — 2026-09-25

### Added

- Stop and resume the same cloud computer from Python, including after reconnecting.
- Control local CLI and SDK telemetry capture.

### Fixed

- Create cloud computers on compute pools by sending the required idempotency key.
- Wait for package publication before running the installer smoke check.

## 0.1.1 — 2026-09-23

### Added

- Choose a fixed execution location with `LocalComputer` or `CloudComputer`, while keeping the same computer API.
- Create local desktop computers with `celesto computer create` and open their terminals with `celesto computer terminal ID`. Use `--cloud` explicitly for cloud create, list, terminal, and delete operations.
- Connect automation tools to the browser and viewers to the screen of the same local or cloud `Computer` with `browser()` and `display()`. Display connections default to read-only; see [connection usage](docs/python-cloud.md#connect-to-the-browser-or-screen).

### Changed

- `Computer()` and `Computer.get(id)` now run locally by default. Cloud applications must use `provider="cloud"` or `CloudComputer`; explicit `local=True` and `local=False` remain supported. See the [migration guide](docs/local-first.md).

### Fixed

- Keep sandbox creation output clear when several SSH ports are busy; record one summary after choosing a free port.
- Find Homebrew's disk preparation tools automatically when growing sandbox disks on macOS.

## 0.0.15a0 — 2026-09-19

### Added

- Run commands on a local computer or Celesto Cloud with `from celesto import Computer`.
- Stream command output with `Computer.run_stream()`.
- Keep computers across Python sessions with `lifetime="persistent"` and reconnect with `Computer.get()`.

### Changed

- Publish the Python package as `celesto`. Install this alpha with `pip install 'celesto==0.0.15a0'`.
- Use `celesto` for all CLI commands, installation, updates, and shell completion.
- Use `CELESTO_RUNTIME` to override the local executable used by the TypeScript SDK.
- Update installation guides, examples, and release checks for the new package name.
- Rename the native package to `celesto-core`, the TypeScript package to
  `@celestoai/celesto`, and the guest agent to `celesto-guest-agent`.
- New state and configuration use `~/.celesto` and `CELESTO_*`; legacy
  `~/.smolvm` state and `SMOLVM_*` variables are read during the transition.

### Removed

- The `smolvm` executable alias and old Python import path. This is a breaking release.
- An obsolete OpenAI Agents example that depended on an unavailable integration.

Published images from before this release retain their SmolVM guest protocol and
should be rebuilt before using the renamed guest agent.
