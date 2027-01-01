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

"""`celesto bazel` commands, the credential helper and the token trade, against stubs."""

from __future__ import annotations

import io
import json
import os
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from celesto.cli import _credentials, bazel, bazel_proxy
from celesto.cli.main import main

API_KEY = "celesto_sk_test"
REPO = "CelestoAI/celesto"
PORT = 20999  # what default_port() answers in these tests


class Clock:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now


class StubCelesto:
    """Celesto's user-token route, as far as the helper sees it.

    It takes an API key as ``Authorization: Bearer <key>``, like the CLI's
    other cloud calls, and answers with a one-hour read-only cache token.
    """

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.lock = threading.Lock()
        self.api_keys = {API_KEY}
        self.computers_only_keys: set[str] = set()  # keys without ci:read
        self.former_members: set[str] = set()  # keys whose owner left the organization
        self.trades: list[tuple[str, str]] = []  # (API key, repository)
        self.refused_repositories: set[str] = set()
        self.rejected_cache_tokens: set[str] = set()  # what the gateway now answers 401 to
        self.server_clock_offset = 0.0  # Celesto's clock minus the laptop's
        self.trade_delay = 0.0
        self.drip_seconds = 0.0
        self.counter = 0
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                body = self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode()
                if urlsplit(self.path).path != "/v1/ci-cache/bazel/user-token":
                    self._json(404, {})
                    return
                self._json(*stub.user_token(self.headers.get("Authorization", ""), body))

            def _json(self, status: int, payload: dict[str, Any]) -> None:
                data = json.dumps(payload).encode()
                self.send_response(status)
                if status == 401:
                    self.send_header("WWW-Authenticate", 'Bearer error="invalid_token"')
                if payload.get("scope_error"):
                    self.send_header("WWW-Authenticate", 'Bearer error="insufficient_scope"')
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if not stub.drip_seconds:
                    self.wfile.write(data)
                    return
                for byte in data:  # a slow server: one byte at a time
                    self.wfile.write(bytes([byte]))
                    self.wfile.flush()
                    time.sleep(stub.drip_seconds)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def user_token(self, authorization: str, body: str) -> tuple[int, dict[str, Any]]:
        time.sleep(self.trade_delay)
        with self.lock:
            key = authorization.removeprefix("Bearer ")
            if key not in self.api_keys:
                return 401, {"detail": "Invalid API key"}
            if key in self.computers_only_keys:
                return 403, {"detail": "Insufficient scope", "scope_error": True}
            if key in self.former_members:
                return 403, {"detail": {"error_code": "organization_access_denied"}}
            repository = json.loads(body)["repository"]
            self.trades.append((key, repository))
            if repository.lower() in self.refused_repositories:
                return 403, {"detail": "refused"}
            self.counter += 1
            server_now = self.clock() + self.server_clock_offset
            expires_at = datetime.fromtimestamp(server_now + 3600, UTC)
            return 200, {
                "token": f"cache-{self.counter}",
                "level": "read",
                "repository": repository,
                "expiresAt": expires_at.isoformat(),
                "expiresIn": 3600,
            }


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    value = Clock()
    monkeypatch.setattr(bazel, "_now", value)
    return value


@pytest.fixture
def stub(clock: Clock) -> Iterator[StubCelesto]:
    server = StubCelesto(clock)
    yield server
    server.server.shutdown()
    server.server.server_close()


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("celesto.cli.commands.app._before_command", lambda **kwargs: None)
    monkeypatch.setattr(
        _credentials, "CREDENTIALS_PATH", tmp_path / "home" / ".celesto" / "credentials"
    )
    monkeypatch.setattr(bazel_proxy, "BAZEL_DIR", tmp_path / "home" / ".celesto" / "bazel")
    # Proxies the helper starts find the same folder through HOME.
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(bazel, "default_port", lambda: PORT)
    monkeypatch.delenv("CELESTO_API_KEY", raising=False)


def _login(stub: StubCelesto) -> None:
    """What 'celesto auth login' saves."""
    _credentials.write_credentials(api_key=API_KEY, email="dev@example.com", base_url=stub.base_url)


def _saved_login(home: Path, stub: StubCelesto) -> None:
    (home / ".celesto").mkdir(parents=True)
    (home / ".celesto" / "credentials").write_text(
        json.dumps({"api_key": API_KEY, "email": "dev@example.com", "base_url": stub.base_url})
    )


