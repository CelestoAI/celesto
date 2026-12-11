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

"""Handlers for ``celesto bazel``: read Celesto's Bazel cache from a laptop.

There is one login: the API key that ``celesto auth login`` saves (or
``CELESTO_API_KEY``), found the same way as by the CLI's other cloud calls.

Bazel reads the cache through a proxy on this machine,
``http://127.0.0.1:<port>/<owner>/<repo>`` (``bazel_proxy``), which trades
the API key for a read-only cache token per repository and reads hits
straight from storage. Bazel never sees the API key or a cache token.

``credential-helper`` implements Bazel's credential helper protocol for that
proxy: it makes sure the proxy is running (starting it if not) and answers
with a login-specific credential the proxy requires, so other users of a shared
machine cannot read through it. Bazel fails the whole build when a helper
fails, so every problem is a warning on stderr and an answer with no
headers; the proxy then refuses Bazel, and Bazel builds without the cache.
Bazel cannot pass arguments to a helper, so the package also installs the
executable ``celesto-bazel-credential-helper``, which ``setup`` puts in
``.bazelrc``.
"""

from __future__ import annotations

import contextlib
import errno
import functools
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any
from urllib.parse import urlsplit

import httpx

from celesto.cli._credentials import read_credentials
from celesto.cli.output import emit_error, emit_json, render_error

DEFAULT_BASE_URL = "https://api.celesto.ai"
PROXY_HOST = "127.0.0.1"
HELPER_EXECUTABLE = "celesto-bazel-credential-helper"

# Everything one helper run does, starting the proxy included. Bazel kills a
# helper after --credential_helper_timeout (10 s by default).
HELPER_BUDGET = 7.0
# How long the proxy waits for requests before it exits.
PROXY_IDLE_SECONDS = 30 * 60
# What ``setup`` sets --credential_helper_timeout to, for slow starts.
HELPER_TIMEOUT_FLAG = "30s"

_NAME = re.compile(r"[A-Za-z0-9_.-]{1,100}")

# Replaced in tests to move the clock.
_now: Callable[[], float] = time.time


class _Budget:
    """The time left for one helper run, on the monotonic clock."""

    def __init__(self, seconds: float) -> None:
        self.deadline = time.monotonic() + seconds

    def remaining(self) -> float:
        return self.deadline - time.monotonic()

    def require(self, minimum: float = 0.1) -> float:
        """The seconds left, or raise if fewer than ``minimum`` are."""
        left = self.remaining()
        if left <= minimum:
            raise _helper_timeout()
        return left

    def post(self, client: httpx.Client, url: str, **kwargs: Any) -> httpx.Response:
        """POST, ending within the budget even if the server sends its answer slowly.

        httpx limits each phase and each read, not the whole call, so the call
        runs on a worker thread that is abandoned at the deadline.
        """
        left = self.require()
        outcome: list[httpx.Response | Exception] = []

        def call() -> None:
            try:
                outcome.append(client.post(url, timeout=httpx.Timeout(left), **kwargs))
            except Exception as exc:  # handed to the caller below
                outcome.append(exc)

        worker = threading.Thread(target=call, daemon=True)
        worker.start()
        worker.join(left)
        if not outcome:
            raise _helper_timeout()
        if isinstance(outcome[0], Exception):
            raise outcome[0]
        return outcome[0]


def _helper_timeout() -> BazelError:
    return BazelError(
        "helper_timeout",
        "Getting a Bazel cache token took too long. Check your connection; "
        "Bazel asks again on the next build.",
    )


