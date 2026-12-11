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
- ``tokens.json``: one-hour read-only cache tokens, one per repository.
- ``lock``: held while either file is read and changed. The OAuth server
  revokes the whole login when a refresh token is used twice, so two helper
  processes must never refresh at the same time.

Every file is 0600 in a 0700 directory and is replaced atomically.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

BAZEL_DIR = Path.home() / ".celesto" / "bazel"


def login_path() -> Path:
    return BAZEL_DIR / "login.json"


def tokens_path() -> Path:
    return BAZEL_DIR / "tokens.json"


def _ensure_dir() -> None:
    BAZEL_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    if BAZEL_DIR.is_symlink():
        raise OSError(f"{BAZEL_DIR} must be a directory, not a symbolic link.")
    if os.name != "nt":
        os.chmod(BAZEL_DIR, 0o700)


@contextmanager
def locked() -> Iterator[None]:
    """Hold the store's lock (an exclusive file lock across processes)."""
    _ensure_dir()
    lock_path = BAZEL_DIR / "lock"
    if lock_path.is_symlink():
        raise OSError(f"{lock_path} must not be a symbolic link.")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    locked_now = False
    try:
        if os.name == "nt":
            import msvcrt

            if os.fstat(fd).st_size == 0:
                os.write(fd, b"0")
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)  # type: ignore[attr-defined]
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
        locked_now = True
        yield
    finally:
        try:
            if locked_now:
                if os.name == "nt":
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_UN)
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
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    try:
        if os.name != "nt":
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def delete(path: Path) -> bool:
    """Remove ``path``. Returns False if it was not there."""
    try:
        path.unlink()
        return True
    except FileNotFoundError:
        return False
