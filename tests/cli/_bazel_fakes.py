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

"""A fake Celesto API and R2 for the Bazel cache proxy and helper tests.

The routes and shapes follow the backend: ``/v1/ci-cache/bazel/user-token``
takes the API key; the cache routes under ``/v1/integrations/github/actions/cache``
take the cache token; storage links are presigned, expire, and serve ranges.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

API_KEY = "celesto_sk_test"
CACHE_API = "/v1/integrations/github/actions/cache"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _field(number: int, payload: bytes) -> bytes:
    return _varint(number << 3 | 2) + _varint(len(payload)) + payload


def digest(data: bytes) -> bytes:
    """A REAPI ``Digest`` message for ``data``."""
    return _field(1, sha(data).encode()) + _varint(2 << 3) + _varint(len(data))


def action_result(
    outputs: list[bytes], *, tree: bytes | None = None, stdout: bytes | None = None
) -> bytes:
    """A REAPI ``ActionResult`` naming ``outputs`` as output files."""
    message = b""
    for index, output in enumerate(outputs):
        path = _field(1, f"out{index}".encode())
        message += _field(2, path + _field(2, digest(output)))
    if tree is not None:
        message += _field(3, _field(1, b"dir") + _field(3, digest(tree)))
    if stdout is not None:
        message += _field(6, digest(stdout))
    return message


Answer = tuple[int, dict[str, Any], dict[str, str]]
REFUSALS: dict[str, dict[str, Any]] = {
    "bazel/lookup": {"hit": False, "download": None},
    "bazel/batch-lookup": {"ok": False, "hits": []},
    "celesto/download-url": {"url": "", "expiresIn": 0},
}


class FakeCelesto:
    """The cache API, the user-token route and R2, on one local port."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.api_keys = {API_KEY}
        self.trade_keys: list[str] = []  # the API key of each trade
        self.objects: dict[tuple[str, str], bytes] = {}  # (area, hash) -> bytes
        self.tokens: set[str] = set()
        self.trades: list[str] = []  # repositories
        self.calls: list[tuple[str, dict[str, Any]]] = []  # (route, body)
        self.ranges: list[tuple[str, str]] = []  # (entry id, Range header)
        self.link_lifetime = 60  # expiresIn the API reports
        self.link_valid_seconds = 3600.0  # how long storage accepts a link
        self.lookup_links_dead = False  # storage refuses links from lookup, not refreshed ones
        self.refresh_refused = False  # download-url answers its refusal
        self.gone: set[str] = set()  # hashes storage no longer has
        self.api_status: int | None = None  # answer every cache API call with this
        self.gateway_only = False  # an API without backend #1676: laptop tokens refused
        self.storage_delay = 0.0
        self.max_parallel_ranges = 0
        self._ranges_now = 0
        self._links: dict[str, tuple[str, float]] = {}  # signature -> (entry id, deadline)
        self._entries: dict[str, tuple[str, str]] = {}  # entry id -> (area, hash)
        self._counter = 0
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send(
                self, status: int, body: bytes = b"", ctype: str = "application/json"
            ) -> None:
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:  # noqa: N802
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                body = json.loads(raw or b"{}")
                path = urlsplit(self.path).path
                auth = self.headers.get("Authorization", "").removeprefix("Bearer ")
                status, answer, headers = fake.post(path, auth, body)
                payload = json.dumps(answer).encode()
                self.send_response(status)
                for name, value in {"Content-Type": "application/json", **headers}.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self) -> None:  # noqa: N802
                parts = urlsplit(self.path)
                match = re.fullmatch(r"/r2/(\d+)", parts.path)
                if not match:
                    self._send(404)
                    return
                signature = parse_qs(parts.query).get("sig", [""])[0]
                status, data, headers = fake.storage(
                    match[1], signature, self.headers.get("Range", "")
                )
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        ThreadingHTTPServer.request_queue_size = 256  # many parallel ranges at once
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def add(self, area: str, data: bytes) -> str:
        """Store ``data`` in the cache; returns its hash."""
        hash_ = sha(data)
        self.objects[(area, hash_)] = data
        return hash_

    def routes(self) -> list[str]:
        return [route for route, _body in self.calls]

    def _next(self) -> int:
        self._counter += 1
        return self._counter

    def _link(self, entry_id: str, *, dead: bool = False) -> str:
        signature = f"s{self._next()}"
        valid = 0.0 if dead else self.link_valid_seconds
        self._links[signature] = (entry_id, time.monotonic() + valid)
        return f"{self.base_url}/r2/{entry_id}?sig={signature}"

    def post(self, path: str, auth: str, body: dict[str, Any]) -> Answer:
        status, answer, *headers = self._post(path, auth, body)
        return status, answer, headers[0] if headers else {}

    def _post(self, path: str, auth: str, body: dict[str, Any]) -> tuple[Any, ...]:
        with self.lock:
            if path == "/v1/ci-cache/bazel/user-token":
                if auth not in self.api_keys:
                    return 401, {"detail": "Invalid API key"}
                token = f"cache-{self._next()}"
                self.tokens.add(token)
                self.trades.append(body["repository"])
                self.trade_keys.append(auth)
                expires = datetime.fromtimestamp(time.time() + 3600, UTC).isoformat()
                return 200, {
                    "token": token,
                    "level": "read",
                    "repository": body["repository"],
                    "expiresAt": expires,
                    "expiresIn": 3600,
                }
            if not path.startswith(CACHE_API + "/"):
                return 404, {}
            route = path.removeprefix(CACHE_API + "/")
            self.calls.append((route, body))
            if self.api_status is not None:
                return self.api_status, {}
            if auth not in self.tokens:
                # Like the API (backend #1676): a refusal with 200 and the header.
                return 200, REFUSALS[route], {"X-Celesto-Cache-Auth": "invalid"}
            if self.gateway_only:
                return 200, REFUSALS[route], {"X-Celesto-Cache-Auth": "gateway"}
            if route == "bazel/lookup":
                data = self.objects.get((body["area"], body["hash"]))
                if data is None:
                    return 200, {"hit": False, "download": None}
                entry_id = str(self._next())
                self._entries[entry_id] = (body["area"], body["hash"])
                return 200, {
                    "hit": True,
                    "download": {
                        "entryId": entry_id,
                        "sizeBytes": str(len(data)),
                        "url": self._link(entry_id, dead=self.lookup_links_dead),
                        "expiresIn": self.link_lifetime,
                        "ticket": f"ticket-{entry_id}",
                    },
                }
            if route == "bazel/batch-lookup":
                present = [h for h in body["hashes"] if ("cas", h) in self.objects]
                return 200, {"ok": True, "hits": sorted(present)}
            if route == "celesto/download-url":
                entry_id = str(body["entryId"])
                if (
                    self.refresh_refused
                    or body.get("ticket") != f"ticket-{entry_id}"
                    or entry_id not in self._entries
                ):
                    return 200, {"url": "", "expiresIn": 0}
                return 200, {"url": self._link(entry_id), "expiresIn": self.link_lifetime}
            return 404, {}

    def storage(
        self, entry_id: str, signature: str, range_header: str
    ) -> tuple[int, bytes, dict[str, str]]:
        with self.lock:
            self.ranges.append((entry_id, range_header))
            link = self._links.get(signature)
            if link is None or link[0] != entry_id or link[1] < time.monotonic():
                return 403, b"<Error>expired</Error>", {}
            key = self._entries[entry_id]
            data = None if key[1] in self.gone else self.objects.get(key)
            self._ranges_now += 1
            self.max_parallel_ranges = max(self.max_parallel_ranges, self._ranges_now)
        try:
            time.sleep(self.storage_delay)
            if data is None:
                return 404, b"", {}
            match = re.fullmatch(r"bytes=(\d+)-(\d+)", range_header)
            if not match:
                return 200, data, {}
            start, end = int(match[1]), min(int(match[2]), len(data) - 1)
            if start >= len(data):
                return 416, b"", {}
            return (
                206,
                data[start : end + 1],
                {"Content-Range": f"bytes {start}-{end}/{len(data)}"},
            )
        finally:
            with self.lock:
                self._ranges_now -= 1
