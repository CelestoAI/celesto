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

"""The local Bazel cache proxy, over HTTP, against a fake Celesto API and R2."""

from __future__ import annotations

import contextlib
import os
import secrets
import socket
import stat
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
import pytest

from celesto.cli import _credentials, bazel_proxy
from tests.cli._bazel_fakes import API_KEY, Answer, FakeCelesto, action_result, sha

REPO = "CelestoAI/celesto"
SECRET = secrets.token_urlsafe(32)


@pytest.fixture
def fake() -> Iterator[FakeCelesto]:
    server = FakeCelesto()
    yield server
    server.close()


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(bazel_proxy, "BAZEL_DIR", tmp_path / "home" / ".celesto" / "bazel")
    monkeypatch.setattr(
        _credentials, "CREDENTIALS_PATH", tmp_path / "home" / ".celesto" / "credentials"
    )
    monkeypatch.delenv("CELESTO_API_KEY", raising=False)


class Running:
    def __init__(self, server: bazel_proxy.ProxyServer, thread: threading.Thread) -> None:
        self.server = server
        self.thread = thread
        self.url = f"http://127.0.0.1:{server.port}"

    def get(self, path: str, secret: str | None = SECRET) -> httpx.Response:
        headers = {"Authorization": f"Bearer {secret}"} if secret else {}
        return httpx.get(f"{self.url}{path}", headers=headers, timeout=30)


@pytest.fixture
def proxy(fake: FakeCelesto) -> Iterator[Running]:
    _credentials.write_credentials(api_key=API_KEY, email="", base_url=fake.base_url)
    server = bazel_proxy.ProxyServer(0, SECRET)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    yield Running(server, thread)
    server.stop()
    thread.join(timeout=5)


def _cas(hash_: str) -> str:
    return f"/{REPO}/cas/{hash_}"


def _ac(hash_: str) -> str:
    return f"/{REPO}/ac/{hash_}"


# --- hits and misses -------------------------------------------------------------------


def test_a_cas_hit_is_read_from_storage(proxy: Running, fake: FakeCelesto) -> None:
    data = b"compiled output" * 100
    hash_ = fake.add("cas", data)

    response = proxy.get(_cas(hash_))

    assert response.status_code == 200
    assert response.content == data
    assert fake.trades == [REPO]
    assert fake.routes() == ["bazel/lookup"]
    assert fake.calls[0][1] == {"area": "cas", "hash": hash_}


def test_a_miss_is_a_404(proxy: Running, fake: FakeCelesto) -> None:
    response = proxy.get(_cas("b" * 64))

    assert response.status_code == 404
    assert fake.ranges == []


def test_an_empty_object_needs_no_storage_read(proxy: Running, fake: FakeCelesto) -> None:
    hash_ = fake.add("cas", b"")

    response = proxy.get(_cas(hash_))

    assert (response.status_code, response.content) == (200, b"")
    assert fake.ranges == []


def test_a_hit_whose_object_is_gone_is_a_404(proxy: Running, fake: FakeCelesto) -> None:
    hash_ = fake.add("cas", b"x" * 10)
    fake.gone.add(hash_)

    assert proxy.get(_cas(hash_)).status_code == 404


def test_one_cache_token_serves_many_requests(proxy: Running, fake: FakeCelesto) -> None:
    hashes = [fake.add("cas", f"blob {n}".encode()) for n in range(40)]

    with ThreadPoolExecutor(20) as pool:
        statuses = list(pool.map(lambda h: proxy.get(_cas(h)).status_code, hashes))

    assert statuses == [200] * 40
    assert fake.trades == [REPO]


def test_each_repository_gets_its_own_token(proxy: Running, fake: FakeCelesto) -> None:
    hash_ = fake.add("cas", b"shared")

    assert proxy.get(_cas(hash_)).status_code == 200
    assert proxy.get(f"/CelestoAI/other/cas/{hash_}").status_code == 200

    assert fake.trades == [REPO, "CelestoAI/other"]


def test_a_rejected_cache_token_is_traded_again_once(proxy: Running, fake: FakeCelesto) -> None:
    hash_ = fake.add("cas", b"data")
    assert proxy.get(_cas(hash_)).status_code == 200
    fake.tokens.clear()  # the backend stops accepting it (revoked key, rotation)

    assert proxy.get(_cas(hash_)).status_code == 200

    assert fake.trades == [REPO, REPO]


def test_a_token_still_refused_after_a_new_trade_is_a_miss(
    proxy: Running, fake: FakeCelesto
) -> None:
    hash_ = fake.add("cas", b"data")
    original = fake._post

    def forget_every_token(path: str, auth: str, body: dict[str, Any]) -> tuple[Any, ...]:
        answer = original(path, auth, body)
        fake.tokens.clear()  # e.g. the key's owner was just removed
        return answer

    fake._post = forget_every_token  # type: ignore[method-assign]

    assert proxy.get(_cas(hash_)).status_code == 404

    assert fake.trades == [REPO, REPO]
    assert fake.routes() == ["bazel/lookup", "bazel/lookup"]


