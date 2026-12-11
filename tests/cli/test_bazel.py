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

"""`celesto bazel login/logout/setup/credential-helper` against a stub Celesto."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import html
import io
import json
import os
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import threading
import time
import webbrowser
from collections.abc import Iterator
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest

from celesto.cli import _bazel_store, _credentials, bazel
from celesto.cli.main import main

SHA = "a" * 64
CACHE_URI = f"https://bazel.celesto.ai/CelestoAI/celesto/cas/{SHA}"


class Clock:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now


class StubCelesto:
    """Celesto's OAuth server and user-token route, as far as the CLI sees them.

    Mirrors the backend's rules: S256 PKCE, loopback ``/callback`` redirects,
    the CI cache resource and scope only, refresh rotation that revokes the
    login when a refresh token is used twice, and one-hour tokens.
    """

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.lock = threading.Lock()
        self.deny = False
        self.authorize_requests: list[dict[str, str]] = []
        self.token_forms: list[dict[str, str]] = []
        self.codes: dict[str, dict[str, str]] = {}
        self.access: dict[str, float] = {}
        self.refresh: dict[str, bool] = {}  # token -> already used
        self.revoked_login = False
        self.revoked_tokens: list[str] = []
        self.trades: list[tuple[str, str]] = []
        self.refused_repositories: set[str] = set()
        self.rejected_cache_tokens: set[str] = set()  # what the gateway now answers 401 to
        self.server_clock_offset = 0.0  # Celesto's clock minus the laptop's
        self.token_delay = 0.0
        # Lose the next token response: "before_commit" or "after_commit" the rotation.
        self.lose_token_response: str | None = None
        self.trade_delay = 0.0
        self.drip_seconds = 0.0
        self.counter = 0
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlsplit(self.path)
                if parsed.path != "/oauth/authorize":
                    self._json(404, {})
                    return
                query = {key: values[0] for key, values in parse_qs(parsed.query).items()}
                location = stub.authorize(query)
                if location is None:
                    self._json(400, {"error": "invalid_request"})
                    return
                self.send_response(302)
                self.send_header("Location", location)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_POST(self) -> None:  # noqa: N802
                body = self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode()
                answer = self._post(urlsplit(self.path).path, body)
                if answer is None:
                    # The response is lost: close the connection without one.
                    self.close_connection = True
                    return
                self._json(*answer)

            def _post(self, path: str, body: str) -> tuple[int, dict[str, Any]] | None:
                if path in {"/oauth/token", "/oauth/revoke"}:
                    content_type = self.headers.get("Content-Type", "").split(";")[0]
                    if content_type != "application/x-www-form-urlencoded":
                        return 400, {"error": "invalid_request"}
                    form = {key: values[0] for key, values in parse_qs(body).items()}
                    if path == "/oauth/revoke":
                        stub.revoke(form)
                        return 200, {}
                    return stub.token(form)
                if path == "/v1/ci-cache/bazel/user-token":
                    return stub.user_token(self.headers.get("Authorization", ""), body)
                return 404, {}

            def _json(self, status: int, payload: dict[str, Any]) -> None:
                data = json.dumps(payload).encode()
                self.send_response(status)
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

    def _next(self, prefix: str) -> str:
        self.counter += 1
        return f"{prefix}{self.counter}"

    def authorize(self, query: dict[str, str]) -> str | None:
        self.authorize_requests.append(query)
        redirect = urlsplit(query.get("redirect_uri", ""))
        if (
            query.get("client_id") != "celesto-cli"
            or redirect.scheme != "http"
            or redirect.hostname != "127.0.0.1"
            or redirect.path != "/callback"
            or not redirect.port
        ):
            return None
        state = query["state"]
        if (
            query.get("response_type") != "code"
            or query.get("code_challenge_method") != "S256"
            or len(query.get("code_challenge", "")) != 43
            or query.get("resource") != f"{self.base_url}/v1/ci-cache"
            or query.get("scope") != "ci_cache:read"
            or not state
        ):
            return (
                f"{query['redirect_uri']}?{urlencode({'error': 'invalid_request', 'state': state})}"
            )
        if self.deny:
            return (
                f"{query['redirect_uri']}?{urlencode({'error': 'access_denied', 'state': state})}"
            )
        code = self._next("code-")
        self.codes[code] = query
        return f"{query['redirect_uri']}?{urlencode({'code': code, 'state': state})}"

    def issue(self) -> dict[str, Any]:
        access, refresh = self._next("cel_oat_"), self._next("cel_ort_")
        self.access[access] = self.clock() + 3600
        self.refresh[refresh] = False
        return {
            "access_token": access,
            "token_type": "Bearer",
            "expires_in": 3600,
            "refresh_token": refresh,
            "scope": "ci_cache:read",
        }

    def token(self, form: dict[str, str]) -> tuple[int, dict[str, Any]] | None:
        time.sleep(self.token_delay)
        with self.lock:
            lose, self.lose_token_response = self.lose_token_response, None
            if lose == "before_commit":
                return None
            self.token_forms.append(form)
            if form.get("grant_type") == "authorization_code":
                request = self.codes.pop(form.get("code", ""), None)
                verifier = form.get("code_verifier", "")
                challenge = (
                    base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
                    .rstrip(b"=")
                    .decode()
                )
                if (
                    request is None
                    or any(
                        form.get(key) != request[key]
                        for key in ("client_id", "redirect_uri", "resource")
                    )
                    or challenge != request["code_challenge"]
                ):
                    return 400, {"error": "invalid_grant"}
                return 200, self.issue()
            if form.get("grant_type") == "refresh_token":
                token = form.get("refresh_token", "")
                if (
                    form.get("client_id") != "celesto-cli"
                    or form.get("resource") != f"{self.base_url}/v1/ci-cache"
                    or token not in self.refresh
                ):
                    return 400, {"error": "invalid_grant"}
                if self.refresh[token]:
                    self.revoked_login = True
                    return 400, {"error": "invalid_grant"}
                if self.revoked_login:
                    return 400, {"error": "invalid_grant"}
                self.refresh[token] = True
                issued = self.issue()
                return None if lose == "after_commit" else (200, issued)
            return 400, {"error": "unsupported_grant_type"}

    def revoke(self, form: dict[str, str]) -> None:
        self.revoked_tokens.append(form.get("token", ""))
        if form.get("token") in self.refresh:
            self.revoked_login = True

    def user_token(self, authorization: str, body: str) -> tuple[int, dict[str, Any]]:
        time.sleep(self.trade_delay)
        with self.lock:
            token = authorization.removeprefix("Bearer ")
            expires = self.access.get(token)
            if self.revoked_login or expires is None or expires <= self.clock():
                return 401, {"detail": "Invalid or expired token"}
            repository = json.loads(body)["repository"]
            self.trades.append((token, repository))
            if repository.lower() in self.refused_repositories:
                return 403, {"detail": "refused"}
            server_now = self.clock() + self.server_clock_offset
            expires_at = datetime.fromtimestamp(server_now + 3600, UTC)
            return 200, {
                "token": self._next("cache-"),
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
    monkeypatch.setattr(_bazel_store, "BAZEL_DIR", tmp_path / "home" / ".celesto" / "bazel")
    monkeypatch.setattr(
        _credentials, "CREDENTIALS_PATH", tmp_path / "home" / ".celesto" / "credentials"
    )
    monkeypatch.delenv(bazel.CACHE_URL_ENV, raising=False)


def _browser(
    monkeypatch: pytest.MonkeyPatch, visits: list[httpx.Response] | None = None
) -> list[threading.Thread]:
    """A browser that approves the consent page at once.

    Returns its worker threads: join them before reading ``visits``, since
    the CLI finishes once the callback arrives, maybe before the browser
    has read the reply.
    """
    workers: list[threading.Thread] = []

    def open_url(url: str) -> bool:
        def visit() -> None:
            response = httpx.get(url, follow_redirects=True, timeout=10)
            if visits is not None:
                visits.append(response)

        worker = threading.Thread(target=visit, daemon=True)
        workers.append(worker)
        worker.start()
        return True

    monkeypatch.setattr(webbrowser, "open", open_url)
    return workers


def _join(workers: list[threading.Thread]) -> None:
    for worker in workers:
        worker.join(timeout=10)
        assert not worker.is_alive()


def _login(stub: StubCelesto) -> None:
    issued = stub.issue()
    _bazel_store.write_json(
        _bazel_store.login_path(),
        {
            "base_url": stub.base_url,
            "client_id": "celesto-cli",
            "resource": f"{stub.base_url}/v1/ci-cache",
            "scope": "ci_cache:read",
            "access_token": issued["access_token"],
            "access_expires_at": stub.clock() + 3600,
            "refresh_token": issued["refresh_token"],
        },
    )


def _helper(
    uri: str = CACHE_URI, *, action: str = "get", raw: str | None = None
) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    stdin = io.StringIO(raw if raw is not None else json.dumps({"uri": uri}))
    code = bazel.run_credential_helper(action, stdin=stdin, stdout=stdout, stderr=stderr)
    return code, stdout.getvalue(), stderr.getvalue()


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


# --- login / logout ------------------------------------------------------------


def test_login_runs_pkce_on_a_loopback_redirect_and_stores_tokens_0600(
    monkeypatch: pytest.MonkeyPatch, stub: StubCelesto, capsys: pytest.CaptureFixture[str]
) -> None:
    visits: list[httpx.Response] = []
    workers = _browser(monkeypatch, visits)

    assert main(["bazel", "login", "--base-url", stub.base_url, "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["data"]["scope"] == "ci_cache:read"
    [request] = stub.authorize_requests
    redirect = urlsplit(request["redirect_uri"])
    assert (redirect.scheme, redirect.hostname, redirect.path) == ("http", "127.0.0.1", "/callback")
    assert request["code_challenge_method"] == "S256"
    exchange = stub.token_forms[0]
    assert exchange["grant_type"] == "authorization_code"
    assert exchange["redirect_uri"] == request["redirect_uri"]
    assert 43 <= len(exchange["code_verifier"]) <= 128
    _join(workers)
    assert visits[0].status_code == 200

    login = _bazel_store.read_json(_bazel_store.login_path())
    assert login is not None
    assert login["refresh_token"].startswith("cel_ort_")
    assert login["access_token"].startswith("cel_oat_")
    assert _mode(_bazel_store.login_path()) == 0o600
    assert _mode(_bazel_store.BAZEL_DIR) == 0o700
    # The API key file is a different file and is not created by this login.
    assert not _credentials.CREDENTIALS_PATH.exists()


def test_login_waits_past_a_redirect_with_the_wrong_state(
    monkeypatch: pytest.MonkeyPatch, stub: StubCelesto
) -> None:
    statuses: list[int] = []
    workers: list[threading.Thread] = []

    def open_url(url: str) -> bool:
        redirect_uri = parse_qs(urlsplit(url).query)["redirect_uri"][0]

        def visit() -> None:
            forged = httpx.get(f"{redirect_uri}?code=stolen&state=wrong", timeout=10)
            statuses.append(forged.status_code)
            statuses.append(httpx.get(url, follow_redirects=True, timeout=10).status_code)

        workers.append(threading.Thread(target=visit, daemon=True))
        workers[-1].start()
        return True

    monkeypatch.setattr(webbrowser, "open", open_url)

    assert main(["bazel", "login", "--base-url", stub.base_url, "--json"]) == 0
    _join(workers)
    assert statuses == [404, 200]
    assert [form["code"] for form in stub.token_forms] != ["stolen"]


def test_login_reports_a_cancelled_consent(
    monkeypatch: pytest.MonkeyPatch, stub: StubCelesto, capsys: pytest.CaptureFixture[str]
) -> None:
    stub.deny = True
    _browser(monkeypatch)

    assert main(["bazel", "login", "--base-url", stub.base_url, "--json"]) == 1

    error = json.loads(capsys.readouterr().out)["error"]
    assert error["code"] == "login_cancelled"
    assert "celesto bazel login" in error["message"]
    assert _bazel_store.read_json(_bazel_store.login_path()) is None


def test_login_times_out_without_a_redirect(
    monkeypatch: pytest.MonkeyPatch, stub: StubCelesto, capsys: pytest.CaptureFixture[str]
) -> None:
    code = bazel.run_login(
        base_url=stub.base_url, open_browser=False, timeout=0.2, json_output=True
    )

    assert code == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out)["error"]["code"] == "login_timeout"
    assert "Open this URL to sign in" in captured.err


def test_login_is_not_blocked_by_an_idle_browser_connection(
    monkeypatch: pytest.MonkeyPatch, stub: StubCelesto
) -> None:
    """Browsers open speculative connections to localhost and send nothing on them."""
    idle: list[socket.socket] = []

    def open_url(url: str) -> bool:
        port = urlsplit(parse_qs(urlsplit(url).query)["redirect_uri"][0]).port
        assert port is not None
        idle.append(socket.create_connection(("127.0.0.1", port)))

        def visit() -> None:
            time.sleep(0.2)
            httpx.get(url, follow_redirects=True, timeout=10)

        threading.Thread(target=visit, daemon=True).start()
        return True

    monkeypatch.setattr(webbrowser, "open", open_url)
    codes: list[int] = []
    login = threading.Thread(
        target=lambda: codes.append(
            bazel.run_login(base_url=stub.base_url, open_browser=True, timeout=3, json_output=True)
        ),
        daemon=True,
    )
    try:
        login.start()
        login.join(timeout=20)
        assert not login.is_alive(), "login hung on an idle connection"
        assert codes == [0]
    finally:
        for connection in idle:
            connection.close()


@pytest.mark.skipif(os.name == "nt", reason="symbolic links need privileges on Windows")
@pytest.mark.parametrize("command", [["bazel", "logout", "--json"], ["bazel", "login", "--json"]])
def test_login_and_logout_report_a_broken_store(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    command: list[str],
) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _bazel_store.BAZEL_DIR.parent.mkdir(parents=True)
    _bazel_store.BAZEL_DIR.symlink_to(elsewhere)
    opened: list[str] = []
    monkeypatch.setattr(webbrowser, "open", opened.append)

    assert main(command) == 1

    error = json.loads(capsys.readouterr().out)["error"]
    assert error["code"] == "credentials_store_error"
    assert "celesto bazel login" in error["message"]
    assert opened == []


def test_login_finishes_when_the_browser_hangs_up_before_the_reply(
    monkeypatch: pytest.MonkeyPatch, stub: StubCelesto
) -> None:
    def reply_fails(text: str, quote: bool = True) -> str:
        raise ConnectionResetError("the browser closed the connection")

    def open_url(url: str) -> bool:
        # The reply never comes: this browser hung up.
        with contextlib.suppress(httpx.HTTPError):
            httpx.get(url, follow_redirects=True, timeout=10)
        return True

    monkeypatch.setattr(webbrowser, "open", open_url)
    monkeypatch.setattr(html, "escape", reply_fails)
    codes: list[int] = []
    login = threading.Thread(
        target=lambda: codes.append(
            bazel.run_login(base_url=stub.base_url, open_browser=True, timeout=5, json_output=True)
        ),
        daemon=True,
    )
    login.start()
    login.join(timeout=20)

    assert codes == [0]


def test_login_does_not_wait_for_a_browser_that_blocks(
    monkeypatch: pytest.MonkeyPatch, stub: StubCelesto
) -> None:
    """On Unix, webbrowser.open() can hold until a text-mode browser exits."""
    release = threading.Event()

    def open_url(url: str) -> bool:
        threading.Thread(
            target=lambda: httpx.get(url, follow_redirects=True, timeout=10), daemon=True
        ).start()
        release.wait(30)
        return True

    monkeypatch.setattr(webbrowser, "open", open_url)
    codes: list[int] = []
    login = threading.Thread(
        target=lambda: codes.append(
            bazel.run_login(base_url=stub.base_url, open_browser=True, timeout=5, json_output=True)
        ),
        daemon=True,
    )
    try:
        login.start()
        login.join(timeout=20)
        assert codes == [0]
    finally:
        release.set()


def test_login_checks_where_it_will_save_before_opening_the_browser(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _bazel_store.login_path().mkdir(parents=True)
    opened: list[str] = []
    monkeypatch.setattr(webbrowser, "open", opened.append)

    assert main(["bazel", "login", "--json"]) == 1

    assert json.loads(capsys.readouterr().out)["error"]["code"] == "credentials_store_error"
    assert opened == []


@pytest.mark.parametrize("base_url", ["https://[bad", "https://api.celesto.ai:99999"])
def test_login_reports_a_malformed_base_url(
    base_url: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["bazel", "login", "--base-url", base_url, "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "invalid_configuration"


def test_login_refuses_remote_plaintext_http(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["bazel", "login", "--base-url", "http://example.com", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "invalid_configuration"


def test_logout_revokes_the_refresh_token_and_deletes_local_files(
    stub: StubCelesto, capsys: pytest.CaptureFixture[str]
) -> None:
    _login(stub)
    refresh = _bazel_store.read_json(_bazel_store.login_path())["refresh_token"]  # type: ignore[index]
    assert _helper()[0] == 0

    assert main(["bazel", "logout", "--json"]) == 0

    data = json.loads(capsys.readouterr().out)["data"]
    assert data["removed"] is True and data["revoked"] is True
    assert stub.revoked_tokens == [refresh]
    assert not _bazel_store.login_path().exists()

    assert main(["bazel", "logout", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["message"] == "Already logged out."


def test_logout_still_deletes_the_login_when_celesto_is_unreachable(
    stub: StubCelesto, capsys: pytest.CaptureFixture[str]
) -> None:
    _login(stub)
    login = _bazel_store.read_json(_bazel_store.login_path())
    assert login is not None
    login["base_url"] = "http://127.0.0.1:9"
    _bazel_store.write_json(_bazel_store.login_path(), login)

    assert main(["bazel", "logout"]) == 0

    captured = capsys.readouterr()
    assert "Logged out" in captured.out
    assert "connected apps" in captured.err
    assert not _bazel_store.login_path().exists()


def test_api_key_login_and_bazel_login_do_not_touch_each_other(
    monkeypatch: pytest.MonkeyPatch, stub: StubCelesto, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        "celesto.cli.main._fetch_authenticated_email", lambda base_url, api_key: "dev@example.com"
    )
    _login(stub)

    assert main(["auth", "login", "--api-key", "celesto_sk_test", "--json"]) == 0
    assert _credentials.read_api_key() == "celesto_sk_test"
    assert _mode(_credentials.CREDENTIALS_PATH) == 0o600
    assert _bazel_store.read_json(_bazel_store.login_path()) is not None

    assert main(["auth", "logout", "--json"]) == 0
    assert _bazel_store.read_json(_bazel_store.login_path()) is not None

    assert main(["auth", "login", "--api-key", "celesto_sk_test", "--json"]) == 0
    assert main(["bazel", "logout", "--json"]) == 0
    assert _credentials.read_api_key() == "celesto_sk_test"
    capsys.readouterr()


# --- credential helper -----------------------------------------------------------


def test_helper_answers_bazels_protocol(stub: StubCelesto, clock: Clock) -> None:
    _login(stub)

    code, out, err = _helper()

    assert (code, err) == (0, "")
    assert out.count("\n") == 1
    response = json.loads(out)
    assert response == {
        "headers": {"Authorization": ["Bearer cache-3"]},
        "expires": datetime.fromtimestamp(clock() + 3600 - 60, UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    assert stub.trades[0][1] == "CelestoAI/celesto"


def test_helper_trades_a_new_token_on_every_ask(stub: StubCelesto, clock: Clock) -> None:
    """The helper never hands back a token it gave out before.

    Bazel caches each answer until ``expires`` and asks again once that time
    passes, or earlier after a 401 ``invalid_token`` (see
    ``test_real_bazel_asks_again_after_a_rejected_token``). An earlier token on
    an early ask would be one the gateway refused.
    """
    _login(stub)
    first = json.loads(_helper()[1])["headers"]["Authorization"][0]
    stub.rejected_cache_tokens.add(first.removeprefix("Bearer "))

    clock.now += 60
    code, out, _err = _helper()

    assert code == 0
    second = json.loads(out)["headers"]["Authorization"][0]
    assert second.removeprefix("Bearer ") not in stub.rejected_cache_tokens
    assert len(stub.trades) == 2
    # The access token was still good: no refresh was spent.
    assert stub.token_forms == []


def test_helper_trades_for_the_repository_in_the_uri(stub: StubCelesto) -> None:
    _login(stub)

    assert _helper(f"https://bazel.celesto.ai/CelestoAI/other/ac/{SHA}")[0] == 0

    assert [repository for _token, repository in stub.trades] == ["CelestoAI/other"]


def test_helper_measures_expiry_on_the_laptop_clock(stub: StubCelesto, clock: Clock) -> None:
    """A laptop clock that runs an hour fast must not shorten the token's life."""
    _login(stub)
    stub.server_clock_offset = -3500.0

    response = json.loads(_helper()[1])

    expected = datetime.fromtimestamp(clock() + 3600 - 60, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert response["expires"] == expected


def test_helper_refreshes_an_expired_access_token_and_rotates_it(
    stub: StubCelesto, clock: Clock
) -> None:
    _login(stub)
    before = _bazel_store.read_json(_bazel_store.login_path())
    assert before is not None

    clock.now += 4000
    code, out, err = _helper()

    assert (code, err) == (0, "")
    after = _bazel_store.read_json(_bazel_store.login_path())
    assert after is not None
    assert after["refresh_token"] != before["refresh_token"]
    assert stub.refresh[before["refresh_token"]] is True
    assert stub.trades[-1][0] == after["access_token"]
    assert [form["grant_type"] for form in stub.token_forms] == ["refresh_token"]


def test_helper_refreshes_once_when_the_access_token_is_refused_early(stub: StubCelesto) -> None:
    _login(stub)
    stub.access.clear()  # Celesto no longer accepts the stored access token.

    code, out, _err = _helper()

    assert code == 0
    assert json.loads(out)["headers"]["Authorization"][0].startswith("Bearer cache-")
    assert len(stub.token_forms) == 1


def test_a_refresh_lost_before_celesto_rotated_it_is_retried(
    stub: StubCelesto, clock: Clock
) -> None:
    _login(stub)
    clock.now += 4000
    stub.lose_token_response = "before_commit"

    assert _helper()[0] == 1
    code, _out, err = _helper()

    assert (code, err) == (0, "")
    assert stub.revoked_login is False


def test_a_refresh_lost_after_celesto_rotated_it_ends_in_a_clear_login_error(
    stub: StubCelesto, clock: Clock
) -> None:
    """The retry is refused and Celesto revokes the grant whose new tokens were lost.

    Asking for a new login without retrying would end the same way for the
    user, but would leave that grant's unreceived refresh token alive.
    """
    _login(stub)
    clock.now += 4000
    stub.lose_token_response = "after_commit"

    code, out, err = _helper()
    assert (code, out) == (1, "")
    assert "Could not reach Celesto" in err

    code, out, err = _helper()
    assert (code, out) == (1, "")
    assert "Run 'celesto bazel login'" in err
    assert stub.revoked_login is True


def test_helper_gives_up_on_an_answer_sent_slowly(
    monkeypatch: pytest.MonkeyPatch, stub: StubCelesto
) -> None:
    """httpx limits each read, not the whole call; the helper must stop at its budget."""
    monkeypatch.setattr(bazel, "HELPER_BUDGET", 1.0, raising=False)
    _login(stub)
    stub.drip_seconds = 0.1

    started = time.monotonic()
    code, out, err = _helper()

    assert time.monotonic() - started < 2.0
    assert (code, out) == (1, "")
    assert "took too long" in err


def test_helper_reports_a_malformed_uri(stub: StubCelesto) -> None:
    _login(stub)

    code, out, err = _helper("https://[bazel.celesto.ai/o/r/cas/x")

    assert (code, out) == (1, "")
    assert "not valid" in err


def test_concurrent_helpers_use_a_refresh_token_only_once(stub: StubCelesto, clock: Clock) -> None:
    _login(stub)
    clock.now += 4000
    results: list[int] = []

    def run() -> None:
        results.append(_helper()[0])

    threads = [threading.Thread(target=run) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert results == [0] * 6
    assert stub.revoked_login is False
    assert len(stub.token_forms) == 1
    assert len(stub.trades) == 6


def test_helper_starts_no_refresh_without_time_to_finish_it(
    monkeypatch: pytest.MonkeyPatch, stub: StubCelesto, clock: Clock
) -> None:
    """Bazel kills a slow helper; a kill mid-refresh would cost the login."""
    monkeypatch.setattr(bazel, "HELPER_BUDGET", 2.0, raising=False)
    _login(stub)
    clock.now += 4000

    code, out, err = _helper()

    assert (code, out) == (1, "")
    assert "took too long" in err
    assert stub.token_forms == []


def test_helper_gives_up_on_a_slow_celesto_within_its_budget(
    monkeypatch: pytest.MonkeyPatch, stub: StubCelesto
) -> None:
    monkeypatch.setattr(bazel, "HELPER_BUDGET", 1.0, raising=False)
    _login(stub)
    stub.trade_delay = 4.0

    started = time.monotonic()
    code, out, err = _helper()

    assert time.monotonic() - started < 2.0
    assert (code, out) == (1, "")
    assert err


def test_helper_does_not_wait_forever_for_the_lock(
    monkeypatch: pytest.MonkeyPatch, stub: StubCelesto
) -> None:
    monkeypatch.setattr(bazel, "HELPER_BUDGET", 0.5, raising=False)
    _login(stub)
    results: list[tuple[int, str, str]] = []
    helper = threading.Thread(target=lambda: results.append(_helper()), daemon=True)

    with _bazel_store.locked():
        helper.start()
        helper.join(timeout=5)

    assert not helper.is_alive()
    [(code, out, err)] = results
    assert (code, out) == (1, "")
    assert "Another Celesto credential helper" in err


def test_helper_reports_a_revoked_login_on_stderr_only(stub: StubCelesto, clock: Clock) -> None:
    _login(stub)
    stub.revoked_login = True
    clock.now += 4000

    code, out, err = _helper()

    assert (code, out) == (1, "")
    assert "celesto bazel login" in err


def test_helper_without_a_login(stub: StubCelesto) -> None:
    code, out, err = _helper()
    assert (code, out) == (1, "")
    assert "Run 'celesto bazel login'" in err


def test_helper_reports_a_refused_repository(stub: StubCelesto) -> None:
    _login(stub)
    stub.refused_repositories.add("celestoai/celesto")

    code, out, err = _helper()

    assert (code, out) == (1, "")
    assert "refused Bazel cache access for CelestoAI/celesto" in err


@pytest.mark.parametrize(
    "raw",
    ["", "not json", "[]", '{"uri": 3}', json.dumps({"uri": "https://bazel.celesto.ai/"})],
)
def test_helper_rejects_bad_requests(raw: str) -> None:
    code, out, err = _helper(raw=raw)
    assert (code, out) == (1, "")
    assert err


def test_helper_rejects_other_commands() -> None:
    code, out, err = _helper(action="store")
    assert (code, out) == (2, "")
    assert "'get'" in err


def test_helper_accepts_the_cache_host_with_an_explicit_port(stub: StubCelesto) -> None:
    _login(stub)
    code, out, _err = _helper(f"https://BAZEL.celesto.ai:443/CelestoAI/celesto/cas/{SHA}")
    assert code == 0
    assert json.loads(out)["headers"]["Authorization"][0].startswith("Bearer cache-")


def test_login_replaces_and_revokes_an_earlier_login(
    monkeypatch: pytest.MonkeyPatch, stub: StubCelesto, capsys: pytest.CaptureFixture[str]
) -> None:
    _login(stub)
    old = _bazel_store.read_json(_bazel_store.login_path())
    assert old is not None
    assert _helper()[0] == 0
    _browser(monkeypatch)

    assert main(["bazel", "login", "--base-url", stub.base_url, "--json"]) == 0

    capsys.readouterr()
    new = _bazel_store.read_json(_bazel_store.login_path())
    assert new is not None and new["refresh_token"] != old["refresh_token"]
    assert stub.revoked_tokens == [old["refresh_token"]]


def test_helper_sends_no_token_to_other_hosts(stub: StubCelesto) -> None:
    _login(stub)

    code, out, err = _helper("https://github.com/bazelbuild/bazel/archive/x.tar.gz")

    assert code == 0
    assert json.loads(out) == {"headers": {}}
    assert "Not sending a Celesto token to github.com." in err
    assert stub.trades == []


def test_helper_executable_prints_only_the_response(stub: StubCelesto, tmp_path: Path) -> None:
    """The installed entry point and the click command write nothing else to stdout."""
    home = tmp_path / "subprocess-home"
    bazel_dir = home / ".celesto" / "bazel"
    issued = stub.issue()
    bazel_dir.mkdir(parents=True)
    (bazel_dir / "login.json").write_text(
        json.dumps(
            {
                "base_url": stub.base_url,
                "resource": f"{stub.base_url}/v1/ci-cache",
                "access_token": issued["access_token"],
                "access_expires_at": 4_000_000_000,
                "refresh_token": issued["refresh_token"],
            }
        )
    )
    stub.access[issued["access_token"]] = 4_000_000_000
    env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home)}
    env.pop("PYTEST_CURRENT_TEST", None)
    env.pop(bazel.CACHE_URL_ENV, None)
    request = json.dumps({"uri": CACHE_URI})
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
        response = json.loads(completed.stdout)
        assert response["headers"]["Authorization"][0].startswith("Bearer cache-")


