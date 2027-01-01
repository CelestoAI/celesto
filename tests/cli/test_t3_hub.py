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

"""`celesto t3 hub` against a stand-in cloud computer."""

from __future__ import annotations

import base64
import json
import shlex
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from celesto.cli import t3_hub
from celesto.cli.main import main
from celesto.exceptions import CelestoError
from celesto.types import CommandResult

URL = "https://p-demo.celesto.dev"
PAIR_URL = f"{URL}/pair#token=secret-token"
PAIRED = json.dumps({"pairUrl": PAIR_URL, "expiresAt": "2026-12-25T09:06:53.155Z"})


def _result(stdout: str = "", stderr: str = "", exit_code: int = 0) -> CommandResult:
    return CommandResult(stdout=stdout, stderr=stderr, exit_code=exit_code)


@pytest.fixture
def cloud(monkeypatch: pytest.MonkeyPatch) -> Mock:
    monkeypatch.setattr("celesto.cli.commands.app._before_command", lambda **kwargs: None)
    monkeypatch.setattr("celesto.cli.t3_hub.time.sleep", lambda seconds: None)
    monkeypatch.setattr(
        t3_hub, "_resolve_cloud_connection", lambda: ("cel-key", "https://api.celesto.ai")
    )
    handle = Mock(id="cmp_hub")
    handle.publish_port.return_value = Mock(url=URL)
    handle.run.side_effect = [_result(), _result(PAIRED)]
    factory = Mock(return_value=handle)
    factory.get.return_value = handle
    monkeypatch.setattr(t3_hub, "CloudComputer", factory)
    return factory


def _sent_files(cloud: Mock) -> list[str]:
    """The files that the setup command carries to the hub's computer."""
    files = []
    for argument in shlex.split(cloud.return_value.run.call_args_list[0].args[0]):
        try:
            files.append(base64.b64decode(argument, validate=True).decode())
        except ValueError:
            continue
    return files


def test_new_hub_prints_a_pairing_link(
    cloud: Mock, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "it's secret")
    arguments = ["t3", "hub", "--env", "ANTHROPIC_API_KEY", "--idle-minutes", "5"]
    assert main(arguments) == 0

    cloud.assert_called_once_with(
        template_id="coding-agent", lifetime="persistent", size_id="micro"
    )
    cloud.return_value.publish_port.assert_called_once_with(8080)
    cloud.return_value.close.assert_called_once()
    sent = {"env": {"ANTHROPIC_API_KEY": "it's secret"}, "hub": {"idle_minutes": 5}}
    assert json.dumps(sent) in _sent_files(cloud)
    captured = capsys.readouterr()
    assert PAIR_URL in captured.out
    assert "celesto t3 hub cmp_hub" in captured.out
    assert "celesto computer delete cmp_hub --cloud" in captured.out
    assert "it's secret" not in captured.out + captured.err
    assert "cel-key" not in captured.out + captured.err


def test_existing_hub_waits_out_a_stop_then_wakes(
    cloud: Mock, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    statuses = iter(["stopping", "stopped"])
    monkeypatch.setattr(t3_hub, "get_cloud_computer", lambda _: {"status": next(statuses)})

    assert main(["t3", "hub", "cmp_hub", "--json"]) == 0

    cloud.assert_not_called()
    cloud.return_value.resume.assert_called_once()
    assert json.loads(capsys.readouterr().out)["data"] == {
        "computer_id": "cmp_hub",
        "url": URL,
        "pairing_url": PAIR_URL,
        "expires_at": "2026-12-25T09:06:53.155Z",
    }


def test_updating_a_hub_only_changes_what_was_asked(
    cloud: Mock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands = tmp_path / ".local" / "bin"
    commands.mkdir(parents=True)
    stubs = {
        "celesto": "exit 0",
        "claude": "exit 0",
        "curl": 'case "$*" in *well-known*) test -e "$HOME/serving" ;; esac',
        "setsid": 'case "$*" in *run-hub*) ;; *) exec "$@" ;; esac',
        "t3": f"""case "$1$2" in
  serve*) touch "$HOME/serving" ;;
  authsession) echo hub-token ;;
  authpairing) echo '{PAIRED}' ;;
esac""",
        "uv": "exit 0",
    }
    for name, body in stubs.items():
        (commands / name).write_text(f"#!/bin/sh\n{body}\n")
        (commands / name).chmod(0o755)

    def run(command: str, *, timeout: int) -> CommandResult:
        done = subprocess.run(
            command.removeprefix("sudo -Hu ohm "),
            shell=True,
            env={"HOME": str(tmp_path), "PATH": f"{commands}:/usr/bin:/bin"},
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return _result(done.stdout, done.stderr, done.returncode)

    cloud.return_value.run.side_effect = run
    monkeypatch.setattr(t3_hub, "get_cloud_computer", lambda _: {"status": "running"})
    monkeypatch.setenv("FIRST", "it's one")
    monkeypatch.setenv("SECOND", "two")

    assert main(["t3", "hub", "--env", "FIRST", "--idle-minutes", "5", "--max-running", "3"]) == 0
    assert main(["t3", "hub", "cmp_hub", "--env", "SECOND", "--max-running", "4"]) == 0

    folder = tmp_path / ".celesto-t3"
    settings = json.loads((folder / "hub.json").read_text())
    assert settings == {"idle_minutes": 5, "max_running": 4}
    show = f'. "{folder}/env"; echo "$FIRST $SECOND"'
    shown = subprocess.run(["sh", "-c", show], capture_output=True, text=True).stdout
    assert shown == "it's one two\n"
    # These files hold keys.
    assert not [file.name for file in folder.iterdir() if file.stat().st_mode & 0o077]


@pytest.mark.parametrize("name", ["NOT_SET_ANYWHERE", "NAME=value"])
def test_a_wrong_variable_is_reported_before_anything_is_created(
    cloud: Mock, name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("NOT_SET_ANYWHERE", raising=False)
    assert main(["t3", "hub", "--env", name]) == 2
    cloud.assert_not_called()


@pytest.mark.parametrize(
    "outcomes",
    [
        [_result(stderr="download failed", exit_code=1)],
        [CelestoError("connection lost")],
        [_result(), _result(f"unexpected {PAIR_URL}")],
        [_result(), _result(PAIRED, exit_code=1)],
    ],
)
def test_failure_keeps_the_computer_and_says_how_to_recover(
    cloud: Mock, outcomes: list[object], capsys: pytest.CaptureFixture[str]
) -> None:
    cloud.return_value.run.side_effect = outcomes

    assert main(["t3", "hub", "--json"]) == 1

    cloud.return_value.delete.assert_not_called()
    cloud.return_value.close.assert_called_once()
    output = capsys.readouterr().out
    assert "secret-token" not in output
    error = json.loads(output)["error"]
    assert error["details"] == {"computer_id": "cmp_hub"}
    assert "celesto t3 hub cmp_hub" in error["recovery"]
    assert "celesto computer delete cmp_hub --cloud" in error["recovery"]
