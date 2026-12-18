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

"""The local Bazel cache proxy behind ``celesto bazel serve``.

Bazel reads ``--remote_cache=http://127.0.0.1:<port>/<owner>/<repo>``. For
each ``GET /<owner>/<repo>/{ac|cas}/<sha256>`` the proxy:

1. trades the ``celesto auth login`` API key for that repository's read-only
   cache token (``POST /v1/ci-cache/bazel/user-token``), kept until a minute
   before it expires;
2. asks the cache API ``bazel/lookup`` with that token;
3. on a hit, reads the object from its presigned storage link, in parallel
   16 MiB ranges for large objects, trading the hit's ticket at
   ``celesto/download-url`` for a fresh link when one is about to expire or
   storage refuses it;
4. for an action result, answers the hit only when every output it names is
   in the cache (``bazel/batch-lookup``), as the CI proxy does.

These are the routes and shapes of the in-VM proxy (``dataplane/ci-cache`` in
the backend). Every miss and every failure is a 404, never a 5xx: Bazel then
builds the action itself, and Bazel's circuit breaker, which counts errors,
stays closed. Uploads are refused (403); ``celesto bazel setup`` turns them off.

Other local users can reach 127.0.0.1, so every cache request must carry
a login-specific bearer credential derived from the private per-user secret
in ``~/.celesto/bazel/secret``. Bazel gets it from the credential helper, which
first checks that the program on the port is this proxy: ``/_celesto/health``
answers an HMAC of a fresh nonce under the secret, which only the owner's proxy
can compute. The proxy exits after 30 idle minutes.
"""

from __future__ import annotations

import argparse
import collections
import contextlib
import contextvars
import faulthandler
import functools
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import signal
import socketserver
import stat
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx

log = logging.getLogger("celesto.bazel.proxy")

BAZEL_DIR = Path.home() / ".celesto" / "bazel"
CACHE_API_PATH = "/v1/integrations/github/actions/cache"
CACHE_AUTH_HEADER = "X-Celesto-Cache-Auth"
HEALTH_PATH = "/_celesto/health"
STOP_PATH = "/_celesto/stop"

# Storage ranges: each piece is one ranged GET; big objects read several at once.
PIECE_BYTES = 16 * 1024 * 1024
PARALLEL_PIECES = 4
# Pieces held in memory across all requests, so many big downloads stay bounded.
PIECES_IN_FLIGHT = 16
# The CI proxy's limits: action results it checks, hashes per batch lookup.
MAX_ACTION_RESULT_BYTES = 16 * 1024 * 1024
BATCH_LOOKUP_MAX = 500
# Each cache API call that answers a GET; Bazel waits on it.
LOOKUP_TIMEOUT = 5.0
# A storage range must start answering, and keep sending, within this.
STORAGE_TIMEOUT = 30.0
# Trade for a fresh storage link when the current one has less than this left.
LINK_REFRESH_MARGIN = 15.0
# Trade for a new cache token when the current one has less than this left.
TOKEN_MARGIN = 60.0
# After a failed trade, answer misses for this long instead of trading again
# (user tokens are limited to 30 a minute).
TOKEN_FAILURE_HOLD = 30.0
IDLE_SECONDS = 30 * 60

_HASH = re.compile(r"[0-9a-f]{64}")
_NAME = re.compile(r"[A-Za-z0-9_.-]{1,100}")


# --- the per-user secret -----------------------------------------------------------


def _ensure_dir() -> Path:
    """``~/.celesto/bazel``, created 0700; a symbolic link there is refused."""
    if BAZEL_DIR.is_symlink():
        raise OSError(f"{BAZEL_DIR} is a symbolic link")
    BAZEL_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(BAZEL_DIR, 0o700)
    return BAZEL_DIR


def secret_path() -> Path:
    return BAZEL_DIR / "secret"