def _helper(uri: str, *, action: str = "get", raw: str | None = None) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    stdin = io.StringIO(raw if raw is not None else json.dumps({"uri": uri}))
    code = bazel.run_credential_helper(action, stdin=stdin, stdout=stdout, stderr=stderr)
    return code, stdout.getvalue(), stderr.getvalue()


# --- trading the API key for a cache token (the proxy does this) -------------------


def test_the_trade_sends_the_api_key_and_returns_the_cache_token(
    stub: StubCelesto, clock: Clock
) -> None:
    _login(stub)

    issued = bazel.cache_token(REPO)

    assert issued == {"token": "cache-1", "expires_at": clock() + 3600}
    assert stub.trades == [(API_KEY, REPO)]


def test_bazel_login_and_logout_are_gone(capsys: pytest.CaptureFixture[str]) -> None:
    """One login: 'celesto auth login'."""
    assert main(["bazel", "login"]) != 0
    assert main(["bazel", "logout"]) != 0
    capsys.readouterr()


def test_the_api_key_comes_from_celesto_api_key_first(monkeypatch: pytest.MonkeyPatch) -> None:
    """Like the CLI's other cloud calls: the variable, then the saved login."""
    _credentials.write_credentials(
        api_key="saved", email="", base_url="https://staging.celesto.example"
    )
    assert bazel.celesto_api_key() == ("saved", "https://staging.celesto.example")

    monkeypatch.setenv("CELESTO_API_KEY", " from-env ")

    assert bazel.celesto_api_key() == ("from-env", bazel.DEFAULT_BASE_URL)


def test_the_trade_measures_expiry_on_the_laptop_clock(stub: StubCelesto, clock: Clock) -> None:
    """A laptop clock that runs an hour fast must not shorten the token's life."""
    _login(stub)
    stub.server_clock_offset = -3500.0

    assert bazel.cache_token(REPO)["expires_at"] == clock() + 3600


def _trade_error(budget: float = 7.0) -> bazel.BazelError:
    with pytest.raises(bazel.BazelError) as caught:
        bazel.cache_token(REPO, bazel._Budget(budget))
    return caught.value


def test_the_trade_gives_up_on_an_answer_sent_slowly(stub: StubCelesto) -> None:
    """httpx limits each read, not the whole call; the trade must stop at its budget."""
    _login(stub)
    stub.drip_seconds = 0.1

    started = time.monotonic()
    error = _trade_error(1.0)

    assert time.monotonic() - started < 2.0
    assert error.code == "helper_timeout"


def test_the_trade_gives_up_on_a_slow_celesto(stub: StubCelesto) -> None:
    _login(stub)
    stub.trade_delay = 4.0

    started = time.monotonic()
    error = _trade_error(1.0)

    assert time.monotonic() - started < 2.0
    assert "took too long" in str(error)


def test_the_trade_reports_an_unreachable_celesto() -> None:
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        port = unused.getsockname()[1]
    _credentials.write_credentials(api_key=API_KEY, email="", base_url=f"http://127.0.0.1:{port}")

    assert "Could not reach Celesto" in str(_trade_error())


def test_the_trade_reports_a_rejected_api_key(stub: StubCelesto) -> None:
    _login(stub)
    stub.api_keys.clear()

    error = _trade_error()

    assert error.code == "api_key_rejected"
    assert "Run 'celesto auth login'" in str(error)


def test_the_trade_reports_a_key_without_ci_read(stub: StubCelesto) -> None:
    _login(stub)
    stub.computers_only_keys.add(API_KEY)

    error = _trade_error()

    assert error.code == "api_key_scope_required"
    assert "'ci:read'" in str(error)
    assert "run 'celesto auth login'" in str(error)


def test_the_trade_reports_an_owner_who_left_the_organization(stub: StubCelesto) -> None:
    _login(stub)
    stub.former_members.add(API_KEY)

    assert _trade_error().code == "organization_access_denied"


def test_the_trade_without_a_login(stub: StubCelesto) -> None:
    error = _trade_error()

    assert str(error) == "You are not logged in to Celesto. Run 'celesto auth login'."
    assert stub.trades == []


@pytest.mark.parametrize("base_url", ["ftp://api.celesto.ai", "https://[bad"])
def test_the_trade_reports_a_saved_login_with_a_bad_api_url(base_url: str) -> None:
    _credentials.write_credentials(api_key=API_KEY, email="", base_url=base_url)

    error = _trade_error()

    assert "invalid API URL" in str(error)
    assert "Run 'celesto auth login' again." in str(error)


