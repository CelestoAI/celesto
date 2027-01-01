"""Handlers for ``celesto ci``: Celesto CI jobs, logs, machine sizes and billed usage."""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, localcontext
from functools import wraps
from types import ModuleType
from typing import Annotated, Any

import httpx
from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    Field,
    StrictInt,
    StrictStr,
    ValidationError,
)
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
        known: dict[tuple[int, str | None], CIError] | None = None,
        subject: str = "CI jobs",
        wait: float | None = None,
        timed_out: CIError | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """GET one CI route.

        ``missing`` replaces the job-not-found error for a 404; ``list_field``
        names a field the answer must carry as a list. ``known`` maps a status
        and the backend's exact ``detail`` text, or ``None`` for any detail, to
        the error to report; ``subject`` names what a refused API key can't read.
        ``wait`` is how many seconds the server may stay silent once connected,
        instead of the client's limit; ``timed_out`` is the error to report then.
        """
        if job_id is not None:
            kwargs["job_id"] = job_id
        request = endpoint._get_kwargs(
            x_current_organization=self._transport._organization, **kwargs
        )
        client = self._transport._client.get_httpx_client()
        if wait is not None:
            limits = client.timeout.as_dict()
            request["timeout"] = httpx.Timeout(**{**limits, "read": wait})
        try:
            response = client.request(**request)
        except httpx.TransportError as exc:
            if timed_out is not None and isinstance(exc, httpx.ReadTimeout):
                raise timed_out from None
            raise CIError(
                "cloud_transport_error",
                f"Could not reach Celesto ({type(exc).__name__}). Check your connection and retry.",
            ) from None
        if response.status_code == 404 and missing is not None:
            raise missing
        # The client follows no redirects, so a 3xx is an answer we can't use, not data.
        if not 200 <= response.status_code < 300:
            raise _api_error(
                response.status_code, response.content, job_id=job_id, known=known, subject=subject
            )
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


def _api_error(
    status_code: int,
    content: bytes,
    *,
    job_id: int | None = None,
    known: dict[tuple[int, str | None], CIError] | None = None,
    subject: str = "CI jobs",
) -> CIError:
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
    if known and isinstance(detail, str) and (status_code, detail) in known:
        return known[(status_code, detail)]
    if known and (status_code, None) in known:
        return known[(status_code, None)]
    code = detail.get("error_code") if isinstance(detail, dict) else None
    # CELESTO_API_KEY wins over the stored login, so logging in again
    # cannot replace a key that came from the environment.
    from_environment = bool(os.environ.get("CELESTO_API_KEY", "").strip())
    if status_code == 403 and code == "api_key_endpoint_not_allowed":
        return CIError(
            code,
            f"This API key can't read {subject}. Set CELESTO_API_KEY to your dashboard's "
            "default API key, or unset it and run 'celesto auth login'."
            if from_environment
            else f"This API key can't read {subject}. "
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


def _memory_usage(body: dict[str, Any]) -> dict[str, Any]:
    summary = body.get("summary")
    peak = summary.get("peak_memory_used_mb") if isinstance(summary, dict) else None
    limit = body.get("memory_limit_mb")
    status = body.get("status")
    if not isinstance(status, str) or any(
        value is not None and type(value) is not int for value in (peak, limit)
    ):
        raise _invalid_response()
    return {"status": status, "peak_memory_used_mb": peak, "memory_limit_mb": limit}


def _peak_memory_text(usage: dict[str, Any] | None) -> str | None:
    if usage is None:
        return "Could not be read. Run this command again in a minute."
    peak, limit, status = usage["peak_memory_used_mb"], usage["memory_limit_mb"], usage["status"]
    if peak is not None:
        text = format_size_gb(peak)
        if limit is not None:
            text += f" of {format_size_gb(limit)}"
        return f"{text} (some samples are missing)" if status == "partial" else text
    if status == "pending":
        return None
    if status == "processing":
        return "Not ready yet. Run this command again in a minute."
    if status == "expired":
        return "No longer available."
    return "Not recorded."


@_handler("ci.jobs.show")
def run_jobs_show(*, job_id: int, json_output: bool) -> int:
    """Handle ``celesto ci jobs show``."""
    from _celesto_cloud_api.api.git_hub_actions_on_celesto import (
        job_details_v1_integrations_github_actions_jobs_job_id_get as endpoint,
    )
    from _celesto_cloud_api.api.git_hub_actions_on_celesto import (
        job_usage_v1_integrations_github_actions_jobs_job_id_usage_get as usage_endpoint,
    )

    def read(connection: _Connection) -> dict[str, Any]:
        job = connection.get(endpoint, job_id=job_id)
        try:
            usage = _memory_usage(connection.get(usage_endpoint, job_id=job_id, wait=10))
        except CIError:
            usage = None  # The job's details are still worth showing.
        return {**job, "usage": usage}

    command = "ci.jobs.show"
    code, job = _run(command, json_output, read)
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
        ("Peak memory", _peak_memory_text(job["usage"])),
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


# The backend's exact 422 texts (usage_spend_service.py). Its 502s and 503s
# (prices unavailable, history being prepared) reach clients with generic
# details, so every 502 and 503 reads as unavailable.
USAGE_RANGE_LIMIT_DAYS = 92
USAGE_BACKWARDS = "to must not be before from"
USAGE_TOO_LONG = f"Date range is limited to {USAGE_RANGE_LIMIT_DAYS} days"
# A range the backend hasn't added up recently can take over 30 seconds, the
# client's limit. It then keeps the result for up to 5 minutes, so a retry is
# usually quick.
USAGE_WAIT_SECONDS = 60


# Money is sent as a decimal string; a JSON number would already have lost digits.
# Decimal alone would also take "1_2.3", " 12.3", "-0" or non-ASCII digits.
_DECIMAL = re.compile(r"[0-9]+(\.[0-9]+)?([eE][+-]?[0-9]+)?")


def _decimal_text(value: object) -> object:
    if not isinstance(value, str) or not _DECIMAL.fullmatch(value):
        raise ValueError("money must be a decimal string such as 12.34")
    return value


# The backend writes days as YYYY-MM-DD and times as RFC 3339 with seconds.
_ISO_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_ISO_TIME = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9](\.[0-9]{1,6})?"
    r"(Z|[+-]([01][0-9]|2[0-3]):[0-5][0-9])"
)


