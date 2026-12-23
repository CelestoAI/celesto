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

"""`celesto bazel setup/credential-helper` against a stub Celesto."""

from __future__ import annotations

import io
import json
import os
import shlex
import shutil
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
from urllib.parse import urlsplit

import pytest

from celesto.cli import _credentials, bazel
from celesto.cli.main import main

SHA = "a" * 64
CACHE_URI = f"https://bazel.celesto.ai/CelestoAI/celesto/cas/{SHA}"
API_KEY = "celesto_sk_test"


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
    monkeypatch.delenv(bazel.CACHE_URL_ENV, raising=False)
    monkeypatch.delenv("CELESTO_API_KEY", raising=False)


def _login(stub: StubCelesto) -> None:
    """What 'celesto auth login' saves."""
    _credentials.write_credentials(api_key=API_KEY, email="dev@example.com", base_url=stub.base_url)


def _saved_login(home: Path, stub: StubCelesto) -> None:
    (home / ".celesto").mkdir(parents=True)
    (home / ".celesto" / "credentials").write_text(
        json.dumps({"api_key": API_KEY, "email": "dev@example.com", "base_url": stub.base_url})
    )


def _helper(
    uri: str = CACHE_URI, *, action: str = "get", raw: str | None = None
) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    stdin = io.StringIO(raw if raw is not None else json.dumps({"uri": uri}))
    code = bazel.run_credential_helper(action, stdin=stdin, stdout=stdout, stderr=stderr)
    return code, stdout.getvalue(), stderr.getvalue()


# --- credential helper -----------------------------------------------------------


def test_helper_trades_the_api_key_and_gives_bazel_only_the_cache_token(
    stub: StubCelesto, clock: Clock
) -> None:
    _login(stub)

    code, out, err = _helper()

    assert (code, err) == (0, "")
    assert out.count("\n") == 1
    assert json.loads(out) == {
        "headers": {"Authorization": ["Bearer cache-1"]},
        "expires": datetime.fromtimestamp(clock() + 3600 - 60, UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    assert stub.trades == [(API_KEY, "CelestoAI/celesto")]
    assert API_KEY not in out


def test_bazel_login_and_logout_are_gone(capsys: pytest.CaptureFixture[str]) -> None:
    """One login: 'celesto auth login'."""
    assert main(["bazel", "login"]) != 0
    assert main(["bazel", "logout"]) != 0
    capsys.readouterr()


def test_helper_uses_celesto_api_key_first(monkeypatch: pytest.MonkeyPatch) -> None:
    """Like the CLI's other cloud calls: the variable, then the saved login."""
    _credentials.write_credentials(
        api_key="saved", email="", base_url="https://staging.celesto.example"
    )
    assert bazel.api_login() == ("saved", "https://staging.celesto.example")

    monkeypatch.setenv("CELESTO_API_KEY", " from-env ")

    assert bazel.api_login() == ("from-env", bazel.DEFAULT_BASE_URL)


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


def test_helper_trades_for_the_repository_in_the_uri(stub: StubCelesto) -> None:
    _login(stub)

    assert _helper(f"https://bazel.celesto.ai/CelestoAI/other/ac/{SHA}")[0] == 0

    assert [repository for _key, repository in stub.trades] == ["CelestoAI/other"]


def test_helper_measures_expiry_on_the_laptop_clock(stub: StubCelesto, clock: Clock) -> None:
    """A laptop clock that runs an hour fast must not shorten the token's life."""
    _login(stub)
    stub.server_clock_offset = -3500.0

    response = json.loads(_helper()[1])

    expected = datetime.fromtimestamp(clock() + 3600 - 60, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert response["expires"] == expected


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
    assert "took too long" in err


def test_helper_reports_an_unreachable_celesto(monkeypatch: pytest.MonkeyPatch) -> None:
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        port = unused.getsockname()[1]
    _credentials.write_credentials(api_key=API_KEY, email="", base_url=f"http://127.0.0.1:{port}")

    code, out, err = _helper()

    assert (code, out) == (1, "")
    assert "Could not reach Celesto" in err


def test_helper_reports_a_malformed_uri(stub: StubCelesto) -> None:
    _login(stub)

    code, out, err = _helper("https://[bazel.celesto.ai/o/r/cas/x")

    assert (code, out) == (1, "")
    assert "not valid" in err


def test_helper_reports_a_rejected_api_key_on_stderr_only(stub: StubCelesto) -> None:
    _login(stub)
    stub.api_keys.clear()

    code, out, err = _helper()

    assert (code, out) == (1, "")
    assert "Celesto did not accept your API key" in err
    assert "Run 'celesto auth login'" in err


def test_helper_reports_a_key_without_ci_read(stub: StubCelesto) -> None:
    _login(stub)
    stub.computers_only_keys.add(API_KEY)

    code, out, err = _helper()

    assert (code, out) == (1, "")
    assert "cannot read CI data" in err
    assert "'ci:read'" in err
    assert "run 'celesto auth login'" in err


def test_helper_reports_an_owner_who_left_the_organization(stub: StubCelesto) -> None:
    _login(stub)
    stub.former_members.add(API_KEY)

    code, out, err = _helper()

    assert (code, out) == (1, "")
    assert "no longer a member" in err
    assert "refused Bazel cache access" not in err


def test_helper_without_a_login(stub: StubCelesto) -> None:
    code, out, err = _helper()

    assert (code, out) == (1, "")
    assert "You are not logged in to Celesto. Run 'celesto auth login'." in err
    assert stub.trades == []


@pytest.mark.parametrize("base_url", ["ftp://api.celesto.ai", "https://[bad"])
def test_helper_reports_a_saved_login_with_a_bad_api_url(base_url: str) -> None:
    _credentials.write_credentials(api_key=API_KEY, email="", base_url=base_url)

    code, out, err = _helper()

    assert (code, out) == (1, "")
    assert "invalid API URL" in err
    assert "Run 'celesto auth login' again." in err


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
    _saved_login(home, stub)
    env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home)}
    for name in ("PYTEST_CURRENT_TEST", bazel.CACHE_URL_ENV, "CELESTO_API_KEY"):
        env.pop(name, None)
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

    captured = capsys.readouterr()
    assert captured.out.splitlines()[:2] == [
        "build --remote_cache=https://bazel.staging.celesto.ai/o/r",
        "build --credential_helper=bazel.staging.celesto.ai=/bin/helper",
    ]
    assert (
        f"keep {bazel.CACHE_URL_ENV}=https://bazel.staging.celesto.ai set whenever you build"
        in captured.err
    )


def test_setup_says_nothing_about_the_override_when_it_is_unset(
    stub: StubCelesto, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _login(stub)
    monkeypatch.setattr(bazel, "helper_path", lambda: "/bin/helper")

    assert main(["bazel", "setup", "--repo", "o/r", "--json"]) == 0

    notes = json.loads(capsys.readouterr().out)["data"]["notes"]
    assert not any(bazel.CACHE_URL_ENV in note for note in notes)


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
    _saved_login(home, stub)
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
        f"HOME={shlex.quote(str(home))} CELESTO_API_KEY= CELESTO_BAZEL_CACHE_URL={gateway.url} "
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
