"""Handlers for ``celesto ci``: Celesto CI jobs, logs and machine sizes."""

from __future__ import annotations

import json
import os
import shlex
import sys
from collections.abc import Callable
from functools import wraps
from types import ModuleType
from typing import Any

import httpx
from rich.table import Table
from rich.text import Text

from celesto._cloud import _CloudComputer
from celesto.cli._credentials import read_credentials
from celesto.cli.output import (
    console_stderr,
    console_stdout,
    emit_error,
    emit_json,
    format_size_gb,
    render_error,
)


class CIError(Exception):
    """A failure the CLI reports with a code and a recovery command."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class _Connection:
    """The cloud transport's API key, base URL and organization, used for CI reads.

    CI routes answer plain JSON objects, so responses are read as JSON rather
    than through the generated models; the generated modules still build each
    request, so paths and parameters follow the backend schema.
    """

    def __init__(self) -> None:
        if not os.environ.get("CELESTO_API_KEY"):
            stored = read_credentials()
            if stored and not all(isinstance(stored[key], str) for key in ("api_key", "base_url")):
                raise ValueError("The stored Celesto login has non-text fields.")
        self._transport = _CloudComputer()

    def close(self) -> None:
        self._transport.close()

    def get(
        self,
        endpoint: ModuleType,
        *,
        job_id: int | None = None,
        missing: CIError | None = None,
        list_field: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """GET one CI route.

        ``missing`` replaces the job-not-found error for a 404; ``list_field``
        names a field the answer must carry as a list.
        """
        if job_id is not None:
            kwargs["job_id"] = job_id
        request = endpoint._get_kwargs(
            x_current_organization=self._transport._organization, **kwargs
        )
        try:
            response = self._transport._client.get_httpx_client().request(**request)
        except httpx.TransportError as exc:
            raise CIError(
                "cloud_transport_error",
                f"Could not reach Celesto ({type(exc).__name__}). Check your connection and retry.",
            ) from None
        if response.status_code == 404 and missing is not None:
            raise missing
        # The client follows no redirects, so a 3xx is an answer we can't use, not data.
        if not 200 <= response.status_code < 300:
            raise _api_error(response.status_code, response.content, job_id=job_id)
        try:
            body = response.json()
        except ValueError:
            body = None
        items = body.get(list_field) if isinstance(body, dict) and list_field else None
        if not isinstance(body, dict) or (
            list_field is not None
            and not (isinstance(items, list) and all(isinstance(item, dict) for item in items))
        ):
            raise _invalid_response()
        return body

    def open_shell(self, job_id: int) -> dict[str, Any]:
        """POST the job's shell route and return the gateway ticket.

        The backend schema in this checkout has no generated module for this
        route yet, so the request is built here with the same transport.
        """
        headers: dict[str, str] = {}
        if self._transport._organization:
            headers["x-current-organization"] = self._transport._organization
        try:
            response = self._transport._client.get_httpx_client().request(
                method="post",
                url=f"/v1/integrations/github/actions/jobs/{job_id}/shell",
                headers=headers,
            )
        except httpx.TransportError as exc:
            raise CIError(
                "cloud_transport_error",
                f"Could not reach Celesto ({type(exc).__name__}). Check your connection and retry.",
            ) from None
        if response.status_code != 201:
            raise _shell_error(response.status_code, response.content, job_id)
        try:
            body = response.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise _invalid_response()
        return body


def _invalid_response() -> CIError:
    return CIError(
        "cloud_invalid_response",
        "Celesto returned an invalid response. "
        "Retry, or run 'celesto update' if it keeps happening.",
    )


# The backend's exact 502 texts for GitHub failures (github_actions_logs.py). Any
# other 502 may come from a gateway in front of Celesto, so it is not blamed on GitHub.
GITHUB_ACCESS_DENIED = "GitHub access is unavailable. Check the App installation."
GITHUB_UNAVAILABLE = "GitHub is unavailable. Try again."


def _api_error(status_code: int, content: bytes, *, job_id: int | None = None) -> CIError:
    # Interpret only known statuses and public error codes; never print
    # arbitrary server text, which can echo credentials.
    if status_code == 404 and job_id is not None:
        return CIError(
            "ci_job_not_found",
            f"CI job {job_id} was not found. Run 'celesto ci jobs list' to see your jobs.",
        )
    try:
        body = json.loads(content)
    except (ValueError, RecursionError):
        body = None
    detail = body.get("detail") if isinstance(body, dict) else None
    code = detail.get("error_code") if isinstance(detail, dict) else None
    # CELESTO_API_KEY wins over the stored login, so logging in again
    # cannot replace a key that came from the environment.
    from_environment = bool(os.environ.get("CELESTO_API_KEY", "").strip())
    if status_code == 403 and code == "api_key_endpoint_not_allowed":
        return CIError(
            code,
            "This API key can't read CI jobs. Set CELESTO_API_KEY to your dashboard's "
            "default API key, or unset it and run 'celesto auth login'."
            if from_environment
            else "This API key can't read CI jobs. "
            "Run 'celesto auth login' with your dashboard's default API key.",
        )
    if status_code == 502 and detail == GITHUB_ACCESS_DENIED:
        return CIError(
            "github_access_denied",
            "Celesto's GitHub App can't read this repository. "
            "Check its installation in your GitHub organization's settings.",
        )
    if status_code == 502 and detail == GITHUB_UNAVAILABLE:
        return CIError("github_unavailable", "GitHub is unavailable right now. Retry in a minute.")
    if status_code == 401:
        return CIError(
            "unauthorized",
            "Your Celesto API key was refused. Set CELESTO_API_KEY to a valid key, "
            "or unset it and run 'celesto auth login'."
            if from_environment
            else "Your Celesto API key was refused. Run 'celesto auth login'.",
        )
    return CIError(
        f"http_{status_code}",
        f"Celesto CI returned HTTP {status_code}. Retry, then check 'celesto auth status'.",
    )


def _fail(command: str, error: Exception, *, json_output: bool) -> int:
    code = error.code if isinstance(error, CIError) else "invalid_configuration"
    if json_output:
        return emit_error(command, code, str(error))
    render_error(str(error))
    return 1


def _run(command: str, json_output: bool, read: Any) -> tuple[int, dict[str, Any] | None]:
    """Open a connection, run ``read(connection)``, and report any failure."""
    try:
        connection = _Connection()
    except ValueError:
        # No API key, or a stored login whose fields are unusable.
        missing = CIError(
            "not_logged_in", "Your Celesto login is missing or invalid. Run 'celesto auth login'."
        )
        return _fail(command, missing, json_output=json_output), None
    try:
        return 0, read(connection)
    except CIError as exc:
        return _fail(command, exc, json_output=json_output), None
    finally:
        connection.close()


def _handler(command: str) -> Callable[[Callable[..., int]], Callable[..., int]]:
    """Guard a command's output: a reader that closed early, or an answer missing fields.

    ``celesto ci logs 812 | head`` closes stdout mid-print; that ends quietly.
    A backend answer whose items lack the fields the text output reads is
    reported as an invalid response instead of a traceback.
    """

    def wrap(handler: Callable[..., int]) -> Callable[..., int]:
        @wraps(handler)
        def run(*, json_output: bool, **kwargs: Any) -> int:
            try:
                code = handler(json_output=json_output, **kwargs)
                # A pipe buffers short output, so a closed reader only shows up
                # when it is flushed; flush here rather than at interpreter exit.
                sys.stdout.flush()
                return code
            except BrokenPipeError:
                from celesto.cli.main import _suppress_broken_pipe

                _suppress_broken_pipe()
                return 0
            except (KeyError, TypeError, AttributeError):
                return _fail(command, _invalid_response(), json_output=json_output)

        return run

    return wrap


def _status_text(status: str) -> Text:
    """Keep the API's status readable even without color."""
    styles = {
        "success": "green",
        "failure": "red",
        "failed": "red",
        "setup_failed": "red",
        "timed_out": "red",
        "action_required": "yellow",
        "queued": "yellow",
        "running": "yellow",
        "in_progress": "yellow",
        "cancelled": "dim",
        "skipped": "dim",
    }
    return Text(status, style=styles.get(status, ""))


