"""Click command tree for the Celesto CLI."""

from __future__ import annotations

import importlib.metadata
import re
import shlex
from datetime import date
from functools import wraps
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import click

from celesto import _telemetry
from celesto.cli.commands.options import (
    LinuxOnlyOption,
    backend_option,
    boot_timeout_option,
    comm_channel_option,
    complete_browser_session_names,
    complete_sandbox_names,
    image_dir_option,
    json_option,
    positive_float_type,
    positive_int_type,
    qemu_machine_option,
    ssh_auth_options,
)
from celesto.cli.version_check import maybe_print_update_notice
from celesto.host.doctor import run_doctor
from celesto.types import BrowserSessionState, GuestFlushPolicy, GuestOS, SnapshotType, VMState

CONTEXT_SETTINGS = {"help_option_names": ["-h", "--help"]}


def _handlers() -> Any:
    from celesto.cli import main

    return main


def _before_command(*, json_output: bool = False, skip_update_notice: bool = False) -> None:
    maybe_print_update_notice(json_output=json_output or skip_update_notice)
    context = click.get_current_context(silent=True)
    if context is None or context.params.get("cloud"):
        return
    parts = context.command_path.split()[1:]
    if not parts:
        return
    noun = parts[0]
    if noun in {"computer", "sandbox"}:
        if "snapshot" in parts:
            feature: _telemetry.Feature = "snapshot"
        elif parts[-1] in {"run", "exec", "shell", "ssh", "terminal"}:
            feature = "command_execution"
        elif parts[-1] in {"desktop", "open"}:
            feature = "desktop"
        else:
            feature = "computer"
    elif noun == "browser":
        feature = "browser"
    elif noun == "snapshot":
        feature = "snapshot"
    elif noun in {"image", "images", "windows", "prune"}:
        feature = "image"
    elif noun in {"setup", "doctor", "bridge"}:
        feature = "setup"
    elif noun in {
        "auth",
        "bazel",
        "billing",
        "ci",
        "update",
        "completion",
        "config",
        "server",
        "t3",
        "ui",
    }:
        return
    else:
        feature = "setup"
    root = context.find_root()
    root.ensure_object(dict)["_telemetry_feature"] = feature
    _telemetry.begin_local_use("cli")


def _ns(**values: Any) -> SimpleNamespace:
    return SimpleNamespace(**values)


def _computer_range(minimum: int, maximum: int, example: int) -> Any:
    """Validate one computer size option with an actionable recovery command."""

    def validate(
        ctx: click.Context,
        param: click.Parameter,
        value: int | None,
    ) -> int | None:
        if value is not None and not minimum <= value <= maximum:
            option = (
                next(iter(param.opts), f"--{param.name}") if isinstance(param, click.Option) else ""
            )
            raise click.BadParameter(
                f"choose a value from {minimum} to {maximum}; run "
                f"'celesto computer create --desktop {option} {example}'.",
                ctx=ctx,
                param=param,
            )
        return value

    return validate


def _mounts(values: tuple[str, ...]) -> list[str] | None:
    return list(values) or None


def _reject_provided_options(names: tuple[str, ...], *, recovery: str) -> None:
    """Avoid silently dropping options while routing to another provider."""
    context = click.get_current_context()
    for name in names:
        if context.get_parameter_source(name) != click.core.ParameterSource.DEFAULT:
            option = next((param for param in context.command.params if param.name == name), None)
            flag = (
                option.opts[0]
                if isinstance(option, click.Option)
                else f"--{name.replace('_', '-')}"
            )
            raise click.UsageError(
                f"{flag} is unavailable for this computer; omit it and run '{recovery}'."
            )


def computer_provider_options(function: Any, *, cloud_supported: bool = True) -> Any:
    """Resolve mutually exclusive location flags before dispatch."""

    @click.option("--local", is_flag=True, help="Use your machine (the default).")
    @click.option("--cloud", is_flag=True, hidden=not cloud_supported, help="Use Celesto Cloud.")
    @wraps(function)
    def wrapped(*args: Any, local: bool, cloud: bool, **kwargs: Any) -> Any:
        if local and cloud:
            raise click.UsageError("Choose either --local or --cloud, not both.")
        if cloud and not cloud_supported:
            action = click.get_current_context().info_name or ""
            guidance = {
                "open": "Open the computer",
                "logs": "View the computer's logs",
                "templates": "View templates",
            }.get(action)
            if guidance is None:
                raise click.UsageError("This command is available only for local computers.")
            verb = "are" if action in {"logs", "templates"} else "is"
            raise click.UsageError(
                f"Cloud {action} {verb} unavailable in this CLI. "
                f"{guidance} in the Celesto Cloud dashboard."
            )
        context = click.get_current_context()
        if (
            cloud
            and context.info_name in {"terminal", "exec"}
            and context.get_parameter_source("boot_timeout") != click.core.ParameterSource.DEFAULT
        ):
            raise click.UsageError(
                "--boot-timeout applies to local computers; omit it with --cloud."
            )
        return function(*args, provider="cloud" if cloud else "local", **kwargs)

    return wrapped


def computer_local_options(function: Any) -> Any:
    """Accept --local and explain that --cloud is unavailable."""
    return computer_provider_options(function, cloud_supported=False)


@click.group(context_settings=CONTEXT_SETTINGS, invoke_without_command=True)
@click.version_option(
    importlib.metadata.version("celesto"),
    "-V",
    "--version",
    prog_name="celesto",
    message="%(prog)s %(version)s",
)
@click.pass_context
def cli(ctx: click.Context) -> int | None:
    """Create, manage, and connect to disposable computers for AI agents.

    Use `celesto computer` for computer commands. `celesto sandbox` is an
    equivalent spelling for every subcommand.
    """
    if ctx.invoked_subcommand is None:
        click.echo(ctx.get_help())
        return 0
    token = _telemetry.cli_enter()
    ctx.call_on_close(lambda: _telemetry.cli_exit(token))
    return None


@cli.result_callback()
@click.pass_context
def _record_cli_result(ctx: click.Context, /, result: Any, **_kwargs: Any) -> Any:
    feature = (ctx.obj or {}).get("_telemetry_feature")
    if feature is not None and (result is None or result == 0):
        _telemetry.record_success("cli", feature)
    return result


@cli.group(context_settings=CONTEXT_SETTINGS, invoke_without_command=True)
@click.pass_context
def config(ctx: click.Context) -> None:
    """View and change Celesto settings."""
    if ctx.invoked_subcommand is None:
        enabled, source = _telemetry.status()
        click.echo(f"telemetry: {'on' if enabled else 'off'} ({source})")


@config.group("telemetry", context_settings=CONTEXT_SETTINGS, invoke_without_command=True)
@click.pass_context
def telemetry_config(ctx: click.Context) -> None:
    """View or change local usage telemetry."""
    if ctx.invoked_subcommand is None:
        enabled, source = _telemetry.status()
        click.echo(f"Telemetry is {'on' if enabled else 'off'} ({source}).")


@telemetry_config.command("on")
def telemetry_on() -> None:
    """Allow local usage telemetry after its first-use notice."""
    try:
        _telemetry.set_enabled(True)
    except (OSError, ValueError) as exc:
        raise click.ClickException(
            "Couldn't save the telemetry setting. Check your home-folder permissions and "
            "run 'celesto config telemetry on' again."
        ) from exc
    enabled, source = _telemetry.status()
    if enabled:
        click.echo("Telemetry is on.")
    else:
        click.echo(f"Telemetry preference is on, but {source} keeps it off.")


@telemetry_config.command("off")
def telemetry_off() -> None:
    """Stop sending local usage telemetry."""
    try:
        _telemetry.set_enabled(False)
    except (OSError, ValueError) as exc:
        raise click.ClickException(
            "Couldn't save the telemetry setting. Check your home-folder permissions and "
            "run 'celesto config telemetry off' again."
        ) from exc
    click.echo("Telemetry is off.")


@cli.group(context_settings=CONTEXT_SETTINGS)
def auth() -> None:
    """Authenticate the CLI with Celesto Cloud."""


@auth.command("login")
@click.option(
    "--api-key",
    default=None,
    help="Celesto API key. Omit to be prompted (recommended, keeps it out of shell history).",
)
@click.option(
    "--base-url",
    default="https://api.celesto.ai",
    show_default=True,
    hidden=True,
    help="Celesto Cloud API base URL.",
)
@json_option
def auth_login(api_key: str | None, base_url: str, json_output: bool) -> Any:
    """Log in with a Celesto API key, same as CELESTO_API_KEY in the SDKs."""
    _before_command(json_output=json_output)
    return _handlers()._run_auth_login(_ns(api_key=api_key, base_url=base_url, json=json_output))


@auth.command("status")
@json_option
def auth_status(json_output: bool) -> Any:
    """Show who the stored credentials belong to, if any."""
    _before_command(json_output=json_output)
    return _handlers()._run_auth_status(_ns(json=json_output))


@auth.command("logout")
@json_option
def auth_logout(json_output: bool) -> Any:
    """Remove the locally stored API key."""
    _before_command(json_output=json_output)
    return _handlers()._run_auth_logout(_ns(json=json_output))


@cli.group(context_settings=CONTEXT_SETTINGS)
def bazel() -> None:
    """Read your organization's Celesto Bazel cache from this machine."""