def test_a_401_from_the_cache_api_is_traded_again_once(proxy: Running, fake: FakeCelesto) -> None:
    fake.api_status = 401

    assert proxy.get(_cas("e" * 64)).status_code == 404

    assert fake.trades == [REPO, REPO]


def test_an_api_that_needs_the_gateway_is_a_miss_without_a_new_trade(
    proxy: Running, fake: FakeCelesto
) -> None:
    fake.gateway_only = True
    hash_ = fake.add("cas", b"data")

    assert proxy.get(_cas(hash_)).status_code == 404

    assert fake.trades == [REPO]


# --- large objects and storage links ---------------------------------------------------


def test_a_large_object_is_read_in_parallel_ranges(
    monkeypatch: pytest.MonkeyPatch, proxy: Running, fake: FakeCelesto
) -> None:
    monkeypatch.setattr(bazel_proxy, "PIECE_BYTES", 1000)
    fake.storage_delay = 0.05
    data = os.urandom(10_500)
    hash_ = fake.add("cas", data)

    response = proxy.get(_cas(hash_))

    assert response.status_code == 200
    assert response.content == data
    assert sorted(rng for _entry, rng in fake.ranges) == sorted(
        f"bytes={start}-{min(start + 999, 10_499)}" for start in range(0, 10_500, 1000)
    )
    assert 1 < fake.max_parallel_ranges <= bazel_proxy.PARALLEL_PIECES


def test_many_large_downloads_at_once_finish(
    monkeypatch: pytest.MonkeyPatch, proxy: Running, fake: FakeCelesto
) -> None:
    """More pieces than slots across requests must not deadlock."""
    monkeypatch.setattr(bazel_proxy, "PIECE_BYTES", 500)
    blobs = [os.urandom(5_000 + n) for n in range(24)]
    hashes = [fake.add("cas", blob) for blob in blobs]

    with ThreadPoolExecutor(24) as pool:
        responses = list(pool.map(lambda h: proxy.get(_cas(h)), hashes))

    assert [r.status_code for r in responses] == [200] * 24
    assert [r.content for r in responses] == blobs


def test_an_expired_link_is_refreshed_and_retried(proxy: Running, fake: FakeCelesto) -> None:
    fake.lookup_links_dead = True
    data = b"needs a fresh link"
    hash_ = fake.add("cas", data)

    response = proxy.get(_cas(hash_))

    assert (response.status_code, response.content) == (200, data)
    assert fake.routes() == ["bazel/lookup", "celesto/download-url"]
    refresh = fake.calls[1][1]
    assert refresh == {"entryId": refresh["entryId"], "ticket": f"ticket-{refresh['entryId']}"}
    assert len(fake.ranges) == 2  # the refused read, then the retry


def test_a_link_about_to_expire_is_refreshed_before_use(proxy: Running, fake: FakeCelesto) -> None:
    fake.link_lifetime = 5  # less than the 15 s margin
    hash_ = fake.add("cas", b"short-lived link")

    assert proxy.get(_cas(hash_)).status_code == 200

    assert fake.routes() == ["bazel/lookup", "celesto/download-url"]


def test_a_refused_link_refresh_is_a_miss(proxy: Running, fake: FakeCelesto) -> None:
    fake.lookup_links_dead = True
    fake.refresh_refused = True
    hash_ = fake.add("cas", b"never readable")

    assert proxy.get(_cas(hash_)).status_code == 404


def test_downloads_bazel_hangs_up_on_give_their_slots_back(
    monkeypatch: pytest.MonkeyPatch, proxy: Running, fake: FakeCelesto
) -> None:
    """More hang-ups than there are slots must not leave later downloads waiting forever."""
    monkeypatch.setattr(bazel_proxy, "PIECE_BYTES", 100)
    data = os.urandom(1000)
    hash_ = fake.add("cas", data)
    original = bazel_proxy._Handler._send_head
    hang_ups = bazel_proxy.PIECES_IN_FLIGHT + 2

    def hang_up(self: bazel_proxy._Handler, size: int) -> None:
        nonlocal hang_ups
        if hang_ups > 0:
            hang_ups -= 1
            raise ConnectionResetError("Bazel hung up")
        original(self, size)

    monkeypatch.setattr(bazel_proxy._Handler, "_send_head", hang_up)

    while hang_ups > 0:
        with contextlib.suppress(httpx.HTTPError):  # the proxy closes the connection
            proxy.get(_cas(hash_))
    response = proxy.get(_cas(hash_))

    assert (response.status_code, response.content) == (200, data)
    slots = proxy.server.piece_slots
    deadline = time.monotonic() + 5
    while slots._value != bazel_proxy.PIECES_IN_FLIGHT:
        assert time.monotonic() < deadline, "slots were not given back"
        time.sleep(0.02)


