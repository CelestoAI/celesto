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

"""The hub's web server: passes T3 Code apps to the right T3 Code server."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import aclosing, asynccontextmanager, suppress
from typing import Any
from urllib.parse import unquote

import httpx
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.requests import HTTPConnection, Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidStatus, WebSocketException

from celesto.t3_hub.chat_list import ACTIVE, ARCHIVE
from celesto.t3_hub.hub import CANCEL_SETUP, DISPATCH, LAUNCH, Hub, Machine
from celesto.t3_hub.rpc import (
    Json,
    LinkLostError,
    RequestId,
    T3Error,
    chunk,
    dumps,
    failure,
    frames,
    is_stream,
    success,
)

logger = logging.getLogger("celesto.t3_hub")

SUBSCRIBE_SHELL = "orchestration.subscribeShell"
SUBSCRIBE_SETUP = "subscribeWorktreeSetup"
SUBSCRIBE_TERMINALS = "subscribeTerminalMetadata"
CREATE_ASSET_URL = "assets.createUrl"

# The hub reaches a chat's computer with its own full access, so an app that was
# paired with less must not get through it.
_REQUIRED_PERMISSIONS = {
    "filesystem:read",
    "filesystem:write",
    "orchestration:operate",
    "orchestration:read",
    "source-control:write",
    "terminal:operate",
}
# These would run an agent on the hub, next to its Celesto key.
_UNAVAILABLE = {
    "agentSessions.import": "Importing sessions",
    "scheduledTasks.runNow": "Scheduled tasks",
    "scheduledTasks.setEnabled": "Scheduled tasks",
    "scheduledTasks.upsert": "Scheduled tasks",
    "threadHandoff.start": "Moving chats",
    "threads.moveWorkspace": "Moving chats",
    "workflows.resume": "Workflows",
}
_UNAVAILABLE_PATHS = ("/mcp/", "/oauth/mcp/", "/api/peer-link/")
_LIMITED_ACCESS = (
    "This device was paired with limited access. Pair it again with a new link "
    "from 'celesto t3 hub'."
)
# T3 Code sends this much of a stream before it waits for the app.
_MAX_UNCONFIRMED = 8
_MAX_UNCONFIRMED_TERMINAL_TEXT = 64 * 1024
_TERMINAL_STREAMS = {"terminal.attach", "terminal.observe"}
_HOP_HEADERS = {
    "connection",
    "content-length",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}
_WS_HEADERS = {
    "sec-websocket-accept",
    "sec-websocket-extensions",
    "sec-websocket-key",
    "sec-websocket-protocol",
    "sec-websocket-version",
}
_SIGNED_PATH = re.compile(r"^(/api/assets/|/api/attachments/upload/)hub\.([\w-]+)\.(.+)$")
_THREAD_PATH = re.compile(r"^/api/orchestration/threads/([^/]+)(?:/(bounded|history|transcript))?$")
_FRAME_PART_BYTES = 48 * 1024


def _forward_headers(connection: HTTPConnection) -> list[tuple[str, str]]:
    skip = _HOP_HEADERS | _WS_HEADERS
    return [(name, value) for name, value in connection.headers.items() if name not in skip]


def _is_unavailable(path: str) -> bool:
    """Whether a request path leads to something that must not run on the hub.

    T3 Code resolves encoded, repeated and relative parts of a path, so a plain
    comparison would miss other spellings. Its own apps never send `..`.
    """
    for _ in range(5):
        if (decoded := unquote(path)) == path:
            break
        path = decoded
    else:
        return True
    parts = [part for part in path.replace("\\", "/").lower().split("/") if part]
    return ".." in parts or "." in parts or f"/{'/'.join(parts)}/".startswith(_UNAVAILABLE_PATHS)


def split_frame(text: str) -> list[str]:
    """Split a large message so a slow connection still looks alive to the app."""
    if len(text) * 4 <= _FRAME_PART_BYTES:
        return [text]
    data, parts, start = text.encode(), [], 0
    while start < len(data):
        end = min(start + _FRAME_PART_BYTES, len(data))
        # Do not cut inside a character.
        while end < len(data) and data[end] & 0xC0 == 0x80:
            end -= 1
        parts.append(data[start:end].decode())
        start = end
    return [f"\x1e{part}" for part in parts[:-1]] + parts[-1:]


class Sessions:
    """What each connected app may do, as the hub's own T3 Code reports it."""

    def __init__(self, hub: Hub) -> None:
        self._hub = hub
        self._tickets: dict[str, tuple[float, bool]] = {}

    async def full_access(self, connection: HTTPConnection) -> bool:
        ticket = connection.query_params.get("wsTicket")
        if ticket is not None:
            return self._tickets.pop(ticket, (0, False))[1]
        return await self.check(connection)

    async def check(self, connection: HTTPConnection) -> bool:
        headers = [
            (name, value)
            for name, value in connection.headers.items()
            if name in {"authorization", "cookie", "host"}
        ]
        response = await self._hub.http.get(
            f"{self._hub.config.home_url}/api/auth/session", headers=headers
        )
        if response.status_code != 200:
            return False
        session = response.json()
        # `scopes` is a shorter list that T3 Code keeps for older apps.
        missing = _REQUIRED_PERMISSIONS - set(session.get("permissions", []))
        return bool(session.get("authenticated")) and not missing

    async def remember_ticket(self, request: Request, ticket: str) -> None:
        now = time.monotonic()
        self._tickets = {key: item for key, item in self._tickets.items() if item[0] > now}
        self._tickets[ticket] = (now + 600, await self.check(request))