def _port_option(func: Any) -> Any:
    return click.option(
        "--port",
        type=click.IntRange(1024, 65535),
        default=None,
        help="Port of the local cache proxy. Defaults to one fixed for your user.",
    )(func)


@bazel.command("setup")
@click.option(
    "--repo",
    "repository",
    default=None,
    metavar="OWNER/REPO",
    help="GitHub repository whose cache to read. Defaults to the git remote.",
)
@click.option(
    "--write",
    is_flag=True,
    help="Save the lines to user.bazelrc in the workspace instead of printing them.",
)
@click.option(
    "--file",
    default=None,
    metavar="PATH",
    help="With --write, the file to save the lines to.",
)
@_port_option
@click.option(
    "--print-tools-bazel",
    is_flag=True,
    help="Print a tools/bazel script that starts the proxy before each build.",
)
@json_option
def bazel_setup(
    repository: str | None,
    write: bool,
    file: str | None,
    port: int | None,
    print_tools_bazel: bool,
    json_output: bool,
) -> Any:
    """Print, or save, the .bazelrc lines that use the cache."""
    _before_command(json_output=json_output)
    if file is not None and not write:
        raise click.UsageError("--file needs --write.")
    from celesto.cli import bazel as handlers

    if print_tools_bazel:
        click.echo(handlers.TOOLS_BAZEL, nl=False)
        return 0
    return handlers.run_setup(
        repository=repository, write=write, file=file, port=port, json_output=json_output
    )


@bazel.command("serve")
@_port_option
def bazel_serve(port: int | None) -> Any:
    """Run the local cache proxy in the foreground."""
    _before_command(json_output=False)
    from celesto.cli import bazel as handlers

    return handlers.run_serve(port=port or handlers.default_port())


@bazel.command("start")
@_port_option
@json_option
def bazel_start(port: int | None, json_output: bool) -> Any:
    """Start the local cache proxy in the background."""
    _before_command(json_output=json_output)
    from celesto.cli import bazel as handlers

    return handlers.run_start(port=port or handlers.default_port(), json_output=json_output)


@bazel.command("stop")
@_port_option
@json_option
def bazel_stop(port: int | None, json_output: bool) -> Any:
    """Stop the local cache proxy."""
    _before_command(json_output=json_output)
    from celesto.cli import bazel as handlers

    return handlers.run_stop(port=port or handlers.default_port(), json_output=json_output)


@bazel.command("status")
@_port_option
@json_option
def bazel_status(port: int | None, json_output: bool) -> Any:
    """Show whether the local cache proxy is running."""
    _before_command(json_output=json_output)
    from celesto.cli import bazel as handlers

    return handlers.run_status(port=port or handlers.default_port(), json_output=json_output)


@bazel.command("credential-helper")
@click.argument("action")
def bazel_credential_helper(action: str) -> Any:
    """Answer Bazel's credential requests (Bazel runs this)."""
    from celesto.cli import bazel as handlers

    return handlers.run_credential_helper(action)


@cli.group(context_settings=CONTEXT_SETTINGS)
def t3() -> None:
    """Run T3 Code chats on cloud computers."""


@t3.command("hub")
@click.argument("computer_id", metavar="[COMPUTER]", required=False)
@click.option(
    "--env",
    "env_names",
    metavar="NAME",
    multiple=True,
    help="Copy this variable, such as ANTHROPIC_API_KEY, from your terminal to every chat.",
)
@click.option(
    "--size",
    "size_id",
    default=None,
    help="Size of each chat's computer, such as standard; omitted uses the account default.",
)
@click.option(
    "--idle-minutes",
    type=click.IntRange(1, 1440),
    default=None,
    help="Stop a chat's computer after this long without work (default 10).",
)
@click.option(
    "--max-running",
    type=click.IntRange(1, 100),
    default=None,
    help="Most chat computers to run at once (default 5).",
)
@json_option
def t3_hub(
    computer_id: str | None,
    env_names: tuple[str, ...],
    size_id: str | None,
    idle_minutes: int | None,
    max_running: int | None,
    json_output: bool,
) -> int:
    """Run a T3 Code hub that gives every chat its own cloud computer.

    Sets up a small computer for the hub and prints a link to pair with it.
    Name an existing hub's COMPUTER to update it and pair another device.
    """
    _before_command(json_output=json_output)
    from celesto.cli.t3_hub import run_hub

    return run_hub(
        computer_id=computer_id,
        env_names=env_names,
        size_id=size_id,
        idle_minutes=idle_minutes,
        max_running=max_running,
        json_output=json_output,
    )


@t3.command("hub-serve", hidden=True)
def t3_hub_serve() -> int:
    """Serve the hub (the hub's computer runs this)."""
    from celesto.cli.t3_hub import run_hub_serve

    return run_hub_serve()


@cli.group(context_settings=CONTEXT_SETTINGS)
def billing() -> None:
    """Check prepaid credit, rates and automatic purchases."""


@billing.command("balance")
@json_option
def billing_balance(json_output: bool) -> int:
    """Show remaining prepaid credit after recorded usage."""
    _before_command(json_output=json_output)
    from celesto.cli.billing import run

    return run("balance", json_output=json_output)


@billing.command("rates")
@json_option
def billing_rates(json_output: bool) -> int:
    """List current hourly USD rates by size."""
    _before_command(json_output=json_output)
    from celesto.cli.billing import run

    return run("rates", json_output=json_output)


@billing.command("auto-topup")
@json_option
def billing_auto_topup(json_output: bool) -> int:
    """Show automatic top-up settings and this month's automatic purchases."""
    _before_command(json_output=json_output)
    from celesto.cli.billing import run

    return run("auto-topup", json_output=json_output)


@cli.group(context_settings=CONTEXT_SETTINGS)
def ci() -> None:
    """See your Celesto CI jobs, their logs, machine sizes and billed usage."""


def _at_most(limit: int) -> Any:
    """A click callback refusing values longer than the backend accepts."""

    def check(_ctx: click.Context, param: click.Parameter, value: str | None) -> str | None:
        if value is not None and len(value) > limit:
            raise click.BadParameter(
                f"{param.opts[0]} can be at most {limit} characters.", param=param
            )
        return value

    return check


@ci.group("jobs", context_settings=CONTEXT_SETTINGS)
def ci_jobs() -> None:
    """GitHub Actions jobs that ran on Celesto."""


@ci_jobs.command("list")
@click.option(
    "--status",
    type=click.Choice(["in-progress", "needs-action", "completed", "failed", "passed"]),
    default=None,
    help="Show only jobs in this state.",
)
@click.option(
    "--repo",
    "repository",
    default=None,
    callback=_at_most(255),
    help="Show only this repository (OWNER/REPO).",
)
@click.option("--workflow", default=None, callback=_at_most(255), help="Show only this workflow.")
@click.option(
    "--search",
    default="",
    callback=_at_most(200),
    help="Show jobs whose fields contain every word.",
)
@click.option(
    "--limit",
    type=click.IntRange(1, 100),
    default=20,
    show_default=True,
    help="Most recent jobs to show.",
)
@json_option
def ci_jobs_list(
    status: str | None,
    repository: str | None,
    workflow: str | None,
    search: str,
    limit: int,
    json_output: bool,
) -> Any:
    """List recent CI jobs, newest first."""
    _before_command(json_output=json_output)
    from celesto.cli import ci as handlers

    return handlers.run_jobs_list(
        status=status,
        repository=repository,
        workflow=workflow,
        search=search,
        limit=limit,
        json_output=json_output,
    )


@ci_jobs.command("show")
@click.argument("job_id", type=int)
@json_option
def ci_jobs_show(job_id: int, json_output: bool) -> Any:
    """Show one CI job's status, repository, machine, peak memory and GitHub link."""
    _before_command(json_output=json_output)
    from celesto.cli import ci as handlers

    return handlers.run_jobs_show(job_id=job_id, json_output=json_output)


@ci.command("logs")
@click.argument("job_id", type=int)
@click.option("--step", type=click.IntRange(min=1), default=None, help="Show only this step.")
@json_option
def ci_logs(job_id: int, step: int | None, json_output: bool) -> Any:
    """Print a CI job's log, step by step."""
    _before_command(json_output=json_output)
    from celesto.cli import ci as handlers

    return handlers.run_logs(job_id=job_id, step=step, json_output=json_output)


def _utc_day(_ctx: click.Context, _param: click.Parameter, value: str | None) -> date | None:
    """A UTC calendar day written as YYYY-MM-DD."""
    if value is None:
        return None
    try:
        if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            return date.fromisoformat(value)
    except ValueError:
        pass
    raise click.BadParameter("use a date as YYYY-MM-DD, for example 2026-12-01.")


@ci.command("usage")
@click.option(
    "--from",
    "from_day",
    default=None,
    callback=_utc_day,
    metavar="YYYY-MM-DD",
    help="First UTC day. Default: the first of the --to month.",
)
@click.option(
    "--to",
    "to_day",
    default=None,
    callback=_utc_day,
    metavar="YYYY-MM-DD",
    help="Last UTC day, included. Default: today, or 91 days after --from if that is earlier.",
)
@json_option
def ci_usage(from_day: date | None, to_day: date | None, json_output: bool) -> Any:
    """Show billed CI runtime and its estimated cost, by repository.

    Covers this UTC month so far unless you pass --from or --to; a range covers
    at most 92 days, both ends included. Runners are billed only while they run
    a job.
    """
    _before_command(json_output=json_output)
    from celesto.cli import ci as handlers

    return handlers.run_usage(from_day=from_day, to_day=to_day, json_output=json_output)