@_handler("ci.runners.list")
def run_runners_list(*, json_output: bool) -> int:
    """Handle ``celesto ci runners list``."""
    from _celesto_cloud_api.api.git_hub_actions_on_celesto import (
        list_runners_v1_integrations_github_actions_runners_get as endpoint,
    )

    command = "ci.runners.list"
    code, data = _run(
        command, json_output, lambda connection: connection.get(endpoint, list_field="runners")
    )
    if data is None:
        return code
    if json_output:
        emit_json(command, 0, data=data)
        return 0
    print(f"{'LABEL':<18}  {'VCPU':>4}  {'RAM':>7}  {'DISK':>8}")
    for runner in data["runners"]:
        ram_gb = runner.get("ram_gb")
        disk_gb = runner.get("disk_size_gb")
        ram = f"{ram_gb} GB" if ram_gb is not None else format_size_gb(runner["ram_mb"])
        disk = f"{disk_gb} GB" if disk_gb is not None else format_size_gb(runner["disk_size_mb"])
        print(f"{runner['label']:<18}  {runner['vcpus']:>4}  {ram:>7}  {disk:>8}")
    return 0


# `--status` names on the command line, and the jobs page tab each one reads.
STATUS_TABS = {
    "in-progress": "in_progress",
    "needs-action": "needs_action",
    "completed": "completed",
    "failed": "failed",
    "passed": "passed",
}