# --- parsing -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("uri", "repository"),
    [
        (f"https://bazel.celesto.ai/CelestoAI/celesto/cas/{SHA}", "CelestoAI/celesto"),
        (f"https://bazel.celesto.ai/o/r.js/ac/{SHA}", "o/r.js"),
        ("https://bazel.celesto.ai/owner/my_repo-2", "owner/my_repo-2"),
        ("https://bazel.celesto.ai/owner/repo/", "owner/repo"),
    ],
)
def test_repository_from_cache_uri(uri: str, repository: str) -> None:
    assert bazel.repository_from_cache_uri(uri) == repository


@pytest.mark.parametrize(
    "uri",
    [
        "https://bazel.celesto.ai/",
        "https://bazel.celesto.ai/owner",
        "https://bazel.celesto.ai/../repo/cas/x",
        "https://bazel.celesto.ai/own%20er/repo",
        "https://bazel.celesto.ai/owner/re$po",
    ],
)
def test_repository_from_cache_uri_rejects(uri: str) -> None:
    with pytest.raises(bazel.BazelError):
        bazel.repository_from_cache_uri(uri)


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
        "build --remote_cache=https://bazel.celesto.ai/CelestoAI/celesto",
        f"build --credential_helper=bazel.celesto.ai={helper}",
        "build --credential_helper_timeout=30s",
        "build --noremote_upload_local_results",
    ]
    assert "celesto bazel login" in captured.err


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
        lines[1] == 'build "--credential_helper=bazel.celesto.ai='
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
    assert "https://bazel.celesto.ai/CelestoAI/other" in text
    assert "https://bazel.celesto.ai/CelestoAI/celesto" not in text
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
        "You are not logged in yet. Run 'celesto bazel login'."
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