@ci.group("runners", context_settings=CONTEXT_SETTINGS)
def ci_runners() -> None:
    """Machine sizes a workflow can ask for with runs-on."""


@ci_runners.command("list")
@json_option
def ci_runners_list(json_output: bool) -> Any:
    """Show each runs-on label with its vCPUs, RAM and disk."""
    _before_command(json_output=json_output)
    from celesto.cli import ci as handlers

    return handlers.run_runners_list(json_output=json_output)


@cli.group(context_settings=CONTEXT_SETTINGS)
def sandbox() -> None:
    """Create, inspect, connect to, and delete computers."""


@sandbox.command("create")
@click.option(
    "--desktop", is_flag=True, help="Create a Linux desktop computer instead of a minimal one."
)
@computer_provider_options
@click.option("-n", "--name", default=None, help="Name for a local computer.")
@click.option(
    "--os",
    "os_name",
    type=click.Choice([guest_os.value for guest_os in GuestOS]),
    default=None,
    help="Operating system image for local computers; auto-detected when omitted.",
)
@click.option(
    "--image",
    default=None,
    help=(
        "Cloud image ID (requires --cloud), S3 URI, or local qcow2 path; "
        "unavailable with --desktop."
    ),
)
@click.option(
    "--size",
    "size_id",
    default=None,
    help="Cloud size, such as micro, small, or standard; omitted uses the account default.",
)
@click.option("--template", "template_id", default=None, help="Cloud template ID.")
@click.option("--template-version", default=None, help="Cloud template version.")
@click.option(
    "--internet/--no-internet",
    default=None,
    help="Set cloud outbound internet access; omitted uses the server default.",
)
@click.option(
    "--memory",
    "memory_mib",
    type=int,
    default=None,
    metavar="MIB",
    help="Local computer memory; use --size for cloud computers.",
)
@click.option(
    "--disk-size",
    "disk_size_mib",
    type=int,
    default=None,
    metavar="MIB",
    help="Local computer disk size; use --size for cloud computers.",
)
@click.option("--width", type=int, default=None, callback=_computer_range(640, 7680, 1440))
@click.option("--height", type=int, default=None, callback=_computer_range(480, 4320, 900))
@backend_option(default=None)
@qemu_machine_option
@comm_channel_option
@click.option(
    "--mount",
    "mounts",
    multiple=True,
    metavar="LOCAL_PATH[:COMPUTER_PATH]",
    help="Share a folder from your machine; repeat to share more than one.",
)
@click.option(
    "--writable-mounts", is_flag=True, help="Allow the computer to change shared folders."
)
@click.option(
    "--clipboard/--no-clipboard",
    default=True,
    help=(
        "Copy and paste between this Mac and the macOS desktop (on by default). "
        "Use --no-clipboard to keep the two clipboards separate."
    ),
)
@click.option("--yes", is_flag=True, help="Confirm one-time macOS image preparation.")
@click.option(
    "--network",
    "network_mode",
    type=click.Choice(["nat", "bridge"]),
    default="nat",
    help=(
        "Network mode: 'nat' (default, private network) or 'bridge' "
        "(join a network bridge on your machine)."
    ),
)
@click.option(
    "--bridge",
    "bridge_name",
    default=None,
    metavar="BRIDGE",
    help="Linux bridge to attach to (required with --network bridge).",
)
@boot_timeout_option
@json_option
def sandbox_create(
    desktop: bool,
    provider: str,
    name: str | None,
    os_name: str | None,
    image: str | None,
    size_id: str | None,
    template_id: str | None,
    template_version: str | None,
    internet: bool | None,
    memory_mib: int | None,
    disk_size_mib: int | None,
    width: int | None,
    height: int | None,
    backend: str | None,
    qemu_machine: str,
    comm_channel: str | None,
    mounts: tuple[str, ...],
    writable_mounts: bool,
    clipboard: bool,
    yes: bool,
    network_mode: str,
    bridge_name: str | None,
    boot_timeout: float,
    json_output: bool,
) -> Any:
    """Create a minimal computer; add --desktop for a Linux desktop."""
    _before_command(json_output=json_output)
    cloud_command = ["celesto", "computer", "create", "--cloud"]
    for flag, value in (
        ("--size", size_id),
        ("--template", template_id),
        ("--template-version", template_version),
        ("--image", image if provider == "cloud" else None),
    ):
        if value is not None:
            cloud_command.extend((flag, value))
    if internet is not None:
        cloud_command.append("--internet" if internet else "--no-internet")
    if (
        click.get_current_context().get_parameter_source("boot_timeout")
        != click.core.ParameterSource.DEFAULT
    ):
        cloud_command.extend(("--boot-timeout", str(boot_timeout)))
    if json_output:
        cloud_command.append("--json")
    cloud_recovery = shlex.join(cloud_command)
    if provider == "cloud":
        _reject_provided_options(
            (
                "desktop",
                "name",
                "os_name",
                "memory_mib",
                "disk_size_mib",
                "width",
                "height",
                "backend",
                "qemu_machine",
                "comm_channel",
                "mounts",
                "writable_mounts",
                "clipboard",
                "yes",
                "network_mode",
                "bridge_name",
            ),
            recovery=cloud_recovery,
        )
        return _handlers()._run_computer(
            _ns(
                computer_action="create",
                provider="cloud",
                cloud_recovery=cloud_recovery,
                size_id=size_id,
                template_id=template_id,
                template_version=template_version,
                image=image,
                internet=internet,
                boot_timeout=boot_timeout,
                json=json_output,
            )
        )
    if any(value is not None for value in (size_id, template_id, template_version, internet)):
        raise click.UsageError(
            f"Cloud size, template, and internet options require --cloud; run '{cloud_recovery}'."
        )
    if desktop:
        if backend not in (None, "auto", "qemu", "firecracker"):
            raise click.UsageError(
                "Linux desktops support auto, QEMU, or Firecracker; run "
                "'celesto computer create --desktop --backend auto'."
            )
        if memory_mib is not None and not 512 <= memory_mib <= 16384:
            raise click.UsageError(
                "Desktop memory must be 512–16384 MiB; run "
                "'celesto computer create --desktop --memory 2048'."
            )
        if disk_size_mib is not None and not 2048 <= disk_size_mib <= 16384:
            raise click.UsageError(
                "Desktop disk size must be 2048–16384 MiB; run "
                "'celesto computer create --desktop --disk-size 8192'."
            )
        _reject_provided_options(
            (
                "os_name",
                "image",
                "qemu_machine",
                "comm_channel",
                "mounts",
                "writable_mounts",
                "clipboard",
                "yes",
                "network_mode",
                "bridge_name",
            ),
            recovery="celesto computer create --desktop",
        )
        return _handlers()._run_computer(
            _ns(
                computer_action="create",
                provider="local",
                boot_timeout=boot_timeout,
                json=json_output,
                name=name,
                backend=backend or "auto",
                width=width or 1440,
                height=height or 900,
                memory_mib=memory_mib or 2048,
                disk_size_mib=disk_size_mib or 8192,
            )
        )
    _reject_provided_options(("width", "height"), recovery="celesto computer create --desktop")
    if image is not None and os_name is None:
        from celesto.facade import _is_local_image

        if _is_local_image(image):
            cloud_image_recovery = shlex.join([*cloud_command, "--image", image])
            raise click.UsageError(
                "Local image files need --os windows. Cloud image IDs require --cloud; "
                f"run '{cloud_image_recovery}' for a cloud image."
            )
    return _handlers()._run_create(
        _ns(
            command_name="sandbox.create",
            name=name,
            os=os_name,
            image=image,
            memory_mib=memory_mib,
            disk_size_mib=disk_size_mib,
            backend=backend,
            qemu_machine=qemu_machine,
            comm_channel=comm_channel,
            mounts=_mounts(mounts),
            writable_mounts=writable_mounts,
            clipboard=clipboard,
            yes=yes,
            network_mode=network_mode,
            bridge_name=bridge_name,
            boot_timeout=boot_timeout,
            json=json_output,
        )
    )


@sandbox.command("list")
@computer_provider_options
@click.option("--desktop", is_flag=True, help="List Linux desktop computers.")
@click.option("--all", "include_all", is_flag=True, help="Show computers in every state.")
@click.option(
    "--status",
    "status_filter",
    type=click.Choice([state.value for state in VMState]),
    default=None,
)
@click.option(
    "--limit",
    type=positive_int_type(),
    default=50,
    show_default=True,
    help="Maximum cloud computers to request.",
)
@json_option
def sandbox_list(
    provider: str,
    desktop: bool,
    include_all: bool,
    status_filter: str | None,
    limit: int,
    json_output: bool,
) -> Any:
    """List your computers."""
    if include_all and status_filter is not None:
        raise click.UsageError(
            "Use one filter. Run 'celesto computer list --all' or "
            "'celesto computer list --status running'."
        )
    _before_command(json_output=json_output)
    if provider == "cloud":
        _reject_provided_options(
            ("desktop", "include_all", "status_filter"),
            recovery="celesto computer list --cloud",
        )
        return _handlers()._run_computer(
            _ns(computer_action="list", provider="cloud", limit=limit, json=json_output)
        )
    _reject_provided_options(("limit",), recovery="celesto computer list")
    if desktop:
        _reject_provided_options(
            ("include_all", "status_filter"),
            recovery="celesto computer list --desktop",
        )
        return _handlers()._run_computer(
            _ns(computer_action="list", provider="local", json=json_output)
        )
    return _handlers()._run_list(
        include_all=include_all,
        status_filter=status_filter,
        json_output=json_output,
        command_name="sandbox.list",
    )


