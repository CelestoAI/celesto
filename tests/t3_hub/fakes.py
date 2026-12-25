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

"""Stand-ins for T3 Code's server and app, and for Celesto's cloud computers."""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import socket
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect
from websockets.asyncio.client import ClientConnection, connect

from celesto.exceptions import CelestoError
from celesto.t3_hub.computers import Booted, Checkout
from celesto.t3_hub.hub import Hub, HubConfig
from celesto.t3_hub.server import create_app

Json = dict[str, Any]
FULL_ACCESS = [
    "filesystem:read",
    "filesystem:write",
    "orchestration:operate",
    "orchestration:read",
    "source-control:write",
    "terminal:operate",
]


class _Uvicorn(uvicorn.Server):
    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


class WebServer:
    """A server on a free port, which it keeps when it starts again."""

    def __init__(self, app: Starlette) -> None:
        self._app = app
        self._port = 0
        self._server: _Uvicorn | None = None
        self._task: asyncio.Task[None] | None = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._port}"

    @property
    def running(self) -> bool:
        return self._server is not None and not self._server.should_exit

    async def start(self) -> None:
        if self._task is not None:
            await self._task
        # Without naming TCP, asyncio leaves small messages waiting for each other on Linux.
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", self._port))
        self._port = listener.getsockname()[1]
        config = uvicorn.Config(self._app, log_level="error", timeout_graceful_shutdown=1)
        self._server = _Uvicorn(config)
        self._task = asyncio.create_task(self._server.serve(sockets=[listener]))
        while not self._server.started:
            assert not self._task.done(), "the server did not start"
            await asyncio.sleep(0.01)

    async def stop(self) -> None:
        if self._server is None or self._task is None:
            return
        self._server.should_exit = True
        # The hub may be told to stop while it waits here.
        await asyncio.shield(self._task)