def _iso_day(value: object) -> date:
    # Pydantic would read a number as a Unix time, and fromisoformat alone
    # reads a week date such as 2026-W01 as a day.
    if not isinstance(value, str) or not _ISO_DAY.fullmatch(value):
        raise ValueError("a day must be YYYY-MM-DD")
    return date.fromisoformat(value)


def _iso_time(value: object) -> datetime:
    # fromisoformat alone reads an offset of +00:90 as +01:30, and on
    # Python 3.14 an hour of 24 as the next day's midnight.
    if not isinstance(value, str) or not _ISO_TIME.fullmatch(value):
        raise ValueError("a time must be YYYY-MM-DDTHH:MM:SS with a UTC offset")
    return datetime.fromisoformat(value)


# Far above any real amount; keeps _usd's rounding small enough to run.
USD_MAX_EXPONENT = 30


def _money_size(value: Decimal) -> Decimal:
    if value.adjusted() > USD_MAX_EXPONENT:
        raise ValueError("money amount is out of range")
    return value


_USD = Annotated[
    Decimal,
    BeforeValidator(_decimal_text),
    Field(ge=0, allow_inf_nan=False),
    AfterValidator(_money_size),
]
_SECONDS = Annotated[StrictInt, Field(ge=0)]
_DAY = Annotated[date, BeforeValidator(_iso_day)]
_TIME = Annotated[AwareDatetime, BeforeValidator(_iso_time)]


class _UsageAmount(BaseModel):
    seconds: _SECONDS
    estimated_cost_usd: _USD


class _UsageDay(_UsageAmount):
    day: _DAY


def _printable(value: str) -> str:
    # Repository names are printed. GitHub names are visible ASCII, so refuse
    # blanks, control or escape characters and anything a plain terminal can't show.
    if not value.strip() or not value.isascii() or not value.isprintable():
        raise ValueError("a repository must be a printable ASCII name")
    return value


class _UsageRepository(_UsageAmount):
    repository: Annotated[StrictStr, AfterValidator(_printable)] | None


class _UsageRunner(BaseModel):
    size_id: StrictStr
    started_at: _TIME
    hourly_cost_usd: _USD
    accrued_cost_usd: _USD


class _Usage(BaseModel):
    """The backend's answer, checked; ``--json`` prints exactly these fields."""

    from_day: _DAY
    to_day: _DAY
    billed_seconds: _SECONDS
    estimated_cost_usd: _USD
    daily: list[_UsageDay]
    by_repository: list[_UsageRepository]
    running_now: list[_UsageRunner]


_USAGE_ROWS: dict[str, type[BaseModel]] = {
    "daily": _UsageDay,
    "by_repository": _UsageRepository,
    "running_now": _UsageRunner,
}


def _as_sent(data: dict[str, Any]) -> dict[str, Any]:
    """The checked fields of a validated answer, written exactly as the server sent them."""

    def checked(item: dict[str, Any], model: type[BaseModel]) -> dict[str, Any]:
        return {name: item[name] for name in model.model_fields}

    sent = checked(data, _Usage)
    for name, model in _USAGE_ROWS.items():
        sent[name] = [checked(row, model) for row in data[name]]
    return sent


def _days_after(day: date, days: int) -> date:
    """``day`` plus ``days``, stopping at the last date Python can hold."""
    return day + timedelta(days=days) if (date.max - day).days >= days else date.max


def _usage_command(first: date | None, last: date | None) -> str:
    command = "celesto ci usage"
    if first:
        command += f" --from {first.isoformat()}"
    if last:
        command += f" --to {last.isoformat()}"
    return command


def _runtime(seconds: int) -> str:
    """Whole seconds as the dashboard's Usage page writes them."""
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60}s"
    return f"{seconds // 3600}h {seconds % 3600 // 60}m"


