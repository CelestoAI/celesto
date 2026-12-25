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

"""A T3 Code app connected to a real hub, with stand-in T3 Code servers and computers."""

from __future__ import annotations

import asyncio
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from celesto.exceptions import CelestoError
from tests.t3_hub.fakes import FakeApp, RefusedError, RunningHub, until

pytestmark = pytest.mark.asyncio
PROJECT = "project-1"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    folder = tmp_path / "demo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(folder)], check=True)
    subprocess.run(
        ["git", "-C", str(folder), "remote", "add", "origin", "git@github.com:acme/demo.git"],
        check=True,
    )
    return folder


@pytest.fixture
def hub(tmp_path: Path) -> Callable[..., RunningHub]:
    return lambda **settings: RunningHub(tmp_path / "data", **settings)


async def add_project(app: FakeApp, repo: Path) -> None:
    project = {"projectId": PROJECT, "title": "demo", "workspaceRoot": str(repo)}
    await app.call("projects.mutate", {"type": "project.create", **project})
    await until(lambda: PROJECT in app.projects)


async def test_only_calls_about_a_chat_leave_the_hub(
    hub: Callable[..., RunningHub], repo: Path
) -> None:
    async with hub() as running, running.app() as app:
        await add_project(app, repo)
        await app.launch(PROJECT, "chat")

        assert (await app.call("server.getConfig"))["servedBy"] == "home"
        folder = app.threads["chat"]["worktreePath"]
        for payload in ({"threadId": "chat"}, {"cwd": folder}, {"input": {"cwd": f"{folder}/src"}}):
            assert (await app.call("projects.listEntries", payload))["servedBy"] == "cmp_1"
        # The hub has no chats of its own, so an unknown one must not reach its T3 Code.
        with pytest.raises(RefusedError, match="no longer on the hub"):
            await app.dispatch("message.dispatch", "unknown", text="hi")
        assert running.home.commands == []


async def test_each_chat_gets_one_computer_with_a_fresh_copy(
    hub: Callable[..., RunningHub], repo: Path
) -> None:
    async with hub() as running, running.app() as app:
        await add_project(app, repo)
        # An app asks again when it reconnects during the setup.
        first, again = await asyncio.gather(app.launch(PROJECT, "one"), app.launch(PROJECT, "one"))
        assert first == again
        await app.launch(PROJECT, "two")

        await until(lambda: app.threads.keys() == {"one", "two"})
        assert running.computers.log == ["create cmp_1", "create cmp_2"]
        checkout = running.computers.checkouts["cmp_1"]
        assert (checkout.remote, checkout.branch) == ("https://github.com/acme/demo.git", "main")
        assert app.threads["one"]["worktreePath"] != app.threads["two"]["worktreePath"]
        assert app.list_numbers == sorted(set(app.list_numbers))


async def test_a_chat_without_a_project_gets_an_empty_computer(
    hub: Callable[..., RunningHub], tmp_path: Path
) -> None:
    async with hub() as running, running.app() as app:
        project_id = (await app.call("projects.ensureScratch"))["projectId"]
        await until(lambda: project_id in app.projects)
        await app.launch(project_id, "chat")
        assert running.computers.checkouts["cmp_1"].remote == ""
        # T3 Code only gives such a chat its own folder in a project at this path.
        folder = running.computers.t3["cmp_1"].projects[project_id]["workspaceRoot"]
        assert folder == "/cmp_1/scratch"

        await add_project(app, tmp_path)
        with pytest.raises(RefusedError, match="has no Git remote"):
            await app.launch(PROJECT, "other")


async def test_a_long_reply_is_not_cut_off(hub: Callable[..., RunningHub], repo: Path) -> None:
    async with hub() as running, running.app() as app:
        await add_project(app, repo)
        await app.launch(PROJECT, "chat")
        texts = app.open_chat("chat")
        await until(texts)
        words = [f"word {number}" for number in range(100)]
        for word in words:
            running.computers.t3["cmp_1"].say("chat", word)
        await until(lambda: len(texts()) > 100)
        assert texts() == ["hello", *words]


