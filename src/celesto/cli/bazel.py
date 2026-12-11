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

``login`` signs in through Celesto's OAuth server as the first-party public
client ``celesto-cli`` (authorization code, PKCE S256, a loopback redirect on
a random ``127.0.0.1`` port) for the CI cache resource and ``ci_cache:read``
only. No API key is involved.

``credential-helper`` implements Bazel's credential helper protocol. For each
repository it trades the OAuth access token at
``POST /v1/ci-cache/bazel/user-token`` for a read-only cache token that lasts
an hour at most. Bazel cannot pass arguments to a helper, so the package also
installs the executable ``celesto-bazel-credential-helper``, which ``setup``
puts in ``.bazelrc``.

The helper keeps no cache tokens of its own; Bazel caches them. Bazel keeps a
helper's answer per cache base URI until the answer's ``expires`` time. When
the gateway answers 401 ``Bearer error="invalid_token"``, Bazel clears that
cache and runs the helper again (``HttpCacheClient.refreshCredentials``). So a
token the gateway stops accepting (a signing-key rotation, the organization's
cache turned off and on) is replaced on the next request, never kept until
it expires. The cost is one trade per Bazel server about once an hour, far
under the per-member limit (30 a minute).

The generated cloud client predates the user-token route, and the OAuth
endpoints take untyped form bodies, so these calls use ``httpx`` directly.
"""

from __future__ import annotations

import base64
import errno
import hashlib
import html
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from collections.abc import Callable
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import IO, Any
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from celesto.cli import _bazel_store as store
from celesto.cli.output import emit_error, emit_json, render_error

CLIENT_ID = "celesto-cli"
SCOPE = "ci_cache:read"
DEFAULT_BASE_URL = "https://api.celesto.ai"
DEFAULT_CACHE_URL = "https://bazel.celesto.ai"
# Points the helper and ``setup`` at another cache, such as a staging gateway.
CACHE_URL_ENV = "CELESTO_BAZEL_CACHE_URL"
HELPER_EXECUTABLE = "celesto-bazel-credential-helper"
CALLBACK_PATH = "/callback"

# Refresh the OAuth access token when it has less than this left.
ACCESS_TOKEN_MARGIN = 60.0
# Tell Bazel to ask again this long before the cache token really expires.
BAZEL_EXPIRY_SKEW = 60.0
# For login and logout, which a person waits on.
HTTP_TIMEOUT = 15.0
# Everything one helper run does over the network, lock wait included. Bazel
# kills a helper after --credential_helper_timeout (10 s by default); a kill
# after Celesto rotated the refresh token, but before it was saved, would
# make the next refresh reuse the old one, and Celesto then revokes the login.
HELPER_BUDGET = 7.0
# Start a refresh only with at least this much of the budget left.
REFRESH_MIN_BUDGET = 3.0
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
        runs on a worker thread that is abandoned at the deadline. A lost
        refresh answer is handled like any other (see ``_refresh``).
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
        "You are not logged in to the Celesto Bazel cache. Run 'celesto bazel login'.",
    )


def _login_expired() -> BazelError:
    return BazelError(
        "login_expired",
        "Your Celesto Bazel cache login has expired or was revoked. Run 'celesto bazel login'.",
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


def repository_from_cache_uri(uri: str) -> str:
    """Return ``owner/repo`` from a cache URI such as ``https://bazel.celesto.ai/o/r/cas/<sha>``."""
    segments = [segment for segment in urlsplit(uri).path.split("/") if segment]
    repository = valid_repository("/".join(segments[:2])) if len(segments) >= 2 else None
    if repository is None:
        raise BazelError(
            "invalid_cache_uri",
            "Bazel asked for credentials for a URL without a repository. "
            "Set --remote_cache to https://bazel.celesto.ai/<owner>/<repo>; "
            "'celesto bazel setup' prints the right lines.",
        )
    return repository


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


def cache_url() -> str:
    """The cache's base URL: ``$CELESTO_BAZEL_CACHE_URL`` or ``https://bazel.celesto.ai``."""
    value = os.environ.get(CACHE_URL_ENV, "").strip() or DEFAULT_CACHE_URL
    invalid = BazelError(
        "invalid_configuration",
        f"{CACHE_URL_ENV} must be an HTTPS URL with no path, such as {DEFAULT_CACHE_URL}. "
        "Unset it to use the default.",
    )
    try:
        base = _check_base_url(value)
    except BazelError:
        raise invalid from None
    # The repository is the first two path segments, so the cache must be served at the root.
    parts = urlsplit(base)
    if parts.path or parts.query or parts.fragment:
        raise invalid
    return base