class BazelError(Exception):
    """A failure reported with a stable code and a plain-English message."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _not_logged_in() -> BazelError:
    return BazelError(
        "not_logged_in",
        "You are not logged in to Celesto. Run 'celesto auth login'.",
    )


def _key_rejected() -> BazelError:
    return BazelError(
        "api_key_rejected",
        "Celesto did not accept your API key; it may have been revoked. Run 'celesto auth login'.",
    )


def _transport_error(exc: httpx.TransportError) -> BazelError:
    return BazelError(
        "cloud_transport_error",
        f"Could not reach Celesto ({type(exc).__name__}). Check your connection and retry.",
    )


def _invalid_response() -> BazelError:
    return BazelError(
        "cloud_invalid_response",
        "Celesto returned an invalid response. "
        "Retry, or run 'celesto update' if it keeps happening.",
    )


# --- names --------------------------------------------------------------------


def valid_repository(value: str) -> str | None:
    """Return ``owner/repo`` if ``value`` is a valid GitHub repository name, else None."""
    owner, slash, name = value.strip().partition("/")
    if not slash or not _valid_segment(owner) or not _valid_segment(name):
        return None
    return f"{owner}/{name}"


def _valid_segment(value: str) -> bool:
    return bool(_NAME.fullmatch(value)) and value not in {".", ".."}


_SCP_REMOTE = re.compile(r"^(?:[^@/\s]+@)?(?P<host>[^:/\s]+):(?P<path>[^\s]+)$")
_GITHUB_HOSTS = {"github.com", "www.github.com", "ssh.github.com"}


def repository_from_git_remote(url: str) -> str | None:
    """Return ``owner/repo`` for a GitHub remote URL (HTTPS, SSH or scp-like), else None."""
    url = url.strip()
    if "://" in url:
        try:
            parsed = urlsplit(url)
            host, path = parsed.hostname or "", parsed.path
        except ValueError:
            return None
    elif match := _SCP_REMOTE.match(url):
        host, path = match["host"], match["path"]
    else:
        return None
    if host.lower() not in _GITHUB_HOSTS:
        return None
    path = path.strip("/")
    if path.endswith(".git"):
        path = path[: -len(".git")]
    return valid_repository(path) if path.count("/") == 1 else None


def _check_base_url(base_url: str) -> str:
    base_url = base_url.rstrip("/")
    invalid = BazelError(
        "invalid_configuration",
        "The Celesto API URL must use HTTPS; plain HTTP is only allowed for localhost.",
    )
    try:
        parsed = urlsplit(base_url)
        _ = parsed.port  # raises for a port that is not a number in range
    except ValueError:
        raise invalid from None
    local_http = parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
    if not parsed.hostname or (parsed.scheme != "https" and not local_http):
        raise invalid
    return base_url


# --- the API key ---------------------------------------------------------------


def http_client(**kwargs: Any) -> httpx.Client:
    """An httpx client for Celesto and storage that takes proxies from the environment only.

    ``HTTPS_PROXY``, ``HTTP_PROXY``, ``ALL_PROXY`` and ``NO_PROXY`` work as
    usual. httpx's own lookup would also read macOS's system proxy settings
    through SystemConfiguration, which can hang a background process.
    """
    limits = kwargs.get("limits", httpx.Limits())
    verify = httpx.create_ssl_context(trust_env=True)
    mounts: dict[str, httpx.HTTPTransport | None] = {}
    proxies = urllib.request.getproxies_environment()
    for scheme in ("http", "https", "all"):
        url = proxies.get(scheme)
        if url:
            proxy = url if "://" in url else f"http://{url}"
            mounts[f"{scheme}://"] = httpx.HTTPTransport(
                proxy=proxy, limits=limits, verify=verify, trust_env=False
            )
    if mounts:
        for host in proxies.get("no", "").split(","):
            host = host.strip()
            if host == "*":
                mounts = {}
                break
            if host:
                pattern = f"all://*{host}" if host.startswith(".") else f"all://{host}"
                mounts[pattern] = None
    return httpx.Client(trust_env=False, verify=verify, mounts=mounts, **kwargs)


def celesto_api_key() -> tuple[str, str]:
    """The API key and API base URL, found as the CLI's other cloud calls find them.

    ``CELESTO_API_KEY`` first, with the default API; then the key and API that
    ``celesto auth login`` saved.
    """
    key = os.environ.get("CELESTO_API_KEY", "").strip()
    if key:
        return key, DEFAULT_BASE_URL
    stored = read_credentials()
    if not stored or not isinstance(stored["api_key"], str) or not stored["api_key"].strip():
        raise _not_logged_in()
    base_url = stored.get("base_url") or DEFAULT_BASE_URL
    if not isinstance(base_url, str):
        raise _not_logged_in()
    try:
        return stored["api_key"].strip(), _check_base_url(base_url)
    except BazelError:
        raise BazelError(
            "invalid_configuration",
            f"Your saved Celesto login points at an invalid API URL ({base_url}). "
            "Run 'celesto auth login' again.",
        ) from None


def _parse_expiry(body: dict[str, Any]) -> float:
    """When the cache token expires, on this machine's clock.

    ``expiresIn`` is relative, so a laptop clock that runs fast or slow does
    not change it; ``expiresAt`` is the fallback.
    """
    expires_in = body.get("expiresIn")
    if isinstance(expires_in, int | float) and not isinstance(expires_in, bool):
        return _now() + float(expires_in)
    expires_at = body.get("expiresAt")
    if isinstance(expires_at, str):
        try:
            parsed = datetime.fromisoformat(expires_at)
        except ValueError:
            parsed = None
        if parsed is not None:
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            return parsed.timestamp()
    raise _invalid_response()


def _error_code(response: httpx.Response) -> str | None:
    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        return None
    code = detail.get("error_code") if isinstance(detail, dict) else None
    return code if isinstance(code, str) else None


def cache_token(
    repository: str, budget: _Budget | None = None, *, login: tuple[str, str] | None = None
) -> dict[str, Any]:
    """Trade the API key for a new ``{"token", "expires_at"}`` for ``repository``.

    Always a new token; see the module docstring for why nothing is cached here.
    """
    budget = budget or _Budget(HELPER_BUDGET)
    api_key, base_url = login or celesto_api_key()
    with http_client(follow_redirects=False) as client:
        try:
            response = budget.post(
                client,
                f"{base_url}/v1/ci-cache/bazel/user-token",
                json={"repository": repository},
                headers={"Authorization": f"Bearer {api_key}"},
            )
        except httpx.TimeoutException:
            raise _helper_timeout() from None  # httpx's timeout is the budget's remainder
        except httpx.TransportError as exc:
            raise _transport_error(exc) from None
    if response.status_code == 401:
        raise _key_rejected()
    if response.status_code == 403:
        if "insufficient_scope" in response.headers.get("WWW-Authenticate", ""):
            raise BazelError(
                "api_key_scope_required",
                "Your Celesto API key cannot read CI data. Create a key with the default "
                "permissions or 'ci:read' in the dashboard, then run 'celesto auth login' "
                "with it.",
            )
        if _error_code(response) == "organization_access_denied":
            raise BazelError(
                "organization_access_denied",
                "Your API key's owner is no longer a member of its Celesto organization. "
                "Ask an organization owner to restore membership, or run "
                "'celesto auth login' with a key from an organization you belong to.",
            )
        raise BazelError(
            "repository_refused",
            f"Celesto refused Bazel cache access for {repository}. Check that the repository "
            "is connected to your Celesto organization and that its Bazel cache is open to "
            "laptops, or run 'celesto auth login' to use another account.",
        )
    if response.status_code == 429:
        raise BazelError("rate_limited", "Too many Bazel cache token requests. Retry in a minute.")
    if response.status_code == 503:
        raise BazelError(
            "cache_unavailable",
            "Celesto Bazel cache tokens are unavailable right now. Retry later.",
        )
    if response.status_code != 200:
        raise BazelError(
            "cloud_error",
            "Celesto could not issue a Bazel cache token "
            f"(HTTP {response.status_code}). Retry later.",
        )
    try:
        body = response.json()
    except ValueError:
        raise _invalid_response() from None
    token = body.get("token") if isinstance(body, dict) else None
    if not isinstance(token, str) or not token:
        raise _invalid_response()
    return {"token": token, "expires_at": _parse_expiry(body)}


def _rfc3339(timestamp: float) -> str:
    return datetime.fromtimestamp(int(timestamp), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# --- the local proxy -------------------------------------------------------------


def default_port() -> int:
    """This user's proxy port: fixed per user, so ``.bazelrc`` can name it."""
    uid = os.getuid() if hasattr(os, "getuid") else 0
    return 20000 + uid % 10000