def load_secret(*, create: bool) -> str | None:
    """The per-user secret, created 0600 if ``create`` and it does not exist yet."""
    path = secret_path()
    if create and not path.exists():
        _ensure_dir()
        # Written whole, then linked into place: a helper starting at the same
        # moment reads either no file or the finished secret, never half of it.
        fd, temporary = tempfile.mkstemp(prefix=".secret-", dir=BAZEL_DIR)
        try:
            with os.fdopen(fd, "w", encoding="ascii") as handle:
                if os.name != "nt":
                    os.fchmod(handle.fileno(), 0o600)
                handle.write(secrets.token_urlsafe(32))
            with contextlib.suppress(FileExistsError):
                os.link(temporary, path)
        finally:
            Path(temporary).unlink(missing_ok=True)
    try:
        if path.is_symlink():
            raise OSError(f"{path} is a symbolic link")
        if os.name != "nt" and stat.S_IMODE(path.stat().st_mode) & 0o077:
            os.chmod(path, 0o600)
        value = path.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        return None
    if len(value) < 32:
        raise OSError(f"{path} does not hold a valid secret")
    return value


def proof(secret: str, nonce: str) -> str:
    """What ``/_celesto/health`` answers for ``nonce``: proves the secret without sending it."""
    return hmac.new(secret.encode(), nonce.encode(), hashlib.sha256).hexdigest()


# --- action results ----------------------------------------------------------------


class _UnusableError(ValueError):
    """An ActionResult that does not parse or names a digest no entry can have."""


def _varint(data: bytes, offset: int) -> tuple[int, int]:
    value = shift = 0
    while shift < 64:
        if offset >= len(data):
            raise _UnusableError("truncated varint")
        byte = data[offset]
        offset += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, offset
        shift += 7
    raise _UnusableError("varint too long")


def _fields(data: bytes) -> Iterator[tuple[int, int, bytes | int | None]]:
    """``(field number, wire type, value)`` for each field of a protobuf message."""
    offset = 0
    while offset < len(data):
        tag, offset = _varint(data, offset)
        field, wire = tag >> 3, tag & 7
        if field == 0:
            raise _UnusableError("field number 0")
        value: bytes | int | None
        if wire == 0:
            value, offset = _varint(data, offset)
        elif wire == 1:
            offset += 8
            value = None
        elif wire == 2:
            length, offset = _varint(data, offset)
            value = data[offset : offset + length]
            offset += length
        elif wire == 5:
            offset += 4
            value = None
        else:
            raise _UnusableError("unsupported wire type")
        if offset > len(data):
            raise _UnusableError("truncated field")
        yield field, wire, value


def _merge_digest(digest: dict[str, Any], data: bytes) -> None:
    for field, wire, value in _fields(data):
        if field == 1:
            if wire != 2 or not isinstance(value, bytes):
                raise _UnusableError("digest hash has the wrong type")
            try:
                digest["hash"] = value.decode()
            except UnicodeDecodeError:
                raise _UnusableError("digest hash is not UTF-8") from None
        elif field == 2:
            if wire != 0 or not isinstance(value, int):
                raise _UnusableError("digest size has the wrong type")
            digest["size"] = value - (1 << 64) if value >= 1 << 63 else value


def _needed(digest: dict[str, Any]) -> str | None:
    """The hash Bazel would fetch for ``digest``: None for an empty blob."""
    size = digest.get("size", 0)
    if size < 0:
        raise _UnusableError("a digest has a negative size")
    if size == 0:
        return None
    hash_ = digest.get("hash", "")
    if not _HASH.fullmatch(hash_):
        raise _UnusableError("a digest hash is not 64 lowercase hex characters")
    return str(hash_)


def action_result_digests(data: bytes, *, trees: set[str] | None = None) -> list[str]:
    """Hashes of every non-empty blob a REAPI ``ActionResult`` names.

    ``output_files[].digest`` (2.2), ``output_directories[].tree_digest``
    (3.3), ``stdout_digest`` (6) and ``stderr_digest`` (8), as the CI proxy
    reads them.
    """
    hashes: list[str] = []
    singles: dict[int, dict[str, Any]] = {}
    for field, wire, value in _fields(data):
        if field not in (2, 3, 6, 8):
            continue
        if wire != 2 or not isinstance(value, bytes):
            raise _UnusableError("action result field has the wrong type")
        if field in (6, 8):
            _merge_digest(singles.setdefault(field, {}), value)
            continue
        nested: dict[str, Any] | None = None
        for inner, inner_wire, inner_value in _fields(value):
            if inner != field:
                continue
            if inner_wire != 2 or not isinstance(inner_value, bytes):
                raise _UnusableError("digest field has the wrong type")
            nested = nested if nested is not None else {}
            _merge_digest(nested, inner_value)
        if nested is not None and (needed := _needed(nested)):
            hashes.append(needed)
            if field == 3 and trees is not None:
                trees.add(needed)
    for field in (6, 8):
        if field in singles and (needed := _needed(singles[field])):
            hashes.append(needed)
    return hashes