async def test_an_idle_chat_sleeps_stays_readable_and_wakes_on_a_message(
    hub: Callable[..., RunningHub], repo: Path
) -> None:
    async with hub(idle_seconds=0.3) as running, running.app() as app:
        await add_project(app, repo)
        await app.launch(PROJECT, "chat")
        opened_before = app.open_chat("chat")
        await until(lambda: "sleep cmp_1" in running.computers.log)
        opened_asleep = app.open_chat("chat")
        await until(opened_asleep)
        await app.dispatch("thread.metadata.update", "chat", title="Renamed")
        await until(lambda: app.threads["chat"]["title"] == "Renamed")
        with pytest.raises(RefusedError, match="asleep"):
            await app.call("projects.listEntries", {"threadId": "chat"})
        # Reading and organizing a chat must not start a computer that costs money.
        assert "wake cmp_1" not in running.computers.log

        await app.dispatch("message.dispatch", "chat", text="again")

        await until(lambda: "again" in opened_before() and "again" in opened_asleep())
        assert opened_before() == opened_asleep() == ["hello", "again"]
        assert running.computers.t3["cmp_1"].threads["chat"]["title"] == "Renamed"
        assert running.computers.log.count("wake cmp_1") == 1


async def test_a_working_chat_is_not_stopped(hub: Callable[..., RunningHub], repo: Path) -> None:
    async with hub(idle_seconds=0.1) as running, running.app() as app:
        await add_project(app, repo)
        running.computers.new_chats_keep_working = True
        await app.launch(PROJECT, "chat")
        await asyncio.sleep(0.5)
        assert running.computers.log == ["create cmp_1"]
        running.computers.t3["cmp_1"].update("chat", activeRunId=None)
        await until(lambda: "sleep cmp_1" in running.computers.log)


async def test_a_message_survives_a_wake_slower_than_the_app_waits(
    hub: Callable[..., RunningHub], repo: Path
) -> None:
    async with hub(idle_seconds=0.3, accept_seconds=0.2) as running, running.app() as app:
        await add_project(app, repo)
        await app.launch(PROJECT, "chat")
        await until(lambda: "sleep cmp_1" in running.computers.log)
        running.computers.may_wake.clear()
        texts = app.open_chat("chat")
        command = {"type": "message.dispatch", "commandId": "one", "threadId": "chat", "text": "hi"}

        # The app sends it twice, because it lost its connection in between.
        await app.call("orchestration.dispatchCommand", command)
        await app.call("orchestration.dispatchCommand", command)
        assert texts() == ["hello"]
        running.computers.may_wake.set()

        await until(lambda: "hi" in texts())
        assert texts() == ["hello", "hi"]


async def test_an_accepted_message_is_sent_after_a_failed_wake(
    hub: Callable[..., RunningHub], repo: Path
) -> None:
    async with hub(idle_seconds=0.3, accept_seconds=0) as running, running.app() as app:
        await add_project(app, repo)
        await app.launch(PROJECT, "chat")
        await until(lambda: "sleep cmp_1" in running.computers.log)
        running.computers.wake_errors.append(CelestoError("no capacity"))
        await app.dispatch("message.dispatch", "chat", text="hi")
        texts = app.open_chat("chat")
        await until(lambda: "hi" in texts())
        assert texts() == ["hello", "hi"]


async def test_deleting_the_last_chat_deletes_its_computer(
    hub: Callable[..., RunningHub], repo: Path
) -> None:
    async with hub() as running, running.app() as app:
        await add_project(app, repo)
        await app.launch(PROJECT, "first")
        await until(lambda: "first" in app.threads)
        folder = {"type": "existing_worktree", "worktreePath": app.threads["first"]["worktreePath"]}
        await app.launch(PROJECT, "second", workspaceStrategy=folder)
        assert running.computers.log == ["create cmp_1"]

        await app.dispatch("thread.delete", "first")
        await until(lambda: app.threads.keys() == {"second"})
        assert not running.computers.deleted

        # A failed deletion would leave a computer that nobody sees but someone pays for.
        running.computers.delete_errors.append(CelestoError("try later"))
        await app.dispatch("thread.delete", "second")
        await until(lambda: "cmp_1" in running.computers.deleted)
        await until(lambda: not app.threads)


async def test_an_archived_chat_keeps_its_computer_for_a_while(
    hub: Callable[..., RunningHub], repo: Path
) -> None:
    async with hub(archive_seconds=0.5) as running, running.app() as app:
        await add_project(app, repo)
        await app.launch(PROJECT, "chat")
        await app.dispatch("thread.archive", "chat")
        await until(lambda: not app.threads)
        archived = await app.call("orchestration.getArchivedShellSnapshot")
        assert [row["id"] for row in archived["threads"]] == ["chat"]
        await until(lambda: running.computers.deleted)
        assert running.computers.log == ["create cmp_1", "sleep cmp_1", "delete cmp_1"]