class FakeT3:
    """The part of T3 Code's server that the hub depends on. It keeps its data when stopped."""

    def __init__(self, name: str, *, busy: bool = False) -> None:
        self.name = name
        # Whether a new chat keeps working instead of finishing at once.
        self._busy = busy
        self.token = f"token-{name}"
        self.access = {self.token: FULL_ACCESS, "limited": ["orchestration:read"]}
        self.projects: dict[str, Json] = {}
        self.threads: dict[str, Json] = {}
        self.archived: dict[str, Json] = {}
        self.events: dict[str, list[Json]] = {}
        self.commands: list[Json] = []
        self.sequence = 0
        # Chats that the hub asked to launch and to read, and other paths that it asked for.
        self.launching: list[str] = []
        self.reading: list[str] = []
        self.requested: list[str] = []
        self.dispatch_errors: list[str] = []
        # How long a change takes to show in the chat list.
        self.list_delay = 0.0
        # Clear one of these to make a new chat, the chat list or a chat's text wait.
        self.may_launch = asyncio.Event()
        self.may_list = asyncio.Event()
        self.may_read = asyncio.Event()
        self.may_launch.set()
        self.may_list.set()
        self.may_read.set()
        self._tickets: dict[str, list[str]] = {}
        self._watchers: list[tuple[str, asyncio.Queue[list[Json]]]] = []
        self.web = WebServer(
            Starlette(
                routes=[
                    WebSocketRoute("/ws", self._socket),
                    Route("/api/auth/session", self._session),
                    Route("/api/auth/browser-session", self._sign_in, methods=["POST"]),
                    Route("/api/auth/websocket-ticket/rpc", self._ticket, methods=["POST"]),
                    Route("/api/orchestration/shell", self._shell),
                    Route("/api/orchestration/threads/{id}/bounded", self._bounded),
                    Route("/{path:path}", self._other),
                ],
                middleware=[Middleware(GZipMiddleware, minimum_size=1)],
            )
        )

    # -- HTTP ----------------------------------------------------------------

    def _permissions(self, request: Request) -> list[str] | None:
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        return self.access.get(token or request.cookies.get("session", ""))

    async def _session(self, request: Request) -> Response:
        permissions = self._permissions(request)
        return JSONResponse({"authenticated": bool(permissions), "permissions": permissions or []})

    async def _sign_in(self, request: Request) -> Response:
        token = (await request.json())["credential"]
        response = JSONResponse({"authenticated": token in self.access})
        response.set_cookie("session", token)
        return response

    async def _ticket(self, request: Request) -> Response:
        permissions = self._permissions(request)
        if permissions is None:
            return Response(status_code=401)
        ticket = uuid.uuid4().hex
        self._tickets[ticket] = permissions
        return JSONResponse({"ticket": ticket})

    async def _shell(self, request: Request) -> Response:
        if self._permissions(request) is None:
            return Response(status_code=401)
        return JSONResponse(self._snapshot())

    async def _bounded(self, request: Request) -> Response:
        if self._permissions(request) is None:
            return Response(status_code=401)
        thread_id = request.path_params["id"]
        self.reading.append(thread_id)
        await self.may_read.wait()
        if thread_id not in self.events:
            return Response(status_code=404)
        return JSONResponse(self._thread(thread_id))

    async def _other(self, request: Request) -> Response:
        self.requested.append(request.url.path)
        return JSONResponse({"servedBy": self.name})

    # -- WebSocket -----------------------------------------------------------

    async def _socket(self, websocket: WebSocket) -> None:
        if self._tickets.pop(websocket.query_params.get("wsTicket", ""), None) is None:
            await websocket.send_denial_response(Response("Sign in again.", status_code=401))
            return
        await websocket.accept()
        running: dict[Any, asyncio.Task[None]] = {}
        try:
            while True:
                received = json.loads(await websocket.receive_text())
                for frame in received if isinstance(received, list) else [received]:
                    if frame["_tag"] == "Request":
                        running[frame["id"]] = asyncio.create_task(self._answer(websocket, frame))
                    elif frame["_tag"] == "Interrupt" and frame["requestId"] in running:
                        running[frame["requestId"]].cancel()
        except WebSocketDisconnect:
            pass
        finally:
            for task in running.values():
                task.cancel()

    async def _answer(self, websocket: WebSocket, frame: Json) -> None:
        request_id, payload = frame["id"], frame["payload"]
        streams: dict[str, Callable[[], AsyncGenerator[list[Json], None]]] = {
            "orchestration.subscribeShell": self._watch_shell,
            "orchestration.subscribeThread": lambda: self._watch_thread(payload),
            "subscribeTerminalMetadata": self._watch_terminals,
        }
        exit_: Json
        if frame["tag"] in streams:
            async for values in streams[frame["tag"]]():
                await websocket.send_json(
                    {"_tag": "Chunk", "requestId": request_id, "values": values}
                )
            return
        if frame["tag"] == "orchestration.launchThread":
            self.launching.append(payload["threadId"])
            await self.may_launch.wait()
        try:
            exit_ = {"_tag": "Success", "value": self._call(frame["tag"], payload)}
        except LookupError as error:
            cause = [{"_tag": "Fail", "error": {"message": str(error)}}]
            exit_ = {"_tag": "Failure", "cause": cause}
        await websocket.send_json({"_tag": "Exit", "requestId": request_id, "exit": exit_})

    async def _watch(self, topic: str, *first: list[Json]) -> AsyncGenerator[list[Json], None]:
        """Send what is there now, then each change, including those made while sending."""
        queue: asyncio.Queue[list[Json]] = asyncio.Queue()
        self._watchers.append((topic, queue))
        try:
            for values in first:
                yield values
            while True:
                yield await queue.get()
        finally:
            self._watchers.remove((topic, queue))

    def _emit(self, topic: str, item: Json) -> None:
        for wanted, queue in self._watchers:
            if wanted == topic:
                queue.put_nowait([item])

    async def _watch_shell(self) -> AsyncGenerator[list[Json], None]:
        await self.may_list.wait()
        chats = {"kind": "snapshot", "snapshot": self._snapshot()}
        # T3 Code then sends repository details in a second snapshot without any chats.
        details = {
            "kind": "snapshot",
            "snapshot": {**self._snapshot(), "threads": []},
            "resolvedRepositoryIdentityRoots": [],
        }
        async for values in self._watch("shell", [chats], [details]):
            await asyncio.sleep(self.list_delay)
            yield values

    async def _watch_terminals(self) -> AsyncGenerator[list[Json], None]:
        yield [{"type": "snapshot", "terminals": []}]
        await asyncio.Event().wait()

    async def _watch_thread(self, payload: Json) -> AsyncGenerator[list[Json], None]:
        thread_id, after = payload["threadId"], payload.get("afterSequence")
        if after is None:
            missed = [{"kind": "snapshot", **self._thread(thread_id)}]
        else:
            missed = [event for event in self.events[thread_id] if event["sequence"] > after]
        async for values in self._watch(thread_id, *([missed] if missed else [])):
            yield values

    # -- what it stores ------------------------------------------------------

    def _snapshot(self) -> Json:
        return {
            "schemaVersion": 1,
            "snapshotSequence": self.sequence,
            "projects": list(self.projects.values()),
            "threads": list(self.threads.values()),
        }

    def _thread(self, thread_id: str) -> Json:
        texts = [event["text"] for event in self.events[thread_id]]
        return {"snapshotSequence": self.sequence, "thread": {"id": thread_id, "texts": texts}}

    def _changed(self, item: Json) -> None:
        self.sequence += 1
        self._emit("shell", {**item, "sequence": self.sequence})

    def update(self, thread_id: str, **changes: Any) -> None:
        self.threads[thread_id] = {**self.threads[thread_id], **changes}
        self._changed(
            {
                "kind": "thread.updated",
                "location": "active",
                "thread": self.threads[thread_id],
            }
        )

    def say(self, thread_id: str, text: str) -> None:
        self.sequence += 1
        event = {"kind": "event", "sequence": self.sequence, "text": text}
        self.events[thread_id].append(event)
        self._emit(thread_id, event)

    def _call(self, tag: str, payload: Json) -> Any:
        if tag == "projects.mutate":
            if payload["workspaceRoot"] == f"/{self.name}/scratch" and not payload.get(
                "createWorkspaceRootIfMissing"
            ):
                raise LookupError("Failed to mutate project.")
            project = {
                "id": payload["projectId"],
                "title": payload["title"],
                "workspaceRoot": payload["workspaceRoot"],
            }
            self.projects[project["id"]] = project
            self._changed({"kind": "project.updated", "project": project})
            return {"sequence": self.sequence}
        if tag == "projects.ensureScratch":
            folder = f"/{self.name}/scratch"
            project = {"id": "no-project", "title": "No project", "workspaceRoot": folder}
            self.projects["no-project"] = project
            self._changed({"kind": "project.updated", "project": project})
            return {"projectId": "no-project"}
        if tag == "server.getConfig":
            return {"servedBy": self.name, "scratchWorkspaceRoot": f"/{self.name}/scratch"}
        if tag == "orchestration.getArchivedShellSnapshot":
            return {**self._snapshot(), "threads": list(self.archived.values())}
        if tag == "orchestration.launchThread":
            thread_id = payload["threadId"]
            self.events[thread_id] = []
            self.threads[thread_id] = {
                "id": thread_id,
                "projectId": payload["projectId"],
                "title": payload["title"],
                "worktreePath": payload["workspaceStrategy"].get("worktreePath"),
                "activeRunId": "run" if self._busy else None,
            }
            self.update(thread_id)
            self.say(thread_id, payload["initialMessage"]["text"])
            return {"threadId": thread_id, "servedBy": self.name}
        if tag == "orchestration.dispatchCommand":
            return self._dispatch(payload)
        return {"servedBy": self.name, "tag": tag, "payload": payload}

    def _dispatch(self, command: Json) -> Json:
        if self.dispatch_errors:
            raise LookupError(self.dispatch_errors.pop(0))
        self.commands.append(command)
        thread_id, kind = command["threadId"], command["type"]
        if kind == "message.dispatch":
            self.say(thread_id, command["text"])
            if self._busy:
                self.update(thread_id, activeRunId="run")
        elif kind == "thread.metadata.update":
            self.update(thread_id, title=command["title"])
        elif kind in {"thread.archive", "thread.delete"}:
            row = self.threads.pop(thread_id)
            if kind == "thread.archive":
                self.archived[thread_id] = row
            self._changed({"kind": "thread.removed", "location": "active", "threadId": thread_id})
        else:
            raise LookupError(f"unexpected command {kind}")
        return {"sequence": self.sequence}