def _messages(data: bytes, *numbers: int) -> Iterator[bytes]:
    for field, wire, value in _fields(data):
        if field in numbers:
            if wire != 2 or not isinstance(value, bytes):
                raise _UnusableError("tree field has the wrong type")
            yield value


def _tree_files(data: bytes) -> Iterator[str]:
    for directory in _messages(data, 1, 2):  # Tree.root and Tree.children
        for node in _messages(directory, 1):  # Directory.files
            digest: dict[str, Any] = {}
            for value in _messages(node, 2):
                _merge_digest(digest, value)
            if needed := _needed(digest):
                yield needed


# --- the cache API and storage ---------------------------------------------------------


class Miss(Exception):  # noqa: N818 - a cache miss, not an error
    """Answer 404: Bazel builds the action itself."""


@dataclass
class _Token:
    value: str
    expires_at: float
    base_url: str


class _Download:
    """One hit's storage object, with a link that is renewed before it expires."""

    def __init__(self, details: dict[str, Any]) -> None:
        url = details.get("url")
        size = details.get("sizeBytes")
        if isinstance(size, str) and size.isdigit():
            size = int(size)
        entry_id = details.get("entryId")
        expires_in = details.get("expiresIn")
        if (
            not isinstance(url, str)
            or not url
            or not isinstance(size, int)
            or isinstance(size, bool)
            or size <= 0
            or not isinstance(entry_id, str | int)
            or isinstance(entry_id, bool)
        ):
            raise Miss("hit without usable download details")
        ticket = details.get("ticket")
        self.url = url
        self.size = size
        self.entry_id = str(entry_id)
        self.ticket = ticket if isinstance(ticket, str) else ""
        lifetime = float(expires_in) if isinstance(expires_in, int | float) else 60.0
        self.link_expires = time.monotonic() + lifetime
        self.lock = threading.Lock()


# Propagate the authorized login to range workers too, since a signed URL
# refresh may need a new cache token after the saved login has changed.
_request_login = contextvars.ContextVar[tuple[str, str] | None]("request_login", default=None)


