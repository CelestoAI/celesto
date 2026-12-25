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

"""Cloud computers for chats: create, start T3 Code on them, sleep, wake and delete."""

from __future__ import annotations

import asyncio
import base64
import shlex
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Protocol, TypeVar

from celesto import CloudComputer
from celesto._providers.cloud import get_cloud_computer
from celesto.exceptions import CelestoError, VMNotFoundError

# The hub depends on T3 Code's internal calls, so both sides run one tested version.
T3_VERSION = "0.1.17"
T3_PORT = 3773
CHATS_DIR = "/home/ohm/chats"
_BOOT_SECONDS = 600
T = TypeVar("T")

# Starts T3 Code when it is not running yet. A cloud computer has no service
# manager and a stop powers it off, so this runs after every start.
START_T3 = f"""
set -euo pipefail
cd
export PATH="$HOME/.local/bin:$PATH"
alive() {{
  curl -fsS -m 2 -o /dev/null http://127.0.0.1:{T3_PORT}/.well-known/t3/environment 2>/dev/null
}}
alive && exit 0
if [ -f "$HOME/.celesto-t3/env" ]; then set -a; . "$HOME/.celesto-t3/env"; set +a; fi
setsid nohup t3 serve --no-browser --host 127.0.0.1 --port {T3_PORT} \\
  >>"$HOME/.celesto-t3/t3.log" 2>&1 </dev/null &
echo "$!" >"$HOME/.celesto-t3/t3.pid"
for _ in $(seq 240); do alive && exit 0; sleep 0.25; done
echo "T3 Code did not start. See ~/.celesto-t3/t3.log on the computer." >&2
exit 1
"""

INSTALL = """
install_claude() { (set -o pipefail; curl -fsSL https://claude.ai/install.sh | bash); }
install_t3() {
  (set -o pipefail; curl -fsSL https://t3.codes/install.sh | T3CODE_VERSION="$1" sh)
}
"""

# `setsid` gives a server its own process group, so this also stops its agents.
# The saved ID can be from before a restart, so check what it is now.
STOP_GROUP = """
stop_group() {
  local pid
  pid=$(cat "$HOME/.celesto-t3/$1.pid" 2>/dev/null) || return 0
  tr '\\0' ' ' 2>/dev/null <"/proc/$pid/cmdline" | grep -q -- "$2" || return 0
  kill -TERM -- "-$pid" 2>/dev/null || return 0
  for _ in $(seq 40); do kill -0 -- "-$pid" 2>/dev/null || return 0; sleep 0.25; done
}
"""
# Stopping a computer cuts its power, so stop T3 Code cleanly and flush the disk first.
_STOP_T3 = f"{STOP_GROUP}stop_group t3 serve\nsync\n"

