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

``credential-helper`` implements Bazel's credential helper protocol. For each
repository it trades the API key at ``POST /v1/ci-cache/bazel/user-token`` for
a read-only cache token that lasts an hour at most, and gives Bazel only that
token, never the key. Bazel cannot pass arguments to a helper, so the package
also installs the executable ``celesto-bazel-credential-helper``, which
``setup`` puts in ``.bazelrc``.

The helper keeps no cache tokens of its own; Bazel caches them. Bazel keeps a
helper's answer per cache base URI until the answer's ``expires`` time. When
the gateway answers 401 ``Bearer error="invalid_token"``, Bazel clears that
cache and runs the helper again (``HttpCacheClient.refreshCredentials``). So a
token the gateway stops accepting (a signing-key rotation, the organization's
cache turned off and on) is replaced on the next request, never kept until
it expires. The cost is one trade per Bazel server about once an hour, far
under the per-member limit (30 a minute).

The generated cloud client predates the user-token route, so the call uses
``httpx`` directly.
"""

from __future__ import annotations

import errno
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any
from urllib.parse import urlsplit

import httpx

from celesto.cli._credentials import read_credentials
from celesto.cli.output import emit_error, emit_json, render_error

DEFAULT_BASE_URL = "https://api.celesto.ai"
DEFAULT_CACHE_URL = "https://bazel.celesto.ai"
# Points the helper and ``setup`` at another cache, such as a staging gateway.
CACHE_URL_ENV = "CELESTO_BAZEL_CACHE_URL"
HELPER_EXECUTABLE = "celesto-bazel-credential-helper"

# Tell Bazel to ask again this long before the cache token really expires.
BAZEL_EXPIRY_SKEW = 60.0
# Everything one helper run does over the network. Bazel kills a helper after
# --credential_helper_timeout (10 s by default), so finish well before that.
HELPER_BUDGET = 7.0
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


# --- the API key ---------------------------------------------------------------


def api_login() -> tuple[str, str]:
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


def cache_token(repository: str, budget: _Budget | None = None) -> dict[str, Any]:
    """Trade the API key for a new ``{"token", "expires_at"}`` for ``repository``.

    Always a new token; see the module docstring for why nothing is cached here.
    """
    budget = budget or _Budget(HELPER_BUDGET)
    api_key, base_url = api_login()
    with httpx.Client(follow_redirects=False) as client:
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


def _fail(command: str, error: BazelError, *, json_output: bool) -> int:
    if json_output:
        return emit_error(command, error.code, str(error))
    render_error(str(error))
    return 1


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
    try:
        api_login()
    except BazelError as exc:
        notes.append(str(exc))
    if os.environ.get(CACHE_URL_ENV, "").strip():
        notes.append(
            f"{CACHE_URL_ENV} is set, so these lines use {base}. The helper reads it too: "
            f"keep {CACHE_URL_ENV}={base} set whenever you build, or the helper sends no "
            "token to this cache."
        )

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