class CacheClient:
    """Calls the cache API and storage for the proxy, with one cache token per repository."""

    def __init__(self) -> None:
        from celesto.cli import bazel

        self.http = bazel.http_client(
            follow_redirects=False,
            limits=httpx.Limits(max_connections=256, max_keepalive_connections=64),
        )
        self._lock = threading.Lock()
        # Keyed by (API key, API URL, repository): a new login never reuses an old login's token.
        self._tokens: dict[tuple[str, str, str], _Token] = {}
        self._token_locks: dict[tuple[str, str, str], threading.Lock] = {}
        self._failed: dict[tuple[str, str, str], float] = {}

    def close(self) -> None:
        self.http.close()

    def token(self, repository: str, *, stale: str | None = None) -> _Token:
        """The repository's cache token for the current login.

        A new one if it is near its end or is ``stale``. The login is read on
        every call, so a new 'celesto auth login', or a logout, applies at once.
        """
        from celesto.cli import bazel

        # No Bazel-specific login: this is the API key from 'celesto auth login'
        # (or CELESTO_API_KEY), traded below for a short-lived read-only token
        # because the cache API routes accept only cache tokens.
        try:
            api_key, base_url = bazel.celesto_api_key()
        except bazel.BazelError as exc:
            raise Miss(str(exc)) from None
        if (api_key, base_url) != _request_login.get():
            raise Miss("login changed during request")
        key = (api_key, base_url, repository)
        with self._lock:
            lock = self._token_locks.setdefault(key, threading.Lock())
        with lock:
            current = self._tokens.get(key)
            if (
                current is not None
                and current.value != stale
                and current.expires_at - bazel._now() > TOKEN_MARGIN
            ):
                return current
            if time.monotonic() < self._failed.get(key, 0.0):
                raise Miss("cache token unavailable")
            try:
                issued = bazel.cache_token(
                    repository, bazel._Budget(LOOKUP_TIMEOUT * 2), login=(api_key, base_url)
                )
            except bazel.BazelError as exc:
                self._failed[key] = time.monotonic() + TOKEN_FAILURE_HOLD
                log.warning("no cache token for %s: %s", repository, exc)
                raise Miss(str(exc)) from None
            token = _Token(issued["token"], issued["expires_at"], base_url)
            self._tokens[key] = token
            self._failed.pop(key, None)
            return token

    def call(self, repository: str, route: str, body: dict[str, Any]) -> dict[str, Any]:
        """POST ``body`` to a cache API route with the repository's token.

        A token the API no longer accepts (401, or ``X-Celesto-Cache-Auth:
        invalid`` on a refusal it answers with 200) is traded again once.
        """
        token = self.token(repository)
        for attempt in range(2):
            try:
                response = self.http.post(
                    f"{token.base_url}{CACHE_API_PATH}/{route}",
                    json=body,
                    headers={"Authorization": f"Bearer {token.value}"},
                    timeout=LOOKUP_TIMEOUT,
                )
            except httpx.HTTPError as exc:
                raise Miss(f"{route} failed ({type(exc).__name__})") from None
            auth = response.headers.get(CACHE_AUTH_HEADER, "").strip().lower()
            if response.status_code == 401 or auth == "invalid":
                if attempt == 0:
                    token = self.token(repository, stale=token.value)
                    continue
                break
            if auth == "gateway":
                raise Miss(f"{route} does not accept laptop cache tokens on this Celesto API")
            if not response.is_success:
                raise Miss(f"{route} answered HTTP {response.status_code}")
            try:
                answer = response.json()
            except ValueError:
                raise Miss(f"{route} answered something that is not JSON") from None
            if not isinstance(answer, dict):
                raise Miss(f"{route} answered something that is not an object")
            return answer
        raise Miss(f"{route} refused a new cache token")

    def lookup(self, repository: str, area: str, hash_: str) -> _Download | None:
        """The hit's download, or None for an empty object; Miss when there is none."""
        answer = self.call(repository, "bazel/lookup", {"area": area, "hash": hash_})
        if answer.get("hit") is not True:
            raise Miss("not in the cache")
        details = answer.get("download")
        if not isinstance(details, dict):
            raise Miss("hit without download details")
        if details.get("sizeBytes") in (0, "0"):
            return None
        return _Download(details)

    def all_present(self, repository: str, hashes: list[str]) -> bool:
        """Whether every hash is in the cache; Miss when the check itself fails."""
        wanted = list(dict.fromkeys(hashes))
        for start in range(0, len(wanted), BATCH_LOOKUP_MAX):
            chunk = wanted[start : start + BATCH_LOOKUP_MAX]
            answer = self.call(repository, "bazel/batch-lookup", {"hashes": chunk})
            hits = answer.get("hits")
            if answer.get("ok") is not True or not isinstance(hits, list):
                raise Miss("batch lookup refused")
            if not set(chunk) <= set(hits):
                return False
        return True

    def _refresh_link(self, repository: str, download: _Download, used: str) -> None:
        with download.lock:
            if download.url != used:
                return  # another piece refreshed it already
            answer = self.call(
                repository,
                "celesto/download-url",
                {"entryId": download.entry_id, "ticket": download.ticket},
            )
            url, expires_in = answer.get("url"), answer.get("expiresIn")
            if not isinstance(url, str) or not url:
                raise Miss("storage link refresh refused")
            download.url = url
            lifetime = float(expires_in) if isinstance(expires_in, int | float) else 60.0
            download.link_expires = time.monotonic() + lifetime

    def piece(self, repository: str, download: _Download, start: int, end: int) -> bytes:
        """Bytes ``start``..``end`` (inclusive) of the object."""
        for attempt in range(2):
            url = download.url
            if download.link_expires - time.monotonic() < LINK_REFRESH_MARGIN:
                self._refresh_link(repository, download, url)
                url = download.url
            try:
                with self.http.stream(
                    "GET",
                    url,
                    headers={"Range": f"bytes={start}-{end}", "Accept-Encoding": "identity"},
                    timeout=httpx.Timeout(STORAGE_TIMEOUT),
                ) as response:
                    status = response.status_code
                    whole = start == 0 and end == download.size - 1
                    if status == 206 or (status == 200 and whole):
                        expected = end - start + 1
                        data = bytearray()
                        for chunk in response.iter_raw():
                            if len(data) + len(chunk) > expected:
                                raise Miss("storage answered too many bytes")
                            data.extend(chunk)
                        if len(data) != expected:
                            raise Miss("storage answered the wrong number of bytes")
                        return bytes(data)
                    if status not in (400, 401, 403) or attempt:
                        raise Miss(f"storage answered HTTP {status}")
            except httpx.HTTPError as exc:
                raise Miss(f"storage read failed ({type(exc).__name__})") from None
            self._refresh_link(repository, download, url)
        raise Miss("storage refused a fresh link")