def test_the_trade_reports_a_refused_repository(stub: StubCelesto) -> None:
    _login(stub)
    stub.refused_repositories.add("celestoai/celesto")

    assert "refused Bazel cache access for CelestoAI/celesto" in str(_trade_error())


# --- credential helper and the local proxy ---------------------------------------------


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@pytest.fixture
def port() -> Iterator[int]:
    """A free port; any proxy started on it is stopped afterwards."""
    chosen = _free_port()
    yield chosen
    if bazel.run_stop(port=chosen, json_output=True) != 0:
        _dump_and_kill(chosen)


def _dump_and_kill(port: int) -> None:
    """For a proxy that would not stop: print its stacks and log, then kill it."""
    found = subprocess.run(
        ["pgrep", "-f", f"celesto.cli.bazel_proxy --port {port} "],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.split()
    pids = [int(pid) for pid in found]
    for pid in pids:
        os.kill(pid, signal.SIGUSR1)
    time.sleep(1)
    log = bazel_proxy.BAZEL_DIR / "serve.log"
    print(f"proxy pids {pids}; {log}:")
    print(log.read_text(errors="replace") if log.exists() else "(no log)")
    for pid in pids:
        os.kill(pid, signal.SIGKILL)


def _proxy_uri(port: int) -> str:
    return f"http://127.0.0.1:{port}/{REPO}"


def _secret() -> str:
    secret = bazel_proxy.load_secret(create=False)
    assert secret
    return secret


def _cache_headers() -> dict[str, list[str]]:
    secret = _secret()
    credential = bazel.cache_credential(secret, bazel.login_fingerprint(secret))
    return {"Authorization": [f"Bearer {credential}"]}


def test_helper_starts_the_proxy_and_answers_with_a_login_credential(
    port: int, clock: Clock
) -> None:
    code, out, err = _helper(_proxy_uri(port))

    assert (code, err) == (0, "")
    assert out.count("\n") == 1
    secret = _secret()
    assert json.loads(out) == {
        "headers": _cache_headers(),
        "expires": datetime.fromtimestamp(clock(), UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    pid = bazel.proxy_pid(port, secret)
    assert pid and pid != os.getpid()
    assert "serving the Celesto Bazel cache" in (bazel_proxy.BAZEL_DIR / "serve.log").read_text()

    assert _helper(_proxy_uri(port))[0] == 0
    assert bazel.proxy_pid(port, secret) == pid


def test_helper_replaces_a_proxy_started_with_another_api_key(
    monkeypatch: pytest.MonkeyPatch, port: int
) -> None:
    """A build reads the cache with its own CELESTO_API_KEY, not the first build's."""
    monkeypatch.setenv("CELESTO_API_KEY", "celesto_sk_first")
    old = json.loads(_helper(_proxy_uri(port))[1])["headers"]["Authorization"][0]
    first = bazel.proxy_pid(port, _secret())
    assert _helper(_proxy_uri(port))[0] == 0
    assert bazel.proxy_pid(port, _secret()) == first

    monkeypatch.setenv("CELESTO_API_KEY", "celesto_sk_second")
    code, out, err = _helper(_proxy_uri(port))

    assert (code, err) == (0, "")
    assert json.loads(out)["headers"]
    second = bazel.proxy_pid(port, _secret())
    assert second and second != first
    assert (
        httpx.get(_proxy_uri(port), headers={"Authorization": old}, trust_env=False).status_code
        == 401
    )
    current = json.loads(out)["headers"]["Authorization"][0]
    assert (
        httpx.get(_proxy_uri(port), headers={"Authorization": current}, trust_env=False).status_code
        == 404
    )


def test_helper_keeps_the_proxy_when_the_saved_login_changes(stub: StubCelesto, port: int) -> None:
    """The proxy reads the saved login on every request, so it needs no restart."""
    _login(stub)
    assert _helper(_proxy_uri(port))[0] == 0
    first = bazel.proxy_pid(port, _secret())
    _credentials.write_credentials(api_key="celesto_sk_new", email="", base_url=stub.base_url)

    assert _helper(_proxy_uri(port))[0] == 0

    assert bazel.proxy_pid(port, _secret()) == first


def test_helper_never_sends_proxy_checks_through_an_http_proxy(
    monkeypatch: pytest.MonkeyPatch, port: int
) -> None:
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")  # nothing listens there
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)

    code, out, err = _helper(_proxy_uri(port))

    assert (code, err) == (0, "")
    assert json.loads(out)["headers"]


def test_api_and_storage_calls_take_proxies_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in (
        "HTTP_PROXY",
        "http_proxy",
        "HTTPS_PROXY",
        "https_proxy",
        "ALL_PROXY",
        "all_proxy",
        "NO_PROXY",
        "no_proxy",
    ):
        monkeypatch.delenv(name, raising=False)
    assert not bazel.http_client()._mounts

    monkeypatch.setenv("HTTPS_PROXY", "proxy.corp.example:3128")
    monkeypatch.setenv("NO_PROXY", "localhost,.internal.example")
    mounts = {
        pattern.pattern: transport for pattern, transport in bazel.http_client()._mounts.items()
    }

    assert isinstance(mounts["https://"], httpx.HTTPTransport)
    assert mounts["all://localhost"] is None
    assert mounts["all://*.internal.example"] is None


def test_custom_ca_is_used_for_direct_and_proxied_requests(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import ssl

    monkeypatch.setenv("SSL_CERT_DIR", str(tmp_path))
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.setenv("https_proxy", "http://proxy.example:3128")
    monkeypatch.setenv("no_proxy", "localhost")
    with bazel.http_client() as client:
        assert isinstance(client._transport, httpx.HTTPTransport)
        direct = client._transport._pool._ssl_context
        mounted = client._transport_for_url(httpx.URL("https://example.org"))
        assert mounted is not client._transport
        assert isinstance(mounted, httpx.HTTPTransport)
        assert mounted._pool._ssl_context is direct
        assert direct is not None
        assert direct.verify_mode == ssl.CERT_REQUIRED
        assert direct.get_ca_certs() == []


def test_helpers_asked_at_once_start_one_proxy(port: int) -> None:
    results: list[tuple[int, str, str]] = []
    threads = [
        threading.Thread(target=lambda: results.append(_helper(_proxy_uri(port)))) for _ in range(6)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert [json.loads(out)["headers"] for _code, out, _err in results] == [_cache_headers()] * 6
    log = (bazel_proxy.BAZEL_DIR / "serve.log").read_text()
    assert log.count("serving the Celesto Bazel cache") == 1


def test_helper_never_sends_the_secret_to_another_program_on_the_port() -> None:
    """Another user could listen on the port first; the helper must not hand it the secret."""
    seen: list[str] = []

    class Squatter(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            seen.append(self.headers.get("Authorization", ""))
            body = b'{"proof": "guess", "pid": 1}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Squatter)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        code, out, err = _helper(_proxy_uri(server.server_address[1]))
    finally:
        server.shutdown()
        server.server_close()

    assert (code, json.loads(out)["headers"]) == (0, {})
    assert "Another program is using 127.0.0.1:" in err
    assert "celesto bazel setup --port PORT --write" in err
    assert seen and all(value == "" for value in seen)


def test_helper_waits_for_a_proxy_slow_to_answer(port: int) -> None:
    """A proxy still starting, or busy, is not another program on the port."""
    from celesto.cli import bazel_proxy

    secret = bazel_proxy.load_secret(create=True) or ""
    assert secret
    answered: list[float] = []

    class Slow(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            if not answered:
                time.sleep(1.5)  # longer than one health check waits
            answered.append(time.monotonic())
            nonce = parse_qs(urlsplit(self.path).query)["nonce"][0]
            body = json.dumps(
                {
                    "proof": bazel_proxy.proof(secret, nonce),
                    "pid": 4242,
                    "login": bazel.login_fingerprint(secret),
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Slow)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        code, out, err = _helper(_proxy_uri(server.server_address[1]))
    finally:
        server.shutdown()
        server.server_close()

    assert (code, err) == (0, "")
    assert json.loads(out)["headers"] == _cache_headers()
    assert len(answered) >= 2


def test_helper_never_fails_the_build_when_the_proxy_cannot_start(
    monkeypatch: pytest.MonkeyPatch, port: int
) -> None:
    """Bazel fails the whole build when a helper exits non-zero."""
    monkeypatch.setattr(bazel, "HELPER_BUDGET", 1.0)
    monkeypatch.setattr(bazel, "_spawn_proxy", lambda port: None)

    code, out, err = _helper(_proxy_uri(port))

    assert (code, json.loads(out)["headers"]) == (0, {})
    assert "did not start" in err
    assert f"celesto bazel serve --port {port}" in err
    assert "Building without the Celesto cache." in err


@pytest.mark.skipif(os.name == "nt", reason="symbolic links need privileges on Windows")
def test_helper_never_fails_the_build_when_its_folder_is_broken(tmp_path: Path, port: int) -> None:
    bazel_proxy.BAZEL_DIR.parent.mkdir(parents=True)
    bazel_proxy.BAZEL_DIR.symlink_to(tmp_path)

    code, out, err = _helper(_proxy_uri(port))

    assert (code, json.loads(out)["headers"]) == (0, {})
    assert "Make it a folder you own" in err


@pytest.mark.parametrize(
    "uri",
    [
        "https://github.com/bazelbuild/bazel/archive/x.tar.gz",
        "https://127.0.0.1:8443/o/r",
        "http://127.0.0.1/o/r",
    ],
)
def test_helper_sends_no_secret_to_other_urls(uri: str) -> None:
    code, out, err = _helper(uri)

    assert (code, json.loads(out)["headers"]) == (0, {})
    assert "Not sending the Celesto cache secret" in err
    assert not bazel_proxy.secret_path().exists()


@pytest.mark.parametrize("raw", ["", "not json", "[]", '{"uri": 3}'])
def test_helper_rejects_requests_bazel_never_sends(raw: str) -> None:
    code, out, err = _helper("", raw=raw)
    assert (code, out) == (1, "")
    assert "Bazel sends this" in err


def test_helper_rejects_other_commands() -> None:
    code, out, err = _helper("", action="store")
    assert (code, out) == (2, "")
    assert "'get'" in err


def test_helper_executable_prints_only_the_response(port: int, tmp_path: Path) -> None:
    """The installed entry point and the click command write nothing else, and return at once.

    The proxy they start must not hold their stdout: Bazel reads it to its end.
    """
    env = {**os.environ, "HOME": str(tmp_path / "home")}
    for name in ("PYTEST_CURRENT_TEST", "CELESTO_API_KEY"):
        env.pop(name, None)
    request = json.dumps({"uri": _proxy_uri(port)})
    for code in (
        "from celesto.cli.bazel import credential_helper_main; "
        "raise SystemExit(credential_helper_main())",
        "import sys; from celesto.cli.main import main; "
        "raise SystemExit(main(['bazel', 'credential-helper', *sys.argv[1:]]))",
    ):
        completed = subprocess.run(
            [sys.executable, "-c", code, "get"],
            input=request,
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
            check=False,
        )
        assert completed.returncode == 0, completed.stderr
        assert completed.stderr == ""
        assert json.loads(completed.stdout)["headers"] == _cache_headers()


def test_start_status_and_stop(port: int, capsys: pytest.CaptureFixture[str]) -> None:
    def run(*args: str) -> dict[str, Any]:
        assert main(["bazel", *args, "--port", str(port), "--json"]) == 0
        data: dict[str, Any] = json.loads(capsys.readouterr().out)["data"]
        return data

    assert run("status")["running"] is False
    started = run("start")
    assert started["running"] is True and started["pid"] > 0
    assert run("status")["pid"] == started["pid"]
    assert run("stop")["stopped"] is True
    assert run("status")["running"] is False
    assert run("stop")["stopped"] is False


def test_the_started_proxy_exits_when_idle(monkeypatch: pytest.MonkeyPatch, port: int) -> None:
    monkeypatch.setattr(bazel, "PROXY_IDLE_SECONDS", 1)
    _secret_answer = _helper(_proxy_uri(port))
    assert json.loads(_secret_answer[1])["headers"]
    secret = _secret()

    deadline = time.monotonic() + 15
    while bazel.proxy_pid(port, secret) is not None:
        assert time.monotonic() < deadline, "the proxy did not exit"
        time.sleep(0.2)
    assert "idle for 1 seconds; exiting" in (bazel_proxy.BAZEL_DIR / "serve.log").read_text()


def test_serve_refuses_a_port_its_proxy_already_has(
    port: int, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["bazel", "start", "--port", str(port)]) == 0

    assert main(["bazel", "serve", "--port", str(port)]) == 1

    assert "already running" in capsys.readouterr().err


def test_serve_reports_a_port_another_program_has(capsys: pytest.CaptureFixture[str]) -> None:
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        number = taken.getsockname()[1]
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(bazel, "proxy_pid", lambda *args, **kwargs: None)
            assert main(["bazel", "serve", "--port", str(number)]) == 1

    assert f"Could not listen on 127.0.0.1:{number}" in capsys.readouterr().err


# --- parsing -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "repository"),
    [
        ("git@github.com:CelestoAI/celesto.git", "CelestoAI/celesto"),
        ("git@github.com:CelestoAI/celesto", "CelestoAI/celesto"),
        ("https://github.com/CelestoAI/celesto.git", "CelestoAI/celesto"),
        ("https://github.com/CelestoAI/celesto/", "CelestoAI/celesto"),
        ("https://user:token@github.com/CelestoAI/celesto", "CelestoAI/celesto"),
        ("ssh://git@github.com/CelestoAI/celesto.git", "CelestoAI/celesto"),
        ("ssh://git@ssh.github.com:443/CelestoAI/celesto.git", "CelestoAI/celesto"),
        ("https://gitlab.com/CelestoAI/celesto.git", None),
        ("https://github.com/CelestoAI", None),
        ("https://github.com/CelestoAI/celesto/tree/main", None),
        ("/srv/git/celesto.git", None),
        ("https://[bad/owner/repo.git", None),
        ("", None),
    ],
)
def test_repository_from_git_remote(url: str, repository: str | None) -> None:
    assert bazel.repository_from_git_remote(url) == repository


# --- setup ---------------------------------------------------------------------------


def _git_repo(path: Path, remote: str | None) -> Path:
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    if remote:
        subprocess.run(["git", "remote", "add", "origin", remote], cwd=path, check=True)
    (path / "MODULE.bazel").write_text("")
    return path


def test_setup_prints_lines_from_the_git_remote(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(_git_repo(tmp_path / "ws", "git@github.com:CelestoAI/celesto.git"))
    monkeypatch.setattr(
        bazel, "helper_path", lambda: "/opt/celesto/bin/celesto-bazel-credential-helper"
    )

    assert main(["bazel", "setup"]) == 0

    captured = capsys.readouterr()
    helper = "/opt/celesto/bin/celesto-bazel-credential-helper"
    assert captured.out.splitlines() == [
        f"build --remote_cache=http://127.0.0.1:{PORT}/CelestoAI/celesto",
        f"build --credential_helper=127.0.0.1={helper}",
        "build --credential_helper_timeout=30s",
        "build --remote_upload_local_results=false",
        "build --remote_local_fallback",
        "build --remote_download_toplevel",
    ]
    assert "Run 'celesto auth login'" in captured.err


def test_setup_quotes_a_helper_path_with_spaces(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        bazel, "helper_path", lambda: "/Users/a b/bin/celesto-bazel-credential-helper"
    )

    assert main(["bazel", "setup", "--repo", "o/r", "--json"]) == 0

    lines = json.loads(capsys.readouterr().out)["data"]["lines"]
    assert (
        lines[1] == 'build "--credential_helper=127.0.0.1='
        '/Users/a b/bin/celesto-bazel-credential-helper"'
    )


def test_setup_write_manages_one_block_in_user_bazelrc(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    workspace = _git_repo(tmp_path / "ws", "https://github.com/CelestoAI/celesto")
    (workspace / ".bazelrc").write_text("build --jobs=8\n")
    (workspace / "pkg").mkdir()
    monkeypatch.chdir(workspace / "pkg")
    monkeypatch.setattr(bazel, "helper_path", lambda: "/bin/helper")
    (workspace / "user.bazelrc").write_text("build --config=mine\n")

    assert main(["bazel", "setup", "--write", "--json"]) == 0
    first = json.loads(capsys.readouterr().out)["data"]
    assert main(["bazel", "setup", "--write", "--repo", "CelestoAI/other", "--json"]) == 0
    capsys.readouterr()

    text = (workspace / "user.bazelrc").read_text()
    assert first["written_to"] == str(workspace / "user.bazelrc")
    assert any("try-import %workspace%/user.bazelrc" in note for note in first["notes"])
    assert text.startswith("build --config=mine\n\n# BEGIN celesto bazel cache")
    assert text.count(bazel.BLOCK_BEGIN) == 1
    assert f"http://127.0.0.1:{PORT}/CelestoAI/other" in text
    assert f"http://127.0.0.1:{PORT}/CelestoAI/celesto" not in text
    assert (workspace / ".bazelrc").read_text() == "build --jobs=8\n"


def test_setup_write_to_a_chosen_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    workspace = _git_repo(tmp_path / "ws", "https://github.com/CelestoAI/celesto")
    (workspace / ".bazelrc").write_text("try-import %workspace%/user.bazelrc\n")
    monkeypatch.chdir(workspace)
    monkeypatch.setattr(bazel, "helper_path", lambda: "/bin/helper")

    assert main(["bazel", "setup", "--write", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["notes"] == [
        "You are not logged in to Celesto. Run 'celesto auth login'."
    ]

    assert main(["bazel", "setup", "--write", "--file", "ci.bazelrc"]) == 0
    assert "Wrote" in capsys.readouterr().out
    assert bazel.BLOCK_END in (workspace / "ci.bazelrc").read_text()


def test_setup_without_a_github_remote_names_the_flag(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(_git_repo(tmp_path / "ws", None))

    assert main(["bazel", "setup", "--json"]) == 1

    error = json.loads(capsys.readouterr().out)["error"]
    assert error["code"] == "repository_unknown"
    assert "celesto bazel setup --repo OWNER/REPO" in error["message"]


def test_setup_rejects_a_bad_repo_name(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["bazel", "setup", "--repo", "not a repo", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "invalid_repository"


def test_setup_file_needs_write(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["bazel", "setup", "--file", "x.bazelrc", "--json"]) == 2
    assert "--file needs --write" in json.loads(capsys.readouterr().out)["error"]["message"]


def test_setup_uses_the_chosen_port(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(bazel, "helper_path", lambda: "/bin/helper")

    assert main(["bazel", "setup", "--repo", "o/r", "--port", "31000"]) == 0

    assert capsys.readouterr().out.splitlines()[0] == (
        "build --remote_cache=http://127.0.0.1:31000/o/r"
    )


def test_the_default_port_is_fixed_per_user(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.undo()
    if not hasattr(os, "getuid"):
        pytest.skip("no user ids")
    assert bazel.default_port() == 20000 + os.getuid() % 10000


def test_setup_prints_a_tools_bazel_hook(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["bazel", "setup", "--print-tools-bazel"]) == 0

    script = capsys.readouterr().out
    assert script.startswith("#!/usr/bin/env bash\n")
    assert "celesto bazel start" in script
    assert 'exec "${BAZEL_REAL:?' in script


def test_setup_write_keeps_the_file_when_the_write_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "user.bazelrc"
    target.write_text("build --config=mine\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(bazel, "helper_path", lambda: "/bin/helper")

    def fail(*args: Any) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "replace", fail)

    assert main(["bazel", "setup", "--repo", "o/r", "--write", "--json"]) == 1

    assert json.loads(capsys.readouterr().out)["error"]["code"] == "write_failed"
    assert target.read_text() == "build --config=mine\n"
    assert [path.name for path in tmp_path.iterdir()] == ["user.bazelrc"]


def test_setup_write_reports_a_symlink_loop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "user.bazelrc").symlink_to(tmp_path / "user.bazelrc")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(bazel, "helper_path", lambda: "/bin/helper")

    assert main(["bazel", "setup", "--repo", "o/r", "--write", "--json"]) == 1

    assert json.loads(capsys.readouterr().out)["error"]["code"] == "write_failed"


def test_setup_write_reports_a_symlink_loop_on_older_python(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Before Python 3.13, Path.resolve() raised RuntimeError for a loop."""

    def loop(self: Path, strict: bool = False) -> Path:
        raise RuntimeError(f"Symlink loop from {self}")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(bazel, "helper_path", lambda: "/bin/helper")
    monkeypatch.setattr(Path, "resolve", loop)

    assert main(["bazel", "setup", "--repo", "o/r", "--write", "--json"]) == 1

    assert json.loads(capsys.readouterr().out)["error"]["code"] == "write_failed"


def test_setup_write_follows_a_symlinked_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    real = tmp_path / "dotfiles" / "user.bazelrc"
    real.parent.mkdir()
    real.write_text("")
    (tmp_path / "user.bazelrc").symlink_to(real)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(bazel, "helper_path", lambda: "/bin/helper")

    assert main(["bazel", "setup", "--repo", "o/r", "--write", "--json"]) == 0

    capsys.readouterr()
    assert (tmp_path / "user.bazelrc").is_symlink()
    assert bazel.BLOCK_BEGIN in real.read_text()


# --- real Bazel ------------------------------------------------------------------------


class WritableCache:
    """A plain Bazel HTTP cache that keeps what Bazel uploads, to fill the fake Celesto."""

    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], bytes] = {}
        cache = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _key(self) -> tuple[str, str]:
                area, _slash, hash_ = self.path.strip("/").partition("/")
                return area, hash_

            def do_GET(self) -> None:  # noqa: N802
                data = cache.objects.get(self._key())
                self.send_response(404 if data is None else 200)
                self.send_header("Content-Length", str(len(data or b"")))
                self.end_headers()
                self.wfile.write(data or b"")

            def do_PUT(self) -> None:  # noqa: N802
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                cache.objects[self._key()] = body
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

        ThreadingHTTPServer.request_queue_size = 256
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.mark.skipif(
    not os.environ.get("CELESTO_TEST_REAL_BAZEL") or os.name == "nt",
    reason="runs real Bazel builds; set CELESTO_TEST_REAL_BAZEL=1 with bazel on PATH",
)
def test_real_bazel_reads_the_cache_through_the_local_proxy(tmp_path: Path, port: int) -> None:
    """A clean build is all remote cache hits, read through the proxy the helper starts.

    The first build fills a plain cache; its objects become the fake Celesto's.
    The second build uses the lines 'celesto bazel setup' writes, at --jobs=200.
    Set CELESTO_TEST_BAZEL_DISTDIR to a --distdir for Bazel's own dependencies.
    """
    from tests.cli._bazel_fakes import FakeCelesto

    bazel_binary = shutil.which("bazelisk") or shutil.which("bazel")
    assert bazel_binary, "bazel is not on PATH"
    home = tmp_path / "home"
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "MODULE.bazel").write_text("")
    small = [f"s{n}" for n in range(60)]
    rules = [
        f'genrule(name = "{name}", outs = ["{name}.txt"], cmd = "echo {name} > $@")'
        for name in small
    ]
    # Bigger than one 16 MiB range, so the proxy reads it in parallel pieces.
    rules.append(
        'genrule(name = "big", outs = ["big.bin"], '
        'cmd = "head -c 40000000 /dev/zero | tr \\"\\\\0\\" x > $@")'
    )
    rules.append(
        'genrule(name = "top", srcs = [' + ", ".join(f'":{n}"' for n in small) + "], "
        'outs = ["top.txt"], cmd = "cat $(SRCS) > $@")'
    )
    (workspace / "BUILD").write_text("\n".join(rules) + "\n")
    distdir = os.environ.get("CELESTO_TEST_BAZEL_DISTDIR")
    extra = [f"--distdir={distdir}"] if distdir else []
    output_base = tmp_path / "output_base"
    startup = [bazel_binary, "--ignore_all_rc_files", f"--output_base={output_base}"]

    def build(*flags: str) -> subprocess.CompletedProcess[str]:
        subprocess.run([*startup, "clean"], cwd=workspace, capture_output=True, check=False)
        return subprocess.run(
            [*startup, "build", "//:top", "//:big", *extra, *flags],
            cwd=workspace,
            capture_output=True,
            text=True,
            timeout=900,
            check=False,
        )

    writable = WritableCache()
    fake = FakeCelesto()
    try:
        filled = build(f"--remote_cache={writable.url}", "--remote_upload_local_results")
        assert filled.returncode == 0, filled.stderr[-3000:]
        fake.objects = dict(writable.objects)
        home.mkdir(exist_ok=True)
        (home / ".celesto").mkdir(exist_ok=True)
        (home / ".celesto" / "credentials").write_text(
            json.dumps({"api_key": API_KEY, "email": "", "base_url": fake.base_url})
        )
        helper = tmp_path / "helper"
        helper.write_text(
            "#!/bin/sh\n"
            f"HOME={shlex.quote(str(home))} CELESTO_API_KEY= "
            f"exec {shlex.quote(sys.executable)} -c "
            '"from celesto.cli.bazel import credential_helper_main; '
            'raise SystemExit(credential_helper_main())" "$@"\n'
        )
        helper.chmod(0o755)
        lines = bazel.bazelrc_lines(REPO, port=port, helper=str(helper))
        flags = [line.removeprefix("build ") for line in lines]
        completed = build(*flags, "--jobs=200")
    finally:
        subprocess.run([*startup, "shutdown"], cwd=workspace, capture_output=True, check=False)
        writable.server.shutdown()
        fake.close()

    assert completed.returncode == 0, completed.stderr[-3000:]
    actions = len(small) + 2
    assert f"{actions} remote cache hit" in completed.stderr, completed.stderr[-3000:]
    assert "Remote Cache:" not in completed.stderr, completed.stderr[-3000:]
    assert fake.trades == [REPO]
    big = workspace / "bazel-bin" / "big.bin"
    assert big.stat().st_size == 40_000_000
    big_ranges = [rng for _entry, rng in fake.ranges if rng.startswith("bytes=16777216-")]
    assert big_ranges, "the big output was not read in ranges"