def _proxy_dir_error(exc: OSError) -> BazelError:
    from celesto.cli import bazel_proxy

    return BazelError(
        "proxy_folder_error",
        f"Could not use {bazel_proxy.BAZEL_DIR} ({exc.strerror or exc}). Make it a folder "
        f"you own, for example with 'rm -rf {bazel_proxy.BAZEL_DIR}', then build again.",
    )


def _port_taken(port: int) -> BazelError:
    return BazelError(
        "port_in_use",
        f"Another program is using 127.0.0.1:{port}, so the Celesto Bazel cache proxy cannot "
        "run there. Pick a free port with 'celesto bazel setup --port PORT --write'.",
    )


def cache_credential(secret: str, fingerprint: str) -> str:
    # The public health endpoint signs arbitrary UTF-8 nonces. Keep these
    # messages outside that domain, even for an empty (logged out) login.
    return hmac.digest(secret.encode(), b"\xffcache:" + fingerprint.encode(), "sha256").hex()


def login_fingerprint(secret: str) -> str:
    """Which login this process would use, as a value only the secret's holders can compute.

    The proxy reports its own in its health check. The helper compares it with
    its own, so a build never reads the cache with another login's API key.
    """
    try:
        key, base_url = celesto_api_key()
    except BazelError:
        return ""
    return _derive_fingerprint(secret, key, base_url)