# --- the HTTP server ---------------------------------------------------------------------


class ProxyServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 256

    def __init__(self, port: int, secret: str, *, idle_seconds: float = IDLE_SECONDS) -> None:
        from celesto.cli import bazel  # the health check uses it; load it before listening

        super().__init__(("127.0.0.1", port), _Handler, bind_and_activate=False)
        self.secret = secret
        self.login_fingerprint = bazel.login_fingerprint
        self.client = CacheClient()
        self.pieces = ThreadPoolExecutor(max_workers=PIECES_IN_FLIGHT, thread_name_prefix="piece")
        self.piece_slots = threading.BoundedSemaphore(PIECES_IN_FLIGHT)
        self.idle_seconds = idle_seconds
        self._activity = threading.Lock()
        self._active = 0
        self._last = time.monotonic()
        self._stopping = threading.Event()
        # Listen only once ready: the helper waits a short time for an answer.
        try:
            self.server_bind()
            self.server_activate()
        except BaseException:
            self.server_close()
            self.pieces.shutdown(wait=False)
            raise

    def server_bind(self) -> None:
        # HTTPServer.server_bind looks up the host's full name (socket.getfqdn),
        # a reverse DNS lookup that can hang for minutes, as on macOS CI runners.
        # The name is only used in CGI variables, so skip the lookup.
        socketserver.TCPServer.server_bind(self)
        self.server_name = "127.0.0.1"
        self.server_port = self.port

    @property
    def port(self) -> int:
        return int(self.server_address[1])

    @contextmanager
    def busy(self) -> Iterator[None]:
        with self._activity:
            self._active += 1
        try:
            yield
        finally:
            with self._activity:
                self._active -= 1
                self._last = time.monotonic()

    def idle_for(self) -> float:
        with self._activity:
            return 0.0 if self._active else time.monotonic() - self._last

    def stop(self) -> None:
        """Stop serving; safe from any thread but the one in ``serve_forever``."""
        if not self._stopping.is_set():
            self._stopping.set()
            threading.Thread(target=self.shutdown, daemon=True).start()

    def run(self) -> None:
        """Serve until stopped, or idle for ``idle_seconds``."""

        def watch() -> None:
            step = max(0.05, min(30.0, self.idle_seconds / 4))
            while not self._stopping.wait(step):
                if self.idle_for() >= self.idle_seconds:
                    log.info("idle for %d seconds; exiting", int(self.idle_seconds))
                    self.stop()

        threading.Thread(target=watch, daemon=True).start()
        try:
            self.serve_forever(poll_interval=0.2)
        finally:
            self.pieces.shutdown(wait=False, cancel_futures=True)
            self.client.close()
            self.server_close()