# Runs detached and records each step in ~/.celesto-t3/stages, because one
# command can take at most five minutes and a long one can lose its connection.
_BOOT = f"""
umask 077
base="$HOME/.celesto-t3"
mkdir -p "$base"
: >"$base/stages"
printf %s "$1" | base64 -d >"$base/env"
printf %s "$2" | base64 -d >"$base/start.sh"
shift 2
cat >"$base/boot.sh" <<'BOOT'
set -uo pipefail
version="$1" label="$2" remote="$3" branch="$4" main="$5" worktree="$6"
base="$HOME/.celesto-t3"
export PATH="$HOME/.local/bin:$PATH" GIT_TERMINAL_PROMPT=0
stage() {{ printf '%s\\n' "$*" >>"$base/stages"; }}
fail() {{ stage "failed $(printf %s "$1" | tail -c 600 | tr '\\n' ' ')"; exit 1; }}
{INSTALL}
# Each of these takes 10 seconds or more, so run them next to each other.
install_claude >"$base/claude.log" 2>&1 &
claude=$!
start_t3() {{
  install_t3 "$version" && t3 environment name "$label" && bash "$base/start.sh" \\
    && t3 auth session issue --token-only --ttl 3650d --label "Celesto hub" >"$base/token"
}}
start_t3 >"$base/install.log" 2>&1 &
t3=$!
stage fetch
if [ -n "$remote" ]; then
  mkdir -p "$(dirname "$main")"
  out=$(timeout 20 git clone --quiet "$remote" "$main" 2>&1)
  status=$?
  if [ "$status" -eq 124 ]; then
    # A very large repository: fetch old file contents only when something reads them.
    rm -rf "$main"
    out=$(git clone --quiet --filter=blob:none "$remote" "$main" 2>&1)
    status=$?
  fi
  [ "$status" -eq 0 ] || fail "Could not clone $remote: $out"
  stage checkout
  if [ -n "$branch" ] && ! git -C "$main" show-ref -q --verify "refs/remotes/origin/$branch"; then
    fail "Branch $branch is not on $remote. Push it, or pick another branch."
  fi
  [ -n "$branch" ] || branch=$(git -C "$main" symbolic-ref --short HEAD)
  if [ -n "$worktree" ]; then
    out=$(git -C "$main" checkout --quiet --detach 2>&1 \\
      && git -C "$main" worktree add "$worktree" "$branch" 2>&1) || fail "Could not check out: $out"
  elif ! git -C "$main" show-ref -q --verify "refs/heads/$branch"; then
    git -C "$main" branch --track "$branch" "origin/$branch" >/dev/null 2>&1
  fi
fi
stage agent
wait "$claude" || fail "Could not install Claude Code: $(tail -n 3 "$base/claude.log")"
wait "$t3" || fail "Could not start T3 Code: $(tail -n 3 "$base/install.log")"
stage "ready $branch"
BOOT
setsid nohup bash "$base/boot.sh" "$@" >"$base/boot.log" 2>&1 </dev/null &
"""

# The hub's variables can have changed since the computer was made.
_WAKE = """
umask 077
printf %s "$1" | base64 -d >"$HOME/.celesto-t3/env"
exec bash "$HOME/.celesto-t3/start.sh"
"""

# Waits for a step after the first $1, then prints the new ones.
_BOOT_STATUS = """
for _ in $(seq 100); do
  [ "$(wc -l <"$HOME/.celesto-t3/stages")" -gt "$1" ] && break
  sleep 0.2
done
tail -n "+$(($1 + 1))" "$HOME/.celesto-t3/stages"
if grep -q '^ready' "$HOME/.celesto-t3/stages"; then
  printf 'token '; tr -d '\\n' <"$HOME/.celesto-t3/token"
fi
"""


def as_user(script: str, *arguments: str) -> str:
    """Run a script as the computer's normal user; cloud commands run as root."""
    load_profile = 'exec bash -c "$0" "$@"'
    return shlex.join(
        ["sudo", "-Hu", "ohm", "bash", "-lc", load_profile, script, "celesto-t3", *arguments]
    )


def encoded(text: str) -> str:
    """Carry a file as one command argument."""
    return base64.b64encode(text.encode()).decode()


@dataclass(frozen=True)
class Checkout:
    """What to put on a chat's computer, and where. All empty for a chat without a project."""

    remote: str
    branch: str
    main: str
    # Empty when T3 Code should make the chat's worktree itself.
    worktree: str


@dataclass(frozen=True)
class Booted:
    url: str
    token: str
    branch: str


class Computers(Protocol):
    """Everything the hub asks of Celesto. Tests replace it."""

    async def create(self, created: Callable[[str], None]) -> None: ...
    async def boot(
        self, computer_id: str, checkout: Checkout, progress: Callable[[str], None]
    ) -> Booted: ...
    async def wake(self, computer_id: str) -> None: ...
    async def sleep(self, computer_id: str, *, force: bool = False) -> None: ...
    async def delete(self, computer_id: str) -> None: ...
    async def status(self, computer_id: str) -> str: ...