def _usd(amount: Decimal) -> str:
    """Dollars and cents as the dashboard's Usage page writes them; --json keeps every digit."""
    if 0 < amount < Decimal("0.01"):
        return "<$0.01"
    with localcontext() as context:
        # Every whole-dollar digit, two for cents and one for a carry
        # (99.995 becomes 100.00); the default 28 digits can be too few.
        context.prec = max(context.prec, amount.adjusted() + 4)
        return f"${amount.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):,}"


@_handler("ci.usage")
def run_usage(*, from_day: date | None, to_day: date | None, json_output: bool) -> int:
    """Handle ``celesto ci usage``: billed CI runtime and its estimated cost for a UTC day range."""
    from _celesto_cloud_api.api.billing import get_ci_usage_v1_billing_usage_ci_get as endpoint
    from _celesto_cloud_api.types import UNSET

    command = "ci.usage"
    today = datetime.now(UTC).date()
    last = to_day or today
    # The backend fills a missing --to with today and a missing --from with the
    # first of the --to month, so only these two ranges can be refused.
    if from_day and to_day:
        # Swapped, but never longer than one range.
        swapped_end = min(from_day, _days_after(to_day, USAGE_RANGE_LIMIT_DAYS - 1))
        backwards = (
            f"--from {from_day} is after --to {to_day}. "
            f"Run '{_usage_command(to_day, swapped_end)}'."
        )
        if swapped_end < from_day:
            backwards += (
                f" A range can cover at most {USAGE_RANGE_LIMIT_DAYS} days, "
                "so read the rest in further ranges."
            )
    else:
        backwards = (
            f"--from {from_day} is after today ({today}, UTC). "
            "Run 'celesto ci usage' for this month so far."
        )
    first = from_day or last.replace(day=1)
    longest = _days_after(first, USAGE_RANGE_LIMIT_DAYS - 1)
    unavailable = "CI usage is temporarily unavailable. Retry in a few minutes."
    known: dict[tuple[int, str | None], CIError] = {
        (422, USAGE_BACKWARDS): CIError("invalid_date_range", backwards),
        (422, USAGE_TOO_LONG): CIError(
            "date_range_too_long",
            f"A range can cover at most {USAGE_RANGE_LIMIT_DAYS} days. "
            f"Start with '{_usage_command(first, longest)}', then read the rest "
            f"in further ranges of up to {USAGE_RANGE_LIMIT_DAYS} days.",
        ),
        (502, None): CIError("ci_usage_unavailable", unavailable),
        (503, None): CIError("ci_usage_unavailable", unavailable),
    }
    unsupported = CIError(
        "ci_usage_unsupported",
        "This Celesto server doesn't report CI usage yet. "
        "See CI usage on the dashboard's Usage page.",
    )

    code, data = _run(
        command,
        json_output,
        lambda connection: connection.get(
            endpoint,
            from_=from_day or UNSET,
            to=to_day or UNSET,
            known=known,
            missing=unsupported,
            subject="CI usage",
            wait=USAGE_WAIT_SECONDS,
            timed_out=CIError(
                "ci_usage_timeout",
                f"Celesto didn't respond for {USAGE_WAIT_SECONDS} seconds. "
                f"Wait a minute, then run '{_usage_command(from_day, to_day)}' again.",
            ),
        ),
    )
    if data is None:
        return code
    try:
        usage = _Usage.model_validate(data)
    except ValidationError:
        return _fail(command, _invalid_response(), json_output=json_output)
    if json_output:
        emit_json(command, 0, data=_as_sent(data))
        return 0
    span = f"{usage.from_day.isoformat()} to {usage.to_day.isoformat()} (UTC)"
    totals = bool(usage.billed_seconds or usage.estimated_cost_usd or usage.by_repository)
    if not totals:
        print(f"No billed CI runtime from {span}.")
    else:
        print(f"CI usage from {span}")
        print(f"Billed runtime:  {_runtime(usage.billed_seconds)}")
        print(f"Estimated cost:  {_usd(usage.estimated_cost_usd)}")
        rows = [
            [
                row.repository or "Unattributed CI usage",
                _runtime(row.seconds),
                _usd(row.estimated_cost_usd),
            ]
            for row in usage.by_repository
        ]
        header = ["REPOSITORY", "RUNTIME", "ESTIMATED COST"]
        widths = [max(len(row[i]) for row in [header, *rows]) for i in range(len(header))]
        if rows:
            print()
            for row in [header, *rows]:
                print(f"{row[0]:<{widths[0]}}  {row[1]:>{widths[1]}}  {row[2]:>{widths[2]}}")
    if usage.running_now:
        count = len(usage.running_now)
        overlap = " Part of its time may already be in the totals above." if totals else ""
        print()
        print(f"Running now: {count} CI runner{'s' if count != 1 else ''} on a job.{overlap}")
    print()
    print(
        "Runners are billed only while they run a job. Totals update about every 15 minutes "
        "and are estimates before credit, not an invoice."
    )
    print("Daily figures: add --json. Credit balance: celesto billing balance")
    return 0