def _jobs_list_command(
    status: str | None, repository: str | None, workflow: str | None, search: str
) -> str:
    """The same `jobs list` with the user's filters and the largest page."""
    parts = ["celesto", "ci", "jobs", "list"]
    for flag, value in (
        ("--status", status),
        ("--repo", repository),
        ("--workflow", workflow),
        ("--search", search),
    ):
        if value:
            parts += [flag, shlex.quote(value)]
    return " ".join([*parts, "--limit", "100"])


@_handler("ci.jobs.list")
def run_jobs_list(
    *,
    status: str | None,
    repository: str | None,
    workflow: str | None,
    search: str,
    limit: int,
    json_output: bool,
) -> int:
    """Handle ``celesto ci jobs list``."""
    from _celesto_cloud_api.api.git_hub_actions_on_celesto import (
        page_jobs_v1_integrations_github_actions_jobs_page_get as endpoint,
    )
    from _celesto_cloud_api.models import PageJobsV1IntegrationsGithubActionsJobsPageGetTab as Tab
    from _celesto_cloud_api.types import UNSET

    command = "ci.jobs.list"
    code, data = _run(
        command,
        json_output,
        lambda connection: connection.get(
            endpoint,
            list_field="items",
            tab=Tab(STATUS_TABS[status]) if status else Tab.ALL,
            q=search,
            repository=repository or UNSET,
            workflow=workflow or UNSET,
            page=0,
            page_size=limit,
        ),
    )
    if data is None:
        return code
    jobs = data["items"]
    total = data.get("total")
    # bool is an int subclass; a page without a real count can't say how many jobs exist.
    if not isinstance(total, int) or isinstance(total, bool):
        return _fail(command, _invalid_response(), json_output=json_output)
    if json_output:
        emit_json(command, 0, data={"jobs": jobs, "total": total})
        return 0
    if not jobs:
        print("No CI jobs match.")
        return 0
    rows = [
        [
            str(job.get("job_id", "")),
            str(job.get("status") or ""),
            str(job.get("repository") or ""),
            str(job.get("workflow_name") or "-"),
            str(job.get("job_name") or "-"),
            str(job.get("head_branch") or "-"),
            str(job.get("created_at") or ""),
        ]
        for job in jobs
    ]
    header = ["ID", "STATUS", "REPOSITORY", "WORKFLOW", "JOB", "BRANCH", "CREATED"]
    console = console_stdout()
    # Rich's terminal flag also honors FORCE_COLOR, including redirected stdout.
    interactive = sys.stdout.isatty()
    if interactive:
        # Keep IDs and statuses intact; full names and timestamps are in jobs show.
        table = Table(box=None, padding=(0, 1), pad_edge=False)
        table.add_column("ID", no_wrap=True)
        table.add_column("STATUS", no_wrap=True)
        for label in ("REPOSITORY", "JOB / WORKFLOW", "BRANCH"):
            table.add_column(Text(label, no_wrap=True, overflow="ellipsis"), overflow="ellipsis")
        if console.width >= 120:
            table.add_column("CREATED", no_wrap=True)
        for row in rows:
            cells = [
                Text(row[0]),
                _status_text(row[1]),
                Text(row[2], no_wrap=True, overflow="ellipsis"),
                Text(f"{row[4]} / {row[3]}", no_wrap=True, overflow="ellipsis"),
                Text(row[5], no_wrap=True, overflow="ellipsis"),
            ]
            if console.width >= 120:
                cells.append(Text(row[6], style="dim"))
            table.add_row(*cells)
        console.print(table)
        console.print(Text(f"Details: celesto ci jobs show {rows[0][0]}", style="dim"))
        console.print(Text(f"Logs:    celesto ci logs {rows[0][0]}", style="dim"))
    else:
        widths = [max(len(row[i]) for row in [header, *rows]) for i in range(len(header))]
        for row in [header, *rows]:
            print(
                "  ".join(
                    cell.ljust(width) for cell, width in zip(row, widths, strict=True)
                ).rstrip()
            )
    if total > len(jobs):
        more = (
            "Narrow the list with --status, --repo or --search."
            if limit >= 100
            else f"Run '{_jobs_list_command(status, repository, workflow, search)}' to see more."
        )
        message = f"Showing {len(jobs)} of {total} jobs. {more}"
        if interactive:
            console.print(Text(message, style="dim"))
        else:
            print(message)
    return 0