@sandbox.command("info")
@click.argument("vm_id", metavar="computer", shell_complete=complete_sandbox_names)
@computer_provider_options
@json_option
def sandbox_info(vm_id: str, provider: str, json_output: bool) -> Any:
    """Show details about a computer."""
    _before_command(json_output=json_output)
    if provider == "cloud":
        return _handlers()._run_computer(
            _ns(computer_action="get", computer_id=vm_id, provider="cloud", json=json_output)
        )
    return _handlers()._run_info(
        vm_id=vm_id,
        json_output=json_output,
        command_name="sandbox.info",
    )


@sandbox.command("start")
@click.argument("vm_id", metavar="computer", shell_complete=complete_sandbox_names)
@computer_provider_options
@boot_timeout_option
@json_option
def sandbox_start(vm_id: str, provider: str, boot_timeout: float, json_output: bool) -> Any:
    """Start a stopped computer."""
    _before_command(json_output=json_output)
    if provider == "cloud":
        _reject_provided_options(
            ("boot_timeout",), recovery=f"celesto computer start {vm_id} --cloud"
        )
        return _handlers()._run_computer(
            _ns(computer_action="start", computer_id=vm_id, provider="cloud", json=json_output)
        )
    return _handlers()._run_vm_start(
        _ns(command_name="sandbox.start", vm_id=vm_id, boot_timeout=boot_timeout, json=json_output)
    )


@sandbox.command("desktop")
@click.argument("vm_id", metavar="computer", shell_complete=complete_sandbox_names)
@click.option("--start", "start_if_needed", is_flag=True, help="Start a stopped computer first.")
@boot_timeout_option
@json_option
def sandbox_desktop(
    vm_id: str,
    start_if_needed: bool,
    boot_timeout: float,
    json_output: bool,
) -> Any:
    """Open a macOS computer's desktop."""
    _before_command(json_output=json_output)
    return _handlers()._run_desktop(
        _ns(
            command_name="sandbox.desktop",
            vm_id=vm_id,
            start=start_if_needed,
            boot_timeout=boot_timeout,
            json=json_output,
        )
    )


@sandbox.command("stop")
@click.argument("vm_id", metavar="computer", shell_complete=complete_sandbox_names)
@computer_provider_options
@click.option(
    "--timeout",
    type=positive_float_type(),
    default=3.0,
    show_default=True,
    help="Seconds to wait before forcing shutdown.",
)
@json_option
def sandbox_stop(vm_id: str, provider: str, timeout: float, json_output: bool) -> Any:
    """Stop a running computer."""
    _before_command(json_output=json_output)
    if provider == "cloud":
        _reject_provided_options(("timeout",), recovery=f"celesto computer stop {vm_id} --cloud")
        return _handlers()._run_computer(
            _ns(computer_action="stop", computer_id=vm_id, provider="cloud", json=json_output)
        )
    return _handlers()._run_stop(
        _ns(command_name="sandbox.stop", vm_id=vm_id, timeout=timeout, json=json_output)
    )


@sandbox.command("pause")
@click.argument("vm_id", metavar="computer", shell_complete=complete_sandbox_names)
@json_option
def sandbox_pause(vm_id: str, json_output: bool) -> Any:
    """Pause a running computer."""
    _before_command(json_output=json_output)
    return _handlers()._run_pause(_ns(command_name="sandbox.pause", vm_id=vm_id, json=json_output))


@sandbox.command("resume")
@click.argument("vm_id", metavar="computer", shell_complete=complete_sandbox_names)
@json_option
def sandbox_resume(vm_id: str, json_output: bool) -> Any:
    """Resume a paused computer."""
    _before_command(json_output=json_output)
    return _handlers()._run_resume(
        _ns(command_name="sandbox.resume", vm_id=vm_id, json=json_output)
    )


@sandbox.command("shell")
@click.argument("vm_id", metavar="computer", shell_complete=complete_sandbox_names)
@boot_timeout_option
def sandbox_shell(vm_id: str, boot_timeout: float) -> Any:
    """Open a fast shell in a computer."""
    _before_command()
    return _handlers()._run_shell(
        _ns(
            command_name="sandbox.shell",
            vm_id=vm_id,
            boot_timeout=boot_timeout,
        )
    )


@sandbox.command("ssh")
@click.argument("vm_id", metavar="computer", shell_complete=complete_sandbox_names)
@computer_provider_options
@ssh_auth_options
@boot_timeout_option
def sandbox_ssh(
    vm_id: str, provider: str, ssh_key: str | None, ssh_user: str, boot_timeout: float
) -> Any:
    """Open an SSH shell in a computer."""
    _before_command()
    if provider == "cloud":
        _reject_provided_options(
            ("ssh_key", "ssh_user", "boot_timeout"),
            recovery=f"celesto computer ssh {vm_id} --cloud",
        )
        return _handlers()._run_computer(
            _ns(computer_action="terminal", computer_id=vm_id, provider="cloud", json=False)
        )
    return _handlers()._run_ssh(
        _ns(
            command_name="sandbox.ssh",
            vm_id=vm_id,
            ssh_key=ssh_key,
            ssh_user=ssh_user,
            boot_timeout=boot_timeout,
        )
    )


@sandbox.command(
    "exec",
    short_help="Run a command in a computer and print its output.",
    context_settings={"ignore_unknown_options": True},
)
@click.argument("vm_id", metavar="computer", shell_complete=complete_sandbox_names)
@click.argument("command", nargs=-1, required=True, metavar="-- COMMAND ...")
@computer_provider_options
@click.option("--desktop", is_flag=True, help="Run in a Linux desktop computer.")
@click.option(
    "--timeout",
    type=positive_int_type(),
    default=30,
    show_default=True,
    help="Seconds to wait for the command to finish.",
)
@click.option(
    "--start",
    is_flag=True,
    help="Start the computer first if it is not already running.",
)
@boot_timeout_option
@json_option
def sandbox_exec(
    vm_id: str,
    command: tuple[str, ...],
    provider: str,
    desktop: bool,
    timeout: int,
    start: bool,
    boot_timeout: float,
    json_output: bool,
) -> Any:
    """Run a command in a computer and print its output.

    The computer must already be running. Pass --start to have it started
    automatically first.

    \b
    Example:
      celesto computer exec my-computer -- ls -la /root
    """
    _before_command(json_output=json_output)
    if provider == "cloud":
        _reject_provided_options(("desktop",), recovery=f"celesto computer exec {vm_id} --cloud")
        return _handlers()._run_computer(
            _ns(
                computer_action="exec",
                computer_id=vm_id,
                command=command,
                provider="cloud",
                timeout=timeout,
                start=start,
                json=json_output,
            )
        )
    if desktop:
        return _handlers()._run_computer(
            _ns(
                computer_action="exec",
                computer_id=vm_id,
                command=command,
                provider="local",
                timeout=timeout,
                boot_timeout=boot_timeout,
                json=json_output,
            )
        )
    return _handlers()._run_exec(
        _ns(
            command_name="sandbox.exec",
            vm_id=vm_id,
            command=command,
            timeout=timeout,
            start=start,
            boot_timeout=boot_timeout,
            json=json_output,
        )
    )


@sandbox.command("logs")
@click.argument("vm_id", metavar="computer", shell_complete=complete_sandbox_names)
@computer_local_options
@click.option(
    "--tail",
    type=positive_int_type(),
    default=200,
    show_default=True,
    help="Number of lines to show from the end of the log.",
)
@click.option("-f", "--follow", is_flag=True, help="Keep printing new log lines as they arrive.")
@json_option
def sandbox_logs(vm_id: str, provider: str, tail: int, follow: bool, json_output: bool) -> Any:
    """Show a computer's boot and console logs."""
    _before_command(json_output=json_output)
    return _handlers()._run_logs(
        _ns(
            command_name="sandbox.logs",
            vm_id=vm_id,
            tail=tail,
            follow=follow,
            json=json_output,
        )
    )