def resource_url(base_url: str) -> str:
    """The OAuth resource of the CI cache on this API."""
    return f"{base_url}/v1/ci-cache"


# --- OAuth -------------------------------------------------------------------


def new_pkce_pair() -> tuple[str, str]:
    """Return a PKCE ``(verifier, S256 challenge)`` pair (RFC 7636)."""
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _http() -> httpx.Client:
    return httpx.Client(timeout=HTTP_TIMEOUT, follow_redirects=False)


def _token_call(
    client: httpx.Client,
    base_url: str,
    form: dict[str, str],
    *,
    budget: _Budget | None = None,
) -> dict[str, Any]:
    """POST the token endpoint and return the stored login it yields."""
    url = f"{base_url}/oauth/token"
    try:
        if budget is None:
            response = client.post(url, data=form)
        else:
            response = budget.post(client, url, data=form)
    except httpx.TransportError as exc:
        raise _transport_error(exc) from None
    if response.status_code == 400:
        try:
            error = response.json().get("error")
        except (ValueError, AttributeError):
            error = None
        if error == "invalid_grant":
            raise _login_expired()
    if response.status_code == 429:
        raise BazelError(
            "rate_limited", "Celesto is receiving too many sign-in requests. Retry in a minute."
        )
    if response.status_code >= 500:
        raise BazelError(
            "cloud_error",
            f"Celesto's sign-in service failed (HTTP {response.status_code}). Retry later.",
        )
    if response.status_code != 200:
        raise BazelError(
            "oauth_error",
            f"Celesto refused the sign-in (HTTP {response.status_code}). "
            "Run 'celesto bazel login' to try again.",
        )
    try:
        body = response.json()
        access_token = body["access_token"]
        refresh_token = body["refresh_token"]
        expires_in = float(body["expires_in"])
    except (ValueError, KeyError, TypeError):
        raise _invalid_response() from None
    if not isinstance(access_token, str) or not isinstance(refresh_token, str):
        raise _invalid_response()
    return {
        "base_url": base_url,
        "client_id": CLIENT_ID,
        "resource": form["resource"],
        "scope": body.get("scope") if isinstance(body.get("scope"), str) else SCOPE,
        "access_token": access_token,
        "access_expires_at": _now() + expires_in,
        "refresh_token": refresh_token,
    }


def _revoke(client: httpx.Client, base_url: str, token: str) -> bool:
    """Revoke a token at Celesto. Revoking the refresh token ends the whole login."""
    try:
        response = client.post(
            f"{base_url}/oauth/revoke", data={"token": token, "client_id": CLIENT_ID}
        )
    except httpx.TransportError:
        return False
    return response.status_code == 200


class _Callback:
    """The first redirect that carries our ``state``."""

    def __init__(self, state: str) -> None:
        self.state = state
        self.result: dict[str, str] | None = None
        self.done = threading.Event()
        self.lock = threading.Lock()


def _callback_handler(callback: _Callback) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        # A browser may open a speculative connection and never send on it.
        timeout = 5

        def do_GET(self) -> None:  # noqa: N802 - http.server's name
            parsed = urlsplit(self.path)
            query = {key: values[0] for key, values in parse_qs(parsed.query).items() if values}
            state = query.get("state", "")
            if parsed.path != CALLBACK_PATH or not secrets.compare_digest(
                state.encode(), callback.state.encode()
            ):
                # Not our redirect (a favicon, a stale tab, or someone else's state).
                self._reply(404, "This is not the Celesto sign-in you started.")
                return
            # The first matching redirect wins, and the login goes on even if
            # the browser hangs up before it reads the reply.
            with callback.lock:
                first = not callback.done.is_set()
                if first:
                    callback.result = query
                    callback.done.set()
            if not first:
                self._reply(409, "This sign-in has already finished. You can close this tab.")
            elif "code" in query:
                self._reply(
                    200, "You are signed in. You can close this tab and return to the terminal."
                )
            else:
                self._reply(400, "Sign-in did not finish. Return to the terminal for details.")

        def _reply(self, status: int, message: str) -> None:
            body = (
                "<!doctype html><meta charset=utf-8><title>Celesto</title>"
                f"<p style='font-family:sans-serif'>{html.escape(message)}</p>"
            ).encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return  # keep the terminal quiet

    return Handler


def _oauth_error_code(value: str) -> str:
    return value if re.fullmatch(r"[a-z_]{1,64}", value) else "unknown_error"