@functools.lru_cache(maxsize=8)
def _derive_fingerprint(secret: str, key: str, base_url: str) -> str:
    # A key derivation function, salted with the secret: nothing in the health
    # check's answer helps recover the API key. Cached, since both the helper
    # and every health check ask.
    return hashlib.pbkdf2_hmac(
        "sha256", f"{key}\n{base_url}".encode(), f"celesto-login\n{secret}".encode(), 100_000
    ).hex()


def proxy_pid(port: int, secret: str, *, timeout: float = 1.0) -> int | None:
    """The pid of this user's proxy on ``port``, or None if nothing listens there.

    Raises ``port_in_use`` when something else answers: it never learns the
    secret, because the proxy proves it holds the secret instead of being sent it.
    """
    health = _proxy_health(port, secret, timeout=timeout)
    return None if health is None else health[0]


def _proxy_health(port: int, secret: str, *, timeout: float = 1.0) -> tuple[int, str] | None:
    """``(pid, login fingerprint)`` of this user's proxy on ``port``; see ``proxy_pid``."""
    from celesto.cli import bazel_proxy

    nonce = secrets.token_hex(16)
    try:
        response = httpx.get(
            f"http://{PROXY_HOST}:{port}{bazel_proxy.HEALTH_PATH}",
            trust_env=False,  # never through a proxy, and no system proxy lookup
            params={"nonce": nonce},
            timeout=timeout,
        )
    except httpx.TimeoutException:
        raise BazelError(
            "proxy_not_answering",
            f"The Celesto Bazel cache proxy on 127.0.0.1:{port} did not answer in time. "
            f"Check it with 'celesto bazel status --port {port}', or restart it with "
            f"'celesto bazel stop --port {port}'.",
        ) from None
    except httpx.HTTPError:
        return None  # nothing listening, or a proxy that is stopping
    try:
        body = response.json()
    except ValueError:
        body = None
    if (
        response.status_code != 200
        or not isinstance(body, dict)
        or not isinstance(body.get("proof"), str)
        or not hmac.compare_digest(body["proof"], bazel_proxy.proof(secret, nonce))
    ):
        raise _port_taken(port)
    pid = body.get("pid")
    login = body.get("login")
    return (
        pid if isinstance(pid, int) and not isinstance(pid, bool) else 0,
        login if isinstance(login, str) else "",
    )


def _patient_health(port: int, secret: str, budget: _Budget) -> tuple[int, str] | None:
    """``_proxy_health``, waiting within ``budget`` for a proxy too busy to answer at once."""
    while True:
        try:
            return _proxy_health(port, secret, timeout=max(min(1.0, budget.remaining()), 0.1))
        except BazelError as exc:
            if exc.code != "proxy_not_answering" or budget.remaining() <= 0.2:
                raise


def _stop_proxy(port: int, secret: str, pid: int, *, seconds: float) -> None:
    """Ask this user's proxy on ``port`` to stop, and wait until it has."""
    from celesto.cli import bazel_proxy

    with contextlib.suppress(httpx.HTTPError):
        httpx.post(
            f"http://{PROXY_HOST}:{port}{bazel_proxy.STOP_PATH}",
            trust_env=False,
            headers={"Authorization": f"Bearer {secret}"},
            timeout=min(5.0, max(seconds, 0.1)),
        )
    deadline = time.monotonic() + seconds
    while proxy_pid(port, secret) is not None:
        if time.monotonic() > deadline:
            raise BazelError(
                "proxy_still_running",
                f"The Celesto Bazel cache proxy (pid {pid}) did not stop. "
                f"Stop it with 'kill {pid}'.",
            )
        time.sleep(0.1)