@sandbox.command("delete")
@computer_provider_options
@click.option("--desktop", is_flag=True, help="Delete a Linux desktop computer by its ID.")
@click.argument("vm_ids", nargs=-1, metavar="computer...", shell_complete=complete_sandbox_names)
@click.option("--all", "all_sandboxes", is_flag=True, help="Delete every computer.")
@click.option("--force", "--yes", is_flag=True, help="Skip the confirmation prompt for --all.")
@click.option("--dry-run", is_flag=True, help="Show what would be deleted.")
@json_option
def sandbox_delete(
    provider: str,
    desktop: bool,
    vm_ids: tuple[str, ...],
    all_sandboxes: bool,
    force: bool,
    dry_run: bool,
    json_output: bool,
) -> Any:
    """Delete one or more computers."""
    if all_sandboxes and vm_ids:
        raise click.UsageError(
            "Choose one target. Run 'celesto computer delete my-computer' or "
            "'celesto computer delete --all --force'."
        )
    if not all_sandboxes and not vm_ids:
        raise click.UsageError(
            "Pass a target. Run 'celesto computer delete my-computer' or "
            "'celesto computer delete --all --force'."
        )
    if all_sandboxes and json_output and not force:
        from celesto.cli.output import emit_error

        return emit_error(
            "sandbox.delete",
            "refused",
            "Refusing to delete computers without --force in --json mode. "
            "Run 'celesto computer delete --all --force --json' to confirm.",
            recovery="Run 'celesto computer delete --all --force --json' to confirm.",
        )

    _before_command(json_output=json_output)
    if provider == "cloud":
        _reject_provided_options(("desktop",), recovery="celesto computer delete --cloud")
        if all_sandboxes or dry_run or len(vm_ids) != 1:
            raise click.UsageError(
                "Cloud delete accepts one computer ID; run "
                "'celesto computer list --cloud' to choose one."
            )
        if not force and not json_output:
            click.confirm(f"Delete cloud computer '{vm_ids[0]}' and its files?", abort=True)
        return _handlers()._run_computer(
            _ns(computer_action="delete", computer_id=vm_ids[0], provider="cloud", json=json_output)
        )
    if desktop:
        if all_sandboxes or dry_run or len(vm_ids) != 1:
            raise click.UsageError(
                "Linux desktop delete accepts one computer ID; run "
                "'celesto computer list --desktop' to choose one."
            )
        if not force and not json_output:
            click.confirm(f"Delete Linux desktop computer '{vm_ids[0]}' and its files?", abort=True)
        return _handlers()._run_computer(
            _ns(computer_action="delete", computer_id=vm_ids[0], provider="local", json=json_output)
        )
    from celesto.cli.cleanup import run_cleanup, run_delete

    if all_sandboxes:
        return run_cleanup(
            dry_run=dry_run,
            json_output=json_output,
            force=force,
            command_name="sandbox.delete",
        )
    return run_delete(
        vm_ids=list(vm_ids),
        dry_run=dry_run,
        json_output=json_output,
        command_name="sandbox.delete",
    )


@sandbox.command("prune")
@click.option("--dry-run", is_flag=True, help="Show what would be deleted.")
@click.option("--force", is_flag=True, help="Skip the confirmation prompt.")
@click.option(
    "--include-saved",
    is_flag=True,
    help="Also delete disks you asked Celesto to save.",
)
@json_option
def sandbox_prune(
    dry_run: bool,
    force: bool,
    include_saved: bool,
    json_output: bool,
) -> Any:
    """Delete files left behind by computers that no longer exist."""
    _before_command(json_output=json_output)
    from celesto.cli.cleanup import run_prune_sandboxes

    return run_prune_sandboxes(
        dry_run=dry_run,
        force=force,
        include_retained=include_saved,
        json_output=json_output,
    )


@cli.command("setup", help="Install or validate local runtime dependencies.")
@click.option("--check-only", is_flag=True, help="Check what is needed without installing.")
@click.option("--with-docker", is_flag=True, help="Also install or check Docker.")
@click.option(
    "--macos", "macos_runtime", is_flag=True, help="Prepare your Mac to run macOS desktops."
)
@click.option("--skip-deps", is_flag=True, help="Skip installing system packages.")
@click.option("--assets-dir", is_flag=True, help="Print the packaged setup-assets directory.")
@click.option("--no-configure-runtime", cls=LinuxOnlyOption, is_flag=True)
@click.option("--runtime-user", cls=LinuxOnlyOption, default=None)
@click.option("--remove-runtime-config", cls=LinuxOnlyOption, is_flag=True)
@click.option("--for-bake", cls=LinuxOnlyOption, is_flag=True)
@click.option("--skip-kvm-check", cls=LinuxOnlyOption, is_flag=True)
@click.option("--skip-runtime-check", cls=LinuxOnlyOption, is_flag=True)
@click.option("--firecracker-version", cls=LinuxOnlyOption, default=None, metavar="VER")
@click.option(
    "--firecracker-dir",
    cls=LinuxOnlyOption,
    type=click.Path(path_type=Path, file_okay=False),
    default=None,
    metavar="DIR",
    help=(
        "Folder for the Firecracker program (default: $CELESTO_FIRECRACKER_DIR or ~/.celesto/bin)."
    ),
)
def setup(
    check_only: bool,
    with_docker: bool,
    macos_runtime: bool,
    skip_deps: bool,
    assets_dir: bool,
    no_configure_runtime: bool,
    runtime_user: str | None,
    remove_runtime_config: bool,
    for_bake: bool,
    skip_kvm_check: bool,
    skip_runtime_check: bool,
    firecracker_version: str | None,
    firecracker_dir: Path | None,
) -> Any:
    _before_command(skip_update_notice=assets_dir)
    return _handlers()._run_setup(
        check_only=check_only,
        with_docker=with_docker,
        macos_runtime=macos_runtime,
        configure_runtime=not no_configure_runtime,
        no_configure_runtime=no_configure_runtime,
        skip_deps=skip_deps,
        runtime_user=runtime_user,
        remove_runtime_config=remove_runtime_config,
        for_bake=for_bake,
        skip_kvm_check=skip_kvm_check,
        skip_runtime_check=skip_runtime_check,
        firecracker_version=firecracker_version,
        firecracker_dir=firecracker_dir,
        assets_dir=assets_dir,
    )


@cli.command("doctor", help="Check whether your machine can run computers.")
@backend_option(default=None)
@click.option("--strict", is_flag=True, help="Fail if any check reports a warning.")
@json_option
def doctor(backend: str | None, strict: bool, json_output: bool) -> Any:
    _before_command(json_output=json_output)
    return run_doctor(backend=backend, json_output=json_output, strict=strict)


@cli.command("update", help="Upgrade Celesto to the latest stable release.")
@click.option("--check", "check_only", is_flag=True, help="Check without installing.")
@json_option
def update(check_only: bool, json_output: bool) -> Any:
    _before_command(json_output=json_output)
    from celesto.cli.update import run_update

    return run_update(check=check_only, json_output=json_output)


@cli.command("completion", short_help="Print or install a shell tab-completion script.")
@click.argument("shell", type=click.Choice(["bash", "zsh", "fish"]))
@click.option(
    "--install",
    "install",
    is_flag=True,
    help="Set up completion for the shell in one step instead of printing the script.",
)
def completion(shell: str, install: bool) -> int:
    """Print or install a shell tab-completion script for celesto.

    Completion suggests subcommands, options, and the names of your existing
    computers. The quickest setup is one command:

    \b
      celesto completion bash --install   # also: zsh, fish

    Without --install the script is printed so you can wire it up yourself:

    \b
    bash:  eval "$(celesto completion bash)"
    zsh:   eval "$(celesto completion zsh)"
    fish:  celesto completion fish > ~/.config/fish/completions/celesto.fish
    """
    from click.shell_completion import get_completion_class

    completion_cls = get_completion_class(shell)
    if completion_cls is None:  # pragma: no cover - guarded by click.Choice
        raise click.UsageError(f"Shell completion is not supported for '{shell}'.")
    comp = completion_cls(cli, {}, "celesto", "_CELESTO_COMPLETE")
    script = comp.source()
    if install:
        from celesto.cli.completion import run_completion_install

        return run_completion_install(shell, script)
    click.echo(script)
    return 0


@cli.command("prune", help="Remove stale image-cache entries (alias for 'celesto image prune').")
@click.option("--dry-run", is_flag=True, help="Show what would be removed.")
@click.option("--cache-dir", default=None, hidden=True)
@image_dir_option
@json_option
def prune(dry_run: bool, cache_dir: str | None, image_dir: str | None, json_output: bool) -> Any:
    _before_command(json_output=json_output)
    from celesto.cli.prune import run_prune

    return run_prune(dry_run=dry_run, json_output=json_output, cache_dir=image_dir or cache_dir)


@cli.group(context_settings=CONTEXT_SETTINGS)
def image() -> None:
    """Download and manage the images computers start from."""


@image.command("pull")
@click.argument("preset", metavar="[preset]", required=False, default=None)
@click.option(
    "--all",
    "all_images",
    is_flag=True,
    help="Download every image for your machine (all operating systems).",
)
@click.option(
    "--arch",
    type=click.Choice(["amd64", "arm64"]),
    default=None,
    help="Processor type of the image; defaults to your machine's.",
)
@click.option(
    "--vmm",
    type=click.Choice(["firecracker", "qemu", "libkrun"]),
    default=None,
    help="Engine that boots the image; defaults to what your machine uses.",
)
@click.option(
    "--os",
    "os_name",
    type=click.Choice(["ubuntu", "alpine"]),
    default=None,
    help="Operating system inside the image; single pulls default to ubuntu, "
    "and with --all this limits the download.",
)
@image_dir_option
@json_option
def image_pull(
    preset: str | None,
    all_images: bool,
    arch: str | None,
    vmm: str | None,
    os_name: str | None,
    image_dir: str | None,
    json_output: bool,
) -> Any:
    """Download an image before first use."""
    if bool(preset) == all_images:
        raise click.UsageError(
            "Choose one target: 'celesto image pull ubuntu' or 'celesto image pull --all'."
        )
    _before_command(json_output=json_output)
    if all_images:
        from celesto.cli.image import run_image_pull_all

        return run_image_pull_all(
            arch=arch,
            vmm=vmm,
            os_name=os_name,
            image_dir=image_dir,
            json_output=json_output,
        )
    from celesto.cli.image import run_image_pull

    return run_image_pull(
        preset=cast(str, preset),
        arch=arch,
        vmm=vmm,
        os_name=os_name,
        image_dir=image_dir,
        json_output=json_output,
    )