def _browser_login(
    base_url: str, *, open_browser: bool, timeout: float, notice: IO[str]
) -> dict[str, Any]:
    """Run the authorization-code flow and return the new login."""
    verifier, challenge = new_pkce_pair()
    callback = _Callback(secrets.token_urlsafe(32))
    # Threaded, so an idle connection can't keep the redirect from being read,
    # and daemon threads, so shutting down never waits for one.
    server = ThreadingHTTPServer(("127.0.0.1", 0), _callback_handler(callback))
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1})
    thread.daemon = True
    thread.start()
    try:
        redirect_uri = f"http://127.0.0.1:{server.server_address[1]}{CALLBACK_PATH}"
        resource = resource_url(base_url)
        authorize_url = f"{base_url}/oauth/authorize?" + urlencode(
            {
                "response_type": "code",
                "client_id": CLIENT_ID,
                "redirect_uri": redirect_uri,
                "state": callback.state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "resource": resource,
                "scope": SCOPE,
            }
        )
        print(
            "Sign in to Celesto in your browser to give this machine read access "
            "to your organization's Bazel cache.",
            file=notice,
        )
        print(
            (
                "If your browser does not open, visit:"
                if open_browser
                else "Open this URL to sign in:"
            )
            + f"\n\n  {authorize_url}\n",
            file=notice,
            flush=True,
        )
        if open_browser:
            # On Unix a text-mode browser can hold webbrowser.open() until it exits.
            threading.Thread(target=webbrowser.open, args=(authorize_url,), daemon=True).start()
        if not callback.done.wait(timeout):
            raise BazelError(
                "login_timeout",
                f"No sign-in arrived from the browser within {int(timeout)} seconds. "
                "Run 'celesto bazel login' to try again.",
            )
    finally:
        server.shutdown()
        server.server_close()

    result = callback.result or {}
    if "code" not in result:
        error = _oauth_error_code(result.get("error", ""))
        if error == "access_denied":
            raise BazelError(
                "login_cancelled",
                "Sign-in was cancelled in the browser. Run 'celesto bazel login' to try again.",
            )
        raise BazelError(
            "oauth_error",
            f"Celesto refused the sign-in ({error}). Run 'celesto bazel login' to try again, "
            "or run 'celesto update' if it keeps happening.",
        )
    try:
        with _http() as client:
            return _token_call(
                client,
                base_url,
                {
                    "grant_type": "authorization_code",
                    "code": result["code"],
                    "redirect_uri": redirect_uri,
                    "client_id": CLIENT_ID,
                    "code_verifier": verifier,
                    "resource": resource,
                },
            )
    except BazelError as exc:
        if exc.code != "login_expired":
            raise
        raise BazelError(
            "oauth_error",
            "Celesto did not accept the sign-in code. Run 'celesto bazel login' to try again.",
        ) from None


# --- the credential helper's token logic -------------------------------------


def _read_login() -> dict[str, Any]:
    login = store.read_json(store.login_path())
    if login is None or not all(
        isinstance(login.get(key), str) for key in ("base_url", "refresh_token", "resource")
    ):
        raise _not_logged_in()
    return login


def _refresh(client: httpx.Client, login: dict[str, Any], budget: _Budget) -> dict[str, Any]:
    """Rotate the refresh token and save the new pair before anything else.

    If the response is lost, the stored refresh token is sent again on the
    next refresh attempt, on purpose. Celesto may not have rotated it, and then the retry
    works. If Celesto did rotate it, the retry is refused, Celesto revokes
    the grant whose new tokens never arrived, and the helper asks for
    'celesto bazel login'. That is the same outcome for the user as refusing
    to retry, without leaving the grant's unreceived refresh token alive.
    """
    base_url = _check_base_url(login["base_url"])
    budget.require(REFRESH_MIN_BUDGET)
    fresh = _token_call(
        client,
        base_url,
        {
            "grant_type": "refresh_token",
            "refresh_token": login["refresh_token"],
            "client_id": CLIENT_ID,
            "resource": login["resource"],
        },
        budget=budget,
    )
    # The old refresh token is spent; losing the new one would end the login.
    store.write_json(store.login_path(), fresh)
    return fresh


def _access_token(
    client: httpx.Client, login: dict[str, Any], budget: _Budget, *, force: bool
) -> dict[str, Any]:
    expires_at = login.get("access_expires_at")
    if (
        force
        or not isinstance(login.get("access_token"), str)
        or not isinstance(expires_at, int | float)
        or expires_at - _now() < ACCESS_TOKEN_MARGIN
    ):
        return _refresh(client, login, budget)
    return login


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