@contextmanager
def _start_lock(port: int, budget: _Budget) -> Iterator[None]:
    """Only one process starts the proxy for ``port`` at a time.

    POSIX only; elsewhere the port's bind decides which start wins.
    """
    try:
        import fcntl
    except ImportError:
        yield
        return
    from celesto.cli import bazel_proxy

    with open(bazel_proxy.BAZEL_DIR / f"start-{port}.lock", "a") as handle:
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if budget.remaining() <= 0.05:
                    raise _helper_timeout() from None
                time.sleep(0.05)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _spawn_proxy(port: int) -> None:
    from celesto.cli import bazel_proxy

    log_path = bazel_proxy.BAZEL_DIR / "serve.log"
    with contextlib.suppress(OSError):
        if log_path.stat().st_size > 5 * 1024 * 1024:
            log_path.unlink()
    kwargs: dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
    else:
        kwargs["start_new_session"] = True
    with open(log_path, "ab") as log_file:
        # Never hand the child Bazel's pipes: Bazel reads the helper's stdout to its end.
        subprocess.Popen(
            [
                sys.executable,
                "-m",
                "celesto.cli.bazel_proxy",
                "--port",
                str(port),
                "--idle-timeout",
                str(PROXY_IDLE_SECONDS),
            ],
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=log_file,
            close_fds=True,
            **kwargs,
        )


def ensure_proxy(port: int, budget: _Budget) -> tuple[str, int]:
    """Start this user's proxy on ``port`` if it is not running. Returns ``(credential, pid)``.

    A running proxy that would read the cache with another login (another
    ``CELESTO_API_KEY``) is replaced by one started with this process's login.
    """
    from celesto.cli import bazel_proxy

    try:
        secret = bazel_proxy.load_secret(create=True)
    except OSError as exc:
        raise _proxy_dir_error(exc) from None
    assert secret is not None
    mine = login_fingerprint(secret)
    credential = cache_credential(secret, mine)
    health = _patient_health(port, secret, budget)
    if health is not None and hmac.compare_digest(health[1], mine):
        return credential, health[0]
    try:
        with _start_lock(port, budget):
            health = _patient_health(port, secret, budget)
            if health is not None:
                if hmac.compare_digest(health[1], mine):
                    return credential, health[0]
                _stop_proxy(port, secret, health[0], seconds=max(budget.remaining() - 1, 0.5))
            _spawn_proxy(port)
            while True:
                time.sleep(0.1)
                left = budget.remaining()
                if left < 0.1:
                    break
                try:
                    pid = proxy_pid(port, secret, timeout=min(1.0, left))
                except BazelError as exc:
                    if exc.code != "proxy_not_answering":
                        raise
                    continue  # still starting up
                if pid is not None:
                    return credential, pid
    except OSError as exc:
        raise _proxy_dir_error(exc) from None
    raise BazelError(
        "proxy_not_started",
        f"The Celesto Bazel cache proxy did not start on 127.0.0.1:{port}. "
        f"See {bazel_proxy.BAZEL_DIR / 'serve.log'}, or run 'celesto bazel serve --port {port}' "
        "to see the error.",
    )


def _proxy_port(uri: str) -> int | None:
    """The port of a request for the local proxy, or None for any other URL."""
    try:
        parts = urlsplit(uri)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme.lower() != "http" or parts.hostname not in (PROXY_HOST, "localhost"):
        return None
    return port