@_handler("ci.jobs.show")
def run_jobs_show(*, job_id: int, json_output: bool) -> int:
    """Handle ``celesto ci jobs show``."""
    from _celesto_cloud_api.api.git_hub_actions_on_celesto import (
        job_details_v1_integrations_github_actions_jobs_job_id_get as endpoint,
    )

    command = "ci.jobs.show"
    code, job = _run(
        command, json_output, lambda connection: connection.get(endpoint, job_id=job_id)
    )
    if job is None:
        return code
    if json_output:
        emit_json(command, 0, data=job)
        return 0
    status = str(job.get("status") or "")
    status_text = _status_text(status)
    if job.get("status_message"):
        status += f" ({job['status_message']})"
        status_text.append(f" ({job['status_message']})", style="default")
    console = console_stdout()
    for label, value in (
        ("Job", job.get("job_id")),
        ("Status", status),
        ("Repository", job.get("repository")),
        ("Workflow", job.get("workflow_name")),
        ("Job name", job.get("job_name")),
        ("Branch", job.get("head_branch")),
        ("Commit", job.get("head_sha")),
        ("Machine", job.get("size_id")),
        ("Created", job.get("created_at")),
        ("Started", job.get("execution_started_at")),
        ("Finished", job.get("execution_completed_at")),
        ("GitHub", job.get("github_job_url")),
    ):
        if value not in (None, ""):
            if console.is_terminal:
                console.print(
                    Text.assemble(
                        (f"{label + ':':<12} ", "bold"),
                        status_text if label == "Status" else Text(str(value)),
                    ),
                    soft_wrap=True,
                )
            else:
                print(f"{label + ':':<12} {value}")
    if console.is_terminal:
        console.print(Text(f"Logs: celesto ci logs {job_id}", style="dim"))
    return 0


# The backend returns at most this many lines per step (github_actions_logs.py).
MAX_STEP_LINES = "5,000"