class FakeComputers:
    """Cloud computers that each run a `FakeT3`."""

    def __init__(self) -> None:
        self._numbers = itertools.count(1)
        self.t3: dict[str, FakeT3] = {}
        self.checkouts: dict[str, Checkout] = {}
        self.log: list[str] = []
        self.deleted: set[str] = set()
        self._broken: set[str] = set()
        self.create_errors: list[Exception] = []
        self.wake_errors: list[Exception] = []
        self.delete_errors: list[Exception] = []
        self.new_chats_keep_working = False
        self.list_delay = 0.0
        # Clear one of these to make that step wait.
        self.may_create = asyncio.Event()
        self.may_wake = asyncio.Event()
        self.may_create.set()
        self.may_wake.set()

    async def create(self, created: Callable[[str], None]) -> None:
        computer_id = f"cmp_{next(self._numbers)}"
        self.log.append(f"create {computer_id}")
        self.t3[computer_id] = FakeT3(computer_id, busy=self.new_chats_keep_working)
        created(computer_id)
        await self.may_create.wait()
        if self.create_errors:
            raise self.create_errors.pop(0)

    async def boot(
        self, computer_id: str, checkout: Checkout, progress: Callable[[str], None]
    ) -> Booted:
        self.checkouts[computer_id] = checkout
        for stage in ("fetch", "checkout", "agent"):
            progress(stage)
        t3 = self.t3[computer_id]
        t3.list_delay = self.list_delay
        await t3.web.start()
        return Booted(t3.web.url, t3.token, checkout.branch)

    async def break_down(self, computer_id: str) -> None:
        """Leave a computer running without T3 Code, and unable to run commands."""
        await self.t3[computer_id].web.stop()
        self._broken.add(computer_id)

    async def wake(self, computer_id: str) -> None:
        if computer_id in self._broken:
            raise CelestoError("T3 Code did not start.")
        web = self.t3[computer_id].web
        if web.running:
            return
        self.log.append(f"wake {computer_id}")
        if self.wake_errors:
            raise self.wake_errors.pop(0)
        await self.may_wake.wait()
        await web.start()

    async def sleep(self, computer_id: str, *, force: bool = False) -> None:
        if computer_id in self._broken and not force:
            raise CelestoError("The computer does not run commands.")
        self._broken.discard(computer_id)
        self.log.append(f"sleep {computer_id}")
        await self.t3[computer_id].web.stop()

    async def delete(self, computer_id: str) -> None:
        self.log.append(f"delete {computer_id}")
        if self.delete_errors:
            raise self.delete_errors.pop(0)
        await self.t3[computer_id].web.stop()
        self.deleted.add(computer_id)

    async def status(self, computer_id: str) -> str:
        if computer_id in self.deleted:
            return "deleted"
        running = computer_id in self._broken or self.t3[computer_id].web.running
        return "running" if running else "stopped"