def run_credential_helper(
    action: str,
    *,
    stdin: IO[str] | None = None,
    stdout: IO[str] | None = None,
    stderr: IO[str] | None = None,
) -> int:
    """Answer one Bazel credential helper request.

    Writes exactly one JSON object to stdout. Bazel fails the build when a
    helper fails, so for every request Bazel makes this exits 0: a problem is
    a warning on stderr and an answer with no headers, and Bazel then builds
    without the cache. Exit 1 and 2 are for requests Bazel never makes.
    """
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    stderr = stderr or sys.stderr
    budget = _Budget(HELPER_BUDGET)
    prefix = "celesto bazel credential-helper: "

    def answer(headers: dict[str, list[str]]) -> int:
        body: dict[str, Any] = {"headers": headers}
        # Bazel caches even empty answers by URI across builds. Each build
        # must check the listener and the current login again.
        body["expires"] = _rfc3339(_now())
        stdout.write(json.dumps(body) + "\n")
        stdout.flush()
        return 0

    if action != "get":
        print(
            f"{prefix}Unsupported command '{action}'. Bazel runs this helper with 'get'.",
            file=stderr,
        )
        return 2
    try:
        request = json.loads(stdin.read())
    except ValueError:
        request = None
    uri = request.get("uri") if isinstance(request, dict) else None
    if not isinstance(uri, str) or not uri:
        print(
            f"{prefix}Expected a JSON request such as "
            '{"uri": "http://127.0.0.1:<port>/<owner>/<repo>"} on standard input. '
            "Bazel sends this; run the helper through Bazel.",
            file=stderr,
        )
        return 1
    port = _proxy_port(uri)
    if port is None:
        # A helper configured without a scope is asked about every host.
        # Never send the secret there; let Bazel go on without it.
        host = urlsplit(uri).hostname if "://" in uri else None
        print(
            f"{prefix}Not sending the Celesto cache secret to {host or 'that URL'}. "
            f"Scope the helper with --credential_helper={PROXY_HOST}=...; "
            "'celesto bazel setup' prints the right lines.",
            file=stderr,
        )
        return answer({})
    try:
        credential, _pid = ensure_proxy(port, budget)
    except BazelError as exc:
        print(f"{prefix}{exc} Building without the Celesto cache.", file=stderr)
        return answer({})
    return answer({"Authorization": [f"Bearer {credential}"]})


def credential_helper_main(argv: list[str] | None = None) -> int:
    """Entry point of ``celesto-bazel-credential-helper`` (Bazel passes ``get``)."""
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print(
            f"usage: {HELPER_EXECUTABLE} get\n"
            "Bazel runs this with a JSON request on standard input. "
            "Run 'celesto bazel setup' to configure it.",
            file=sys.stderr,
        )
        return 2
    return run_credential_helper(args[0])


# --- commands ----------------------------------------------------------------


def _fail(command: str, error: BazelError, *, json_output: bool) -> int:
    if json_output:
        return emit_error(command, error.code, str(error))
    render_error(str(error))
    return 1


def run_serve(*, port: int) -> int:
    """Handle ``celesto bazel serve``: the proxy in the foreground, logging to stderr."""
    import logging

    from celesto.cli import bazel_proxy

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stderr
    )
    try:
        secret = bazel_proxy.load_secret(create=True)
        assert secret is not None
        if proxy_pid(port, secret) is not None:
            print(
                f"The Celesto Bazel cache proxy is already running on 127.0.0.1:{port}. "
                f"Stop it with 'celesto bazel stop --port {port}' first.",
                file=sys.stderr,
            )
            return 1
    except OSError as exc:
        render_error(str(_proxy_dir_error(exc)))
        return 1
    except BazelError as exc:
        render_error(str(exc))
        return 1
    return bazel_proxy.serve(port, idle_seconds=PROXY_IDLE_SECONDS)


def run_start(*, port: int, json_output: bool) -> int:
    """Handle ``celesto bazel start``."""
    command = "bazel.start"
    try:
        _credential, pid = ensure_proxy(port, _Budget(15.0))
    except BazelError as exc:
        return _fail(command, exc, json_output=json_output)
    if json_output:
        emit_json(command, 0, data={"running": True, "port": port, "pid": pid})
    else:
        print(f"The Celesto Bazel cache proxy is running on http://127.0.0.1:{port} (pid {pid}).")
    return 0


def run_stop(*, port: int, json_output: bool) -> int:
    """Handle ``celesto bazel stop``."""
    from celesto.cli import bazel_proxy

    command = "bazel.stop"
    try:
        secret = bazel_proxy.load_secret(create=False)
        pid = proxy_pid(port, secret) if secret else None
        if secret and pid is not None:
            _stop_proxy(port, secret, pid, seconds=5)
    except OSError as exc:
        return _fail(command, _proxy_dir_error(exc), json_output=json_output)
    except BazelError as exc:
        return _fail(command, exc, json_output=json_output)
    stopped = pid is not None
    if json_output:
        emit_json(command, 0, data={"stopped": stopped, "port": port})
    elif stopped:
        print(f"Stopped the Celesto Bazel cache proxy on 127.0.0.1:{port}.")
    else:
        print(f"The Celesto Bazel cache proxy was not running on 127.0.0.1:{port}.")
    return 0