async def test_cancelling_a_setup_leaves_no_computer_behind(
    hub: Callable[..., RunningHub], repo: Path
) -> None:
    async with hub() as running, running.app() as app:
        await add_project(app, repo)
        running.computers.may_create.clear()
        progress = app.watch("subscribeWorktreeSetup", {"threadId": "chat"})
        launch = asyncio.create_task(app.launch(PROJECT, "chat"))
        await until(lambda: running.computers.log)
        assert await app.call("worktreeSetup.cancel", {"threadId": "chat"}) == {"cancelled": True}
        with pytest.raises(RefusedError, match="cancelled"):
            await launch
        running.computers.may_create.set()
        await until(lambda: "cmp_1" in running.computers.deleted)
        assert progress[-1]["phase"] == "cancelled"


async def test_a_full_hub_stops_an_idle_chat_but_never_a_working_one(
    hub: Callable[..., RunningHub], repo: Path
) -> None:
    async with hub(max_running=1) as running, running.app() as app:
        await add_project(app, repo)
        await app.launch(PROJECT, "idle")
        await app.launch(PROJECT, "busy")
        assert running.computers.log == ["create cmp_1", "sleep cmp_1", "create cmp_2"]
        running.computers.t3["cmp_2"].update("busy", activeRunId="run")
        await until(lambda: app.threads["busy"]["activeRunId"])
        with pytest.raises(RefusedError, match="limit"):
            await app.launch(PROJECT, "third")
        assert running.computers.t3["cmp_2"].web.running


async def test_a_restarted_hub_keeps_its_chats(hub: Callable[..., RunningHub], repo: Path) -> None:
    async with hub() as running:
        async with running.app() as app:
            await add_project(app, repo)
            await app.launch(PROJECT, "chat")
        await running.web.stop()
        # Someone stops and starts the computer while the hub is down.
        await running.computers.t3["cmp_1"].web.stop()
        await running.computers.t3["cmp_1"].web.start()
        await running.start_hub()
        async with running.app() as app:
            await until(lambda: "chat" in app.threads)
            await app.dispatch("message.dispatch", "chat", text="still here")
            texts = app.open_chat("chat")
            await until(lambda: texts() == ["hello", "still here"])
        assert running.computers.log == ["create cmp_1"]


async def test_a_computer_without_t3_code_is_not_left_running(
    hub: Callable[..., RunningHub], repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with hub(idle_seconds=0.2, lost_seconds=0.3) as running, running.app() as app:
        await add_project(app, repo)
        await app.launch(PROJECT, "chat")

        async def running_without_t3(_: str) -> Any:
            return "running"

        async def broken_wake(_: str) -> None:
            raise CelestoError("T3 Code did not start.")

        monkeypatch.setattr(running.computers, "status", running_without_t3)
        monkeypatch.setattr(running.computers, "wake", broken_wake)
        await running.computers.t3["cmp_1"].web.stop()
        await until(lambda: "sleep cmp_1" in running.computers.log)
        assert "chat" in app.threads


async def test_a_device_with_limited_access_cannot_use_chats(
    hub: Callable[..., RunningHub], repo: Path
) -> None:
    async with hub() as running, running.app() as app, running.app("limited") as limited:
        await add_project(app, repo)
        await app.launch(PROJECT, "chat")
        with pytest.raises(RefusedError, match="limited access"):
            await limited.call("projects.listEntries", {"threadId": "chat"})
        with pytest.raises(RefusedError, match="limited access"):
            await limited.launch(PROJECT, "other")
        assert not limited.threads


async def test_only_an_app_that_reads_compressed_answers_gets_them(
    hub: Callable[..., RunningHub],
) -> None:
    async with hub() as running, httpx.AsyncClient() as http:
        url = f"{running.web.url}/api/auth/session"
        assert (await http.get(url)).headers["content-encoding"] == "gzip"
        del http.headers["accept-encoding"]
        plain = await http.get(url)
        assert "content-encoding" not in plain.headers
        assert plain.json()["authenticated"] is False


async def test_http_requests_need_a_paired_app(hub: Callable[..., RunningHub], repo: Path) -> None:
    async with hub() as running, running.app() as app, httpx.AsyncClient() as http:
        await add_project(app, repo)
        await app.launch(PROJECT, "chat")
        chat = f"{running.web.url}/api/orchestration/threads/chat/bounded"
        chats = f"{running.web.url}/api/orchestration/shell"
        for url in (chat, chats):
            assert (await http.get(url)).status_code == 401
        paired = {"authorization": f"Bearer {running.home.token}"}
        assert (await http.get(chat, headers=paired)).json()["thread"]["texts"] == ["hello"]
        threads = (await http.get(chats, headers=paired)).json()["threads"]
        assert [row["id"] for row in threads] == ["chat"]
        # The key that opens a chat's own computer must stay on the hub.
        assert running.computers.t3["cmp_1"].token not in str(threads)