@image.command("list")
@image_dir_option
@json_option
def image_list(image_dir: str | None, json_output: bool) -> Any:
    """Show downloaded images and how much space they use."""
    _before_command(json_output=json_output)
    from celesto.cli.image import run_image_list

    return run_image_list(image_dir=image_dir, json_output=json_output)


# Docker-familiar spelling; same command, same "image.list" JSON envelope.
image.add_command(image_list, name="ls")


@cli.command("images", help="Show downloaded images (alias for 'celesto image list').")
@image_dir_option
@json_option
def images(image_dir: str | None, json_output: bool) -> Any:
    _before_command(json_output=json_output)
    from celesto.cli.image import run_image_list

    return run_image_list(image_dir=image_dir, json_output=json_output, command_name="images")


@image.command("inspect")
@click.argument("name", metavar="name-or-preset")
@image_dir_option
@json_option
def image_inspect(name: str, image_dir: str | None, json_output: bool) -> Any:
    """Show one image in detail: files, checksums, and where it came from."""
    _before_command(json_output=json_output)
    from celesto.cli.image import run_image_inspect

    return run_image_inspect(name=name, image_dir=image_dir, json_output=json_output)


@image.command("rm")
@click.argument("name", metavar="name-or-preset")
@click.option("--dry-run", is_flag=True, help="Show what would be removed.")
@image_dir_option
@json_option
def image_rm(name: str, dry_run: bool, image_dir: str | None, json_output: bool) -> Any:
    """Remove a downloaded image to free disk space."""
    _before_command(json_output=json_output)
    from celesto.cli.image import run_image_rm

    return run_image_rm(
        name=name,
        image_dir=image_dir,
        dry_run=dry_run,
        json_output=json_output,
    )


@image.command("build")
@click.argument("context_path", metavar="path", default=".")
@click.option("-t", "--tag", required=True, metavar="NAME", help="Name for the built image.")
@click.option(
    "--os",
    "os_name",
    type=click.Choice(["macos"]),
    default=None,
    help="Build a local macOS desktop image instead of a Dockerfile image.",
)
@click.option(
    "--ipsw",
    default=None,
    metavar="latest|PATH",
    help="Apple restore image for --os macos; defaults to latest.",
)
@click.option("-f", "--file", "dockerfile", default=None, metavar="PATH", help="Dockerfile path.")
@click.option(
    "--size-mb",
    type=positive_int_type(),
    default=512,
    show_default=True,
    help="Disk size of the built image.",
)
@click.option(
    "--build-arg",
    "build_args",
    multiple=True,
    metavar="KEY=VALUE",
    help="Values passed to the Dockerfile's ARG lines.",
)
@click.option(
    "--arch",
    type=click.Choice(["amd64", "arm64"]),
    default=None,
    help="Processor type to build for; defaults to your machine's.",
)
@backend_option(default="auto")
@click.option("--init", default="/init", show_default=True, help="Program the image starts with.")
@image_dir_option
@json_option
@click.pass_context
def image_build(
    ctx: click.Context,
    context_path: str,
    tag: str,
    os_name: str | None,
    ipsw: str | None,
    dockerfile: str | None,
    size_mb: int,
    build_args: tuple[str, ...],
    arch: str | None,
    backend: str,
    init: str,
    image_dir: str | None,
    json_output: bool,
) -> Any:
    """Build a Linux image from a Dockerfile or a local macOS image."""
    _before_command(json_output=json_output)
    if os_name == "macos":
        if dockerfile is not None or build_args or arch is not None or init != "/init":
            raise click.UsageError(
                "--file, --build-arg, --arch, and --init only apply to Dockerfile images."
            )
        unsupported = [
            option
            for option, parameter in (("--size-mb", "size_mb"), ("--backend", "backend"))
            if ctx.get_parameter_source(parameter) is click.core.ParameterSource.COMMANDLINE
        ]
        if unsupported:
            options = " and ".join(unsupported)
            retry_arguments = [
                "celesto",
                "image",
                "build",
                "--os",
                "macos",
                "--ipsw",
                ipsw or "latest",
                "-t",
                tag,
            ]
            if image_dir is not None:
                retry_arguments.extend(["--image-dir", image_dir])
            if json_output:
                retry_arguments.append("--json")
            retry = shlex.join(retry_arguments)
            raise click.UsageError(
                f"{options} {'is' if len(unsupported) == 1 else 'are'} not available for macOS "
                f"images; run '{retry}' without {'it' if len(unsupported) == 1 else 'them'}."
            )
        from celesto.cli.image import run_macos_image_build

        return run_macos_image_build(
            tag=tag,
            ipsw=ipsw or "latest",
            image_dir=image_dir,
            json_output=json_output,
        )
    if ipsw is not None:
        raise click.UsageError("--ipsw requires --os macos.")

    from celesto.cli.image import run_image_build

    return run_image_build(
        tag=tag,
        context_path=context_path,
        dockerfile=dockerfile,
        size_mb=size_mb,
        build_args=build_args,
        arch=arch,
        backend=backend,
        init=init,
        image_dir=image_dir,
        json_output=json_output,
    )


@image.command("save")
@click.argument("name", metavar="name")
@click.option("-o", "--output", required=True, metavar="FILE", help="Where to write the archive.")
@image_dir_option
@json_option
def image_save(name: str, output: str, image_dir: str | None, json_output: bool) -> Any:
    """Pack a downloaded image into a file you can copy to another machine."""
    _before_command(json_output=json_output)
    from celesto.cli.image_transfer import run_image_save

    return run_image_save(name=name, output=output, image_dir=image_dir, json_output=json_output)


@image.command("load")
@click.option("-i", "--input", "input_file", required=True, metavar="FILE", help="Archive to load.")
@click.option("--force", is_flag=True, help="Replace the image if it already exists.")
@image_dir_option
@json_option
def image_load(input_file: str, force: bool, image_dir: str | None, json_output: bool) -> Any:
    """Unpack an image archive created with 'celesto image save'."""
    _before_command(json_output=json_output)
    from celesto.cli.image_transfer import run_image_load

    return run_image_load(
        input_file=input_file,
        image_dir=image_dir,
        force=force,
        json_output=json_output,
    )


@image.command("prune", help="Remove image caches left behind by older Celesto versions.")
@click.option("--dry-run", is_flag=True, help="Show what would be removed.")
@image_dir_option
@json_option
def image_prune(dry_run: bool, image_dir: str | None, json_output: bool) -> Any:
    _before_command(json_output=json_output)
    from celesto.cli.prune import run_prune

    return run_prune(
        dry_run=dry_run,
        json_output=json_output,
        cache_dir=image_dir,
        command_name="image.prune",
    )


@cli.command("ui", help="Start the local dashboard.")
@click.option("--host", default="127.0.0.1", show_default=True)
@click.option("--port", default=8080, show_default=True, type=int)
@click.option("--allow-beta", is_flag=True)
def ui(host: str, port: int, allow_beta: bool) -> Any:
    _before_command()
    return _handlers()._run_ui(host=host, port=port, allow_beta=allow_beta)


@cli.group(context_settings=CONTEXT_SETTINGS)
def server() -> None:
    """Run the local Celesto HTTP API."""


@server.command("start")
@click.option("--host", default="127.0.0.1", show_default=True)
@click.option("--port", default=8000, show_default=True, type=int)
@click.option("--sdk-session", is_flag=True, hidden=True)
@click.option("--control-fd", default=3, type=int, hidden=True)
def server_start(host: str, port: int, sdk_session: bool, control_fd: int) -> Any:
    """Start the local API server."""
    _before_command()
    return _handlers()._run_server_start(
        host=host, port=port, sdk_session=sdk_session, control_fd=control_fd
    )


@sandbox.group(context_settings=CONTEXT_SETTINGS)
def snapshot() -> None:
    """Save and restore computer state."""


@snapshot.command("create")
@click.argument("vm_id", metavar="computer", shell_complete=complete_sandbox_names)
@click.option("--snapshot-id", default=None)
@click.option(
    "--snapshot-type",
    type=click.Choice([snapshot_type.value for snapshot_type in SnapshotType]),
    default=SnapshotType.FULL.value,
    show_default=True,
)
@click.option("--resume-source", is_flag=True)
@click.option(
    "--live-only",
    is_flag=True,
    help="Keep a running QEMU computer available during a disk snapshot, or fail.",
)
@click.option(
    "--flush-policy",
    type=click.Choice([policy.value for policy in GuestFlushPolicy]),
    default=GuestFlushPolicy.REQUIRED.value,
    show_default=True,
    help=(
        "How to save pending file writes before a disk snapshot: required fails on "
        "error, best-effort continues, and skip does not try."
    ),
)
@json_option
def snapshot_create(
    vm_id: str,
    snapshot_id: str | None,
    snapshot_type: str,
    resume_source: bool,
    live_only: bool,
    flush_policy: str,
    json_output: bool,
) -> Any:
    """Save a computer snapshot."""
    _before_command(json_output=json_output)
    return _handlers()._run_snapshot(
        _ns(
            snapshot_action="create",
            vm_id=vm_id,
            snapshot_id=snapshot_id,
            snapshot_type=snapshot_type,
            resume_source=resume_source,
            live_only=live_only,
            flush_policy=flush_policy,
            command_name="sandbox.snapshot.create",
            json=json_output,
        )
    )