# --- action results -------------------------------------------------------------------------


def test_an_action_result_is_served_when_its_outputs_are_cached(
    proxy: Running, fake: FakeCelesto
) -> None:
    outputs = [b"output one", b"output two"]
    for output in outputs:
        fake.add("cas", output)
    fake.add("cas", b"a tree")
    fake.add("cas", b"stdout text")
    result = action_result(outputs, tree=b"a tree", stdout=b"stdout text")
    hash_ = fake.add("ac", result)

    response = proxy.get(_ac(hash_))

    assert (response.status_code, response.content) == (200, result)
    batch = [body for route, body in fake.calls if route == "bazel/batch-lookup"]
    assert batch == [
        {"hashes": [sha(b"output one"), sha(b"output two"), sha(b"a tree"), sha(b"stdout text")]}
    ]


def test_an_action_result_with_an_evicted_output_is_a_miss(
    proxy: Running, fake: FakeCelesto
) -> None:
    fake.add("cas", b"still here")
    hash_ = fake.add("ac", action_result([b"still here", b"evicted"]))

    assert proxy.get(_ac(hash_)).status_code == 404


def test_an_action_result_that_does_not_parse_is_a_miss(proxy: Running, fake: FakeCelesto) -> None:
    hash_ = fake.add("ac", b"\x12\xff\xff")

    assert proxy.get(_ac(hash_)).status_code == 404


def test_an_action_result_with_only_empty_outputs_needs_no_batch_lookup(
    proxy: Running, fake: FakeCelesto
) -> None:
    hash_ = fake.add("ac", action_result([b""]))

    assert proxy.get(_ac(hash_)).status_code == 200
    assert "bazel/batch-lookup" not in fake.routes()


def test_action_result_digests_reads_every_referenced_blob() -> None:
    result = action_result([b"a", b""], tree=b"t", stdout=b"o")

    assert bazel_proxy.action_result_digests(result) == [sha(b"a"), sha(b"t"), sha(b"o")]


# --- failures are misses, never 5xx --------------------------------------------------------


@pytest.mark.parametrize("status", [500, 503, 400])
def test_a_failing_cache_api_is_a_miss(proxy: Running, fake: FakeCelesto, status: int) -> None:
    hash_ = fake.add("cas", b"data")
    fake.api_status = status

    assert proxy.get(_cas(hash_)).status_code == 404


def test_without_a_login_every_request_is_a_miss_and_trades_stop_for_a_while(
    proxy: Running, fake: FakeCelesto
) -> None:
    _credentials.delete_credentials()
    hash_ = fake.add("cas", b"data")

    assert proxy.get(_cas(hash_)).status_code == 404
    assert proxy.get(_cas(hash_)).status_code == 404

    assert fake.trades == []
    assert fake.calls == []


def test_a_new_login_gets_its_own_token(proxy: Running, fake: FakeCelesto) -> None:
    hash_ = fake.add("cas", b"data")
    assert proxy.get(_cas(hash_)).status_code == 200
    fake.api_keys.add("celesto_sk_other")
    _credentials.write_credentials(api_key="celesto_sk_other", email="", base_url=fake.base_url)

    assert proxy.get(_cas(hash_)).status_code == 200

    assert fake.trade_keys == [API_KEY, "celesto_sk_other"]


def test_after_a_logout_nothing_is_read(proxy: Running, fake: FakeCelesto) -> None:
    hash_ = fake.add("cas", b"data")
    assert proxy.get(_cas(hash_)).status_code == 200
    _credentials.delete_credentials()

    assert proxy.get(_cas(hash_)).status_code == 404

    assert fake.routes() == ["bazel/lookup"]


def test_a_rejected_api_key_is_held_off_for_a_while(proxy: Running, fake: FakeCelesto) -> None:
    fake.api_keys.clear()
    hash_ = fake.add("cas", b"data")
    original = fake.post
    attempts: list[str] = []

    def post(path: str, auth: str, body: dict[str, Any]) -> Answer:
        attempts.append(path)
        return original(path, auth, body)

    fake.post = post  # type: ignore[method-assign]

    for _ in range(5):
        assert proxy.get(_cas(hash_)).status_code == 404

    assert attempts == ["/v1/ci-cache/bazel/user-token"]


def test_an_unreachable_celesto_is_a_miss(proxy: Running, fake: FakeCelesto) -> None:
    _credentials.write_credentials(api_key=API_KEY, email="", base_url="http://127.0.0.1:9")

    assert proxy.get(_cas("c" * 64)).status_code == 404


# --- the secret --------------------------------------------------------------------------------


