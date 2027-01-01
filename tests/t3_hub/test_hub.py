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


async def test_a_new_chat_is_not_stopped_before_it_shows_in_the_list(
    hub: Callable[..., RunningHub], repo: Path
) -> None:
    async with hub() as running, running.app() as app:
        await add_project(app, repo)
        running.computers.list_delay = 0.3
        await app.launch(PROJECT, "chat")
        await until(lambda: "chat" in app.threads)
        assert running.computers.log == ["create cmp_1"]


async def test_a_message_that_arrives_as_a_computer_stops_keeps_it_running(
    hub: Callable[..., RunningHub], repo: Path
) -> None:
    async with hub(idle_seconds=0.3) as running, running.app() as app:
        await add_project(app, repo)
        running.computers.new_chats_keep_working = True
        await app.launch(PROJECT, "chat")
        t3 = running.computers.t3["cmp_1"]
        t3.may_read.clear()
        t3.update("chat", activeRunId=None)
        # The hub reads the chat, and then it would stop the computer.
        await until(lambda: t3.reading)
        await app.dispatch("message.dispatch", "chat", text="one more thing")
        t3.may_read.set()
        await asyncio.sleep(0.5)
        assert running.computers.log == ["create cmp_1"]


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


async def test_messages_sent_while_a_computer_wakes_arrive_in_order(
    hub: Callable[..., RunningHub], repo: Path
) -> None:
    async with hub(idle_seconds=0.5, accept_seconds=0) as running, running.app() as app:
        await add_project(app, repo)
        await app.launch(PROJECT, "chat")
        await until(lambda: "sleep cmp_1" in running.computers.log)
        texts, t3 = app.open_chat("chat"), running.computers.t3["cmp_1"]
        t3.may_list.clear()
        await app.dispatch("message.dispatch", "chat", text="one")
        await until(lambda: t3.commands)
        # The hub already sent what was queued, but still waits for the chat list.
        await app.dispatch("message.dispatch", "chat", text="two")
        t3.may_list.set()
        await until(lambda: "two" in texts())
        assert texts() == ["hello", "one", "two"]