@snapshot.command("restore")
@click.argument("snapshot_id", metavar="snapshot")
@click.option("--resume", is_flag=True)
@click.option("--force", is_flag=True)
@json_option
def snapshot_restore(snapshot_id: str, resume: bool, force: bool, json_output: bool) -> Any:
    """Restore a computer from a snapshot."""
    _before_command(json_output=json_output)
    return _handlers()._run_snapshot(
        _ns(
            snapshot_action="restore",
            snapshot_id=snapshot_id,
            resume=resume,
            force=force,
            command_name="sandbox.snapshot.restore",
            json=json_output,
        )
    )


@snapshot.command("delete")
@click.argument("snapshot_id", metavar="snapshot")
@json_option
def snapshot_delete(snapshot_id: str, json_output: bool) -> Any:
    """Delete a snapshot."""
    _before_command(json_output=json_output)
    return _handlers()._run_snapshot(
        _ns(
            snapshot_action="delete",
            snapshot_id=snapshot_id,
            command_name="sandbox.snapshot.delete",
            json=json_output,
        )
    )


@snapshot.command("list")
@click.option(
    "--vm-id", default=None, metavar="COMPUTER", help="Show only this computer's snapshots."
)
@json_option
def snapshot_list(vm_id: str | None, json_output: bool) -> Any:
    """List saved snapshots."""
    _before_command(json_output=json_output)
    return _handlers()._run_snapshot(
        _ns(
            snapshot_action="list",
            vm_id=vm_id,
            command_name="sandbox.snapshot.list",
            json=json_output,
        )
    )


@sandbox.group(context_settings=CONTEXT_SETTINGS)
def file() -> None:
    """Copy files into or out of a computer."""


@file.command("upload")
@click.argument("vm_id", metavar="computer", shell_complete=complete_sandbox_names)
@click.argument("local_path", metavar="local-path")
@click.argument("guest_path", metavar="computer-path")
@click.option("--no-create-dirs", is_flag=True)
@ssh_auth_options
@comm_channel_option
@json_option
def file_upload(
    vm_id: str,
    local_path: str,
    guest_path: str,
    no_create_dirs: bool,
    ssh_key: str | None,
    ssh_user: str,
    comm_channel: str | None,
    json_output: bool,
) -> Any:
    """Copy a file into a computer."""
    _before_command(json_output=json_output)
    return _handlers()._run_file(
        _ns(
            file_action="upload",
            vm_id=vm_id,
            local_path=local_path,
            guest_path=guest_path,
            no_create_dirs=no_create_dirs,
            ssh_key=ssh_key,
            ssh_user=ssh_user,
            comm_channel=comm_channel,
            command_name="sandbox.file.upload",
            json=json_output,
        )
    )


@file.command("download")
@click.argument("vm_id", metavar="computer", shell_complete=complete_sandbox_names)
@click.argument("guest_path", metavar="computer-path")
@click.argument("local_path", metavar="local-path")
@click.option("--no-create-dirs", is_flag=True)
@ssh_auth_options
@comm_channel_option
@json_option
def file_download(
    vm_id: str,
    guest_path: str,
    local_path: str,
    no_create_dirs: bool,
    ssh_key: str | None,
    ssh_user: str,
    comm_channel: str | None,
    json_output: bool,
) -> Any:
    """Copy a file out of a computer."""
    _before_command(json_output=json_output)
    return _handlers()._run_file(
        _ns(
            file_action="download",
            vm_id=vm_id,
            guest_path=guest_path,
            local_path=local_path,
            no_create_dirs=no_create_dirs,
            ssh_key=ssh_key,
            ssh_user=ssh_user,
            comm_channel=comm_channel,
            command_name="sandbox.file.download",
            json=json_output,
        )
    )


@sandbox.group(context_settings=CONTEXT_SETTINGS)
def env() -> None:
    """Manage a computer's environment variables."""


@env.command("set")
@click.argument("vm_id", metavar="computer", shell_complete=complete_sandbox_names)
@click.argument("pairs", nargs=-1, required=True, metavar="KEY=VALUE...")
@ssh_auth_options
@comm_channel_option
@json_option
def env_set(
    vm_id: str,
    pairs: tuple[str, ...],
    ssh_key: str | None,
    ssh_user: str,
    comm_channel: str | None,
    json_output: bool,
) -> Any:
    """Set environment variables in a computer."""
    _before_command(json_output=json_output)
    return _handlers()._run_env(
        _ns(
            env_action="set",
            vm_id=vm_id,
            pairs=list(pairs),
            ssh_key=ssh_key,
            ssh_user=ssh_user,
            comm_channel=comm_channel,
            command_name="sandbox.env.set",
            json=json_output,
        )
    )


@env.command("unset")
@click.argument("vm_id", metavar="computer", shell_complete=complete_sandbox_names)
@click.argument("keys", nargs=-1, required=True, metavar="KEY...")
@ssh_auth_options
@comm_channel_option
@json_option
def env_unset(
    vm_id: str,
    keys: tuple[str, ...],
    ssh_key: str | None,
    ssh_user: str,
    comm_channel: str | None,
    json_output: bool,
) -> Any:
    """Remove environment variables from a computer."""
    _before_command(json_output=json_output)
    return _handlers()._run_env(
        _ns(
            env_action="unset",
            vm_id=vm_id,
            keys=list(keys),
            ssh_key=ssh_key,
            ssh_user=ssh_user,
            comm_channel=comm_channel,
            command_name="sandbox.env.unset",
            json=json_output,
        )
    )


@env.command("list")
@click.argument("vm_id", metavar="computer", shell_complete=complete_sandbox_names)
@click.option("--show-values", is_flag=True)
@ssh_auth_options
@comm_channel_option
@json_option
def env_list(
    vm_id: str,
    show_values: bool,
    ssh_key: str | None,
    ssh_user: str,
    comm_channel: str | None,
    json_output: bool,
) -> Any:
    """List environment variables in a computer."""
    _before_command(json_output=json_output)
    return _handlers()._run_env(
        _ns(
            env_action="list",
            vm_id=vm_id,
            show_values=show_values,
            ssh_key=ssh_key,
            ssh_user=ssh_user,
            comm_channel=comm_channel,
            command_name="sandbox.env.list",
            json=json_output,
        )
    )


@sandbox.group(context_settings=CONTEXT_SETTINGS)
def port() -> None:
    """Manage port forwarding for a computer."""


@port.command("expose")
@click.argument("vm_id", metavar="computer", shell_complete=complete_sandbox_names)
@click.argument("mapping", metavar="[local-port:]computer-port")
@ssh_auth_options
@comm_channel_option
@json_option
def port_expose(
    vm_id: str,
    mapping: str,
    ssh_key: str | None,
    ssh_user: str,
    comm_channel: str | None,
    json_output: bool,
) -> Any:
    """Share a computer port with your machine."""
    _before_command(json_output=json_output)
    return _handlers()._run_port_expose(
        _ns(
            vm_id=vm_id,
            mapping=mapping,
            ssh_key=ssh_key,
            ssh_user=ssh_user,
            comm_channel=comm_channel,
            command_name="sandbox.port.expose",
            json=json_output,
        )
    )


@port.command("close")
@click.argument("vm_id", metavar="computer", shell_complete=complete_sandbox_names)
@click.argument("mapping", metavar="local-port:computer-port")
@ssh_auth_options
@comm_channel_option
@json_option
def port_close(
    vm_id: str,
    mapping: str,
    ssh_key: str | None,
    ssh_user: str,
    comm_channel: str | None,
    json_output: bool,
) -> Any:
    """Stop sharing a computer port."""
    _before_command(json_output=json_output)
    return _handlers()._run_port_close(
        _ns(
            vm_id=vm_id,
            mapping=mapping,
            ssh_key=ssh_key,
            ssh_user=ssh_user,
            comm_channel=comm_channel,
            command_name="sandbox.port.close",
            json=json_output,
        )
    )


@port.command("list")
@click.argument("vm_id", metavar="computer", shell_complete=complete_sandbox_names)
@computer_provider_options
@ssh_auth_options
@comm_channel_option
@json_option
def port_list(
    vm_id: str,
    provider: str,
    ssh_key: str | None,
    ssh_user: str,
    comm_channel: str | None,
    json_output: bool,
) -> Any:
    """List shared computer ports."""
    _before_command(json_output=json_output)
    if provider == "cloud":
        _reject_provided_options(
            ("ssh_key", "ssh_user", "comm_channel"),
            recovery=f"celesto computer port list {vm_id} --cloud",
        )
        return _handlers()._run_computer(
            _ns(computer_action="port_list", computer_id=vm_id, provider="cloud", json=json_output)
        )
    return _handlers()._run_port_list(
        _ns(
            vm_id=vm_id,
            ssh_key=ssh_key,
            ssh_user=ssh_user,
            comm_channel=comm_channel,
            command_name="sandbox.port.list",
            json=json_output,
        )
    )