@pytest.mark.parametrize(
    "value", ["https://[bad", "https://cache.example.test/proxy", "https://cache.example.test:0x"]
)
def test_setup_reports_a_bad_cache_url_override(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], value: str
) -> None:
    monkeypatch.setenv(bazel.CACHE_URL_ENV, value)

    assert main(["bazel", "setup", "--repo", "o/r", "--json"]) == 1

    error = json.loads(capsys.readouterr().out)["error"]
    assert error["code"] == "invalid_configuration"
    assert bazel.CACHE_URL_ENV in error["message"]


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


def test_setup_uses_the_cache_url_override(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(bazel.CACHE_URL_ENV, "https://bazel.staging.celesto.ai/")
    monkeypatch.setattr(bazel, "helper_path", lambda: "/bin/helper")

    assert main(["bazel", "setup", "--repo", "o/r"]) == 0

    assert capsys.readouterr().out.splitlines()[:2] == [
        "build --remote_cache=https://bazel.staging.celesto.ai/o/r",
        "build --credential_helper=bazel.staging.celesto.ai=/bin/helper",
    ]


# --- real Bazel ------------------------------------------------------------------------


class StubGateway:
    """A Bazel HTTP cache that, like the gateway, answers 401 ``invalid_token`` to bad tokens."""

    def __init__(self) -> None:
        self.rejected: set[str] = set()
        self.requests: list[tuple[str, str, str]] = []  # method, path, token
        gateway = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _answer(self) -> None:
                token = self.headers.get("Authorization", "").removeprefix("Bearer ")
                gateway.requests.append((self.command, self.path, token))
                length = int(self.headers.get("Content-Length", "0"))
                if length:
                    self.rfile.read(length)
                if not token or token in gateway.rejected:
                    self.send_response(401)
                    self.send_header("WWW-Authenticate", 'Bearer error="invalid_token"')
                else:
                    self.send_response(404 if self.command == "GET" else 200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            do_GET = do_PUT = _answer  # noqa: N815

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def gateway() -> Iterator[StubGateway]:
    server = StubGateway()
    yield server
    server.server.shutdown()
    server.server.server_close()


@pytest.mark.skipif(
    not os.environ.get("CELESTO_TEST_REAL_BAZEL") or os.name == "nt",
    reason="runs a real Bazel build; set CELESTO_TEST_REAL_BAZEL=1 with bazel on PATH",
)
def test_real_bazel_asks_again_after_a_rejected_token(
    stub: StubCelesto, gateway: StubGateway, tmp_path: Path
) -> None:
    """Bazel runs the helper again after the cache's 401 and retries with the new token."""
    bazel_binary = shutil.which("bazel")
    assert bazel_binary, "bazel is not on PATH"
    home = tmp_path / "home"
    (home / ".celesto" / "bazel").mkdir(parents=True)
    issued = stub.issue()
    stub.access[issued["access_token"]] = 4_000_000_000
    (home / ".celesto" / "bazel" / "login.json").write_text(
        json.dumps(
            {
                "base_url": stub.base_url,
                "resource": f"{stub.base_url}/v1/ci-cache",
                "access_token": issued["access_token"],
                "access_expires_at": 4_000_000_000,
                "refresh_token": issued["refresh_token"],
            }
        )
    )
    original_user_token = stub.user_token
    issued_cache_tokens: list[str] = []

    def reject_the_first_token(authorization: str, body: str) -> tuple[int, dict[str, Any]]:
        status, payload = original_user_token(authorization, body)
        issued_cache_tokens.append(payload["token"])
        if len(issued_cache_tokens) == 1:
            gateway.rejected.add(payload["token"])
        return status, payload

    stub.user_token = reject_the_first_token  # type: ignore[method-assign]
    helper = tmp_path / "helper"
    helper.write_text(
        "#!/bin/sh\n"
        f"HOME={shlex.quote(str(home))} CELESTO_BAZEL_CACHE_URL={gateway.url} "
        f"exec {shlex.quote(sys.executable)} -c "
        '"from celesto.cli.bazel import credential_helper_main; '
        'raise SystemExit(credential_helper_main())" "$@"\n'
    )
    helper.chmod(0o755)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "MODULE.bazel").write_text("")
    (workspace / "BUILD").write_text(
        'genrule(name = "hello", outs = ["hello.txt"], cmd = "echo hi > $@")\n'
    )
    output_base = tmp_path / "output_base"
    try:
        completed = subprocess.run(
            [
                bazel_binary,
                # The developer's own rc files could turn remote reads off.
                "--ignore_all_rc_files",
                f"--output_base={output_base}",
                "build",
                "//:hello",
                f"--remote_cache={gateway.url}/CelestoAI/celesto",
                f"--credential_helper=127.0.0.1={helper}",
                "--credential_helper_timeout=30s",
                "--noremote_upload_local_results",
            ],
            cwd=workspace,
            capture_output=True,
            text=True,
            timeout=600,
            check=False,
        )
    finally:
        subprocess.run(
            [bazel_binary, "--ignore_all_rc_files", f"--output_base={output_base}", "shutdown"],
            cwd=workspace,
            capture_output=True,
            timeout=120,
            check=False,
        )

    assert completed.returncode == 0, completed.stderr[-2000:]
    assert len(issued_cache_tokens) == 2
    first, second = gateway.requests[:2]
    # The same lookup, first with the token the cache refused, then with the new one.
    assert first[0] == second[0] == "GET"
    assert first[1] == second[1]
    assert first[1].startswith("/CelestoAI/celesto/ac/")
    assert (first[2], second[2]) == tuple(issued_cache_tokens)