class RefusedError(Exception):
    """T3 Code or the hub refused a call."""


class FakeApp:
    """Speaks to the hub the way T3 Code's web app does.

    It numbers its requests, expects the same number back, and confirms four
    messages of a stream at a time.
    """

    def __init__(self, connection: ClientConnection) -> None:
        self._connection = connection
        self._numbers = itertools.count(1)
        self._inbox: dict[int, asyncio.Queue[Json]] = {}
        self._tasks = [asyncio.create_task(self._read())]
        self.threads: dict[str, Json] = {}
        self.projects: dict[str, Json] = {}
        self.list_numbers: list[int] = []

    @classmethod
    @contextlib.asynccontextmanager
    async def connected(cls, base_url: str, token: str) -> AsyncIterator[FakeApp]:
        async with httpx.AsyncClient() as http:
            response = await http.post(
                f"{base_url}/api/auth/websocket-ticket/rpc",
                headers={"authorization": f"Bearer {token}"},
            )
        address = base_url.replace("http", "ws", 1)
        query = f"wsTicket={response.json()['ticket']}&orchestrationProtocol=2&ackWindow=4"
        async with connect(f"{address}/ws?{query}") as connection:
            app = cls(connection)
            app._tasks.append(asyncio.create_task(app._follow_list()))
            try:
                yield app
            finally:
                for task in app._tasks:
                    task.cancel()
                await asyncio.gather(*app._tasks, return_exceptions=True)

    async def _read(self) -> None:
        async for text in self._connection:
            frame = json.loads(text)
            self._inbox[frame["requestId"]].put_nowait(frame)

    async def _request(self, tag: str, payload: Json) -> tuple[int, asyncio.Queue[Json]]:
        number = next(self._numbers)
        self._inbox[number] = asyncio.Queue()
        frame = {"_tag": "Request", "id": number, "tag": tag, "payload": payload, "headers": []}
        await self._connection.send(json.dumps(frame))
        return number, self._inbox[number]

    async def call(self, tag: str, payload: Json | None = None) -> Any:
        _, inbox = await self._request(tag, payload or {})
        result = (await asyncio.wait_for(inbox.get(), 10))["exit"]
        if result["_tag"] == "Success":
            return result["value"]
        reason = result["cause"][0]
        raise RefusedError(reason["defect"] if "defect" in reason else reason["error"]["message"])

    async def dispatch(self, kind: str, thread_id: str, **fields: Any) -> Any:
        command = {"type": kind, "commandId": uuid.uuid4().hex, "threadId": thread_id, **fields}
        return await self.call("orchestration.dispatchCommand", command)

    async def launch(self, project_id: str, thread_id: str, **fields: Any) -> Any:
        payload = {
            "commandId": uuid.uuid4().hex,
            "threadId": thread_id,
            "projectId": project_id,
            "title": thread_id,
            "modelSelection": {"instanceId": "claudeAgent", "model": "claude"},
            "workspaceStrategy": {"type": "root"},
            "initialMessage": {"text": "hello", "attachments": []},
        }
        return await self.call("orchestration.launchThread", {**payload, **fields})

    async def stream(self, tag: str, payload: Json) -> AsyncGenerator[Json, None]:
        number, inbox = await self._request(tag, payload)
        for count in itertools.count(1):
            frame = await inbox.get()
            if frame["_tag"] == "Exit":
                return
            for value in frame["values"]:
                yield value
            if count % 4 == 0:
                await self._connection.send(json.dumps({"_tag": "Ack", "requestId": number}))

    def watch(self, tag: str, payload: Json) -> list[Json]:
        """Follow a stream in the background. The returned list grows."""
        seen: list[Json] = []

        async def follow() -> None:
            async for value in self.stream(tag, payload):
                seen.append(value)

        self._tasks.append(asyncio.create_task(follow()))
        return seen

    def open_chat(self, thread_id: str) -> Callable[[], list[str]]:
        """Open a chat, and return a function that lists the texts it shows."""
        seen = self.watch("orchestration.subscribeThread", {"threadId": thread_id})

        def texts() -> list[str]:
            shown: list[str] = []
            for item in seen:
                shown += item["thread"]["texts"] if item["kind"] == "snapshot" else [item["text"]]
            return shown

        return texts

    async def _follow_list(self) -> None:
        async for item in self.stream("orchestration.subscribeShell", {}):
            if item["kind"] == "snapshot":
                snapshot = item["snapshot"]
                self.list_numbers.append(snapshot["snapshotSequence"])
                self.threads = {row["id"]: row for row in snapshot["threads"]}
                self.projects = {row["id"]: row for row in snapshot["projects"]}
                continue
            self.list_numbers.append(item["sequence"])
            if item["kind"] == "thread.updated":
                self.threads[item["thread"]["id"]] = item["thread"]
            elif item["kind"] == "thread.removed":
                self.threads.pop(item["threadId"], None)
            elif item["kind"] == "project.updated":
                self.projects[item["project"]["id"]] = item["project"]