def run_status(*, port: int, json_output: bool) -> int:
    """Handle ``celesto bazel status``."""
    from celesto.cli import bazel_proxy

    command = "bazel.status"
    try:
        secret = bazel_proxy.load_secret(create=False)
        pid = proxy_pid(port, secret) if secret else None
    except OSError as exc:
        return _fail(command, _proxy_dir_error(exc), json_output=json_output)
    except BazelError as exc:
        return _fail(command, exc, json_output=json_output)
    log_path = str(bazel_proxy.BAZEL_DIR / "serve.log")
    if json_output:
        emit_json(
            command,
            0,
            data={"running": pid is not None, "port": port, "pid": pid, "log": log_path},
        )
    elif pid is not None:
        print(f"The Celesto Bazel cache proxy is running on http://127.0.0.1:{port} (pid {pid}).")
        print(f"Log: {log_path}")
    else:
        print(
            f"The Celesto Bazel cache proxy is not running on 127.0.0.1:{port}. Bazel starts it "
            "when it builds, or run 'celesto bazel start'."
        )
    return 0


_WORKSPACE_FILES = ("MODULE.bazel", "WORKSPACE.bazel", "WORKSPACE", "REPO.bazel")
BLOCK_BEGIN = "# BEGIN celesto bazel cache (managed by 'celesto bazel setup')"
BLOCK_END = "# END celesto bazel cache"


def _git(*args: str, cwd: Path) -> str | None:
    try:
        completed = subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, text=True, timeout=10, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return completed.stdout.strip() if completed.returncode == 0 else None


def workspace_root(start: Path) -> Path:
    """The nearest directory with a Bazel workspace file, else the git root, else ``start``."""
    for directory in (start, *start.parents):
        if any((directory / name).is_file() for name in _WORKSPACE_FILES):
            return directory
    top = _git("rev-parse", "--show-toplevel", cwd=start)
    return Path(top) if top else start


def repository_from_git(cwd: Path) -> str | None:
    """``owner/repo`` from the ``origin`` remote, or from the only remote."""
    url = _git("remote", "get-url", "origin", cwd=cwd)
    if url is None:
        remotes = (_git("remote", cwd=cwd) or "").split()
        if len(remotes) == 1:
            url = _git("remote", "get-url", remotes[0], cwd=cwd)
    return repository_from_git_remote(url) if url else None


def helper_path() -> str:
    """An absolute path to ``celesto-bazel-credential-helper``, or its bare name."""
    names = (
        [HELPER_EXECUTABLE + ".exe", HELPER_EXECUTABLE] if os.name == "nt" else [HELPER_EXECUTABLE]
    )
    # Next to this Python first: the helper installed with this copy of celesto.
    for directory in (Path(sys.executable).parent, Path(sys.argv[0]).resolve().parent):
        for name in names:
            candidate = directory / name
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
    found = shutil.which(HELPER_EXECUTABLE)
    return str(Path(found).resolve()) if found else HELPER_EXECUTABLE


def _rc_word(value: str) -> str:
    if not re.search(r"[\s\"'\\]", value):
        return value
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def bazelrc_lines(repository: str, *, port: int, helper: str) -> list[str]:
    return [
        f"build --remote_cache=http://{PROXY_HOST}:{port}/{repository}",
        f"build {_rc_word(f'--credential_helper={PROXY_HOST}={helper}')}",
        f"build --credential_helper_timeout={HELPER_TIMEOUT_FLAG}",
        "build --remote_upload_local_results=false",
        "build --remote_local_fallback",
        "build --remote_download_toplevel",
    ]


TOOLS_BAZEL = """#!/usr/bin/env bash
# Starts the Celesto Bazel cache proxy before Bazel runs, when celesto is
# installed. Bazel's credential helper starts it anyway; this saves that wait.
if command -v celesto >/dev/null 2>&1; then
  celesto bazel start >/dev/null 2>&1 || true
fi
exec "${BAZEL_REAL:?run this through Bazel}" "$@"
"""


