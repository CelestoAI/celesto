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

"""The scripts that prepare a chat's computer, run in a home folder with stub installers."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from celesto.exceptions import CelestoError
from celesto.t3_hub import computers
from celesto.t3_hub.computers import CelestoComputers, Checkout
from celesto.types import CommandResult

URL = "https://p-chat.celesto.dev"
_GIT = ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com"]
# T3 Code answers once `t3 serve` has run.
_STUBS = {
    "curl": 'case "$*" in *well-known*) test -e "$HOME/serving" ;; esac',
    "setsid": 'exec "$@"',
    "t3": """case "$1" in
  serve) touch "$HOME/serving"; echo "$SECRET $@" >>"$HOME/served" ;;
  auth) echo chat-token ;;
esac""",
    "timeout": 'shift; exec "$@"',
}


@pytest.fixture
def computer() -> Mock:
    return Mock()


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, computer: Mock) -> Path:
    folder = tmp_path / "home"
    commands = folder / ".local" / "bin"
    commands.mkdir(parents=True)
    for name, body in _STUBS.items():
        (commands / name).write_text(f"#!/bin/sh\n{body}\n")
        (commands / name).chmod(0o755)

    def run(command: str, *, timeout: int) -> CommandResult:
        done = subprocess.run(
            command.removeprefix("sudo -Hu ohm "),
            shell=True,
            env={"HOME": str(folder), "PATH": f"{commands}:/usr/bin:/bin"},
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return CommandResult(stdout=done.stdout, stderr=done.stderr, exit_code=done.returncode)

    computer.run.side_effect = run
    computer.publish_port.return_value = Mock(url=f"{URL}/")
    monkeypatch.setattr(computers, "CloudComputer", Mock(get=Mock(return_value=computer)))
    monkeypatch.setattr(computers, "get_cloud_computer", lambda _: {"status": "running"})
    return folder


@pytest.fixture
def remote(tmp_path: Path) -> str:
    folder = tmp_path / "remote"
    subprocess.run(["git", "init", "-q", "-b", "main", str(folder)], check=True)
    commit = [*_GIT, "-C", str(folder), "commit", "-q", "--allow-empty", "-m"]
    subprocess.run([*commit, "first"], check=True)
    subprocess.run(["git", "-C", str(folder), "checkout", "-q", "-b", "feature"], check=True)
    subprocess.run([*commit, "second"], check=True)
    subprocess.run(["git", "-C", str(folder), "checkout", "-q", "main"], check=True)
    return str(folder)


@pytest.fixture
def cloud() -> CelestoComputers:
    return CelestoComputers(
        version="1.2.3", env_file="SECRET='a b'\n", size_id=None, template_id="coding-agent"
    )


def _branch(folder: str) -> str:
    command = ["git", "-C", folder, "branch", "--show-current"]
    return subprocess.run(command, check=True, capture_output=True, text=True).stdout.strip()


@pytest.mark.asyncio
@pytest.mark.parametrize(("branch", "expected"), [("feature", "feature"), ("", "main")])
async def test_boot_checks_out_the_branch_and_starts_t3_code(
    home: Path, remote: str, cloud: CelestoComputers, branch: str, expected: str
) -> None:
    main, worktree = str(home / "chats/1/main/demo"), str(home / "chats/1/demo")
    stages: list[str] = []

    booted = await cloud.boot("cmp_1", Checkout(remote, branch, main, worktree), stages.append)

    assert (booted.url, booted.token, booted.branch) == (URL, "chat-token", expected)
    assert _branch(worktree) == expected
    assert stages == ["fetch", "checkout", "agent", "ready"]
    served = (home / "served").read_text()
    assert served.startswith("a b serve")
    assert "--host 127.0.0.1 --port 3773" in served
    assert (home / ".celesto-t3/env").stat().st_mode & 0o077 == 0

    # Waking must leave a T3 Code that is already running alone.
    await cloud.wake("cmp_1")
    assert (home / "served").read_text() == served


@pytest.mark.asyncio
async def test_a_woken_computer_gets_the_newest_variables(
    home: Path, cloud: CelestoComputers
) -> None:
    await cloud.boot("cmp_1", Checkout("", "", "", ""), lambda _: None)
    (home / "serving").unlink()
    changed = CelestoComputers(
        version="1.2.3", env_file="SECRET=new\n", size_id=None, template_id="coding-agent"
    )
    await changed.wake("cmp_1")
    assert (home / "served").read_text().splitlines()[-1].startswith("new serve")


@pytest.mark.asyncio
async def test_boot_leaves_the_worktree_to_t3_code_when_asked(
    home: Path, remote: str, cloud: CelestoComputers
) -> None:
    main = str(home / "chats/1/main/demo")
    booted = await cloud.boot("cmp_1", Checkout(remote, "feature", main, ""), lambda _: None)
    assert booted.branch == "feature"
    branches = subprocess.run(
        ["git", "-C", main, "rev-parse", "feature"], capture_output=True, text=True
    )
    assert branches.returncode == 0, branches.stderr


@pytest.mark.asyncio
async def test_boot_without_a_project_only_starts_t3_code(
    home: Path, cloud: CelestoComputers
) -> None:
    booted = await cloud.boot("cmp_1", Checkout("", "", "", ""), lambda _: None)
    assert (booted.token, booted.branch) == ("chat-token", "")


@pytest.mark.asyncio
async def test_boot_explains_a_missing_branch_or_repository(
    home: Path, remote: str, cloud: CelestoComputers
) -> None:
    main, worktree = str(home / "main"), str(home / "worktree")
    with pytest.raises(CelestoError, match="Branch local-only is not on"):
        await cloud.boot("cmp_1", Checkout(remote, "local-only", main, worktree), lambda _: None)
    with pytest.raises(CelestoError, match="Could not clone"):
        await cloud.boot(
            "cmp_1", Checkout(f"{remote}-gone", "", f"{main}2", worktree), lambda _: None
        )


@pytest.mark.asyncio
async def test_a_computer_that_runs_no_commands_can_still_be_stopped(
    home: Path, cloud: CelestoComputers, computer: Mock
) -> None:
    computer.run.side_effect = CelestoError("no answer")
    with pytest.raises(CelestoError, match="no answer"):
        await cloud.sleep("cmp_1")
    computer.stop.assert_not_called()
    await cloud.sleep("cmp_1", force=True)
    computer.stop.assert_called_once_with()
    computer.delete.assert_not_called()


@pytest.mark.asyncio
async def test_the_id_of_a_computer_that_fails_to_start_is_not_lost(
    home: Path, cloud: CelestoComputers, computer: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    computer.id = None

    def start() -> None:
        computer.id = "cmp_1"
        # The SDK raises this when it could not delete the computer either.
        raise ExceptionGroup("failed", [CelestoError("no capacity"), CelestoError("try later")])

    computer.start.side_effect = start
    monkeypatch.setattr(computers, "CloudComputer", Mock(return_value=computer))
    created: list[str] = []
    with pytest.raises(CelestoError, match="no capacity"):
        await cloud.create(created.append)
    assert created == ["cmp_1"]