async def test_an_accepted_message_survives_a_crash_of_the_hub(
    hub: Callable[..., RunningHub], repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with hub(idle_seconds=0.3, accept_seconds=0) as running:
        async with running.app() as app:
            await add_project(app, repo)
            await app.launch(PROJECT, "chat")
            await until(lambda: "sleep cmp_1" in running.computers.log)
            running.computers.may_wake.clear()
            await app.dispatch("message.dispatch", "chat", text="hi")
        monkeypatch.setattr(running.hub, "save", lambda: None)
        await running.web.stop()
        running.computers.may_wake.set()
        await running.start_hub()
        t3 = running.computers.t3["cmp_1"]
        await until(lambda: t3.commands)
        assert [command["text"] for command in t3.commands] == ["hi"]


async def test_a_message_that_failed_is_reported_and_not_sent_later(
    hub: Callable[..., RunningHub], repo: Path
) -> None:
    async with hub(idle_seconds=0.3) as running, running.app() as app:
        await add_project(app, repo)
        await app.launch(PROJECT, "chat")
        texts = app.open_chat("chat")
        await until(lambda: "sleep cmp_1" in running.computers.log)
        running.computers.wake_errors.append(CelestoError("no capacity"))
        with pytest.raises(RefusedError, match="no capacity"):
            await app.dispatch("message.dispatch", "chat", text="hi")
        # T3 Code on the computer refuses this one, because it has no text.
        with pytest.raises(RefusedError, match="text"):
            await app.dispatch("message.dispatch", "chat")
        await app.dispatch("message.dispatch", "chat", text="hi again")
        await until(lambda: "hi again" in texts())
        assert texts() == ["hello", "hi again"]


async def test_the_text_of_a_deleted_chat_does_not_stay_on_the_hub(
    hub: Callable[..., RunningHub], repo: Path, tmp_path: Path
) -> None:
    def saved() -> set[str]:
        return {path.stem for path in (tmp_path / "data" / "transcripts").glob("*")}

    async with hub(idle_seconds=0.3) as running, running.app() as app:
        await add_project(app, repo)
        await app.launch(PROJECT, "first")
        await until(lambda: "first" in app.threads)
        folder = {"type": "existing_worktree", "worktreePath": app.threads["first"]["worktreePath"]}
        await app.launch(PROJECT, "second", workspaceStrategy=folder)
        await until(lambda: saved() == {"first", "second"})
        await app.dispatch("thread.delete", "first")
        await until(lambda: saved() == {"second"})
        await until(lambda: running.computers.log[-1] == "sleep cmp_1")
        await app.dispatch("thread.delete", "second")
        await until(lambda: running.computers.deleted)
        assert not saved()


async def test_an_accepted_message_outlives_a_passing_error(
    hub: Callable[..., RunningHub], repo: Path
) -> None:
    async with hub(idle_seconds=0.3, accept_seconds=0) as running, running.app() as app:
        await add_project(app, repo)
        await app.launch(PROJECT, "chat")
        texts = app.open_chat("chat")
        await until(lambda: "sleep cmp_1" in running.computers.log)
        running.computers.t3["cmp_1"].dispatch_errors.append("database is locked")
        await app.dispatch("message.dispatch", "chat", text="hi")
        await until(lambda: "hi" in texts())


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


async def test_a_deleted_chat_stays_deleted_after_a_crash_of_the_hub(
    hub: Callable[..., RunningHub], repo: Path
) -> None:
    async with hub(idle_seconds=0.3) as running:
        async with running.app() as app:
            await add_project(app, repo)
            await app.launch(PROJECT, "chat")
            await until(lambda: "sleep cmp_1" in running.computers.log)
            with pytest.MonkeyPatch.context() as crash:
                crash.setattr(running.computers, "delete", lambda _: asyncio.Event().wait())
                await app.dispatch("thread.delete", "chat")
                crash.setattr(running.hub, "save", lambda: None)
                await running.web.stop()
        await running.start_hub()
        await until(lambda: "cmp_1" in running.computers.deleted)


async def test_deleting_a_chat_does_not_delete_one_that_starts_beside_it(
    hub: Callable[..., RunningHub], repo: Path
) -> None:
    async with hub() as running, running.app() as app:
        await add_project(app, repo)
        await app.launch(PROJECT, "first")
        await until(lambda: "first" in app.threads)
        t3 = running.computers.t3["cmp_1"]
        t3.may_launch.clear()
        folder = {"type": "existing_worktree", "worktreePath": app.threads["first"]["worktreePath"]}
        launch = asyncio.create_task(app.launch(PROJECT, "second", workspaceStrategy=folder))
        await until(lambda: "second" in t3.launching)
        await app.dispatch("thread.delete", "first")
        t3.may_launch.set()
        await launch
        await until(lambda: app.threads.keys() == {"second"})
        assert running.computers.log == ["create cmp_1"]


async def test_a_chat_can_start_while_the_deletion_of_the_last_one_waits(
    hub: Callable[..., RunningHub], repo: Path
) -> None:
    async with hub(idle_seconds=0.3) as running, running.app() as app:
        await add_project(app, repo)
        running.computers.new_chats_keep_working = True
        await app.launch(PROJECT, "first")
        await until(lambda: "first" in app.threads)
        folder = {"type": "existing_worktree", "worktreePath": app.threads["first"]["worktreePath"]}
        t3 = running.computers.t3["cmp_1"]
        t3.may_read.clear()
        t3.may_launch.clear()
        t3.update("first", activeRunId=None)
        # The hub is about to stop the computer, so the deletion has to wait for that.
        await until(lambda: t3.reading)
        await app.dispatch("thread.delete", "first")
        launch = asyncio.create_task(app.launch(PROJECT, "second", workspaceStrategy=folder))
        await until(lambda: "second" in t3.launching)
        t3.may_read.set()
        await asyncio.sleep(0.3)
        t3.may_launch.set()
        await launch
        await until(lambda: app.threads.keys() == {"second"})
        assert running.computers.log == ["create cmp_1"]


async def test_a_chat_can_start_beside_one_that_was_archived_long_ago(
    hub: Callable[..., RunningHub], repo: Path
) -> None:
    async with hub(archive_seconds=0.3) as running, running.app() as app:
        await add_project(app, repo)
        await app.launch(PROJECT, "first")
        await until(lambda: "first" in app.threads)
        folder = {"type": "existing_worktree", "worktreePath": app.threads["first"]["worktreePath"]}
        t3 = running.computers.t3["cmp_1"]
        t3.may_launch.clear()
        launch = asyncio.create_task(app.launch(PROJECT, "second", workspaceStrategy=folder))
        await until(lambda: "second" in t3.launching)
        await app.dispatch("thread.archive", "first")
        await asyncio.sleep(0.8)
        t3.may_launch.set()
        await launch
        await until(lambda: app.threads.keys() == {"second"})
        assert running.computers.log == ["create cmp_1"]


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


@pytest.mark.parametrize("hub_restarts", [False, True])
async def test_a_computer_that_does_not_finish_starting_is_deleted(
    hub: Callable[..., RunningHub], repo: Path, hub_restarts: bool
) -> None:
    async with hub() as running:
        async with running.app() as app:
            await add_project(app, repo)
            running.computers.may_create.clear()
            launch = asyncio.create_task(app.launch(PROJECT, "chat"))
            await until(lambda: running.computers.log)
            if hub_restarts:
                await running.web.stop()
                launch.cancel()
                await running.start_hub()
            else:
                running.computers.create_errors.append(CelestoError("no capacity"))
                running.computers.delete_errors.append(CelestoError("try later"))
                running.computers.may_create.set()
                with pytest.raises(RefusedError, match="no capacity"):
                    await launch
        await until(lambda: "cmp_1" in running.computers.deleted)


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


async def test_chats_started_together_stay_within_the_limit(
    hub: Callable[..., RunningHub], repo: Path
) -> None:
    async with hub(max_running=1) as running, running.app() as app:
        await add_project(app, repo)
        await app.launch(PROJECT, "idle")
        running.computers.new_chats_keep_working = True
        # The hub reads a chat's text before it stops the computer.
        running.computers.t3["cmp_1"].may_read.clear()
        launches = [asyncio.create_task(app.launch(PROJECT, name)) for name in ("a", "b")]
        # Give both time to choose the idle chat's computer as the one to stop.
        await asyncio.sleep(0.5)
        running.computers.t3["cmp_1"].may_read.set()
        results = await asyncio.gather(*launches, return_exceptions=True)
        assert [type(result) for result in results].count(RefusedError) == 1
        assert running.computers.log == ["create cmp_1", "sleep cmp_1", "create cmp_2"]


async def test_a_full_hub_does_not_stop_a_chat_that_just_got_a_message(
    hub: Callable[..., RunningHub], repo: Path
) -> None:
    async with hub(max_running=1, settle_seconds=60) as running, running.app() as app:
        await add_project(app, repo)
        await app.launch(PROJECT, "chat")
        # T3 Code did not report yet that this chat is working.
        with pytest.raises(RefusedError, match="limit"):
            await app.launch(PROJECT, "other")
        assert running.computers.log == ["create cmp_1"]


async def test_a_full_hub_does_not_stop_a_chat_that_starts_working_meanwhile(
    hub: Callable[..., RunningHub], repo: Path
) -> None:
    async with hub(max_running=2) as running, running.app() as app:
        await add_project(app, repo)
        running.computers.new_chats_keep_working = True
        for name in ("a", "b"):
            await app.launch(PROJECT, name)
        first, second = running.computers.t3["cmp_1"], running.computers.t3["cmp_2"]
        # One after the other, so that the first chat is the one idle for longest.
        first.update("a", activeRunId=None)
        await until(lambda: not app.threads["a"]["activeRunId"])
        second.update("b", activeRunId=None)
        await until(lambda: not app.threads["b"]["activeRunId"])
        first.may_read.clear()
        launch = asyncio.create_task(app.launch(PROJECT, "c"))
        await until(lambda: first.reading)
        await app.dispatch("message.dispatch", "b", text="hi")
        await until(lambda: app.threads["b"]["activeRunId"])
        # The hub cannot save the first chat, so it does not stop that computer.
        del first.events["a"]
        first.may_read.set()
        with pytest.raises(RefusedError, match="limit"):
            await launch
        assert running.computers.log == ["create cmp_1", "create cmp_2"]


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


@pytest.mark.parametrize("hub_restarts", [False, True])
async def test_a_computer_without_t3_code_is_not_left_running(
    hub: Callable[..., RunningHub], repo: Path, hub_restarts: bool
) -> None:
    async with hub(idle_seconds=0.2, lost_seconds=0.3) as running:
        async with running.app() as app:
            await add_project(app, repo)
            await app.launch(PROJECT, "chat")
        if hub_restarts:
            await running.web.stop()
        await running.computers.break_down("cmp_1")
        if hub_restarts:
            await running.start_hub()
        await until(lambda: "sleep cmp_1" in running.computers.log)
        async with running.app() as app:
            await app.dispatch("message.dispatch", "chat", text="hi")
            texts = app.open_chat("chat")
            await until(lambda: texts() == ["hello", "hi"])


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
        limited = await http.get(chat, headers={"authorization": "Bearer limited"})
        assert (limited.status_code, "hello" in limited.text) == (403, False)
        threads = (await http.get(chats, headers=paired)).json()["threads"]
        assert [row["id"] for row in threads] == ["chat"]
        # The key that opens a chat's own computer must stay on the hub.
        assert running.computers.t3["cmp_1"].token not in str(threads)


async def test_a_browser_that_signs_in_does_not_sign_in_anyone_else(
    hub: Callable[..., RunningHub],
) -> None:
    async with hub() as running, httpx.AsyncClient() as browser, httpx.AsyncClient() as stranger:
        session = f"{running.web.url}/api/auth/session"
        sign_in = f"{running.web.url}/api/auth/browser-session"
        await browser.post(sign_in, json={"credential": running.home.token})
        assert (await browser.get(session)).json()["authenticated"] is True
        assert (await stranger.get(session)).json()["authenticated"] is False
        chats = f"{running.web.url}/api/orchestration/shell"
        assert (await stranger.get(chats)).status_code == 401


@pytest.mark.parametrize(
    "path",
    [
        "/mcp",
        "/MCP/",
        "//mcp",
        "/%6dcp",
        "/api/%2e%2e/mcp",
        "/api/%252e%252e/mcp",
        "/api%5c..%5cmcp",
        "/oauth/mcp/callback",
        "/api/peer-link/offer",
    ],
)
async def test_no_spelling_of_a_closed_path_reaches_t3_code(
    hub: Callable[..., RunningHub], path: str
) -> None:
    async with hub() as running, httpx.AsyncClient() as http:
        assert (await http.get(f"{running.web.url}/settings")).json() == {"servedBy": "home"}
        closed = await http.get(f"{running.web.url}{path}")
        assert (closed.status_code, running.home.requested) == (404, ["/settings"])