class _Window:
    """How much of one stream the app has not confirmed yet, counted the way T3 Code counts it.

    An app confirms several messages at once, except on terminal streams.
    """

    def __init__(self, ack_batch: int, *, terminal: bool) -> None:
        self._batch = 1 if terminal else ack_batch
        self._max_size = _MAX_UNCONFIRMED_TERMINAL_TEXT if terminal else None
        self._sizes: list[int] = []
        self._open = asyncio.Event()
        self._open.set()

    def _update(self) -> None:
        full = len(self._sizes) >= _MAX_UNCONFIRMED or (
            self._max_size is not None and sum(self._sizes) >= self._max_size
        )
        if full:
            self._open.clear()
        else:
            self._open.set()

    def add(self, size: int) -> None:
        self._sizes.append(size)
        self._update()

    def acknowledge(self) -> None:
        del self._sizes[: self._batch]
        self._update()

    async def wait(self) -> None:
        await self._open.wait()


class AppConnection:
    """One app's WebSocket.

    Calls about a chat go to that chat's computer. Everything else passes
    unchanged between the app and the hub's own T3 Code.
    """

    def __init__(self, hub: Hub, socket: WebSocket, *, full_access: bool) -> None:
        self.hub = hub
        self.socket = socket
        self.full_access = full_access
        batch = socket.query_params.get("ackWindow", "")
        self._ack_batch = max(1, min(int(batch), 4)) if batch.isdecimal() else 1
        self._split = "frameParts" in socket.query_params
        self._sending = asyncio.Lock()
        self._running: dict[RequestId, asyncio.Task[None]] = {}
        self._windows: dict[RequestId, _Window] = {}

    async def run(self, home: ClientConnection) -> None:
        from_app = asyncio.create_task(self._from_app(home))
        from_home = asyncio.create_task(self._from_home(home))
        try:
            await asyncio.wait({from_app, from_home}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            tasks = [from_app, from_home, *self._running.values()]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            with suppress(RuntimeError, WebSocketDisconnect):
                await self.socket.close(home.close_code or 1011, home.close_reason or "")

    async def _send_text(self, text: str) -> None:
        async with self._sending:
            for part in split_frame(text) if self._split else [text]:
                await self.socket.send_text(part)

    async def _send(self, frame: Json) -> None:
        await self._send_text(dumps(frame))

    async def _from_home(self, home: ClientConnection) -> None:
        with suppress(ConnectionClosed, WebSocketDisconnect, RuntimeError):
            async for message in home:
                await self._send_text(message if isinstance(message, str) else message.decode())

    async def _from_app(self, home: ClientConnection) -> None:
        with suppress(ConnectionClosed, WebSocketDisconnect, RuntimeError):
            while True:
                text = await self.socket.receive_text()
                received = frames(text)
                passed = [frame for frame in received if not self._take(frame)]
                if len(passed) == len(received):
                    await home.send(text)
                elif passed:
                    await home.send(dumps(passed))

    def _take(self, frame: Json) -> bool:
        """Handle a message here if it is not for the hub's own T3 Code."""
        kind = frame.get("_tag")
        if kind == "Request":
            request_id, tag = frame["id"], frame["tag"]
            work = self._answer(request_id, tag, frame.get("payload") or {})
            if work is None:
                return False
            self._windows[request_id] = _Window(self._ack_batch, terminal=tag in _TERMINAL_STREAMS)
            task = asyncio.create_task(self._serve(request_id, tag, work))
            self._running[request_id] = task
            return True
        request_id = frame.get("requestId")
        if request_id not in self._running:
            return False
        if kind == "Ack":
            self._windows[request_id].acknowledge()
        elif kind == "Interrupt":
            self._running[request_id].cancel()
        return True

    async def _serve(
        self,
        request_id: RequestId,
        tag: str,
        work: AsyncGenerator[list[Any], None] | Awaitable[Any],
    ) -> None:
        try:
            if isinstance(work, AsyncGenerator):
                async with aclosing(work) as batches:
                    async for values in batches:
                        text = dumps(chunk(request_id, values))
                        await self._windows[request_id].wait()
                        self._windows[request_id].add(len(text))
                        await self._send_text(text)
                await self._send(success(request_id))
            else:
                await self._send(success(request_id, await work))
        except asyncio.CancelledError:
            raise
        except T3Error as error:
            await self._fail(request_id, error.cause)
        except LinkLostError:
            await self._fail(
                request_id,
                [{"_tag": "Die", "defect": "Lost the chat's computer. Try again in a moment."}],
            )
        except (WebSocketDisconnect, RuntimeError):
            # The app is gone. Starlette raises RuntimeError if that happened earlier.
            pass
        except Exception:
            logger.exception("Could not answer %s", tag)
            await self._fail(
                request_id, [{"_tag": "Die", "defect": "The Celesto hub could not do this."}]
            )
        finally:
            self._running.pop(request_id, None)
            self._windows.pop(request_id, None)

    async def _fail(self, request_id: RequestId, cause: list[Json]) -> None:
        with suppress(WebSocketDisconnect, RuntimeError):
            await self._send(failure(request_id, cause))

    # -- choosing who answers ------------------------------------------------

    def _answer(
        self, request_id: RequestId, tag: str, payload: Json
    ) -> AsyncGenerator[list[Any], None] | Awaitable[Any] | None:
        hub = self.hub
        if tag in _UNAVAILABLE:
            return self._refuse(f"{_UNAVAILABLE[tag]} is not available on a Celesto hub yet.")
        merged: dict[str, Callable[[], Any]] = {
            LAUNCH: lambda: hub.launch(payload),
            SUBSCRIBE_SHELL: lambda: self._chat_list(payload),
            SUBSCRIBE_SETUP: lambda: self._setup(payload),
            CANCEL_SETUP: lambda: hub.cancel_setup(payload),
            SUBSCRIBE_TERMINALS: self._terminals,
            "orchestration.getArchivedShellSnapshot": self._archived,
            "orchestration.getThreadTitles": lambda: self._titles(payload),
            "orchestration.getThreadLinkMetadata": lambda: self._link_metadata(payload),
        }
        machine = None if tag in merged else hub.machine_for(payload)
        by_id = (
            tag == CREATE_ASSET_URL
            and machine is None
            and payload.get("resource", {}).get("_tag") == "attachment"
        )
        if tag not in merged and machine is None and not by_id and tag != DISPATCH:
            return None
        if not self.full_access:
            return self._refuse(_LIMITED_ACCESS)
        if tag in merged:
            answer: AsyncGenerator[list[Any], None] | Awaitable[Any] = merged[tag]()
            return answer
        if by_id:
            return self._attachment_url(payload)
        if machine is None:
            # The hub's own T3 Code has no chats, and must not start one next to the hub's keys.
            return self._refuse("This chat is no longer on the hub.")
        if tag == CREATE_ASSET_URL:
            return self._asset_url(machine, payload)
        if is_stream(tag):
            return hub.stream(machine, tag, payload)
        return hub.call(machine, tag, payload)

    async def _refuse(self, message: str) -> None:
        raise T3Error(message)

    async def _chat_list(self, payload: Json) -> AsyncGenerator[list[Any], None]:
        await self.hub.home_linked.wait()
        subscriber = self.hub.chats.subscribe()
        try:
            first: list[Json] = [{"kind": "snapshot", "snapshot": self.hub.chats.snapshot(ACTIVE)}]
            if payload.get("requestCompletionMarker"):
                first.append({"kind": "synchronized"})
            yield first
            while True:
                yield await subscriber.take()
        finally:
            self.hub.chats.unsubscribe(subscriber)

    async def _archived(self) -> Json:
        await self.hub.home_linked.wait()
        snapshot = self.hub.chats.snapshot(ARCHIVE)
        snapshot["threads"] = snapshot.pop("archivedThreads")
        return snapshot

    async def _titles(self, payload: Json) -> Json:
        rows = self.hub.chats.rows
        return {key: rows[key]["title"] for key in payload["threadIds"] if key in rows}

    async def _link_metadata(self, payload: Json) -> Json:
        rows = self.hub.chats.rows
        return {
            key: {"title": rows[key]["title"], "projectId": rows[key]["projectId"]}
            for key in payload["threadIds"]
            if key in rows
        }

    async def _setup(self, payload: Json) -> AsyncGenerator[list[Any], None]:
        thread_id = payload["threadId"]
        async with aclosing(self.hub.setup_progress(thread_id)) as progress:
            async for snapshot in progress:
                yield [snapshot]
        machine = self.hub.machine_for_thread(thread_id)
        if machine is not None:
            async with aclosing(self.hub.stream(machine, SUBSCRIBE_SETUP, payload)) as events:
                async for values in events:
                    yield values

    async def _terminals(self) -> AsyncGenerator[list[Any], None]:
        hub = self.hub
        sent: list[Json] | None = None

        def terminals() -> list[Json]:
            return [item for known in hub.terminals.values() for item in known.values()]

        while True:
            async with hub.terminals_changed:
                # One can change while the app receives the list before it.
                while (now := terminals()) == sent:
                    await hub.terminals_changed.wait()
            sent = now
            yield [{"type": "snapshot", "terminals": sent}]

    async def _attachment_url(self, payload: Json) -> Json:
        machine, result = await self.hub.attachment_url(payload)
        return result if machine is None else _signed_for(machine, result)

    async def _asset_url(self, machine: Machine, payload: Json) -> Json:
        return _signed_for(machine, await self.hub.call(machine, CREATE_ASSET_URL, payload))


def _signed_for(machine: Machine, result: Json) -> Json:
    """Mark a signed file address with the computer that serves it."""
    prefix, token = "/api/assets/", result["relativeUrl"].removeprefix("/api/assets/")
    return {**result, "relativeUrl": f"{prefix}hub.{machine.id}.{token}"}


class HubServer:
    def __init__(self, hub: Hub) -> None:
        self.hub = hub
        self.sessions = Sessions(hub)

    async def websocket(self, socket: WebSocket) -> None:
        full_access = await self.sessions.full_access(socket)
        query = httpx.QueryParams(
            [
                (key, value)
                for key, value in socket.query_params.multi_items()
                if key != "frameParts"
            ]
        )
        home_url = httpx.URL(self.hub.config.home_url)
        own_headers = {"host", "origin", "user-agent"}
        try:
            home = await connect(
                # T3 Code compares the browser's origin with the address that the app used.
                f"ws://{socket.headers.get('host', home_url.netloc.decode())}/ws?{query}",
                host=home_url.host,
                port=home_url.port,
                additional_headers=[
                    item for item in _forward_headers(socket) if item[0] not in own_headers
                ],
                origin=socket.headers.get("origin"),  # type: ignore[arg-type]
                user_agent_header=socket.headers.get("user-agent"),
                compression=None,
                max_size=None,
                ping_interval=None,
            )
        except InvalidStatus as refused:
            # T3 Code explains a refused connection in the response, so pass that on.
            answer = refused.response
            await socket.send_denial_response(
                Response(
                    bytes(answer.body or b""),
                    status_code=answer.status_code,
                    media_type=answer.headers.get("Content-Type"),
                )
            )
            return
        except (WebSocketException, OSError):
            logger.warning("The hub's own T3 Code did not answer")
            await socket.send_denial_response(Response("T3 Code is restarting.", status_code=503))
            return
        try:
            await socket.accept()
            await AppConnection(self.hub, socket, full_access=full_access).run(home)
        finally:
            await home.close()

    async def _pass_on(
        self, request: Request, base_url: str, path: str, headers: list[tuple[str, str]]
    ) -> httpx.Response:
        """Send a request on, streaming its body. The caller closes the response."""
        has_body = "content-length" in request.headers or "transfer-encoding" in request.headers
        if "content-length" in request.headers:
            headers = [*headers, ("content-length", request.headers["content-length"])]
        if "accept-encoding" not in request.headers:
            # Otherwise httpx asks for compression that this app did not say it can read.
            headers = [*headers, ("accept-encoding", "identity")]
        url = httpx.URL(f"{base_url}{path}", query=request.url.query.encode() or None)
        upstream = self.hub.http.build_request(
            request.method,
            url,
            headers=headers,
            content=request.stream() if has_body else None,
            timeout=httpx.Timeout(300, connect=15),
        )
        return await self.hub.http.send(upstream, stream=True)

    @staticmethod
    def _reply(upstream: httpx.Response) -> Response:
        response = StreamingResponse(
            upstream.aiter_raw(),
            status_code=upstream.status_code,
            background=BackgroundTask(upstream.aclose),
        )
        response.raw_headers = [
            (name.lower(), value)
            for name, value in upstream.headers.raw
            if name.lower().decode() not in _HOP_HEADERS - {"content-length"}
        ]
        return response

    async def http(self, request: Request) -> Response:
        try:
            return await self._http(request)
        except (httpx.HTTPError, OSError):
            return JSONResponse({"message": "T3 Code did not answer. Try again."}, 502)

    async def _http(self, request: Request) -> Response:
        path = request.url.path
        if _is_unavailable(path):
            return JSONResponse({"message": "This is not available on a Celesto hub yet."}, 404)
        signed = _SIGNED_PATH.match(path)
        if signed:
            machine = self.hub.machines.get(signed[2])
            if machine is None or not machine.awake.is_set():
                return JSONResponse({"message": "This chat's computer is asleep."}, 503)
            headers = [
                item
                for item in _forward_headers(request)
                if item[0] not in {"authorization", "cookie", "host"}
            ]
            return self._reply(
                await self._pass_on(request, machine.url, f"{signed[1]}{signed[3]}", headers)
            )
        home = await self._pass_on(
            request, self.hub.config.home_url, path, _forward_headers(request)
        )
        if path == "/api/orchestration/shell" and home.status_code == 200:
            return await self._shell(home)
        thread = _THREAD_PATH.match(path)
        if thread and request.method == "GET" and home.status_code == 404:
            # The hub's own T3 Code does not know the chats on other computers.
            machine = self.hub.machine_for_thread(thread[1])
            if machine is not None:
                await home.aclose()
                if not await self.sessions.check(request):
                    return JSONResponse({"message": _LIMITED_ACCESS}, 403)
                bounded = thread[2] == "bounded"
                return await self._thread(request, machine, thread[1], bounded=bounded)
        if path.startswith("/api/auth/websocket-ticket") and home.status_code == 200:
            await home.aread()
            await home.aclose()
            await self.sessions.remember_ticket(request, home.json()["ticket"])
            return Response(home.content, media_type="application/json")
        return self._reply(home)

    async def _shell(self, home: httpx.Response) -> Response:
        # The answer only proves that this app may read the chat list.
        await home.aclose()
        await self.hub.home_linked.wait()
        return JSONResponse(self.hub.chats.snapshot(ACTIVE), headers={"cache-control": "no-store"})

    async def _thread(
        self, request: Request, machine: Machine, thread_id: str, *, bounded: bool
    ) -> Response:
        if machine.awake.is_set():
            headers = [
                item
                for item in _forward_headers(request)
                if item[0] not in {"authorization", "cookie", "dpop", "host"}
            ]
            headers.append(("authorization", f"Bearer {machine.token}"))
            return self._reply(await self._pass_on(request, machine.url, request.url.path, headers))
        saved = self.hub.transcript(thread_id) if bounded else None
        if saved is None:
            message = "This chat's computer is asleep. Send a message to wake it."
            return JSONResponse({"message": message}, 503)
        return JSONResponse(saved, headers={"cache-control": "no-store"})


def create_app(hub: Hub) -> Starlette:
    server = HubServer(hub)

    @asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncIterator[None]:
        await hub.start()
        yield
        await hub.stop()

    methods = ["DELETE", "GET", "HEAD", "OPTIONS", "PATCH", "POST", "PUT"]
    return Starlette(
        routes=[
            WebSocketRoute("/ws", server.websocket),
            Route("/{path:path}", server.http, methods=methods),
        ],
        lifespan=lifespan,
    )
