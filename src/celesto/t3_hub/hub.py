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

"""The hub: which computer each chat lives on, and when it runs."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import tempfile
import time
import uuid
from collections.abc import AsyncGenerator, Callable, Coroutine, Iterator
from contextlib import aclosing, contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http.cookiejar import DefaultCookiePolicy
from pathlib import Path
from typing import Any

import httpx
from websockets.exceptions import WebSocketException

from celesto.exceptions import CelestoError
from celesto.t3_hub.chat_list import ACTIVE, ARCHIVE, ChatList
from celesto.t3_hub.computers import CHATS_DIR, Checkout, Computers
from celesto.t3_hub.rpc import Json, LinkLostError, T3Error, T3Link, can_resume

logger = logging.getLogger("celesto.t3_hub")

DISPATCH = "orchestration.dispatchCommand"
LAUNCH = "orchestration.launchThread"
CANCEL_SETUP = "worktreeSetup.cancel"
SUBSCRIBE_THREAD = "orchestration.subscribeThread"
_CONNECTION_ERRORS = (LinkLostError, httpx.HTTPError, WebSocketException, OSError, TimeoutError)

# These organize a chat without running it, so they must not wake its computer.
ORGANIZE = {
    "thread.archive",
    "thread.delete",
    "thread.mark-unread",
    "thread.metadata.update",
    "thread.pin",
    "thread.settle",
    "thread.snooze",
    "thread.unarchive",
    "thread.unpin",
    "thread.unsettle",
    "thread.unsnooze",
    "thread.visit",
}
# Other calls that a person makes on purpose, so they are worth waking a computer for.
_WAKING_CALLS = {
    DISPATCH,
    LAUNCH,
    "git.runStackedAction",
    "projects.writeFile",
    "terminal.open",
    "terminal.write",
    "vcs.createRef",
    "vcs.pull",
    "vcs.switchRef",
}
# States that a computer leaves by itself.
_CHANGING = {"creating", "pending", "restoring", "starting", "stopping"}
_ASLEEP = "This chat's computer is asleep. Send a message to wake it."


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def https_remote(url: str) -> str:
    """Clone over HTTPS: a chat's computer has no SSH key."""
    match = re.fullmatch(r"(?:ssh://)?git@([^:/]+)[:/](.+)", url.strip())
    return f"https://{match[1]}/{match[2]}" if match else url.strip()


def is_working(row: Json) -> bool:
    """Whether a chat is doing something that stopping its computer would cut off."""
    return bool(
        row.get("activeRunId")
        or row.get("activityRunStatus")
        or row.get("pendingBackgroundTasks")
        or row.get("runningSubagentCount")
    )


@dataclass(frozen=True)
class HubConfig:
    home_url: str
    home_token: str
    data_dir: Path
    idle_seconds: float = 600
    # An unanswered question holds a computer longer: stopping it loses the question.
    question_seconds: float = 3600
    archive_seconds: float = 86400
    max_running: int = 5
    tend_seconds: float = 10
    recover_seconds: float = 10
    accept_seconds: float = 40
    retry_seconds: float = 60
    # How long T3 Code on a computer may stay silent before the hub stops the computer.
    lost_seconds: float = 300
    # How long a chat may take to show in the list that it works on a new message.
    settle_seconds: float = 5


@dataclass
class Machine:
    """One chat's computer."""

    id: str
    project_id: str
    root: str
    url: str = ""
    token: str = ""
    state: str = "starting"
    deferred: list[Json] = field(default_factory=list)
    archived_at: float | None = None
    last_used: float = field(default_factory=time.time)
    # Not saved.
    unsaved_since: float | None = None
    # Messages on their way to T3 Code, and when the last one arrived there.
    sending: int = 0
    sent_at: float = 0
    link: T3Link | None = None
    linked: asyncio.Event = field(default_factory=asyncio.Event)
    awake: asyncio.Event = field(default_factory=asyncio.Event)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    follower: asyncio.Task[None] | None = None

    @contextmanager
    def message(self) -> Iterator[None]:
        """Keep the computer running while a message is on its way to it."""
        self.sending += 1
        try:
            yield
        finally:
            self.sending -= 1
            self.last_used = self.sent_at = time.time()

    def saved(self) -> Json:
        return {
            "id": self.id,
            "project_id": self.project_id,
            "root": self.root,
            "url": self.url,
            "token": self.token,
            "deferred": self.deferred,
            "archived_at": self.archived_at,
            "last_used": self.last_used,
        }


class Setup:
    """Progress of one new chat, in the format of T3 Code's worktree setup card."""

    def __init__(self, thread_id: str) -> None:
        self.changed = asyncio.Condition()
        self.done = False
        # True until the chat's own T3 Code takes over.
        self.can_cancel = True
        self.cancelled = False
        self.snapshot: Json = {
            "threadId": thread_id,
            "phase": "running",
            "startedAt": now_iso(),
            "endedAt": None,
            "branch": None,
            "baseRef": None,
            "worktreePath": None,
            "setupScript": None,
            "stages": [
                {
                    "id": stage,
                    "status": "pending",
                    "startedAt": None,
                    "endedAt": None,
                    "percent": None,
                    "detail": None,
                    "tail": [],
                }
                for stage in ("fetch", "checkout", "agent")
            ],
            "error": None,
            "sequence": 0,
            "attemptId": uuid.uuid4().hex,
        }

    async def _publish(self, **changes: Any) -> None:
        async with self.changed:
            sequence = self.snapshot["sequence"] + 1
            self.snapshot = {**self.snapshot, **changes, "sequence": sequence}
            self.changed.notify_all()

    async def stage(self, name: str, detail: str | None = None) -> None:
        """Mark a step as running and every step before it as done."""
        now, stages, reached = now_iso(), [], False
        for stage in self.snapshot["stages"]:
            if stage["id"] == name:
                reached = True
                stage = {
                    **stage,
                    "status": "running",
                    "startedAt": stage["startedAt"] or now,
                    "detail": detail,
                }
            elif not reached and stage["status"] != "done":
                stage = {
                    **stage,
                    "status": "done",
                    "startedAt": stage["startedAt"] or now,
                    "endedAt": now,
                    "detail": None,
                }
            stages.append(stage)
        if stages != self.snapshot["stages"]:
            await self._publish(stages=stages)

    async def hand_over(self) -> None:
        """Let the chat's own T3 Code report the rest, which is making the worktree."""
        self.done = True
        async with self.changed:
            self.changed.notify_all()

    async def finish(self, error: str | None = None) -> None:
        now = now_iso()
        phase = "cancelled" if self.cancelled else "failed" if error else "done"
        ended = "skipped" if self.cancelled else phase
        stages = [
            {**stage, "status": ended, "endedAt": now} if stage["status"] == "running" else stage
            for stage in self.snapshot["stages"]
        ]
        self.done = True
        await self._publish(
            phase=phase, endedAt=now, stages=stages, error=error[:1000] if error else None
        )


