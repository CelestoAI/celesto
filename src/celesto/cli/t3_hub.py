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

"""`celesto t3 hub`: set up a T3 Code hub on a small cloud computer, and pair with it."""

from __future__ import annotations

import json
import logging
import os
import re
import time
from importlib.metadata import version
from pathlib import Path
from typing import Any

import click

from celesto import CloudComputer
from celesto._cloud import _resolve_cloud_connection
from celesto._providers.cloud import get_cloud_computer
from celesto.cli.output import emit_error, emit_json, render_error
from celesto.exceptions import CelestoError
from celesto.t3_hub.computers import (
    INSTALL,
    START_T3,
    STOP_GROUP,
    T3_PORT,
    T3_VERSION,
    as_user,
    encoded,
)

COMMAND = "t3.hub"
HUB_PORT = 8080
HUB_DIR = Path.home() / ".celesto-t3"
PAIRING_MINUTES = 10
_SETTLE_SECONDS = 120

# Keeps T3 Code and the hub running: a cloud computer has no service manager.
_RUN_HUB = """
base="$HOME/.celesto-t3"
export PATH="$HOME/.local/bin:$PATH"
while true; do bash "$base/start.sh"; sleep 10; done &
while true; do celesto t3 hub-serve; sleep 2; done
"""

# Safe to run again. It restarts both servers, so new settings always apply.
_SET_UP = f"""
set -euo pipefail
umask 077
cd
base="$HOME/.celesto-t3"
mkdir -p "$base"
put() {{ printf %s "$2" | base64 -d >"$base/$1"; }}
put new.json "$1"
python3 - "$base" <<'MERGE'
import json, pathlib, shlex, sys
base = pathlib.Path(sys.argv[1])
new = json.loads((base / "new.json").read_text())
for name, changes in new.items():
    file = base / f"{{name}}.json"
    saved = json.loads(file.read_text()) if file.exists() else {{}}
    file.write_text(json.dumps({{**saved, **changes}}))
variables = json.loads((base / "env.json").read_text())
lines = [f"{{name}}={{shlex.quote(value)}}\\n" for name, value in variables.items()]
(base / "env").write_text("".join(lines))
MERGE
rm "$base/new.json"
put start.sh "$2"
mkdir -p "$HOME/.celesto"
printf %s "$3" | base64 -d >"$HOME/.celesto/credentials"
put run-hub.sh "$4"
package="$5" version="$6" label="$7"
export PATH="$HOME/.local/bin:$PATH"
{INSTALL}
install_t3 "$version" >"$base/install.log" 2>&1 &
t3=$!
command -v claude >/dev/null || install_claude >"$base/claude.log" 2>&1 &
claude=$!
if ! celesto --version 2>/dev/null | grep -qF "${{package##*==}}" \\
  || ! "$(uv tool dir)/celesto/bin/python" -c "import starlette, uvicorn" 2>/dev/null; then
  uv tool install --quiet --force "$package"
fi
wait "$t3" || {{ tail -n 3 "$base/install.log" >&2; exit 1; }}
wait "$claude" || {{ tail -n 3 "$base/claude.log" >&2; exit 1; }}
{STOP_GROUP}
stop_group hub run-hub
stop_group t3 serve
t3 environment name "$label" >/dev/null
bash "$base/start.sh"
if [ ! -s "$base/token" ]; then
  t3 auth session issue --token-only --ttl 3650d --label "Celesto hub" >"$base/token.new"
  mv "$base/token.new" "$base/token"
fi
setsid nohup bash "$base/run-hub.sh" >>"$base/hub.log" 2>&1 </dev/null &
echo "$!" >"$base/hub.pid"
for _ in $(seq 120); do
  curl -fsS -m 2 -o /dev/null http://127.0.0.1:{HUB_PORT}/.well-known/t3/environment 2>/dev/null \\
    && exit 0
  sleep 0.5
done
echo "The hub did not start. See ~/.celesto-t3/hub.log on the computer." >&2
tail -n 5 "$base/hub.log" >&2
exit 1
"""

