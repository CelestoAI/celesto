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

"""Local storage for ``celesto bazel login`` and the credential helper.

The Bazel cache login lives in its own directory, ``~/.celesto/bazel/``, apart
from the API key in ``~/.celesto/credentials``: ``celesto auth login`` rewrites
that file whole and ``celesto auth logout`` deletes it, and neither should
touch the cache login (or the reverse).

- ``login.json``: the OAuth refresh and access tokens of the ``celesto-cli``
  client, for the cache resource only.
- ``lock``: held while the login is read and refreshed. The OAuth server
  revokes the whole login when a refresh token is used twice, so two helper
  processes must never refresh at the same time.

Every file is 0600 in a 0700 directory and is replaced atomically. Cache
tokens are not stored; Bazel keeps them (see ``celesto.cli.bazel``).
"""

from __future__ import annotations

import json
import os
import stat
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

BAZEL_DIR = Path.home() / ".celesto" / "bazel"


def login_path() -> Path:
    return BAZEL_DIR / "login.json"


class LockTimeoutError(Exception):
    """Another process held the store's lock for longer than the caller waits."""


def _ensure_dir() -> None:
    BAZEL_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    if BAZEL_DIR.is_symlink():
        raise OSError(f"{BAZEL_DIR} must be a directory, not a symbolic link.")
    if os.name != "nt":
        os.chmod(BAZEL_DIR, 0o700)


def _try_lock(fd: int) -> bool:
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
        except OSError:
            return False
        return True
    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def _unlock(fd: int) -> None:
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def locked(timeout: float | None = None) -> Iterator[None]:
    """Hold the store's lock (an exclusive file lock across processes).

    With ``timeout``, raise ``LockTimeoutError`` instead of waiting longer.
    """
    _ensure_dir()
    lock_path = BAZEL_DIR / "lock"
    if lock_path.is_symlink():
        raise OSError(f"{lock_path} must not be a symbolic link.")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if os.name == "nt" and os.fstat(fd).st_size == 0:
            os.write(fd, b"0")
        deadline = None if timeout is None else time.monotonic() + timeout
        while not _try_lock(fd):
            if deadline is None:
                time.sleep(0.02)
                continue
            left = deadline - time.monotonic()
            if left <= 0:
                raise LockTimeoutError
            time.sleep(min(0.02, left))
            if time.monotonic() >= deadline:
                raise LockTimeoutError
        try:
            yield
        finally:
            _unlock(fd)
    finally:
        os.close(fd)


def read_json(path: Path) -> dict[str, Any] | None:
    """Return the JSON object in ``path``, or None if it is absent or unreadable."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def write_json(path: Path, data: dict[str, Any]) -> None:
    """Replace ``path`` with ``data``, created at 0600."""
    _ensure_dir()
    replace_text(path, json.dumps(data, indent=2), mode=0o600)


def replace_text(path: Path, text: str, *, mode: int | None = None) -> None:
    """Replace ``path`` atomically, so a failed write leaves the old file whole.

    The new file gets ``mode``, or else the old file's mode (0644 for a new one).
    """
    if mode is None:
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


def check_writable(path: Path) -> None:
    """Raise OSError if ``path`` exists and is not a regular file that can be replaced."""
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise OSError(f"{path} must be a regular file.")
    if not os.access(path.parent, os.W_OK | os.X_OK):
        raise PermissionError(f"Cannot write to {path.parent}.")


def delete(path: Path) -> bool:
    """Remove ``path``. Returns False if it was not there."""
    try:
        path.unlink()
        return True
    except FileNotFoundError:
        return False
