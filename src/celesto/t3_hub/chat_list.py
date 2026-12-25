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

"""One chat list made from the hub's projects and every computer's chats."""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable
from contextlib import suppress
from typing import Any

from celesto.t3_hub.rpc import Json

ACTIVE = "active"
ARCHIVE = "archive"


class Subscriber:
    """One open chat list. Keeps only the newest change per chat until it is sent."""

    def __init__(self) -> None:
        self.pending: OrderedDict[tuple[str, str], Json] = OrderedDict()
        self.changed = asyncio.Event()

    def put(self, key: tuple[str, str], item: Json) -> None:
        self.pending.pop(key, None)
        self.pending[key] = item
        self.changed.set()

    async def take(self) -> list[Json]:
        await self.changed.wait()
        self.changed.clear()
        items = list(self.pending.values())
        self.pending.clear()
        return items


class ChatList:
    """Chats by ID with the computer that owns each, plus the hub's own projects.

    Every computer numbers its events separately. T3 Code apps ignore an update
    whose number is not above the last one, so the hub issues its own numbers.
    They start from the clock, which keeps them rising across hub restarts.
    """

    def __init__(self, on_removed: Callable[[str], None] = lambda thread_id: None) -> None:
        self._on_removed = on_removed
        self.sequence = int(time.time() * 1000)
        self.base: Json = {"schemaVersion": 1}
        self.projects: dict[str, Json] = {}
        self.rows: dict[str, Json] = {}
        self.owner: dict[str, str] = {}
        self.location: dict[str, str] = {}
        # The newest event number each computer has reported.
        self.source_sequence: dict[str, int] = {}
        self._subscribers: set[Subscriber] = set()
        self._progress = asyncio.Condition()

    def _next(self) -> int:
        self.sequence = max(self.sequence + 1, int(time.time() * 1000))
        return self.sequence

    def _publish(self, key: tuple[str, str], item: Json) -> None:
        item = {**item, "sequence": self._next()}
        for subscriber in self._subscribers:
            subscriber.put(key, item)

    def snapshot(self, location: str | None = None) -> Json:
        def rows(wanted: str) -> list[Json]:
            if location is not None and location != wanted:
                return []
            return [row for key, row in self.rows.items() if self.location[key] == wanted]

        return {
            **self.base,
            "snapshotSequence": self.sequence,
            "projects": list(self.projects.values()),
            "threads": rows(ACTIVE),
            "archivedThreads": rows(ARCHIVE),
        }

    def subscribe(self) -> Subscriber:
        subscriber = Subscriber()
        self._subscribers.add(subscriber)
        return subscriber

    def unsubscribe(self, subscriber: Subscriber) -> None:
        self._subscribers.discard(subscriber)

    def threads_of(self, owner: str) -> list[str]:
        return [thread_id for thread_id, value in self.owner.items() if value == owner]

    def set_row(self, owner: str, location: str, row: Json) -> None:
        thread_id = row["id"]
        before = self.location.get(thread_id)
        if self.rows.get(thread_id) == row and before == location:
            return
        self.rows[thread_id] = row
        self.owner[thread_id] = owner
        self.location[thread_id] = location
        if location == ACTIVE:
            self._publish(
                ("thread", thread_id),
                {"kind": "thread.updated", "location": ACTIVE, "thread": row},
            )
        elif before == ACTIVE:
            # T3 Code apps read archived chats on demand, so archiving only removes one here.
            self._publish_removed(thread_id)

    def _publish_removed(self, thread_id: str) -> None:
        self._publish(
            ("thread", thread_id),
            {"kind": "thread.removed", "location": ACTIVE, "threadId": thread_id},
        )

    def patch_row(self, thread_id: str, location: str | None = None, **changes: Any) -> None:
        self.set_row(
            self.owner[thread_id],
            location or self.location[thread_id],
            {**self.rows[thread_id], **changes},
        )

    def remove_row(self, thread_id: str) -> None:
        if self.rows.pop(thread_id, None) is None:
            return
        self.owner.pop(thread_id, None)
        if self.location.pop(thread_id, ACTIVE) == ACTIVE:
            self._publish_removed(thread_id)
        self._on_removed(thread_id)

    def remove_owner(self, owner: str) -> None:
        for thread_id in self.threads_of(owner):
            self.remove_row(thread_id)
        self.source_sequence.pop(owner, None)

    def replace_rows(
        self, owner: str, active: Iterable[Json], archived: Iterable[Json] = ()
    ) -> None:
        """Take a computer's full list, removing chats it no longer has."""
        wanted = {row["id"]: (ACTIVE, row) for row in active}
        wanted.update({row["id"]: (ARCHIVE, row) for row in archived})
        for thread_id in self.threads_of(owner):
            if thread_id not in wanted:
                self.remove_row(thread_id)
        for location, row in wanted.values():
            self.set_row(owner, location, row)

    def apply_computer(self, owner: str, item: Json, archived: Iterable[Json] = ()) -> None:
        """Apply one chat list event from a computer, given the chats archived there.

        Its projects are ignored: they are copies of the hub's own.
        """
        kind = item["kind"]
        if kind == "snapshot":
            if "resolvedRepositoryIdentityRoots" in item:
                # Adds repository details to projects. Its chat list is always empty.
                return
            snapshot = item["snapshot"]
            self.replace_rows(owner, snapshot["threads"], archived)
            self.source_sequence[owner] = int(snapshot["snapshotSequence"])
            return
        if kind == "thread.updated":
            self.set_row(owner, item["location"], item["thread"])
        elif kind == "thread.removed" and self.owner.get(item["threadId"]) == owner:
            # T3 Code reports archiving a chat and deleting it the same way.
            kept = next((row for row in archived if row["id"] == item["threadId"]), None)
            if kept is not None:
                self.set_row(owner, ARCHIVE, kept)
            else:
                self.remove_row(item["threadId"])
        if "sequence" in item:
            self.source_sequence[owner] = max(
                self.source_sequence.get(owner, 0), int(item["sequence"])
            )

    def apply_home(self, item: Json) -> None:
        """Apply one event from the hub's own T3 Code, which owns the projects."""
        kind = item["kind"]
        if kind == "snapshot" and "resolvedRepositoryIdentityRoots" in item:
            for project in item["snapshot"]["projects"]:
                if project["id"] in self.projects:
                    identity = project.get("repositoryIdentity")
                    self._set_project(
                        {**self.projects[project["id"]], "repositoryIdentity": identity}
                    )
        elif kind == "snapshot":
            snapshot = item["snapshot"]
            self.base = {"schemaVersion": snapshot["schemaVersion"]}
            projects = {project["id"]: project for project in snapshot["projects"]}
            for project_id in self.projects.keys() - projects.keys():
                self._remove_project(project_id)
            for project in projects.values():
                self._set_project(project)
        elif kind == "project.updated":
            self._set_project(item["project"])
        elif kind == "project.removed":
            self._remove_project(item["projectId"])

    def _set_project(self, project: Json) -> None:
        if self.projects.get(project["id"]) == project:
            return
        self.projects[project["id"]] = project
        self._publish(("project", project["id"]), {"kind": "project.updated", "project": project})

    def _remove_project(self, project_id: str) -> None:
        if self.projects.pop(project_id, None) is not None:
            self._publish(
                ("project", project_id), {"kind": "project.removed", "projectId": project_id}
            )

    async def notify(self) -> None:
        async with self._progress:
            self._progress.notify_all()

    async def caught_up(self, owner: str, sequence: int, *, timeout: float = 5) -> int:
        """Wait until the list shows a computer's event, and return the hub's number for it."""
        # A late event must not fail a change that the computer already made.
        with suppress(TimeoutError):
            async with asyncio.timeout(timeout), self._progress:
                await self._progress.wait_for(
                    lambda: self.source_sequence.get(owner, 0) >= sequence
                )
        return self.sequence

    async def has_row(self, thread_id: str, *, timeout: float = 5) -> bool:
        try:
            async with asyncio.timeout(timeout), self._progress:
                await self._progress.wait_for(lambda: thread_id in self.rows)
        except TimeoutError:
            return False
        return True