class CelestoComputers:
    def __init__(
        self, *, version: str, env_file: str, size_id: str | None, template_id: str
    ) -> None:
        self._version = version
        self._env_file = env_file
        self._size_id = size_id
        self._template_id = template_id
        # The Celesto client is synchronous and a wake can take minutes.
        self._threads = ThreadPoolExecutor(max_workers=16, thread_name_prefix="celesto")

    async def _in_thread(self, work: Callable[[], T]) -> T:
        return await asyncio.get_running_loop().run_in_executor(self._threads, work)

    async def _run(self, computer_id: str, command: str, *, timeout: int = 60) -> str:
        def work() -> str:
            computer = CloudComputer.get(computer_id)
            try:
                result = computer.run(command, timeout=timeout)
            finally:
                computer.close()
            if result.exit_code != 0:
                reason = result.stderr.strip()[-600:] or f"exit code {result.exit_code}"
                raise CelestoError(reason)
            return result.stdout

        return await self._in_thread(work)

    async def create(self, created: Callable[[str], None]) -> None:
        """Create a computer and wait until it runs.

        `created` gets its ID long before that, because a computer that nobody
        remembers keeps billing.
        """
        computer = await self._in_thread(
            lambda: CloudComputer(
                template_id=self._template_id, lifetime="persistent", size_id=self._size_id
            )
        )

        def work() -> None:
            try:
                computer.start()
            finally:
                computer.close()

        starting = asyncio.ensure_future(self._in_thread(work))
        while computer.id is None and not starting.done():
            await asyncio.wait({starting}, timeout=0.1)
        if computer.id is not None:
            created(computer.id)
        try:
            await starting
        except ExceptionGroup as group:
            # It did not start, and the SDK could not delete it either.
            raise CelestoError(str(group.exceptions[0])) from group

    async def boot(
        self, computer_id: str, checkout: Checkout, progress: Callable[[str], None]
    ) -> Booted:
        await self._run(
            computer_id,
            as_user(
                _BOOT,
                encoded(self._env_file),
                encoded(START_T3),
                self._version,
                f"Celesto {computer_id}",
                checkout.remote,
                checkout.branch,
                checkout.main,
                checkout.worktree,
            ),
        )
        url = asyncio.create_task(self._publish(computer_id))
        try:
            async with asyncio.timeout(_BOOT_SECONDS):
                seen, branch = 0, ""
                while True:
                    status = await self._run(computer_id, as_user(_BOOT_STATUS, str(seen)))
                    for line in status.splitlines():
                        word, _, rest = line.partition(" ")
                        if word == "failed":
                            raise CelestoError(rest)
                        if word == "token":
                            return Booted(await url, rest.strip(), branch)
                        if word == "ready":
                            branch = rest
                        progress(word)
                        seen += 1
        except TimeoutError:
            raise CelestoError("The chat's computer took too long to get ready.") from None
        finally:
            if not url.done():
                url.cancel()

    async def _publish(self, computer_id: str) -> str:
        def work() -> str:
            computer = CloudComputer.get(computer_id)
            try:
                url = computer.publish_port(T3_PORT).url
            finally:
                computer.close()
            if url is None:
                raise CelestoError("Celesto did not return a public URL for the chat's computer.")
            return url.rstrip("/")

        return await self._in_thread(work)

    async def wake(self, computer_id: str) -> None:
        def work() -> None:
            if get_cloud_computer(computer_id)["status"] == "running":
                return
            computer = CloudComputer.get(computer_id)
            try:
                computer.resume()
            finally:
                computer.close()

        await self._in_thread(work)
        await self._run(computer_id, as_user(_WAKE, encoded(self._env_file)), timeout=90)

    async def sleep(self, computer_id: str, *, force: bool = False) -> None:
        """Stop a computer. `force` also stops one that no longer runs commands."""
        try:
            await self._run(computer_id, as_user(_STOP_T3))
        except CelestoError:
            if not force:
                raise

        def work() -> None:
            computer = CloudComputer.get(computer_id)
            try:
                computer.stop()
            finally:
                computer.close()

        await self._in_thread(work)

    async def delete(self, computer_id: str) -> None:
        def work() -> None:
            try:
                computer = CloudComputer.get(computer_id)
            except VMNotFoundError:
                return
            try:
                computer.delete()
            finally:
                computer.close()

        await self._in_thread(work)

    async def status(self, computer_id: str) -> str:
        def work() -> str:
            try:
                return str(get_cloud_computer(computer_id)["status"])
            except VMNotFoundError:
                return "deleted"

        return await self._in_thread(work)
