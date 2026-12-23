"""Local-first CLI selection and terminal ownership."""

import json
from collections.abc import Iterator
from pathlib import Path
from typing import cast
from unittest.mock import Mock

import click
import pytest
from click.testing import CliRunner
from pytest import CaptureFixture, MonkeyPatch

from celesto.cli.commands.app import build_cli
from celesto.cli.commands.options import complete_browser_session_names
from celesto.cli.main import main
from celesto.types import CommandResult, VMState


@pytest.fixture(autouse=True)
def isolated_state(monkeypatch: MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("CELESTO_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CELESTO_API_KEY", "test-key")
    monkeypatch.setattr("celesto.cli.commands.app._before_command", lambda **kwargs: None)


def test_every_subcommand_is_available_under_both_nouns() -> None:
    def paths(group: click.Group, prefix: tuple[str, ...] = ()) -> Iterator[tuple[str, ...]]:
        for name, command in group.commands.items():
            path = (*prefix, name)
            yield path
            if isinstance(command, click.Group):
                yield from paths(command, path)

    runner = CliRunner()
    group = build_cli().commands["sandbox"]
    assert isinstance(group, click.Group)
    for path in paths(group):
        sandbox_help = runner.invoke(build_cli(), ["sandbox", *path, "--help"])
        computer_help = runner.invoke(build_cli(), ["computer", *path, "--help"])
        assert sandbox_help.exit_code == computer_help.exit_code == 0, path
        assert sandbox_help.output.splitlines()[1:] == computer_help.output.splitlines()[1:], path


def test_parse_error_json_is_identical_for_both_nouns(capsys: CaptureFixture[str]) -> None:
    payloads = []
    for noun in ("sandbox", "computer"):
        assert main([noun, "start", "--json"]) == 2
        payloads.append(json.loads(capsys.readouterr().out))
    assert payloads[0] == payloads[1]


@pytest.mark.parametrize("noun", ["computer", "sandbox"])
def test_desktop_create_rejects_unsupported_backend(noun: str, monkeypatch: MonkeyPatch) -> None:
    handler = Mock()
    monkeypatch.setattr("celesto.cli.main._run_computer", handler)
    result = CliRunner().invoke(build_cli(), [noun, "create", "--desktop", "--backend", "vz"])
    assert result.exit_code == 2
    assert "celesto computer create --desktop --backend auto" in result.output
    handler.assert_not_called()


def test_conflicting_flags_fail_without_dispatch(monkeypatch: MonkeyPatch) -> None:
    handler = Mock()
    monkeypatch.setattr("celesto.cli.main._run_create", handler)
    assert main(["computer", "create", "--cloud", "--local"]) == 2
    handler.assert_not_called()


@pytest.mark.parametrize("noun", ["computer", "sandbox"])
@pytest.mark.parametrize("reply", ["n\n", "y\n"])
def test_cloud_delete_requires_confirmation(
    noun: str, reply: str, monkeypatch: MonkeyPatch
) -> None:
    handler = Mock(return_value=0)
    monkeypatch.setattr("celesto.cli.main._run_computer", handler)
    result = CliRunner().invoke(build_cli(), [noun, "delete", "demo", "--cloud"], input=reply)
    assert "Delete cloud computer 'demo'" in result.output
    if reply == "y\n":
        assert result.exit_code == 0
        assert handler.call_args.args[0].computer_action == "delete"
    else:
        assert result.exit_code != 0
        handler.assert_not_called()


@pytest.mark.parametrize("noun", ["computer", "sandbox"])
def test_cloud_delete_yes_skips_confirmation(noun: str, monkeypatch: MonkeyPatch) -> None:
    handler = Mock(return_value=0)
    monkeypatch.setattr("celesto.cli.main._run_computer", handler)
    confirm = Mock(side_effect=AssertionError("must not prompt"))
    monkeypatch.setattr("celesto.cli.commands.app.click.confirm", confirm)
    result = CliRunner().invoke(build_cli(), [noun, "delete", "demo", "--cloud", "--yes"])
    assert result.exit_code == 0
    assert handler.call_args.args[0].computer_action == "delete"
    confirm.assert_not_called()


def test_local_terminal_readiness_exit_code_and_close(monkeypatch: MonkeyPatch) -> None:
    desktop = Mock()
    desktop.vm.attach_shell.return_value = 17
    monkeypatch.setattr("celesto.cli.main._require_display_session_mode", Mock())
    factory = Mock(return_value=desktop)
    monkeypatch.setattr("celesto.computer._ComputerSandbox.from_id", factory)
    readiness = Mock(side_effect=lambda *args, **kwargs: kwargs["wait"]())
    monkeypatch.setattr("celesto.cli.main._bring_sandbox_up", readiness)
    cloud = Mock(side_effect=AssertionError("must stay local"))
    monkeypatch.setattr("celesto.cli.cloud_computers.CloudComputer", cloud)
    assert main(["computer", "terminal", "computer-demo", "--boot-timeout", "12"]) == 17
    assert factory.call_args.args == ("computer-demo",)
    desktop.vm.wait_for_shell.assert_called_once_with(timeout=12)
    desktop.vm.attach_shell.assert_called_once_with(timeout=12)
    desktop.close.assert_called_once()
    desktop.delete.assert_not_called()
    cloud.assert_not_called()


def test_local_terminal_failure_closes_without_deleting(monkeypatch: MonkeyPatch) -> None:
    desktop = Mock()
    monkeypatch.setattr("celesto.cli.main._require_display_session_mode", Mock())
    monkeypatch.setattr("celesto.computer._ComputerSandbox.from_id", Mock(return_value=desktop))
    monkeypatch.setattr("celesto.cli.main._bring_sandbox_up", Mock(side_effect=ValueError("bad")))
    assert main(["computer", "terminal", "computer-demo"]) == 1
    desktop.close.assert_called_once()
    desktop.delete.assert_not_called()
    desktop.vm.attach_shell.assert_not_called()


def test_cloud_create_is_persistent_and_closes(
    monkeypatch: MonkeyPatch, capsys: CaptureFixture[str]
) -> None:
    handle = Mock(id="cloud-demo")
    factory = Mock(return_value=handle)
    monkeypatch.setattr("celesto.cli.cloud_computers.CloudComputer", factory)
    assert main(["computer", "create", "--cloud", "--json"]) == 0
    assert factory.call_args.kwargs["lifetime"] == "persistent"
    handle.start.assert_called_once()
    handle.close.assert_called_once()
    handle.delete.assert_not_called()
    assert json.loads(capsys.readouterr().out)["data"]["computer_id"] == "cloud-demo"


def test_cloud_terminal_closes_without_deleting(monkeypatch: MonkeyPatch) -> None:
    handle = Mock()
    handle.terminal.return_value.attach.return_value = None
    factory = Mock()
    factory.get.return_value = handle
    monkeypatch.setattr("celesto.cli.cloud_computers.CloudComputer", factory)
    assert main(["computer", "terminal", "cloud-demo", "--cloud"]) == 0
    factory.get.assert_called_once_with("cloud-demo")
    handle.close.assert_called_once()
    handle.delete.assert_not_called()


def test_cloud_exec_preserves_output_exit_and_close(
    monkeypatch: MonkeyPatch, capsys: CaptureFixture[str]
) -> None:
    handle = Mock()
    handle.run.return_value = CommandResult(stdout="hello\n", stderr="warning\n", exit_code=7)
    factory = Mock()
    factory.get.return_value = handle
    monkeypatch.setattr("celesto.cli.cloud_computers.CloudComputer", factory)

    assert main(["computer", "exec", "cloud-demo", "--cloud", "--json", "--", "echo", "hello"]) == 7

    factory.get.assert_called_once_with("cloud-demo")
    handle.run.assert_called_once_with("echo hello", timeout=30)
    handle.close.assert_called_once()
    payload = json.loads(capsys.readouterr().out)
    assert payload["data"] == {"exit_code": 7, "stdout": "hello\n", "stderr": "warning\n"}
    assert payload["error"]["code"] == "command_failed"


def test_local_desktop_exec_starts_computer_and_preserves_exit(
    monkeypatch: MonkeyPatch, capsys: CaptureFixture[str]
) -> None:
    desktop = Mock()
    desktop.vm.status = VMState.STOPPED
    desktop.run.return_value = CommandResult(stdout="ok\n", stderr="", exit_code=3)
    monkeypatch.setattr("celesto.cli.main._require_display_session_mode", Mock())
    monkeypatch.setattr("celesto.computer._ComputerSandbox.from_id", Mock(return_value=desktop))

    assert main(["computer", "exec", "computer-demo", "--desktop", "--json", "--", "false"]) == 3

    desktop.vm.start.assert_called_once()
    desktop.run.assert_called_once_with("false", timeout=30)
    desktop.close.assert_called_once()
    assert json.loads(capsys.readouterr().out)["data"]["exit_code"] == 3


def test_cloud_list_avoids_local_inventory(
    monkeypatch: MonkeyPatch, capsys: CaptureFixture[str]
) -> None:
    monkeypatch.setattr("celesto.cli.main._cli_state_manager", Mock(side_effect=AssertionError))
    monkeypatch.setattr(
        "celesto._providers.cloud.list_cloud_computers",
        lambda limit: (
            [
                {
                    "computer_id": "cloud-demo",
                    "status": "running",
                    "vcpus": 2,
                    "ram_mb": 2048,
                }
            ],
            False,
        ),
    )
    assert main(["computer", "list", "--cloud", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["computers"] == [
        {
            "computer_id": "cloud-demo",
            "status": "running",
            "vcpus": 2,
            "ram_mb": 2048,
        }
    ]


def test_cloud_list_shows_cpu_and_ram(
    monkeypatch: MonkeyPatch, capsys: CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        "celesto._providers.cloud.list_cloud_computers",
        lambda limit: (
            [
                {
                    "computer_id": "cloud-demo",
                    "status": "running",
                    "vcpus": 2,
                    "ram_mb": 2048,
                }
            ],
            False,
        ),
    )

    assert main(["computer", "list", "--cloud"]) == 0

    assert capsys.readouterr().out == "cloud-demo\trunning\t2 vCPUs\t2.15 GB RAM\n"


def test_cloud_list_reports_possible_truncation(
    monkeypatch: MonkeyPatch, capsys: CaptureFixture[str]
) -> None:
    listing = Mock(return_value=([{"computer_id": "cloud-demo", "status": "running"}], True))
    monkeypatch.setattr("celesto._providers.cloud.list_cloud_computers", listing)

    assert main(["computer", "list", "--cloud", "--limit", "1", "--json"]) == 0

    listing.assert_called_once_with(limit=1)
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["possibly_truncated"] is True
    assert data["limit"] == 1


def test_cloud_list_provider_marks_full_page_as_uncertain(monkeypatch: MonkeyPatch) -> None:
    from celesto._providers.cloud import list_cloud_computers

    provider = Mock()
    provider._call.return_value = Mock(
        computers=[Mock(id="cloud-demo", status="running", vcpus=2, ram_mb=2048)], count=1
    )
    monkeypatch.setattr("celesto._providers.cloud.CloudProvider", Mock(return_value=provider))

    rows, possibly_truncated = list_cloud_computers(limit=1)

    assert rows == [{"computer_id": "cloud-demo", "status": "running", "vcpus": 2, "ram_mb": 2048}]
    assert possibly_truncated is True
    assert provider._call.call_args.kwargs["limit"] == 1
    provider.close.assert_called_once()


def test_cloud_list_provider_marks_matching_count_as_uncertain(
    monkeypatch: MonkeyPatch,
) -> None:
    from celesto._providers.cloud import list_cloud_computers

    provider = Mock()
    provider._call.return_value = Mock(
        computers=[Mock(id="cloud-demo", status="running", vcpus=2, ram_mb=2048)], count=1
    )
    monkeypatch.setattr("celesto._providers.cloud.CloudProvider", Mock(return_value=provider))

    rows, possibly_truncated = list_cloud_computers(limit=50)

    assert rows == [{"computer_id": "cloud-demo", "status": "running", "vcpus": 2, "ram_mb": 2048}]
    assert possibly_truncated is True
    provider.close.assert_called_once()


@pytest.mark.parametrize("action", ["open", "logs", "templates"])
def test_unsupported_cloud_actions_never_run_local(
    action: str, monkeypatch: MonkeyPatch, capsys: CaptureFixture[str]
) -> None:
    monkeypatch.setattr("celesto.cli.main._cli_state_manager", Mock(side_effect=AssertionError))
    positional = ["cloud-demo"] if action in {"open", "logs"} else []
    assert main(["computer", action, *positional, "--cloud"]) == 2
    message = capsys.readouterr().err
    assert "Celesto Cloud dashboard" in message
    assert "computer create --cloud" not in message


def test_cloud_only_errors_are_actionable(
    monkeypatch: MonkeyPatch, capsys: CaptureFixture[str]
) -> None:
    monkeypatch.delenv("CELESTO_API_KEY")
    monkeypatch.setattr("celesto.cli._credentials.read_credentials", lambda: None)
    assert main(["computer", "list", "--cloud", "--json"]) == 1
    message = json.loads(capsys.readouterr().out)["error"]["message"]
    assert "celesto auth login" in message
    assert "api_key=" not in message


def test_missing_sandbox_exec_has_list_recovery(capsys: CaptureFixture[str]) -> None:
    assert main(["sandbox", "exec", "missing", "--json", "--", "true"]) == 1
    message = json.loads(capsys.readouterr().out)["error"]["message"]
    assert "Computer 'missing'" in message
    assert "celesto computer list" in message


def test_unsupported_cloud_action_is_hidden_from_help(capsys: CaptureFixture[str]) -> None:
    assert main(["computer", "logs", "--help"]) == 0
    assert "--cloud" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "status", [VMState.CREATED, VMState.STOPPED, VMState.PAUSED, VMState.RUNNING]
)
def test_local_terminal_starts_or_resumes_existing_computer(
    status: VMState, monkeypatch: MonkeyPatch
) -> None:
    desktop = Mock()
    desktop.vm.status = status
    desktop.vm.attach_shell.return_value = 0
    monkeypatch.setattr("celesto.cli.main._require_display_session_mode", Mock())
    monkeypatch.setattr("celesto.computer._ComputerSandbox.from_id", Mock(return_value=desktop))
    assert main(["computer", "terminal", "computer-demo"]) == 0
    assert desktop.vm.start.call_count == int(status in {VMState.CREATED, VMState.STOPPED})
    assert desktop.vm.resume.call_count == int(status == VMState.PAUSED)
    desktop.vm.wait_for_shell.assert_called_once_with(timeout=30)
    desktop.close.assert_called_once()


def test_local_terminal_error_state_has_recovery(
    monkeypatch: MonkeyPatch, capsys: CaptureFixture[str]
) -> None:
    desktop = Mock()
    desktop.vm.status = VMState.ERROR
    desktop.vm.vm_id = "sbx-demo"
    monkeypatch.setattr("celesto.cli.main._require_display_session_mode", Mock())
    monkeypatch.setattr("celesto.computer._ComputerSandbox.from_id", Mock(return_value=desktop))
    assert main(["computer", "terminal", "computer-demo"]) == 1
    output = " ".join(capsys.readouterr().err.replace("│", " ").split())
    assert "celesto computer logs sbx-demo" in output
    desktop.vm.attach_shell.assert_not_called()
    desktop.close.assert_called_once()


def test_missing_local_computer_has_recovery(capsys: CaptureFixture[str]) -> None:
    assert main(["computer", "terminal", "missing"]) == 1
    error = " ".join(capsys.readouterr().err.replace("│", " ").split())
    assert "celesto computer list --desktop" in error


def test_cloud_terminal_rejects_local_timeout(monkeypatch: MonkeyPatch) -> None:
    handler = Mock()
    monkeypatch.setattr("celesto.cli.main._run_computer", handler)
    assert main(["computer", "terminal", "cloud-demo", "--cloud", "--boot-timeout", "12"]) == 2
    handler.assert_not_called()


def test_ssh_attaches_and_closes_without_deleting(monkeypatch: MonkeyPatch) -> None:
    handle = Mock()
    handle.terminal.return_value.attach.return_value = None
    factory = Mock()
    factory.get.return_value = handle
    monkeypatch.setattr("celesto.cli.cloud_computers.CloudComputer", factory)
    assert main(["computer", "ssh", "hypatia", "--cloud"]) == 0
    factory.get.assert_called_once_with("hypatia")
    handle.close.assert_called_once()
    handle.delete.assert_not_called()


def test_cloud_stop_reports_status(monkeypatch: MonkeyPatch, capsys: CaptureFixture[str]) -> None:
    monkeypatch.setattr(
        "celesto._providers.cloud.stop_cloud_computer",
        lambda computer_id: {"computer_id": computer_id, "status": "stopped"},
    )
    assert main(["computer", "stop", "hypatia", "--cloud", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"] == {
        "computer_id": "hypatia",
        "status": "stopped",
    }


def test_start_requires_id(capsys: CaptureFixture[str]) -> None:
    assert main(["computer", "start", "--cloud", "--json"]) == 2
    payload = json.loads(capsys.readouterr().out)
    assert "Missing argument" in payload["error"]["message"]


def test_cloud_start_resumes_by_id(monkeypatch: MonkeyPatch, capsys: CaptureFixture[str]) -> None:
    monkeypatch.setattr(
        "celesto._providers.cloud.start_cloud_computer",
        lambda computer_id: {"computer_id": computer_id, "status": "running"},
    )
    assert main(["computer", "start", "hypatia", "--cloud", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"] == {
        "computer_id": "hypatia",
        "status": "running",
    }


def test_cloud_port_publish_prints_url(
    monkeypatch: MonkeyPatch, capsys: CaptureFixture[str]
) -> None:
    from celesto.types import PublishedPort

    handle = Mock()
    handle.publish_port.return_value = PublishedPort(
        computer_id="hypatia", port=8000, status="active", url="https://hypatia.celesto.dev:8000"
    )
    factory = Mock()
    factory.get.return_value = handle
    monkeypatch.setattr("celesto.cli.cloud_computers.CloudComputer", factory)

    assert main(["computer", "port", "publish", "hypatia", "--port", "8000"]) == 0

    handle.publish_port.assert_called_once_with(8000)
    assert capsys.readouterr().out.strip() == "https://hypatia.celesto.dev:8000"
    handle.close.assert_called_once()


def test_cloud_port_list_prints_rows(monkeypatch: MonkeyPatch, capsys: CaptureFixture[str]) -> None:
    from celesto.types import PublishedPort

    handle = Mock()
    handle.published_ports.return_value = [
        PublishedPort(
            computer_id="hypatia",
            port=8000,
            status="active",
            url="https://hypatia.celesto.dev:8000",
        )
    ]
    factory = Mock()
    factory.get.return_value = handle
    monkeypatch.setattr("celesto.cli.cloud_computers.CloudComputer", factory)

    assert main(["computer", "port", "list", "hypatia", "--cloud"]) == 0
    assert "8000" in capsys.readouterr().out


def test_cloud_port_list_empty(monkeypatch: MonkeyPatch, capsys: CaptureFixture[str]) -> None:
    handle = Mock()
    handle.published_ports.return_value = []
    factory = Mock()
    factory.get.return_value = handle
    monkeypatch.setattr("celesto.cli.cloud_computers.CloudComputer", factory)

    assert main(["computer", "port", "list", "hypatia", "--cloud"]) == 0
    assert "No published ports." in capsys.readouterr().out


def test_cloud_port_unpublish(monkeypatch: MonkeyPatch, capsys: CaptureFixture[str]) -> None:
    from celesto.types import PublishedPort

    handle = Mock()
    handle.unpublish_port.return_value = PublishedPort(
        computer_id="hypatia", port=8000, status="removed"
    )
    factory = Mock()
    factory.get.return_value = handle
    monkeypatch.setattr("celesto.cli.cloud_computers.CloudComputer", factory)

    assert main(["computer", "port", "unpublish", "hypatia", "--port", "8000"]) == 0
    handle.unpublish_port.assert_called_once_with(8000)
    assert "Unpublished port 8000" in capsys.readouterr().out


@pytest.mark.parametrize(("disk_mib", "disk_label"), [(61440, "64.42 GB"), (57221, "60 GB")])
def test_cloud_get_returns_public_fields(
    monkeypatch: MonkeyPatch, capsys: CaptureFixture[str], disk_mib: int, disk_label: str
) -> None:
    monkeypatch.setattr(
        "celesto._providers.cloud.get_cloud_computer",
        lambda computer_id: {
            "computer_id": computer_id,
            "status": "running",
            "ram_mb": 15259,
            "disk_size_mb": disk_mib,
        },
    )
    assert main(["computer", "get", "hypatia", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"] == {
        "computer_id": "hypatia",
        "status": "running",
        "ram_mb": 15259,
        "disk_size_mb": disk_mib,
    }
    assert main(["computer", "get", "hypatia"]) == 0
    output = capsys.readouterr().out
    assert "RAM: 16 GB\n" in output
    assert f"Disk: {disk_label}\n" in output


def test_cloud_get_not_found_reports_error(
    monkeypatch: MonkeyPatch, capsys: CaptureFixture[str]
) -> None:
    from celesto.exceptions import VMNotFoundError

    def boom(computer_id: str) -> None:
        raise VMNotFoundError(computer_id)

    monkeypatch.setattr("celesto._providers.cloud.get_cloud_computer", boom)
    assert main(["computer", "get", "missing", "--json"]) == 1
    assert "missing" in json.loads(capsys.readouterr().out)["error"]["message"]


def test_cloud_run_prints_stdout_and_returns_remote_exit_code(
    monkeypatch: MonkeyPatch, capsys: CaptureFixture[str]
) -> None:
    from celesto.types import CommandResult

    handle = Mock()
    handle.run.return_value = CommandResult(exit_code=3, stdout="hi\n", stderr="")
    factory = Mock()
    factory.get.return_value = handle
    monkeypatch.setattr("celesto.cli.cloud_computers.CloudComputer", factory)

    assert main(["computer", "run", "hypatia", "uname -a"]) == 3

    factory.get.assert_called_once_with("hypatia")
    handle.run.assert_called_once_with("uname -a", timeout=30)
    assert capsys.readouterr().out == "hi\n"
    handle.close.assert_called_once()


def test_cloud_run_honors_custom_timeout(monkeypatch: MonkeyPatch) -> None:
    from celesto.types import CommandResult

    handle = Mock()
    handle.run.return_value = CommandResult(exit_code=0, stdout="", stderr="")
    factory = Mock()
    factory.get.return_value = handle
    monkeypatch.setattr("celesto.cli.cloud_computers.CloudComputer", factory)

    assert main(["computer", "run", "hypatia", "uname -a", "--timeout", "90"]) == 0
    handle.run.assert_called_once_with("uname -a", timeout=90)


def test_cloud_run_json_reports_remote_exit_code(
    monkeypatch: MonkeyPatch, capsys: CaptureFixture[str]
) -> None:
    from celesto.types import CommandResult

    handle = Mock()
    handle.run.return_value = CommandResult(exit_code=1, stdout="", stderr="boom\n")
    factory = Mock()
    factory.get.return_value = handle
    monkeypatch.setattr("celesto.cli.cloud_computers.CloudComputer", factory)

    assert main(["computer", "run", "hypatia", "false", "--json"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["data"]["exit_code"] == 1
    assert payload["data"]["stderr"] == "boom\n"


CLOUD_COMPUTER_ARGUMENT_PATHS = [
    ("get",),
    ("run",),
    ("open",),
    ("port", "publish"),
    ("port", "unpublish"),
]

BROWSER_SESSION_COMPLETER_PATHS = [
    ("stop",),
    ("open",),
    ("logs",),
]


def _command_at(root: click.Group, *path: str) -> click.Command:
    """Walk a chain of command names down the Click tree."""
    command: click.Command = root
    for name in path:
        assert isinstance(command, click.Group), path
        command = command.commands[name]
    return command


def _shell_completer(command: click.Command, param_name: str) -> object:
    """Return the custom shell completer wired to a parameter, if any."""
    (param,) = [candidate for candidate in command.params if candidate.name == param_name]
    return cast(object, getattr(param, "_custom_shell_complete", None))


@pytest.mark.parametrize("noun", ["computer", "sandbox"])
@pytest.mark.parametrize("path", CLOUD_COMPUTER_ARGUMENT_PATHS, ids=lambda path: "-".join(path))
def test_cloud_computer_ids_are_not_completed_as_browser_sessions(
    noun: str, path: tuple[str, ...]
) -> None:
    """Cloud computer ids live in a namespace the local browser table never holds."""
    command = _command_at(build_cli(), noun, *path)
    assert _shell_completer(command, "computer_id") is None


@pytest.mark.parametrize("noun", ["computer", "sandbox"])
def test_computer_terminal_id_remains_uncompleted(noun: str) -> None:
    """The sibling that never had a completer must not gain one."""
    assert _shell_completer(_command_at(build_cli(), noun, "terminal"), "computer_id") is None


@pytest.mark.parametrize("path", BROWSER_SESSION_COMPLETER_PATHS, ids=lambda path: "-".join(path))
def test_browser_session_ids_keep_their_completer(path: tuple[str, ...]) -> None:
    """Browser commands own this completer, so removing the computer uses keeps it wired."""
    command = _command_at(build_cli(), "browser", *path)
    assert _shell_completer(command, "session_id") is complete_browser_session_names