@pytest.mark.parametrize("secret", [None, "wrong", SECRET + "x"])
def test_requests_without_the_secret_are_refused(
    proxy: Running, fake: FakeCelesto, secret: str | None
) -> None:
    hash_ = fake.add("cas", b"private")

    assert proxy.get(_cas(hash_), secret=secret).status_code == 401
    assert fake.trades == []
    assert fake.calls == []


def _raw_put(port: int, headers: str) -> bytes:
    """A PUT that promises a 1 GB body and sends none of it."""
    with socket.create_connection(("127.0.0.1", port), timeout=5) as conn:
        conn.sendall(
            f"PUT /{REPO}/cas/{'d' * 64} HTTP/1.1\r\nHost: x\r\n"
            f"Content-Length: 1000000000\r\n{headers}\r\n".encode()
        )
        return conn.recv(4096)


@pytest.mark.parametrize(
    ("headers", "status"), [("", b" 401 "), (f"Authorization: Bearer {SECRET}\r\n", b" 403 ")]
)
def test_uploads_are_refused_without_reading_the_body(
    proxy: Running, headers: str, status: bytes
) -> None:
    """Someone sending a body slowly must not hold a thread or keep the proxy awake."""
    answer = _raw_put(proxy.server.port, headers)

    assert status in answer.split(b"\r\n")[0]
    assert b"Connection: close" in answer


def test_uploads_are_refused(proxy: Running, fake: FakeCelesto) -> None:
    url = f"{proxy.url}{_cas('d' * 64)}"

    assert (
        httpx.put(
            url, content=b"x" * 100, headers={"Authorization": f"Bearer {SECRET}"}
        ).status_code
        == 403
    )
    assert httpx.put(url, content=b"x").status_code == 401
    assert fake.calls == []


@pytest.mark.parametrize(
    "path",
    [f"/{REPO}/cas/{'A' * 64}", f"/{REPO}/xyz/{'a' * 64}", "/only/two", f"/../x/cas/{'a' * 64}"],
)
def test_other_paths_are_a_404(proxy: Running, path: str) -> None:
    assert proxy.get(path).status_code == 404


def test_health_proves_the_secret_without_sending_it(proxy: Running) -> None:
    body = proxy.get(f"{bazel_proxy.HEALTH_PATH}?nonce=abc", secret=None).json()

    assert body["proof"] == bazel_proxy.proof(SECRET, "abc")
    assert SECRET not in str(body)
    assert body["pid"] == os.getpid()


def test_stop_needs_the_secret(proxy: Running) -> None:
    assert httpx.post(f"{proxy.url}{bazel_proxy.STOP_PATH}").status_code == 401
    assert proxy.thread.is_alive()

    stop = httpx.post(
        f"{proxy.url}{bazel_proxy.STOP_PATH}", headers={"Authorization": f"Bearer {SECRET}"}
    )

    assert stop.status_code == 200
    proxy.thread.join(timeout=5)
    assert not proxy.thread.is_alive()


def test_starting_does_not_look_up_the_host_name(monkeypatch: pytest.MonkeyPatch) -> None:
    """A slow reverse DNS lookup must not stop the proxy from answering."""

    def hang(*args: Any) -> str:
        raise AssertionError("looked up the host name")

    monkeypatch.setattr(socket, "getfqdn", hang)
    server = bazel_proxy.ProxyServer(0, SECRET)
    try:
        assert server.server_name == "127.0.0.1"
    finally:
        server.server_close()
        server.pieces.shutdown(wait=False)


def test_the_proxy_exits_when_idle(fake: FakeCelesto) -> None:
    server = bazel_proxy.ProxyServer(0, SECRET, idle_seconds=0.3)
    thread = threading.Thread(target=server.run, daemon=True)
    started = time.monotonic()
    thread.start()

    thread.join(timeout=5)

    assert not thread.is_alive()
    assert time.monotonic() - started < 3


def test_the_secret_is_created_private_and_kept() -> None:
    first = bazel_proxy.load_secret(create=True)

    assert first and len(first) >= 32
    assert bazel_proxy.load_secret(create=True) == first
    path = bazel_proxy.secret_path()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


def test_a_secret_readable_by_others_is_made_private() -> None:
    bazel_proxy.load_secret(create=True)
    bazel_proxy.secret_path().chmod(0o644)

    bazel_proxy.load_secret(create=False)

    assert stat.S_IMODE(bazel_proxy.secret_path().stat().st_mode) == 0o600


def test_a_symlinked_folder_is_refused(tmp_path: Path) -> None:
    real = tmp_path / "elsewhere"
    real.mkdir()
    bazel_proxy.BAZEL_DIR.parent.mkdir(parents=True)
    bazel_proxy.BAZEL_DIR.symlink_to(real)

    with pytest.raises(OSError, match="symbolic link"):
        bazel_proxy.load_secret(create=True)