class _Handler(BaseHTTPRequestHandler):
    server: ProxyServer
    protocol_version = "HTTP/1.1"
    timeout = 120  # an idle keep-alive connection
    server_version = "celesto-bazel-proxy"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        log.debug("%s " + format, self.address_string(), *args)

    def _empty(self, status: int) -> None:
        self.send_response(status)
        if self.close_connection:
            self.send_header("Connection", "close")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _authorized(self, *, control: bool = False) -> bool:
        from celesto.cli import bazel

        presented = self.headers.get("Authorization", "")
        secret = self.server.secret
        if not control:
            try:
                login = bazel.celesto_api_key()
            except bazel.BazelError:
                login = None
            _request_login.set(login)
            fingerprint = bazel._derive_fingerprint(secret, *login) if login else ""
            secret = bazel.cache_credential(secret, fingerprint)
        expected = f"Bearer {secret}"
        if hmac.compare_digest(presented.encode(), expected.encode()):
            return True
        self._empty(401)
        return False

    def do_GET(self) -> None:  # noqa: N802
        parts = urlsplit(self.path)
        if parts.path == HEALTH_PATH:
            # Not activity: a status check must not keep an idle proxy alive.
            nonce = parse_qs(parts.query).get("nonce", [""])[0][:128]
            body = json.dumps(
                {
                    "proof": proof(self.server.secret, nonce),
                    "pid": os.getpid(),
                    "login": self.server.login_fingerprint(self.server.secret),
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        with self.server.busy():
            if not self._authorized():
                return
            segments = parts.path.split("/")
            if (
                len(segments) != 5
                or segments[0]
                or not all(_NAME.fullmatch(name) for name in segments[1:3])
                or segments[3] not in ("ac", "cas")
                or not _HASH.fullmatch(segments[4])
            ):
                self._empty(404)
                return
            _blank, owner, repo, area, hash_ = segments
            self._serve(f"{owner}/{repo}", area, hash_)

    def do_PUT(self) -> None:  # noqa: N802
        # Uploads are always refused. Answer before reading any of the body and
        # close the connection, so no one can hold a thread by sending it slowly.
        self.close_connection = True
        if self._authorized():
            self._empty(403)

    def do_POST(self) -> None:  # noqa: N802
        with self.server.busy():
            if urlsplit(self.path).path != STOP_PATH:
                self._empty(404)
                return
            if self._authorized(control=True):
                self._empty(200)
                log.info("stop requested")
                self.server.stop()

    def _serve(self, repository: str, area: str, hash_: str) -> None:
        try:
            download = self.server.client.lookup(repository, area, hash_)
            if download is None:
                self._send_head(0)
            elif area == "ac":
                with self.server.piece_slots:
                    self._serve_action_result(repository, download)
            else:
                self._stream(repository, download)
        except Miss as exc:
            log.debug("miss %s/%s/%s: %s", repository, area, hash_, exc)
            self._empty(404)
        except Exception:  # never a 5xx: Bazel's circuit breaker counts them
            log.exception("failed %s/%s/%s; answering a miss", repository, area, hash_)
            self._empty(404)

    def _send_head(self, size: int) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(size))
        self.end_headers()

    def _serve_action_result(self, repository: str, download: _Download) -> None:
        if download.size > MAX_ACTION_RESULT_BYTES:
            raise Miss("action result too large to check")
        data = self.server.client.piece(repository, download, 0, download.size - 1)
        try:
            trees: set[str] = set()
            hashes = action_result_digests(data, trees=trees)
            for tree in trees:
                self._check_tree(repository, tree)
        except _UnusableError as exc:
            raise Miss(f"unusable action result: {exc}") from None
        if not self.server.client.all_present(repository, hashes):
            raise Miss("an output of the action result is no longer cached")
        self._send_head(len(data))
        self.wfile.write(data)

    def _check_tree(self, repository: str, hash_: str) -> None:
        client = self.server.client
        tree = client.lookup(repository, "cas", hash_)
        if tree is None or tree.size > PIECE_BYTES:
            raise Miss("invalid or oversized output tree")
        # Never wait for a second slot while holding the action result.
        if not self.server.piece_slots.acquire(blocking=False):
            raise Miss("no capacity to check output tree")
        try:
            data = client.piece(repository, tree, 0, tree.size - 1)
            if not client.all_present(repository, list(_tree_files(data))):
                raise Miss("a file in the output tree is no longer cached")
        finally:
            self.server.piece_slots.release()

    def _stream(self, repository: str, download: _Download) -> None:
        """Send the object, reading up to PARALLEL_PIECES ranges at once.

        The first range is read before the 200 is sent, so a hit whose object
        is gone is still a clean 404. A failure after that closes the
        connection; Bazel sees a short body and builds the action itself.

        A slot of ``piece_slots`` is held from a range's request until its
        bytes are sent, which bounds the memory all downloads use. A request
        waits for a slot only while it holds none, so downloads cannot
        deadlock each other.
        """
        server, client = self.server, self.server.client
        slots = server.piece_slots
        ranges = [
            (start, min(start + PIECE_BYTES, download.size) - 1)
            for start in range(0, download.size, PIECE_BYTES)
        ]
        window: collections.deque[Future[bytes]] = collections.deque()
        following = 0

        def fill() -> None:
            nonlocal following
            while following < len(ranges) and len(window) < PARALLEL_PIECES:
                if not slots.acquire(blocking=not window):
                    return
                try:
                    read = functools.partial(client.piece, repository, download, *ranges[following])
                    future = server.pieces.submit(contextvars.copy_context().run, read)
                except BaseException:
                    slots.release()
                    raise
                window.append(future)
                following += 1

        def abandon() -> None:
            while window:
                future = window.popleft()
                if future.cancel():
                    slots.release()
                else:
                    future.add_done_callback(lambda _done: slots.release())

        def take() -> bytes:
            future = window.popleft()
            try:
                return future.result()
            except BaseException:
                slots.release()
                abandon()
                raise

        fill()
        data = take()  # on failure, take() has already released every slot
        held = True  # whether this request still holds the slot of ``data``
        try:
            self._send_head(download.size)
            while True:
                try:
                    self.wfile.write(data)
                finally:
                    data = b""
                    held = False
                    slots.release()
                if not window and following == len(ranges):
                    return
                fill()
                data = take()
                held = True
        except Exception as exc:
            log.warning("stopped sending entry %s: %s", download.entry_id, exc)
            self.close_connection = True
        finally:
            # Bazel can hang up at any point, even before the head is sent.
            if held:
                slots.release()
            abandon()


def serve(port: int, *, idle_seconds: float = IDLE_SECONDS) -> int:
    """Run the proxy in the foreground until it is stopped or idle. Returns an exit status."""
    try:
        secret = load_secret(create=True)
    except OSError as exc:
        print(
            f"Could not use {BAZEL_DIR} ({exc}). Make it a folder you own, then retry.",
            file=sys.stderr,
        )
        return 1
    assert secret is not None
    try:
        server = ProxyServer(port, secret, idle_seconds=idle_seconds)
    except OSError as exc:
        print(
            f"Could not listen on 127.0.0.1:{port} ({exc.strerror or exc}). Another program "
            "may be using the port; pick another with 'celesto bazel setup --port PORT --write'.",
            file=sys.stderr,
        )
        return 1
    log.info("serving the Celesto Bazel cache on http://127.0.0.1:%d (pid %d)", port, os.getpid())
    server.run()
    return 0


def main(argv: list[str] | None = None) -> int:
    """``python -m celesto.cli.bazel_proxy``: how the helper starts the proxy in the background."""
    parser = argparse.ArgumentParser(prog="celesto-bazel-proxy")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--idle-timeout", type=float, default=IDLE_SECONDS)
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stderr
    )
    if hasattr(faulthandler, "register") and hasattr(signal, "SIGUSR1"):
        # 'kill -USR1 <pid>' writes every thread's stack to serve.log.
        faulthandler.register(signal.SIGUSR1, file=sys.stderr, all_threads=True)
    log.info("starting on port %d (pid %d)", args.port, os.getpid())
    return serve(args.port, idle_seconds=args.idle_timeout)


if __name__ == "__main__":
    sys.exit(main())