def _require_claude(payload: Json) -> None:
    if payload["modelSelection"]["instanceId"] != "claudeAgent":
        raise T3Error("Chats on a Celesto hub only run Claude for now. Pick a Claude model.")


class Hub:
    def __init__(self, config: HubConfig, computers: Computers, http: httpx.AsyncClient) -> None:
        self.config = config
        self.computers = computers
        self.http = http
        # Requests of every app go through this client. A cookie it kept from one
        # browser's sign-in would sign in everyone else, so it must keep none.
        http.cookies.jar.set_policy(DefaultCookiePolicy(allowed_domains=[]))
        self.chats = ChatList(self._forget_transcript)
        self.machines: dict[str, Machine] = {}
        self.home: T3Link | None = None
        self.home_linked = asyncio.Event()
        # Terminals by computer ID; the hub's own T3 Code uses "".
        self.terminals: dict[str, dict[tuple[str, str], Json]] = {}
        self.terminals_changed = asyncio.Condition()
        # Computers that were asked for and have no ID yet.
        self._creating = 0
        self._launches: dict[str, asyncio.Task[Json]] = {}
        # Replies that apps wait for, for messages queued while a computer wakes, by command ID.
        self._replies: dict[str, asyncio.Future[Json]] = {}
        # Messages the hub already accepted, so it must deliver them itself.
        self._accepted: set[str] = set()
        self._couriers: dict[str, asyncio.Task[None]] = {}
        self._setups: dict[str, Setup] = {}
        self._setup_started = asyncio.Condition()
        # A chat made by another chat is used before its row arrives.
        self._expected_owner: dict[str, str] = {}
        # Files are uploaded before a chat exists, so the hub's T3 Code keeps the original.
        self._home_attachments: dict[str, str] = {}
        self._tasks: set[asyncio.Task[Any]] = set()
        self._stopping = False

    # -- saved state ---------------------------------------------------------

    @property
    def _state_path(self) -> Path:
        return self.config.data_dir / "state.json"

    def _transcript_path(self, thread_id: str) -> Path:
        name = re.sub(r"[^\w-]", "_", thread_id)
        return self.config.data_dir / "transcripts" / f"{name}.json"

    def _forget_transcript(self, thread_id: str) -> None:
        self._transcript_path(thread_id).unlink(missing_ok=True)

    @staticmethod
    def _write(path: Path, value: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as handle:
            os.fchmod(handle.fileno(), 0o600)
            json.dump(value, handle)
        os.replace(handle.name, path)

    def save(self) -> None:
        chats = [
            {"owner": self.chats.owner[key], "location": self.chats.location[key], "row": row}
            for key, row in self.chats.rows.items()
        ]
        self._write(
            self._state_path,
            {
                "machines": [machine.saved() for machine in self.machines.values()],
                "chats": chats,
                "attachments": self._home_attachments,
            },
        )

    def _load(self) -> None:
        try:
            state = json.loads(self._state_path.read_text())
        except FileNotFoundError:
            return
        for saved in state["machines"]:
            self.machines[saved["id"]] = Machine(**saved, state="asleep")
        for chat in state["chats"]:
            if chat["owner"] in self.machines:
                self.chats.set_row(chat["owner"], chat["location"], chat["row"])
        self._home_attachments = state["attachments"]

    # -- running -------------------------------------------------------------

    def spawn(self, work: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def start(self) -> None:
        self._load()
        self.spawn(self._follow_home())
        for machine in self.machines.values():
            self.spawn(self._recover(machine))
        self.spawn(self._tend())

    async def stop(self) -> None:
        self._stopping = True
        with suppress(TimeoutError):
            async with asyncio.timeout(3):
                # Without its ID, nothing could ever delete such a computer.
                while self._creating:
                    await asyncio.sleep(0.05)
        self.save()
        tasks = [*self._tasks, *(m.follower for m in self.machines.values() if m.follower)]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _recover(self, machine: Machine) -> None:
        """Find out what a computer is doing after the hub lost track of it."""
        broken_since: float | None = None
        async with machine.lock:
            # Do not give up: an overlooked running computer keeps billing.
            while True:
                status = ""
                try:
                    status = await self.computers.status(machine.id)
                    if status == "running" and machine.token:
                        # It may have started without T3 Code.
                        await self.computers.wake(machine.id)
                    if status not in _CHANGING:
                        break
                except CelestoError as exc:
                    logger.warning("Could not check %s: %s", machine.id, exc)
                    if status == "running":
                        broken_since = broken_since or time.time()
                        if time.time() - broken_since >= self.config.lost_seconds:
                            await self._stop_broken(machine)
                await asyncio.sleep(self.config.recover_seconds)
            if status == "running" and machine.token:
                with suppress(*_CONNECTION_ERRORS, T3Error):
                    await self._send_deferred(machine)
                machine.state = "awake"
                machine.last_used = max(machine.last_used, time.time() - self.config.idle_seconds)
                self._start_following(machine)
                machine.awake.set()
        if status == "deleted" or not machine.token:
            await self._discard(machine)
        elif self._queued_messages(machine):
            self._start_courier(machine)

    async def _stop_broken(self, machine: Machine) -> None:
        """Stop a running computer on which T3 Code does not start."""
        logger.warning("Stopping %s because T3 Code does not start", machine.id)
        with suppress(CelestoError):
            await self.computers.sleep(machine.id, force=True)

    async def _follow_home(self) -> None:
        while not self._stopping:
            link = T3Link(self.http, self.config.home_url, self.config.home_token)
            try:
                await link.open()
                self.home = link
                async with asyncio.TaskGroup() as group:
                    group.create_task(self._follow_terminals("", link))
                    async with aclosing(link.stream("orchestration.subscribeShell", {})) as events:
                        async for items in events:
                            for item in items:
                                self.chats.apply_home(item)
                            self.home_linked.set()
                    raise LinkLostError("The hub's T3 Code ended the connection.")
            except* (*_CONNECTION_ERRORS, T3Error) as group_error:
                logger.warning("Lost the hub's own T3 Code: %s", group_error.exceptions[0])
            finally:
                self.home = None
                await link.close()
            await asyncio.sleep(1)

    async def _follow_terminals(self, owner: str, link: T3Link) -> None:
        try:
            async with aclosing(link.stream("subscribeTerminalMetadata", {})) as events:
                async for items in events:
                    known = self.terminals.setdefault(owner, {})
                    for item in items:
                        if item["type"] == "snapshot":
                            known.clear()
                            known.update(
                                {(t["threadId"], t["terminalId"]): t for t in item["terminals"]}
                            )
                        elif item["type"] == "upsert":
                            terminal = item["terminal"]
                            known[(terminal["threadId"], terminal["terminalId"])] = terminal
                        elif item["type"] == "remove":
                            known.pop((item["threadId"], item["terminalId"]), None)
                    await self._terminals_changed()
        finally:
            if self.terminals.pop(owner, None):
                await self._terminals_changed()

    async def _terminals_changed(self) -> None:
        async with self.terminals_changed:
            self.terminals_changed.notify_all()

    def _start_following(self, machine: Machine) -> None:
        if machine.follower is None or machine.follower.done():
            machine.follower = asyncio.create_task(self._follow(machine))

    async def _follow(self, machine: Machine) -> None:
        """Keep one connection to a running computer and copy its chat list."""
        delay = 0.5
        while True:
            link = T3Link(self.http, machine.url, machine.token)
            try:
                await link.open()
                archived = await self._archived_on(link)
                async with asyncio.TaskGroup() as group:
                    group.create_task(self._follow_terminals(machine.id, link))
                    async with aclosing(link.stream("orchestration.subscribeShell", {})) as events:
                        async for items in events:
                            if any(item["kind"] == "thread.removed" for item in items):
                                archived = await self._archived_on(link)
                            for item in items:
                                self.chats.apply_computer(machine.id, item, archived)
                            await self.chats.notify()
                            if not machine.linked.is_set():
                                machine.link = link
                                machine.linked.set()
                                delay = 0.5
                    raise LinkLostError("The chat's computer ended the connection.")
            except* (*_CONNECTION_ERRORS, T3Error) as group_error:
                logger.info("Connection to %s: %s", machine.id, group_error.exceptions[0])
            finally:
                machine.linked.clear()
                machine.link = None
                await link.close()
            await asyncio.sleep(delay)
            delay = min(delay * 2, 10)
            if delay >= 4 and machine.awake.is_set():
                await self._check_stopped(machine)

    @staticmethod
    async def _archived_on(link: T3Link) -> list[Json]:
        snapshot = await link.call("orchestration.getArchivedShellSnapshot", {})
        return list(snapshot["threads"])

    async def _check_stopped(self, machine: Machine) -> None:
        """Notice a computer that someone stopped or deleted, or start T3 Code again."""
        with suppress(CelestoError):
            status = await self.computers.status(machine.id)
            if status == "running":
                await self.computers.wake(machine.id)
            elif status == "deleted":
                self.spawn(self._discard(machine))
            elif status == "stopped":
                self.spawn(self._mark_asleep(machine))

    async def _mark_asleep(self, machine: Machine) -> None:
        async with machine.lock:
            await self._stop_following(machine)
            machine.state = "asleep"
            self.save()

    async def _stop_following(self, machine: Machine) -> None:
        machine.awake.clear()
        if machine.follower is not None:
            machine.follower.cancel()
            await asyncio.gather(machine.follower, return_exceptions=True)
            machine.follower = None

    async def link_to(self, machine: Machine, *, timeout: float = 90) -> T3Link:
        try:
            async with asyncio.timeout(timeout):
                await machine.linked.wait()
        except TimeoutError:
            raise T3Error("The chat's computer is running, but T3 Code did not answer.") from None
        assert machine.link is not None
        return machine.link

    # -- finding a chat's computer -------------------------------------------

    def machine_for_thread(self, thread_id: str) -> Machine | None:
        owner = self.chats.owner.get(thread_id) or self._expected_owner.get(thread_id)
        return self.machines.get(owner) if owner else None

    def _machine_for_path(self, path: str) -> Machine | None:
        for machine in self.machines.values():
            if path == machine.root or path.startswith(f"{machine.root}/"):
                return machine
        # T3 Code chooses the folder of a worktree it makes itself.
        for thread_id, row in self.chats.rows.items():
            worktree = row.get("worktreePath")
            if worktree and (path == worktree or path.startswith(f"{worktree}/")):
                return self.machine_for_thread(thread_id)
        return None

    def machine_for(self, value: Any, depth: int = 3) -> Machine | None:
        """Find the computer that a call's chat ID or folder belongs to."""
        if not isinstance(value, dict) or depth == 0:
            return None
        for key, item in value.items():
            if not isinstance(item, str):
                continue
            machine = None
            if key == "threadId" or key.endswith("ThreadId"):
                machine = self.machine_for_thread(item)
            elif item.startswith("/") and key not in {"text", "query", "contents"}:
                machine = self._machine_for_path(item)
            if machine is not None:
                return machine
        for item in value.values():
            machine = self.machine_for(item, depth - 1)
            if machine is not None:
                return machine
        return None

    # -- calls to a chat's computer ------------------------------------------

    async def call(self, machine: Machine, tag: str, payload: Json) -> Any:
        if tag == DISPATCH:
            return await self._dispatch(machine, payload)
        if tag in _WAKING_CALLS:
            await self.wake(machine)
            machine.last_used = time.time()
        elif not machine.awake.is_set():
            raise T3Error(_ASLEEP)
        link = await self.link_to(machine)
        # Git and checkpoint work on a small computer can be slow.
        return await link.call(tag, payload, timeout=300)

    async def _dispatch(self, machine: Machine, command: Json) -> Json:
        kind = command["type"]
        if kind in ORGANIZE:
            if not machine.awake.is_set() and self._organize_asleep(machine, command):
                return {"sequence": self.chats.sequence}
            link = await self._waking_link(machine)
            result = await link.call(DISPATCH, command)
            # Apps wait for this number in the merged list, not in the computer's own.
            sequence = await self.chats.caught_up(machine.id, result["sequence"])
            if kind == "thread.delete" and not self.chats.threads_of(machine.id):
                self.spawn(
                    self._discard(machine, only_if=lambda: not self.chats.threads_of(machine.id))
                )
            return {"sequence": sequence}
        for key, value in command.items():
            if key.endswith("ThreadId") and value and self.machine_for_thread(value) is None:
                self._expected_owner[value] = machine.id
        if kind == "message.dispatch" and not machine.awake.is_set():
            return await self._message_asleep(machine, command)
        with machine.message():
            link = await self._waking_link(machine)
            command = await self._move_attachments(link, command)
            return dict(await link.call(DISPATCH, command, timeout=120))

    async def _message_asleep(self, machine: Machine, command: Json) -> Json:
        """Wake a computer for a message. If that is slow, accept the message and deliver it later.

        A resume takes minutes when Celesto first has to move the disk to another
        host, and T3 Code apps give up on a message after 60 seconds.
        """
        key = command["commandId"]
        # An app sends the same message again after it reconnects.
        reply = self._replies.get(key)
        if reply is None:
            reply = asyncio.get_running_loop().create_future()
            self._replies[key] = reply
            reply.add_done_callback(lambda done: self._forget_reply(key, done))
            machine.deferred.append(command)
            self._start_courier(machine)
        done, _ = await asyncio.wait({reply}, timeout=self.config.accept_seconds)
        if done:
            return dict(reply.result())
        self._accepted.add(key)
        # From here the app believes that this message was sent, so it must survive a restart.
        self.save()
        return {"sequence": self.chats.sequence}

    def _forget_reply(self, key: str, reply: asyncio.Future[Json]) -> None:
        self._replies.pop(key, None)
        self._accepted.discard(key)
        if not reply.cancelled():
            # The app may be gone, and then nobody else looks at an error.
            reply.exception()

    @staticmethod
    def _queued_messages(machine: Machine) -> list[Json]:
        return [command for command in machine.deferred if command["type"] == "message.dispatch"]

    def _start_courier(self, machine: Machine) -> None:
        courier = self._couriers.get(machine.id)
        if courier is None or courier.done():
            self._couriers[machine.id] = self.spawn(self._carry_messages(machine))

    async def _carry_messages(self, machine: Machine) -> None:
        """Wake a computer until its queued messages have arrived. Waking sends them."""
        failures = 0
        while self._queued_messages(machine) and machine.id in self.machines:
            try:
                await self.wake(machine)
                async with machine.lock:
                    # Some can be queued after the computer woke, or left by a lost connection.
                    if machine.awake.is_set():
                        await self._send_deferred(machine)
            except (*_CONNECTION_ERRORS, T3Error) as exc:
                logger.warning("Messages for %s wait for its computer: %s", machine.id, exc)
                self._return_messages(machine, exc)
                failures += 1
                if failures == 10:
                    # The next wake or the next start of the hub sends what is left.
                    return
                await asyncio.sleep(self.config.retry_seconds)

    def _return_messages(self, machine: Machine, error: Exception) -> None:
        """Give messages back to apps that still wait, because they show them as not sent."""
        for command in self._queued_messages(machine):
            key = command["commandId"]
            reply = self._replies.get(key)
            if reply is not None and not reply.done() and key not in self._accepted:
                machine.deferred.remove(command)
                reply.set_exception(error if isinstance(error, T3Error) else T3Error(str(error)))

    async def _waking_link(self, machine: Machine) -> T3Link:
        await self.wake(machine)
        machine.last_used = time.time()
        return await self.link_to(machine)

    def _organize_asleep(self, machine: Machine, command: Json) -> bool:
        """Show a change to a sleeping chat now, and send it when its computer wakes."""
        thread_id = command["threadId"]
        if thread_id not in self.chats.rows:
            return False
        kind, now = command["type"], now_iso()
        location: str | None = None
        changes: Json
        if kind == "thread.visit":
            changes = {"lastVisitedAt": command["visitedAt"]}
        elif kind == "thread.mark-unread":
            changes = {"lastVisitedAt": None}
        elif kind == "thread.archive":
            changes, location = {"archivedAt": now}, ARCHIVE
        elif kind == "thread.unarchive":
            changes, location = {"archivedAt": None}, ACTIVE
        elif kind == "thread.settle":
            settled = command.get("settledAt") or now
            changes = {"settledOverride": "settled", "settledAt": settled}
        elif kind == "thread.unsettle":
            changes = {"settledOverride": "active", "settledAt": None, "unsettledAt": now}
        elif kind == "thread.pin":
            changes = {"pinnedAt": now, "pinOrderKey": command.get("orderKey")}
        elif kind == "thread.unpin":
            changes = {"pinnedAt": None, "pinOrderKey": None}
        elif kind == "thread.snooze":
            changes = {"snoozedUntil": command["snoozedUntil"], "snoozedAt": now}
        elif kind == "thread.unsnooze":
            changes = {"snoozedUntil": None, "snoozedAt": None}
        elif kind == "thread.metadata.update" and command.keys() <= {
            "type",
            "commandId",
            "threadId",
            "title",
        }:
            changes = {"title": command["title"]}
        elif (
            kind == "thread.delete"
            and not command.get("onlyIfUnused")
            and len(self.chats.threads_of(machine.id)) == 1
            and not machine.sending
        ):
            self.chats.remove_row(thread_id)
            # Without a token, a hub that stops now deletes the computer when it starts again.
            machine.token = ""
            self.save()
            self.spawn(self._discard(machine))
            return True
        else:
            return False
        self.chats.patch_row(thread_id, location, **changes)
        machine.deferred.append(command)
        self.save()
        return True

    async def stream(
        self, machine: Machine, tag: str, payload: Json
    ) -> AsyncGenerator[list[Any], None]:
        """Stream from a computer, holding the stream open while the computer sleeps."""
        if not machine.awake.is_set():
            if tag in _WAKING_CALLS:
                await self.wake(machine)
            elif tag == SUBSCRIBE_THREAD:
                held = self._transcript_items(payload)
                if held:
                    yield held
                    payload = self._after(payload, held)
        while True:
            await machine.awake.wait()
            await machine.linked.wait()
            link = machine.link
            if link is None:
                continue
            try:
                async with aclosing(link.stream(tag, payload)) as events:
                    async for values in events:
                        yield values
                        if tag == SUBSCRIBE_THREAD:
                            payload = self._after(payload, values)
                return
            except LinkLostError:
                if not can_resume(tag):
                    raise
                await asyncio.sleep(0.2)

    @staticmethod
    def _after(payload: Json, items: list[Json]) -> Json:
        seen = payload.get("afterSequence", -1)
        for item in items:
            seen = max(seen, item.get("snapshotSequence", -1), item.get("sequence", -1))
        return payload if seen < 0 else {**payload, "afterSequence": seen}

    # -- transcripts of sleeping chats ---------------------------------------

    def transcript(self, thread_id: str) -> Json | None:
        try:
            return dict(json.loads(self._transcript_path(thread_id).read_text()))
        except FileNotFoundError:
            return None

    def _transcript_items(self, payload: Json) -> list[Json]:
        marker = [{"kind": "synchronized"}] if payload.get("requestCompletionMarker") else []
        if "afterSequence" in payload:
            return marker
        saved = self.transcript(payload["threadId"])
        return [{"kind": "snapshot", **saved}, *marker] if saved else marker

    # -- new chats -----------------------------------------------------------

    async def launch(self, payload: Json) -> Json:
        """Create a chat on a new computer. Asking again for the same chat waits for it."""
        thread_id = payload.setdefault("threadId", str(uuid.uuid4()))
        task = self._launches.get(thread_id)
        if task is None:
            _require_claude(payload)
            # A new chat can also join another chat's folder, on that chat's computer.
            machine = self.machine_for_thread(thread_id) or self.machine_for(
                payload["workspaceStrategy"]
            )
            if machine is not None:
                with machine.message():
                    link = await self._waking_link(machine)
                    payload = await self._move_attachments(link, payload)
                    result = dict(await link.call(LAUNCH, payload, timeout=120))
                    await self.chats.has_row(thread_id)
                return result
            task = self.spawn(self._launch(thread_id, payload))
            self._launches[thread_id] = task
            task.add_done_callback(lambda _: self._launches.pop(thread_id, None))
        # The app may reconnect while the computer starts, so losing it must not cancel this.
        return await asyncio.shield(task)

    async def cancel_setup(self, payload: Json) -> Json:
        thread_id = payload["threadId"]
        setup, launch = self._setups.get(thread_id), self._launches.get(thread_id)
        if setup is not None and launch is not None and setup.can_cancel:
            setup.cancelled = True
            launch.cancel()
            return {"cancelled": True}
        machine = self.machine_for_thread(thread_id)
        if machine is None or machine.link is None:
            return {"cancelled": False}
        return dict(await machine.link.call(CANCEL_SETUP, payload))

    async def _create_computer(self, project_id: str, root: str) -> Machine:
        """Create a computer. If it fails or the chat is cancelled, delete it again."""
        machine: Machine | None = None
        self._creating += 1

        def created(computer_id: str) -> None:
            nonlocal machine
            self._creating -= 1
            machine = self.machines[computer_id] = Machine(computer_id, project_id, root)
            # If the hub stops now, it deletes this unfinished computer when it starts again.
            self.save()

        async def create() -> Machine:
            try:
                await self.computers.create(created)
            finally:
                if machine is None:
                    self._creating -= 1
            assert machine is not None
            return machine

        async def undo() -> None:
            await asyncio.gather(creating, return_exceptions=True)
            if machine is not None:
                await self._discard(machine)

        creating = self.spawn(create())
        try:
            ready: Machine = await asyncio.shield(creating)
            return ready
        except BaseException:
            if not self._stopping:
                self.spawn(undo())
            raise

    async def _launch(self, thread_id: str, payload: Json) -> Json:
        setup = Setup(thread_id)
        async with self._setup_started:
            self._setups[thread_id] = setup
            self._setup_started.notify_all()
        started = time.monotonic()
        machine: Machine | None = None
        try:
            project, checkout_root, checkout = await self._checkout(payload)
            await setup.stage("fetch", "Starting a cloud computer")
            await self._make_room()
            machine = await self._create_computer(project["id"], checkout_root)
            logger.info("Created %s after %.1fs", machine.id, time.monotonic() - started)
            await setup.stage("fetch", "Copying the repository" if checkout.remote else None)

            loop, computer = asyncio.get_running_loop(), machine
            details = {"agent": "Starting T3 Code"}

            def progress(stage: str) -> None:
                if stage in {"checkout", "agent"}:
                    loop.create_task(setup.stage(stage, details.get(stage)))

            booted = await self.computers.boot(computer.id, checkout, progress)
            machine.url, machine.token = booted.url, booted.token
            logger.info("Prepared %s after %.1fs", machine.id, time.monotonic() - started)
            await setup.stage("agent", "Connecting")
            self._start_following(machine)
            link = await self.link_to(machine)
            logger.info("Connected to %s after %.1fs", machine.id, time.monotonic() - started)
            await link.call(
                "projects.mutate",
                {
                    "type": "project.create",
                    "commandId": str(uuid.uuid4()),
                    "projectId": project["id"],
                    "title": project["title"],
                    "workspaceRoot": checkout.main or await self._scratch_folder(link),
                    "createWorkspaceRootIfMissing": not checkout.main,
                    "scripts": project.get("scripts", []),
                },
            )
            strategy = payload["workspaceStrategy"]
            if checkout.worktree:
                strategy = {
                    "type": "existing_worktree",
                    "worktreePath": checkout.worktree,
                    "branch": booted.branch,
                }
            payload = await self._move_attachments(link, payload)
            setup.can_cancel = False
            logger.info("Launching on %s after %.1fs", machine.id, time.monotonic() - started)
            result = await link.call(
                LAUNCH, {**payload, "workspaceStrategy": strategy}, timeout=120
            )
            machine.state = "awake"
            # Not idle yet, however long the setup took.
            machine.last_used = machine.sent_at = time.time()
            machine.awake.set()
            await self.chats.has_row(thread_id)
            self.save()
            t3_makes_worktree = checkout.remote and not checkout.worktree
            await (setup.hand_over() if t3_makes_worktree else setup.finish())
            logger.info("Launched %s after %.1fs", machine.id, time.monotonic() - started)
            return dict(result)
        except (
            asyncio.CancelledError,
            *_CONNECTION_ERRORS,
            CelestoError,
            ValueError,
            KeyError,
        ) as exc:
            if isinstance(exc, asyncio.CancelledError):
                if not setup.cancelled:
                    raise
                message = "Setup was cancelled."
            else:
                message = str(exc) or type(exc).__name__
            logger.warning("Could not start a chat: %s", message)
            await setup.finish(message)
            if machine is not None:
                self.spawn(self._discard(machine))
            raise T3Error(
                message,
                [
                    {
                        "_tag": "Fail",
                        "error": {
                            "_tag": "OrchestrationV2ThreadLaunchError",
                            "commandId": payload["commandId"],
                            "projectId": payload["projectId"],
                            "message": message,
                        },
                    }
                ],
            ) from exc
        finally:
            self.spawn(self._forget_setup(thread_id, setup))

    async def _forget_setup(self, thread_id: str, setup: Setup) -> None:
        await asyncio.sleep(60)
        if self._setups.get(thread_id) is setup:
            del self._setups[thread_id]

    async def _checkout(self, payload: Json) -> tuple[Json, str, Checkout]:
        project = self.chats.projects.get(payload["projectId"])
        if project is None:
            raise T3Error("This project is no longer on the hub. Add it again.")
        # Every chat has its own folder, so a path alone says which computer it is on.
        folder = project["workspaceRoot"]
        root = f"{CHATS_DIR}/{uuid.uuid4().hex[:12]}"
        remote = await self._git(folder, "remote", "get-url", "origin")
        if not remote and self.home is not None and folder == await self._scratch_folder(self.home):
            return project, root, Checkout("", "", "", "")
        if not remote:
            raise T3Error(
                f"Project '{project['title']}' has no Git remote. Each chat gets a fresh copy on "
                "its own computer, so add the project from a Git URL."
            )
        strategy = payload["workspaceStrategy"]
        branch = strategy.get("baseRef") or strategy.get("branch")
        if strategy["type"] != "worktree" and not branch:
            branch = await self._git(folder, "symbolic-ref", "--short", "HEAD")
        branch = (branch or "").removeprefix("origin/")
        name = re.sub(r"[^\w.-]", "-", Path(folder).name) or "project"
        worktree = "" if strategy["type"] == "worktree" else f"{root}/{name}"
        main = f"{root}/main/{name}"
        return project, root, Checkout(https_remote(remote), branch, main, worktree)

    @staticmethod
    async def _scratch_folder(link: T3Link) -> str | None:
        """The folder that makes a project "No project" on a T3 Code server."""
        config: Json = await link.call("server.getConfig", {})
        return config.get("scratchWorkspaceRoot")

    @staticmethod
    async def _git(folder: str, *arguments: str) -> str:
        process = await asyncio.create_subprocess_exec(
            "git",
            "-C",
            folder,
            *arguments,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        output, _ = await process.communicate()
        return output.decode().strip() if process.returncode == 0 else ""

    async def setup_progress(self, thread_id: str) -> AsyncGenerator[Json | None, None]:
        """Report a new chat's setup, then end when the chat is on its computer."""
        yield None
        while (setup := self._setups.get(thread_id)) is None:
            if self.machine_for_thread(thread_id) is not None:
                return
            async with self._setup_started:
                await self._setup_started.wait()
        sent = -1
        while True:
            snapshot, done = setup.snapshot, setup.done
            if snapshot["sequence"] != sent:
                sent = snapshot["sequence"]
                yield snapshot
            if done:
                return
            async with setup.changed:
                if setup.snapshot["sequence"] == sent and not setup.done:
                    await setup.changed.wait()

    # -- files attached to messages ------------------------------------------

    async def _move_attachments(self, link: T3Link, payload: Json) -> Json:
        """Copy files that a person attached from the hub to the chat's computer."""
        if payload.get("initialMessage"):
            message = await self._move_attachments(link, payload["initialMessage"])
            return {**payload, "initialMessage": message}
        if not payload.get("attachments"):
            return payload
        moved = [await self._move_attachment(link, item) for item in payload["attachments"]]
        return {**payload, "attachments": moved}

    async def _move_attachment(self, link: T3Link, item: Json) -> Json:
        if self.home is None or item.get("type") not in {"image", "file"}:
            return item
        resource = {"_tag": "attachment", "attachmentId": item["id"]}
        try:
            source = await self.home.call("assets.createUrl", {"resource": resource})
        except T3Error:
            # Already on the chat's computer, for example in a message sent again.
            return item
        content = await self.http.get(f"{self.home.base_url}{source['relativeUrl']}", timeout=60)
        content.raise_for_status()
        upload = await link.call(
            "attachments.createUploadUrl",
            {
                "type": item["type"],
                "name": item["name"],
                "mimeType": item["mimeType"],
                "sizeBytes": len(content.content),
            },
        )
        stored = await self.http.post(
            f"{link.base_url}{upload['relativeUrl']}", content=content.content, timeout=120
        )
        stored.raise_for_status()
        self._home_attachments[upload["attachmentId"]] = item["id"]
        return {**item, "id": upload["attachmentId"]}

    async def attachment_url(self, payload: Json) -> tuple[Machine | None, Json]:
        """Find an attachment by ID, which does not say which computer has it."""
        attachment_id = payload["resource"]["attachmentId"]
        original = self._home_attachments.get(attachment_id, attachment_id)
        resource = {**payload["resource"], "attachmentId": original}
        await self.home_linked.wait()
        if self.home is None:
            raise T3Error("The hub is restarting. Try again.")
        try:
            return None, await self.home.call("assets.createUrl", {"resource": resource})
        except T3Error as error:
            for machine in self.machines.values():
                if machine.link is not None:
                    with suppress(T3Error, LinkLostError):
                        return machine, await machine.link.call("assets.createUrl", payload)
            raise error

    # -- sleeping, waking and deleting ---------------------------------------

    async def wake(self, machine: Machine) -> None:
        if not machine.awake.is_set():
            # The app may disconnect while it waits, and that must not stop the wake.
            await asyncio.shield(self.spawn(self._wake(machine)))

    async def _wake(self, machine: Machine) -> None:
        async with machine.lock:
            if machine.awake.is_set():
                return
            if self.machines.get(machine.id) is not machine:
                raise T3Error("This chat's computer was deleted.")
            started = time.monotonic()
            await self._make_room()
            machine.state = "waking"
            try:
                await self.computers.wake(machine.id)
                await self._send_deferred(machine)
                self._start_following(machine)
                await self.link_to(machine)
            except (*_CONNECTION_ERRORS, CelestoError) as exc:
                await self._stop_following(machine)
                machine.state = "asleep"
                logger.warning("Could not wake %s: %s", machine.id, exc)
                # It may still start later, and then something has to stop it.
                self.spawn(self._recover(machine))
                raise T3Error(f"Could not wake this chat's computer: {exc}") from exc
            machine.state = "awake"
            machine.last_used = time.time()
            machine.awake.set()
            self.save()
            logger.info("Woke %s in %.1fs", machine.id, time.monotonic() - started)

    async def _send_deferred(self, machine: Machine) -> None:
        """Send changes made while asleep before the computer's older list arrives."""
        if not machine.deferred:
            return
        give_up = time.monotonic() + 60
        while True:
            link = T3Link(self.http, machine.url, machine.token)
            last_try = time.monotonic() >= give_up
            try:
                await link.open()
                while machine.deferred:
                    await self._send_one_deferred(machine, link, machine.deferred[0], last_try)
                self.save()
                return
            except (*_CONNECTION_ERRORS, T3Error):
                if last_try:
                    raise
                await asyncio.sleep(1)
            finally:
                await link.close()

    async def _send_one_deferred(
        self, machine: Machine, link: T3Link, command: Json, last_try: bool
    ) -> None:
        key = command["commandId"]
        reply = self._replies.get(key)
        result: Json = {}
        refused: T3Error | None = None
        try:
            moved = await self._move_attachments(link, command)
            result = await link.call(DISPATCH, moved, timeout=120)
        except (T3Error, httpx.HTTPStatusError) as exc:
            nobody_would_know = reply is None or key in self._accepted
            if command["type"] == "message.dispatch" and nobody_would_know and not last_try:
                # The app shows this message as sent, so a passing error must not lose it.
                raise
            # It must not hold up the rest forever.
            logger.warning("%s refused a queued %s: %s", machine.id, command["type"], exc)
            refused = T3Error(str(exc))
        if command["type"] == "message.dispatch":
            machine.last_used = machine.sent_at = time.time()
        if command in machine.deferred:
            machine.deferred.remove(command)
        if reply is None or reply.done():
            return
        if refused is None:
            reply.set_result(result)
        else:
            reply.set_exception(refused)

    async def _save_transcripts(self, machine: Machine, link: T3Link) -> None:
        for thread_id in self.chats.threads_of(machine.id):
            path = f"/api/orchestration/threads/{thread_id}/bounded"
            self._write(self._transcript_path(thread_id), await link.get(path))

    async def sleep(self, machine: Machine) -> None:
        used = machine.last_used
        async with machine.lock:
            if not machine.awake.is_set():
                return
            started = time.monotonic()
            link = machine.link
            broken = link is None
            try:
                if link is None:
                    logger.warning("Stopping %s because T3 Code does not answer", machine.id)
                else:
                    await self._save_transcripts(machine, link)
                machine.unsaved_since = None
            except (*_CONNECTION_ERRORS, T3Error) as exc:
                # Without its transcript a sleeping chat would open empty, so try again for a while.
                logger.warning("Could not save the chats of %s: %s", machine.id, exc)
                machine.unsaved_since = machine.unsaved_since or time.time()
                if time.time() - machine.unsaved_since < self.config.lost_seconds:
                    return
                broken = True
            if machine.sending or machine.last_used != used:
                # Someone came back meanwhile. Later messages see that it is asleep.
                return
            await self._stop_following(machine)
            machine.state = "sleeping"
            try:
                await self.computers.sleep(machine.id, force=broken)
            except CelestoError as exc:
                logger.warning("Could not stop %s, will retry: %s", machine.id, exc)
                machine.state = "awake"
                with suppress(CelestoError):
                    await self.computers.wake(machine.id)
                self._start_following(machine)
                machine.awake.set()
                return
            machine.state = "asleep"
            self.save()
            logger.info("Stopped %s in %.1fs", machine.id, time.monotonic() - started)

    async def _discard(
        self, machine: Machine, *, only_if: Callable[[], bool] | None = None
    ) -> None:
        """Delete a computer and everything the hub keeps about its chats."""
        async with machine.lock:
            # Asked here and not before, because a chat may have started in the same folder
            # meanwhile. Later ones see that the computer is not awake, and wait for the lock.
            if only_if is not None and (machine.sending or not only_if()):
                return
            await self._stop_following(machine)
            machine.state = "deleting"
            try:
                await self.computers.delete(machine.id)
            except CelestoError as exc:
                # Kept in the saved state, so the next round tries again.
                logger.warning("Could not delete %s, will retry: %s", machine.id, exc)
                machine.token = ""
                machine.archived_at = 0
                machine.state = "asleep"
                self.save()
                return
            self.chats.remove_owner(machine.id)
            self.machines.pop(machine.id, None)
            self.save()
            logger.info("Deleted %s", machine.id)

    def _running(self) -> list[Machine]:
        return [m for m in self.machines.values() if m.state not in {"asleep", "deleting"}]

    def _is_full(self) -> bool:
        return len(self._running()) + self._creating >= self.config.max_running

    def _is_idle(self, machine: Machine) -> bool:
        """Whether stopping a computer now would cut nothing off."""
        settled = machine.sent_at <= time.time() - self.config.settle_seconds
        busy = machine.sending or self._working(machine)
        return machine.awake.is_set() and settled and not busy

    async def _make_room(self) -> None:
        """Stay within the running limit by stopping the computers idle for longest."""
        for machine in sorted(self._running(), key=lambda m: m.last_used):
            if not self._is_full():
                return
            # Asked here and not before, because stopping the previous one takes a while.
            if not self._is_idle(machine):
                continue
            # Losing the app that asked must not leave a computer half stopped.
            await asyncio.shield(self.spawn(self.sleep(machine)))
        # Another chat that started meanwhile may have taken the free place. The caller
        # takes it before it waits for anything else.
        if self._is_full():
            raise T3Error(
                f"{self.config.max_running} chats are working, which is this hub's limit. "
                "Wait for one to finish, or stop one."
            )

    def _rows(self, machine: Machine) -> list[Json]:
        return [self.chats.rows[key] for key in self.chats.threads_of(machine.id)]

    def _working(self, machine: Machine) -> bool:
        return any(is_working(row) for row in self._rows(machine))

    def _is_archived(self, machine: Machine) -> bool:
        """An empty list counts as archived, never as deleted: deleting cannot be undone."""
        return all(self.chats.location[key] == ARCHIVE for key in self.chats.threads_of(machine.id))

    async def _tend(self) -> None:
        """Stop computers that nobody uses and delete those of archived chats."""
        while True:
            await asyncio.sleep(self.config.tend_seconds)
            try:
                for machine in list(self.machines.values()):
                    self._tend_one(machine)
                self.save()
            except Exception:
                # One bad row must not stop the loop that limits spending.
                logger.exception("Could not check the chats' computers")

    def _tend_one(self, machine: Machine) -> None:
        if machine.state not in {"awake", "asleep"} or machine.lock.locked():
            return
        now, rows = time.time(), self._rows(machine)
        if machine.state == "awake" and not machine.linked.is_set():
            if now - machine.last_used >= self.config.idle_seconds + self.config.lost_seconds:
                self.spawn(self.sleep(machine))
            return
        archived = self._is_archived(machine)
        if not archived:
            machine.archived_at = None
        elif machine.archived_at is None:
            machine.archived_at = now
        elif now - machine.archived_at >= self.config.archive_seconds:
            self.spawn(self._discard(machine, only_if=lambda: self._is_archived(machine)))
            return
        if machine.state != "awake":
            return
        waiting = any(row.get("pendingRuntimeRequest") for row in rows)
        if self._working(machine) and not waiting:
            machine.last_used = now
            return
        limit = self.config.question_seconds if waiting else self.config.idle_seconds
        # A new computer has no chat until T3 Code reports it, and must not stop before that.
        if (archived and rows) or now - machine.last_used >= limit:
            self.spawn(self.sleep(machine))