async def until(condition: Callable[[], object], seconds: float = 10) -> None:
    """Wait for something that happens in the background."""
    async with asyncio.timeout(seconds):
        while not condition():
            await asyncio.sleep(0.01)


class RunningHub:
    """A real hub in front of stand-in T3 Code servers and computers."""

    def __init__(self, folder: Path, **settings: Any) -> None:
        self.home = FakeT3("home")
        self.computers = FakeComputers()
        self._folder = folder
        self._settings = {
            "idle_seconds": 60,
            "tend_seconds": 0.05,
            "recover_seconds": 0.05,
            "retry_seconds": 0.05,
            "settle_seconds": 0,
            **settings,
        }
        self._http = httpx.AsyncClient()
        self.hub: Hub
        self.web: WebServer

    async def __aenter__(self) -> RunningHub:
        await self.home.web.start()
        await self.start_hub()
        return self

    async def start_hub(self) -> None:
        config = HubConfig(self.home.web.url, self.home.token, self._folder, **self._settings)
        self.hub = Hub(config, self.computers, self._http)
        self.web = WebServer(create_app(self.hub))
        await self.web.start()

    async def __aexit__(self, *_: object) -> None:
        await self.web.stop()
        for t3 in [self.home, *self.computers.t3.values()]:
            await t3.web.stop()
        await self._http.aclose()

    def app(self, token: str | None = None) -> contextlib.AbstractAsyncContextManager[FakeApp]:
        return FakeApp.connected(self.web.url, token or self.home.token)