_PAIR = f"""
export PATH="$HOME/.local/bin:$PATH"
exec t3 auth pairing create --json --ttl {PAIRING_MINUTES}m --label "celesto t3 hub" \\
  --base-url "$1"
"""


def _wake(computer: CloudComputer, computer_id: str) -> None:
    """Bring a stopped or changing computer back to running."""
    deadline = time.monotonic() + _SETTLE_SECONDS
    while (status := get_cloud_computer(computer_id)["status"]) != "running":
        if status == "stopped":
            computer.resume()
            return
        if status not in {"creating", "pending", "restoring", "starting", "stopping"}:
            raise CelestoError(f"Cloud computer '{computer_id}' is {status} and cannot run a hub.")
        if time.monotonic() > deadline:
            raise CelestoError(f"Cloud computer '{computer_id}' is still {status}.")
        time.sleep(1)


def _pairing(stdout: str) -> tuple[str, str]:
    try:
        pairing = json.loads(stdout[stdout.index("{") :])
        return str(pairing["pairUrl"]), str(pairing["expiresAt"])
    except (ValueError, KeyError, TypeError):
        # The output can hold a live pairing token, so leave it out of the error.
        raise CelestoError("T3 Code did not return a pairing link.") from None


def _package() -> str:
    """The hub runs the same Celesto version as the command that sets it up."""
    return f"celesto[server]=={version('celesto')}"


def _shared_env(names: tuple[str, ...]) -> dict[str, str]:
    values = {}
    for name in names:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            raise click.UsageError(f"--env takes a variable name, not '{name}'.")
        value = os.environ.get(name)
        if not value:
            raise click.UsageError(f"--env {name}: this variable is not set in your terminal.")
        values[name] = value
    return values


def run_hub(
    *,
    computer_id: str | None,
    env_names: tuple[str, ...],
    size_id: str | None,
    idle_minutes: int | None,
    max_running: int | None,
    json_output: bool,
) -> int:
    def progress(message: str) -> None:
        if not json_output:
            click.echo(message, err=True)

    shared_env = _shared_env(env_names)
    chosen = {"size": size_id, "idle_minutes": idle_minutes, "max_running": max_running}
    settings: dict[str, Any] = {key: value for key, value in chosen.items() if value is not None}
    computer: CloudComputer | None = None
    try:
        api_key, base_url = _resolve_cloud_connection()
        if computer_id is None:
            progress("Creating a small cloud computer for the hub...")
            computer = CloudComputer(
                template_id="coding-agent", lifetime="persistent", size_id="micro"
            )
            computer.start()
            computer_id = computer.id
            assert computer_id is not None and api_key is not None
            progress(f"Created cloud computer '{computer_id}'.")
        else:
            computer = CloudComputer.get(computer_id)
            progress(f"Checking cloud computer '{computer_id}'...")
            _wake(computer, computer_id)
        progress("Installing T3 Code and the hub...")
        set_up = as_user(
            _SET_UP,
            # Added to what an existing hub already has.
            encoded(json.dumps({"env": shared_env, "hub": settings})),
            encoded(START_T3),
            encoded(json.dumps({"api_key": api_key, "email": "", "base_url": base_url})),
            encoded(_RUN_HUB),
            _package(),
            T3_VERSION,
            "Celesto",
        )
        started = computer.run(set_up, timeout=300)
        if started.exit_code != 0:
            reason = started.stderr.strip()[-600:] or f"exit code {started.exit_code}"
            raise CelestoError(f"The hub could not start: {reason}")
        url = computer.publish_port(HUB_PORT).url
        if url is None:
            raise CelestoError("Celesto did not return a public URL for the hub.")
        paired = computer.run(as_user(_PAIR, url), timeout=60)
        if paired.exit_code != 0:
            raise CelestoError("T3 Code could not create a pairing link.")
        pairing_url, expires_at = _pairing(paired.stdout)
    except (CelestoError, ValueError) as exc:
        return _fail(exc, computer_id, json_output=json_output)
    finally:
        if computer is not None:
            computer.close()

    if json_output:
        data = {
            "computer_id": computer_id,
            "url": url,
            "pairing_url": pairing_url,
            "expires_at": expires_at,
        }
        emit_json(COMMAND, 0, data=data)
        return 0
    click.echo(
        f"\nYour T3 Code hub is running on cloud computer '{computer_id}'.\n\n"
        f"Pair one device with this link within {PAIRING_MINUTES} minutes:\n\n"
        f"  {pairing_url}\n\n"
        "Open it in a browser, or add it in the T3 Code app under\n"
        "Settings > Environments > Add environment. Every new chat then gets its\n"
        "own cloud computer, which stops when idle and wakes on your next message.\n\n"
        "Anyone with the link can use your hub, and the hub holds your Celesto API\n"
        "key so that it can create computers. Keep the link private.\n\n"
        f"Pair another device, or update the hub:  celesto t3 hub {computer_id}\n"
        f"Remove the hub:  celesto computer delete {computer_id} --cloud"
    )
    return 0