def _trade(
    client: httpx.Client, login: dict[str, Any], repository: str, budget: _Budget
) -> dict[str, Any]:
    """Trade the OAuth access token for a cache token for ``repository``."""
    base_url = _check_base_url(login["base_url"])
    try:
        response = budget.post(
            client,
            f"{base_url}/v1/ci-cache/bazel/user-token",
            json={"repository": repository},
            headers={"Authorization": f"Bearer {login['access_token']}"},
        )
    except httpx.TransportError as exc:
        raise _transport_error(exc) from None
    if response.status_code == 401:
        raise _login_expired()
    if response.status_code == 403:
        raise BazelError(
            "repository_refused",
            f"Celesto refused Bazel cache access for {repository}. Check that the repository "
            "is connected to the organization you chose at sign-in and that its Bazel cache "
            "is open to laptops. To sign in to another organization, run 'celesto bazel login'.",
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


def cache_token(repository: str, budget: _Budget | None = None) -> dict[str, Any]:
    """Trade for a new ``{"token", "expires_at"}`` for ``repository``.

    Always a new token (see the module docstring for why nothing is cached
    here). The store's lock covers only reading and refreshing the OAuth
    login, so concurrent helpers never spend the same refresh token twice.
    """
    budget = budget or _Budget(HELPER_BUDGET)
    with _http() as client:
        with store.locked(timeout=budget.remaining()):
            stored = _read_login()
            login = _access_token(client, stored, budget, force=False)
        try:
            return _trade(client, login, repository, budget)
        except BazelError as exc:
            if exc.code != "login_expired" or login is not stored:
                raise
        # The stored access token was refused before its time; refresh once and retry.
        with store.locked(timeout=budget.remaining()):
            current = _read_login()
            if current["refresh_token"] == stored["refresh_token"]:
                login = _access_token(client, current, budget, force=True)
            else:
                login = current  # Another helper refreshed while we traded.
        return _trade(client, login, repository, budget)


def _rfc3339(timestamp: float) -> str:
    return datetime.fromtimestamp(int(timestamp), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _origin(url: str) -> tuple[str, str, int | None]:
    """Scheme, host and port of ``url``; raises ValueError for a URL that does not parse."""
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    default = {"https": 443, "http": 80}.get(scheme)
    return scheme, (parts.hostname or "").lower(), parts.port or default


def run_credential_helper(
    action: str,
    *,
    stdin: IO[str] | None = None,
    stdout: IO[str] | None = None,
    stderr: IO[str] | None = None,
) -> int:
    """Answer one Bazel credential helper request.

    Writes exactly one JSON object to stdout on success. Never prompts; every
    failure goes to stderr with exit status 1 (2 for a request Bazel never makes).
    """
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    stderr = stderr or sys.stderr
    budget = _Budget(HELPER_BUDGET)
    prefix = "celesto bazel credential-helper: "
    if action != "get":
        print(
            f"{prefix}Unsupported command '{action}'. Bazel runs this helper with 'get'.",
            file=stderr,
        )
        return 2
    try:
        try:
            request = json.loads(stdin.read())
        except ValueError:
            request = None
        uri = request.get("uri") if isinstance(request, dict) else None
        if not isinstance(uri, str) or not uri:
            raise BazelError(
                "invalid_request",
                "Expected a JSON request such as "
                '{"uri": "https://bazel.celesto.ai/<owner>/<repo>"} '
                "on standard input. Bazel sends this; run the helper through Bazel.",
            )
        base = cache_url()
        try:
            requested = _origin(uri)
        except ValueError:
            raise BazelError(
                "invalid_request",
                "Bazel asked for credentials for a URL that is not valid. "
                "Check --remote_cache; 'celesto bazel setup' prints the right lines.",
            ) from None
        if requested != _origin(base):
            # A helper configured without a scope is asked about every host.
            # Never send a cache token there; let Bazel go on without one.
            print(
                f"{prefix}Not sending a Celesto token to {requested[1] or 'that URL'}. "
                f"Scope the helper with --credential_helper={_origin(base)[1]}=...",
                file=stderr,
            )
            stdout.write(json.dumps({"headers": {}}) + "\n")
            stdout.flush()
            return 0
        issued = cache_token(repository_from_cache_uri(uri), budget)
    except BazelError as exc:
        print(f"{prefix}{exc}", file=stderr)
        return 1
    except store.LockTimeoutError:
        print(
            f"{prefix}Another Celesto credential helper is still getting a token. "
            "Bazel asks again on the next build.",
            file=stderr,
        )
        return 1
    except OSError as exc:
        print(f"{prefix}{_store_error(exc)}", file=stderr)
        return 1
    expires = max(_now(), issued["expires_at"] - BAZEL_EXPIRY_SKEW)
    response = {
        "headers": {"Authorization": [f"Bearer {issued['token']}"]},
        "expires": _rfc3339(expires),
    }
    stdout.write(json.dumps(response) + "\n")
    stdout.flush()
    return 0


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


def _store_error(exc: OSError) -> BazelError:
    return BazelError(
        "credentials_store_error",
        f"Could not use the Bazel cache login folder {store.BAZEL_DIR} "
        f"({exc.strerror or exc}). Make it a folder you own, for example with "
        f"'rm -rf {store.BAZEL_DIR}', then run 'celesto bazel login'.",
    )


def _fail(command: str, error: BazelError, *, json_output: bool) -> int:
    if json_output:
        return emit_error(command, error.code, str(error))
    render_error(str(error))
    return 1


def run_login(*, base_url: str, open_browser: bool, timeout: float, json_output: bool) -> int:
    """Handle ``celesto bazel login``."""
    command = "bazel.login"
    try:
        base_url = _check_base_url(base_url)
        # Find a broken store before the browser, not after.
        with store.locked():
            store.check_writable(store.login_path())
        login = _browser_login(
            base_url, open_browser=open_browser, timeout=timeout, notice=sys.stderr
        )
        with store.locked():
            previous = store.read_json(store.login_path())
            store.write_json(store.login_path(), login)
    except OSError as exc:
        return _fail(command, _store_error(exc), json_output=json_output)
    except BazelError as exc:
        return _fail(command, exc, json_output=json_output)
    if previous and isinstance(previous.get("refresh_token"), str):
        # Best effort: do not leave the replaced login connected.
        try:
            previous_base = _check_base_url(str(previous.get("base_url") or base_url))
        except BazelError:
            previous_base = None
        if previous_base is not None:
            with _http() as client:
                _revoke(client, previous_base, previous["refresh_token"])
    data = {"base_url": base_url, "scope": login["scope"], "path": str(store.login_path())}
    if json_output:
        emit_json(command, 0, data=data)
    else:
        print(
            "Logged in to the Celesto Bazel cache (read-only). "
            "Next, run 'celesto bazel setup' in your Bazel workspace."
        )
    return 0


def run_logout(*, json_output: bool) -> int:
    """Handle ``celesto bazel logout``."""
    command = "bazel.logout"
    revoked: bool | None = None
    try:
        with store.locked():
            login = store.read_json(store.login_path())
            if login is not None:
                token = login.get("refresh_token") or login.get("access_token")
                base_url = login.get("base_url")
                revoked = False
                if isinstance(token, str) and isinstance(base_url, str):
                    try:
                        base_url = _check_base_url(base_url)
                    except BazelError:
                        pass
                    else:
                        with _http() as client:
                            revoked = _revoke(client, base_url, token)
            removed = store.delete(store.login_path())
    except OSError as exc:
        return _fail(command, _store_error(exc), json_output=json_output)
    warning = None
    if removed and not revoked:
        warning = (
            "Removed the local login, but could not revoke it at Celesto. "
            "Revoke 'Celesto CLI' on the connected apps page of the Celesto dashboard."
        )
    message = "Logged out of the Celesto Bazel cache." if removed else "Already logged out."
    if json_output:
        emit_json(
            command,
            0,
            data={
                "removed": removed,
                "revoked": bool(revoked),
                "message": message,
                "warning": warning,
            },
        )
    else:
        print(message)
        if warning:
            print(f"Warning: {warning}", file=sys.stderr)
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


def bazelrc_lines(repository: str, *, base: str, helper: str) -> list[str]:
    host = urlsplit(base).hostname or ""
    return [
        f"build {_rc_word(f'--remote_cache={base}/{repository}')}",
        f"build {_rc_word(f'--credential_helper={host}={helper}')}",
        f"build --credential_helper_timeout={HELPER_TIMEOUT_FLAG}",
        "build --noremote_upload_local_results",
    ]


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
    store.replace_text(path, updated)


def run_setup(*, repository: str | None, write: bool, file: str | None, json_output: bool) -> int:
    """Handle ``celesto bazel setup``."""
    command = "bazel.setup"
    cwd = Path.cwd()
    try:
        base = cache_url()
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
    lines = bazelrc_lines(chosen, base=base, helper=helper)
    notes: list[str] = []
    if helper == HELPER_EXECUTABLE:
        notes.append(
            f"Could not find {HELPER_EXECUTABLE} next to celesto, so Bazel will look it up on "
            "PATH. Reinstall celesto if Bazel cannot find it."
        )
    if not store.read_json(store.login_path()):
        notes.append("You are not logged in yet. Run 'celesto bazel login'.")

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
