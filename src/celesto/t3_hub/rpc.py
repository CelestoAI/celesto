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

"""T3 Code's WebSocket calls: JSON frames, and a client for the hub's own calls."""

from __future__ import annotations

import asyncio
import itertools
import json
from collections.abc import AsyncGenerator
from contextlib import aclosing, suppress
from typing import Any
from urllib.parse import urlencode

import httpx
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import WebSocketException

from celesto.exceptions import CelestoError

Json = dict[str, Any]
# T3 Code ignores a reply unless its number has the same type as the request's.
RequestId = int | str
ORCHESTRATION_PROTOCOL = 2

# Calls that keep sending values until the client stops them.
_STREAMS = {
    "cloud.installRelayClient",
    "git.runStackedAction",
    "orchestration.searchThreadStream",
    "scheduledTasks.listWebhookDeliveries",
    "server.getDatabaseStorage",
    "server.getStorageCleanupReport",
    "server.updateServerWithProgress",
    "terminal.attach",
    "terminal.observe",
    "workflows.counts",
}
# These do something once, so they must not be sent again after a reconnect.
_ONE_SHOT_STREAMS = {
    "cloud.installRelayClient",
    "git.runStackedAction",
    "orchestration.searchThreadStream",
    "server.updateServerWithProgress",
}


def is_stream(tag: str) -> bool:
    return tag in _STREAMS or tag.rsplit(".", 1)[-1].startswith("subscribe")


def can_resume(tag: str) -> bool:
    return is_stream(tag) and tag not in _ONE_SHOT_STREAMS


class T3Error(CelestoError):
    """T3 Code refused a call. `cause` is its error, ready to pass to a client."""

    def __init__(self, message: str, cause: list[Json] | None = None) -> None:
        super().__init__(message)
        self.cause = cause or [{"_tag": "Die", "defect": message}]


class LinkLostError(CelestoError):
    """The connection to a T3 Code server closed."""