def _write_block(path: Path, lines: list[str]) -> None:
    try:
        path = path.resolve()  # write through a symbolic link rather than replace it
    except RuntimeError:  # a symbolic link loop, before Python 3.13
        raise OSError(errno.ELOOP, os.strerror(errno.ELOOP), str(path)) from None
    block = "\n".join([BLOCK_BEGIN, *lines, BLOCK_END]) + "\n"
    try:
        existing = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        existing = ""
    pattern = re.compile(re.escape(BLOCK_BEGIN) + r".*?" + re.escape(BLOCK_END) + r"\n?", re.S)
    if pattern.search(existing):
        updated = pattern.sub(lambda _match: block, existing, count=1)
    else:
        separator = (
            ""
            if not existing or existing.endswith("\n\n")
            else ("\n" if existing.endswith("\n") else "\n\n")
        )
        updated = existing + separator + block
    _replace_text(path, updated)


def _replace_text(path: Path, text: str) -> None:
    """Replace ``path`` atomically, keeping its mode, so a failed write leaves it whole."""
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except FileNotFoundError:
        mode = 0o644
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            if os.name != "nt":
                os.fchmod(handle.fileno(), mode)
            handle.write(text)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def run_setup(
    *,
    repository: str | None,
    write: bool,
    file: str | None,
    port: int | None,
    json_output: bool,
) -> int:
    """Handle ``celesto bazel setup``."""
    command = "bazel.setup"
    cwd = Path.cwd()
    port = port or default_port()
    try:
        if repository is not None:
            chosen = valid_repository(repository)
            if chosen is None:
                raise BazelError(
                    "invalid_repository",
                    f"'{repository}' is not a GitHub repository name. Pass --repo OWNER/REPO.",
                )
        else:
            chosen = repository_from_git(cwd)
            if chosen is None:
                raise BazelError(
                    "repository_unknown",
                    "Could not find a GitHub repository in this directory's git remotes. "
                    "Run 'celesto bazel setup --repo OWNER/REPO'.",
                )
    except BazelError as exc:
        return _fail(command, exc, json_output=json_output)

    helper = helper_path()
    lines = bazelrc_lines(chosen, port=port, helper=helper)
    notes: list[str] = []
    if helper == HELPER_EXECUTABLE:
        notes.append(
            f"Could not find {HELPER_EXECUTABLE} next to celesto, so Bazel will look it up on "
            "PATH. Reinstall celesto if Bazel cannot find it."
        )
    try:
        celesto_api_key()
    except BazelError as exc:
        notes.append(str(exc))

    target: Path | None = None
    if write:
        root = workspace_root(cwd)
        target = Path(file).expanduser() if file else root / "user.bazelrc"
        if not target.is_absolute():
            target = cwd / target
        try:
            _write_block(target, lines)
        except OSError as exc:
            return _fail(
                command,
                BazelError(
                    "write_failed",
                    f"Could not write {target} ({exc.strerror or exc}). "
                    "Check the path, or run 'celesto bazel setup' and copy the lines yourself.",
                ),
                json_output=json_output,
            )
        main_rc = root / ".bazelrc"
        if target == root / "user.bazelrc" and not _imports_user_rc(main_rc):
            notes.append(
                f"Bazel reads user.bazelrc only if {main_rc} has this line: "
                "try-import %workspace%/user.bazelrc"
            )
    else:
        notes.append(
            "These lines name a program on this machine, so keep them out of a shared .bazelrc. "
            "Run 'celesto bazel setup --write' to save them to user.bazelrc."
        )

    if json_output:
        emit_json(
            command,
            0,
            data={
                "repository": chosen,
                "lines": lines,
                "written_to": str(target) if target else None,
                "notes": notes,
            },
        )
        return 0
    if target is not None:
        print(f"Wrote the Celesto Bazel cache settings for {chosen} to {target}.")
    else:
        print("\n".join(lines))
    for note in notes:
        print(note, file=sys.stderr)
    return 0


def _imports_user_rc(path: Path) -> bool:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False
    return bool(re.search(r"^\s*(try-)?import\s+%workspace%/user\.bazelrc\s*$", text, re.M))