@cli.group(context_settings=CONTEXT_SETTINGS)
def bridge() -> None:
    """Check network bridges on your machine for bridged networking."""


@bridge.command("check")
@click.argument("bridge_name", metavar="BRIDGE")
@json_option
def bridge_check(bridge_name: str, json_output: bool) -> Any:
    """Check whether a bridge is ready for bridged networking."""
    _before_command(json_output=json_output)
    return _handlers()._run_bridge_check(
        _ns(
            command_name="bridge.check",
            bridge_name=bridge_name,
            json=json_output,
        )
    )


@cli.group(context_settings=CONTEXT_SETTINGS)
def windows() -> None:
    """Build Windows images."""


@windows.command("build-image")
@click.option("--iso", "windows_iso", required=True, metavar="PATH")
@click.option("--virtio-win-iso", "virtio_win_iso", required=True, metavar="PATH")
@click.option("--output", "output_qcow2", required=True, metavar="PATH")
@click.option("--username", default="celesto", show_default=True)
@click.option("--password", default="celesto", show_default=True)
@click.option("--hostname", default="celesto-win", show_default=True)
@click.option("--edition", default="Windows 11 Pro", show_default=True)
@click.option("--disk-size", "disk_size_mib", type=positive_int_type(), default=64 * 1024)
@click.option("--build-timeout", "build_timeout_s", type=positive_float_type(), default=45 * 60)
@json_option
def windows_build_image(
    windows_iso: str,
    virtio_win_iso: str,
    output_qcow2: str,
    username: str,
    password: str,
    hostname: str,
    edition: str,
    disk_size_mib: int,
    build_timeout_s: float,
    json_output: bool,
) -> Any:
    """Build a Windows image."""
    _before_command(json_output=json_output)
    return _handlers()._run_windows_build_image(
        _ns(
            windows_iso=windows_iso,
            virtio_win_iso=virtio_win_iso,
            output_qcow2=output_qcow2,
            username=username,
            password=password,
            hostname=hostname,
            edition=edition,
            disk_size_mib=disk_size_mib,
            build_timeout_s=build_timeout_s,
            json=json_output,
        )
    )


@cli.group(context_settings=CONTEXT_SETTINGS)
def browser() -> None:
    """Manage browser sessions."""


@browser.command("start")
@click.option("--session-id", default=None)
@backend_option(default="auto")
@click.option("--live", is_flag=True)
@click.option("--profile-mode", type=click.Choice(["ephemeral", "persistent"]), default="ephemeral")
@click.option("--profile-id", default=None)
@click.option("--timeout-minutes", type=int, default=30, show_default=True)
@click.option("--viewport-width", type=int, default=1280, show_default=True)
@click.option("--viewport-height", type=int, default=720, show_default=True)
@click.option("--memory", "memory_mib", type=int, default=2048, show_default=True)
@click.option("--disk-size", "disk_size_mib", type=int, default=4096, show_default=True)
@click.option("--record-video", is_flag=True)
@click.option("--no-downloads", is_flag=True)
@boot_timeout_option
@json_option
def browser_start(
    session_id: str | None,
    backend: str,
    live: bool,
    profile_mode: str,
    profile_id: str | None,
    timeout_minutes: int,
    viewport_width: int,
    viewport_height: int,
    memory_mib: int,
    disk_size_mib: int,
    record_video: bool,
    no_downloads: bool,
    boot_timeout: float,
    json_output: bool,
) -> Any:
    """Start a browser session."""
    _before_command(json_output=json_output)
    return _handlers()._run_browser(
        _ns(
            browser_action="start",
            session_id=session_id,
            backend=backend,
            live=live,
            profile_mode=profile_mode,
            profile_id=profile_id,
            timeout_minutes=timeout_minutes,
            viewport_width=viewport_width,
            viewport_height=viewport_height,
            memory_mib=memory_mib,
            disk_size_mib=disk_size_mib,
            record_video=record_video,
            no_downloads=no_downloads,
            boot_timeout=boot_timeout,
            json=json_output,
        )
    )


@browser.command("stop")
@click.argument(
    "session_id", required=False, metavar="session", shell_complete=complete_browser_session_names
)
@click.option("--all", "all_sessions", is_flag=True)
def browser_stop(session_id: str | None, all_sessions: bool) -> Any:
    """Stop a browser session."""
    if all_sessions == (session_id is not None):
        raise click.UsageError(
            "Choose one target. Run 'celesto browser stop browser-id' or "
            "'celesto browser stop --all'."
        )
    _before_command()
    return _handlers()._run_browser(
        _ns(browser_action="stop", session_id=session_id, all=all_sessions)
    )


@browser.command("list")
@click.option(
    "--status",
    type=click.Choice([state.value for state in BrowserSessionState]),
    default=None,
)
@json_option
def browser_list(status: str | None, json_output: bool) -> Any:
    """List browser sessions."""
    _before_command(json_output=json_output)
    return _handlers()._run_browser(_ns(browser_action="list", status=status, json=json_output))


@browser.command("open")
@click.argument("session_id", metavar="session", shell_complete=complete_browser_session_names)
def browser_open(session_id: str) -> Any:
    """Open a browser view."""
    _before_command()
    return _handlers()._run_browser(_ns(browser_action="open", session_id=session_id))


@browser.command("logs")
@click.argument("session_id", metavar="session", shell_complete=complete_browser_session_names)
@click.option("--tail", type=positive_int_type(), default=100, show_default=True)
def browser_logs(session_id: str, tail: int) -> Any:
    """Show recent browser output."""
    _before_command()
    return _handlers()._run_browser(_ns(browser_action="logs", session_id=session_id, tail=tail))


@sandbox.command("terminal")
@click.argument("computer_id")
@computer_provider_options
@boot_timeout_option
def computer_terminal(computer_id: str, provider: str, boot_timeout: float) -> Any:
    """Open a local interactive terminal, or select --cloud; exit keeps the computer."""
    _before_command()
    return _handlers()._run_computer(
        _ns(
            computer_action="terminal",
            computer_id=computer_id,
            provider=provider,
            boot_timeout=boot_timeout,
            json=False,
        )
    )


@sandbox.command("get")
@click.argument("computer_id", metavar="computer")
@json_option
def computer_get(computer_id: str, json_output: bool) -> Any:
    """Inspect a cloud computer's status and connection info."""
    _before_command(json_output=json_output)
    return _handlers()._run_computer(
        _ns(computer_action="get", computer_id=computer_id, provider="cloud", json=json_output)
    )


@sandbox.command("run")
@click.argument("computer_id", metavar="computer")
@click.argument("run_command", metavar="command")
@click.option(
    "--timeout", type=int, default=30, show_default=True, help="Seconds to wait for the command."
)
@json_option
def computer_run(computer_id: str, run_command: str, timeout: int, json_output: bool) -> Any:
    """Run one command on a cloud computer and print its output."""
    _before_command(json_output=json_output)
    return _handlers()._run_computer(
        _ns(
            computer_action="run",
            computer_id=computer_id,
            run_command=run_command,
            timeout=timeout,
            provider="cloud",
            json=json_output,
        )
    )


@sandbox.command("open")
@computer_local_options
@click.argument("computer_id", metavar="computer")
def computer_open(computer_id: str, provider: str) -> Any:
    """Open a Linux desktop computer in your browser."""
    _before_command()
    return _handlers()._run_computer(
        _ns(computer_action="open", computer_id=computer_id, provider=provider, json=False)
    )


@sandbox.command("templates")
@computer_local_options
@json_option
def computer_templates(json_output: bool, provider: str) -> Any:
    """List available computer templates."""
    _before_command(json_output=json_output)
    return _handlers()._run_computer(
        _ns(computer_action="templates", provider=provider, json=json_output)
    )


@port.command("publish")
@click.argument("computer_id", metavar="computer")
@click.option("--port", "port_number", type=int, required=True, help="Port to publish.")
@json_option
def computer_port_publish(computer_id: str, port_number: int, json_output: bool) -> Any:
    """Publish a computer port to the internet and print its URL."""
    _before_command(json_output=json_output)
    return _handlers()._run_computer(
        _ns(
            computer_action="port_publish",
            computer_id=computer_id,
            port_number=port_number,
            provider="cloud",
            json=json_output,
        )
    )


@port.command("unpublish")
@click.argument("computer_id", metavar="computer")
@click.option("--port", "port_number", type=int, required=True, help="Port to unpublish.")
@json_option
def computer_port_unpublish(computer_id: str, port_number: int, json_output: bool) -> Any:
    """Stop publishing a computer port."""
    _before_command(json_output=json_output)
    return _handlers()._run_computer(
        _ns(
            computer_action="port_unpublish",
            computer_id=computer_id,
            port_number=port_number,
            provider="cloud",
            json=json_output,
        )
    )


# Both public nouns use exactly the same Click command tree.
cli.add_command(sandbox, name="computer")


def build_cli() -> click.Group:
    """Return the root Click command."""
    return cli