def dumps(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def frames(text: str | bytes) -> list[Json]:
    value = json.loads(text)
    return value if isinstance(value, list) else [value]


def request_frame(request_id: RequestId, tag: str, payload: Any) -> Json:
    return {"_tag": "Request", "id": request_id, "tag": tag, "payload": payload, "headers": []}


def chunk(request_id: RequestId, values: list[Any]) -> Json:
    return {"_tag": "Chunk", "requestId": request_id, "values": values}


def success(request_id: RequestId, value: Any = None) -> Json:
    return {
        "_tag": "Exit",
        "requestId": request_id,
        "exit": {"_tag": "Success", "value": value},
    }


def failure(request_id: RequestId, cause: list[Json]) -> Json:
    return {
        "_tag": "Exit",
        "requestId": request_id,
        "exit": {"_tag": "Failure", "cause": cause},
    }


def failure_message(cause: Any) -> str:
    """The readable part of a T3 Code error."""
    for reason in cause if isinstance(cause, list) else [cause]:
        if not isinstance(reason, dict):
            continue
        detail = reason.get("error", reason.get("defect"))
        if isinstance(detail, dict) and isinstance(detail.get("message"), str):
            return str(detail["message"])
        if isinstance(detail, str):
            return detail
    return "T3 Code could not finish this request."


async def open_socket(http: httpx.AsyncClient, base_url: str, token: str) -> ClientConnection:
    """Open T3 Code's RPC socket with a one-use ticket bought with `token`."""
    response = await http.post(
        f"{base_url}/api/auth/websocket-ticket/rpc", headers={"authorization": f"Bearer {token}"}
    )
    if response.status_code != 200:
        raise T3Error(f"T3 Code refused the hub's connection (HTTP {response.status_code}).")
    query = {
        "wsTicket": response.json()["ticket"],
        "orchestrationProtocol": str(ORCHESTRATION_PROTOCOL),
    }
    scheme, rest = base_url.split("://", 1)
    return await connect(
        f"{'wss' if scheme == 'https' else 'ws'}://{rest}/ws?{urlencode(query)}",
        max_size=None,
        open_timeout=15,
        # The hub talks to a busy one- or two-core computer; do not drop it too eagerly.
        ping_interval=20,
        ping_timeout=60,
    )


class T3Link:
    """The hub's own connection to one T3 Code server."""

    def __init__(self, http: httpx.AsyncClient, base_url: str, token: str) -> None:
        self.http = http
        self.base_url = base_url
        self.token = token
        self.closed = asyncio.Event()
        self._socket: ClientConnection | None = None
        self._reader: asyncio.Task[None] | None = None
        self._ids = itertools.count(1)
        self._waiting: dict[RequestId | None, asyncio.Queue[Json | None]] = {}

    async def open(self) -> T3Link:
        self._socket = await open_socket(self.http, self.base_url, self.token)
        self._reader = asyncio.create_task(self._read(self._socket))
        return self

    async def _read(self, socket: ClientConnection) -> None:
        try:
            async for text in socket:
                for frame in frames(text):
                    waiting = self._waiting.get(frame.get("requestId"))
                    if waiting is not None:
                        waiting.put_nowait(frame)
        except (WebSocketException, OSError, ValueError):
            # The connection is lost. Every waiting call learns that below.
            pass
        finally:
            self.closed.set()
            for waiting in self._waiting.values():
                waiting.put_nowait(None)

    async def _send(self, frame: Json) -> None:
        if self._socket is None or self.closed.is_set():
            raise LinkLostError("The connection to T3 Code closed.")
        try:
            await self._socket.send(dumps(frame))
        except (WebSocketException, OSError):
            raise LinkLostError("The connection to T3 Code closed.") from None

    async def _frames(self, tag: str, payload: Any) -> AsyncGenerator[Json, None]:
        request_id = next(self._ids)
        inbox: asyncio.Queue[Json | None] = asyncio.Queue()
        self._waiting[request_id] = inbox
        finished = False
        try:
            await self._send(request_frame(request_id, tag, payload))
            while True:
                frame = await inbox.get()
                if frame is None:
                    finished = True
                    raise LinkLostError("The connection to T3 Code closed.")
                finished = frame["_tag"] == "Exit"
                yield frame
                if finished:
                    return
                await self._send({"_tag": "Ack", "requestId": request_id})
        finally:
            self._waiting.pop(request_id, None)
            if not finished and not self.closed.is_set():
                with suppress(LinkLostError):
                    await self._send({"_tag": "Interrupt", "requestId": request_id})

    async def call(self, tag: str, payload: Any, *, timeout: float = 30) -> Any:
        async with asyncio.timeout(timeout), aclosing(self._frames(tag, payload)) as received:
            async for frame in received:
                if frame["_tag"] == "Exit":
                    return self._value(frame)
        raise LinkLostError("The connection to T3 Code closed.")

    async def stream(self, tag: str, payload: Any) -> AsyncGenerator[list[Any], None]:
        """Yield each batch of values. T3 Code sends more once a batch is handled."""
        async with aclosing(self._frames(tag, payload)) as received:
            async for frame in received:
                if frame["_tag"] == "Exit":
                    self._value(frame)
                    return
                yield frame.get("values", [])

    @staticmethod
    def _value(frame: Json) -> Any:
        result = frame["exit"]
        if result["_tag"] == "Success":
            return result.get("value")
        raise T3Error(failure_message(result.get("cause")), result.get("cause"))

    async def get(self, path: str, **query: str) -> Any:
        response = await self.http.get(
            f"{self.base_url}{path}",
            params=query,
            headers={
                "authorization": f"Bearer {self.token}",
                "x-t3-orchestration-protocol": str(ORCHESTRATION_PROTOCOL),
            },
            timeout=60,
        )
        if response.status_code != 200:
            raise T3Error(f"T3 Code returned HTTP {response.status_code}.")
        return response.json()

    async def close(self) -> None:
        self.closed.set()
        if self._socket is not None:
            await self._socket.close()
        if self._reader is not None:
            await asyncio.gather(self._reader, return_exceptions=True)