@_handler("ci.logs")
def run_logs(*, job_id: int, step: int | None, json_output: bool) -> int:
    """Handle ``celesto ci logs``: every step's log in order, or one step's."""
    from _celesto_cloud_api.api.git_hub_actions_on_celesto import (
        job_details_v1_integrations_github_actions_jobs_job_id_get as details_endpoint,
    )
    from _celesto_cloud_api.api.git_hub_actions_on_celesto import (
        job_step_log_v1_integrations_github_actions_jobs_job_id_steps_number_log_get as log_endpoint,  # noqa: E501 - generated module name
    )
    from _celesto_cloud_api.api.git_hub_actions_on_celesto import (
        job_steps_v1_integrations_github_actions_jobs_job_id_steps_get as steps_endpoint,
    )

    command = "ci.logs"

    def read(connection: _Connection) -> dict[str, Any]:
        job = connection.get(details_endpoint, job_id=job_id)
        gone = CIError(
            "ci_log_unavailable",
            f"GitHub no longer has the log for job {job_id}. "
            f"Open {job.get('github_job_url') or 'the job on GitHub'} to check it.",
        )
        steps = connection.get(steps_endpoint, job_id=job_id, missing=gone, list_field="steps")[
            "steps"
        ]
        if step is not None:
            steps = [item for item in steps if item.get("number") == step]
            if not steps:
                raise CIError(
                    "ci_step_not_found",
                    f"Job {job_id} has no step {step}. "
                    f"Run 'celesto ci logs {job_id}' to see all steps.",
                )
        result = []
        for item in steps:
            log = connection.get(
                log_endpoint, job_id=job_id, missing=gone, list_field="lines", number=item["number"]
            )
            result.append(
                {
                    "number": item["number"],
                    "name": item.get("name"),
                    "status": item.get("status"),
                    "conclusion": item.get("conclusion"),
                    "lines": log.get("lines", []),
                    "truncated": bool(log.get("truncated")),
                }
            )
        warnings = []
        if job.get("native_status") != "completed":
            warnings.append(
                f"Job {job_id} is still running, so its log may be incomplete. "
                f"Run 'celesto ci logs {job_id}' again when it finishes."
            )
        return {"job_id": job_id, "steps": result, "warnings": warnings}

    code, data = _run(command, json_output, read)
    if data is None:
        return code
    if json_output:
        emit_json(command, 0, data=data)
        return 0
    console = console_stdout()
    for item in data["steps"]:
        result = item["conclusion"] or item["status"]
        heading = f"── Step {item['number']}: {item['name']} ({result}) ──"
        if console.is_terminal:
            console.print(Text(heading, style=_status_text(str(result)).style), soft_wrap=True)
        else:
            print(heading)
        if item["truncated"]:
            print(f"Only the last {MAX_STEP_LINES} lines of this step are shown.")
        for line in item["lines"]:
            print(line.get("text", ""))
    for warning in data["warnings"]:
        console_stderr().print(Text(warning, style="yellow"))
    return 0


def _shell_error(status_code: int, content: bytes, job_id: int) -> CIError:
    """Map the shell route's refusals to a plain message with a next step."""
    try:
        body = json.loads(content)
    except (ValueError, RecursionError):
        body = None
    detail = body.get("detail") if isinstance(body, dict) else None
    code = detail.get("error_code") if isinstance(detail, dict) else None
    if status_code == 403 and code == "github_account_not_linked":
        return CIError(
            code,
            "Your GitHub account is not linked to Celesto, so Celesto can't tell if you "
            "started this job. Link it in the Celesto dashboard, then run "
            f"'celesto ci shell {job_id}' again.",
        )
    if status_code == 403 and code == "not_job_sender":
        return CIError(
            code,
            "Only the person who started this job, or an organization admin, "
            "can open a shell in it.",
        )
    if status_code == 403 and code != "api_key_endpoint_not_allowed":
        return CIError(
            "shell_permission_denied",
            "Your role in this organization can't open a shell. Ask an organization admin "
            "for write access.",
        )
    if status_code == 404:
        return CIError(
            "ci_job_not_found",
            f"CI job {job_id} was not found. Run 'celesto ci jobs list' to see your jobs.",
        )
    if status_code == 409:
        return CIError(
            "ci_job_not_running",
            f"Job {job_id} is not running. A shell is available only while the job runs; "
            f"check it with 'celesto ci jobs show {job_id}'.",
        )
    return _api_error(status_code, content, job_id=job_id)


def run_shell(*, job_id: int) -> int:
    """Handle ``celesto ci shell``: a terminal inside a running job's runner."""
    from celesto._terminal import cloud_terminal_connection
    from celesto.exceptions import CelestoError

    command = "ci.shell"
    code, ticket = _run(command, False, lambda connection: connection.open_shell(job_id))
    if ticket is None:
        return code
    try:
        connection = cloud_terminal_connection(
            terminal_id=ticket.get("terminal_id"),
            gateway_url=ticket.get("gateway_url"),
            token=ticket.get("token"),
            expires_at=ticket.get("expires_at"),
        )
        # The token lasts about a minute, so connect straight away.
        console_stderr().print(
            Text(
                f"Opening a shell in the runner for job {job_id}. "
                "It ends when the job ends. Press Ctrl+] to leave.",
                style="dim",
            )
        )
        connection.attach()
    except CelestoError as exc:
        return _fail(command, CIError("ci_shell_failed", str(exc)), json_output=False)
    return 0