def _fail(exc: Exception, computer_id: str | None, *, json_output: bool) -> int:
    message = str(exc)
    recovery: str | None = None
    if message.startswith("Set CELESTO_API_KEY"):
        message = "Cloud API key is missing."
        recovery = "Run 'celesto auth login', then try again."
    elif computer_id is not None:
        recovery = (
            "The hub's computer was kept and may still be billed. "
            f"Retry with 'celesto t3 hub {computer_id}', "
            f"or remove it with 'celesto computer delete {computer_id} --cloud'."
        )
    if json_output:
        details = None if computer_id is None else {"computer_id": computer_id}
        code = getattr(exc, "code", None) or "t3_hub_failed"
        return emit_error(COMMAND, str(code), message, recovery=recovery, details=details)
    render_error(message, hint=recovery)
    return 1


def run_hub_serve() -> int:
    """Serve the hub. Runs on the hub's own computer."""
    try:
        import uvicorn

        from celesto.t3_hub.hub import Hub, HubConfig
        from celesto.t3_hub.server import create_app
    except ImportError:
        render_error(
            "The hub's web server is not installed.",
            hint="Run 'uv tool install \"celesto[server]\"', then try again.",
        )
        return 1
    import asyncio

    import httpx

    from celesto.t3_hub.computers import CelestoComputers

    def read(name: str) -> str:
        path = HUB_DIR / name
        return path.read_text() if path.exists() else ""

    settings = json.loads(read("hub.json") or "{}")
    logging.basicConfig(format="%(asctime)s %(message)s")
    logging.getLogger("celesto.t3_hub").setLevel(logging.INFO)

    async def serve() -> None:
        async with httpx.AsyncClient(limits=httpx.Limits(max_connections=None)) as http:
            computers = CelestoComputers(
                version=T3_VERSION,
                env_file=read("env"),
                size_id=settings.get("size"),
                template_id="coding-agent",
            )
            config = HubConfig(
                home_url=f"http://127.0.0.1:{T3_PORT}",
                home_token=read("token").strip(),
                data_dir=HUB_DIR / "hub",
                idle_seconds=60 * settings.get("idle_minutes", 10),
                max_running=settings.get("max_running", 5),
            )
            server = uvicorn.Server(
                uvicorn.Config(
                    create_app(Hub(config, computers, http)),
                    host="127.0.0.1",
                    port=HUB_PORT,
                    log_level="warning",
                    # T3 Code's own answers already have these.
                    date_header=False,
                    server_header=False,
                    # Messages can carry pasted files.
                    ws_max_size=2**26,
                    timeout_graceful_shutdown=5,
                )
            )
            await server.serve()

    asyncio.run(serve())
    return 0
