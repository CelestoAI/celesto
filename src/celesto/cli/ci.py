"""Handlers for ``celesto ci``: Celesto CI jobs, logs, machine sizes and billed usage."""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
from collections import Counter
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, localcontext
from functools import wraps
from types import ModuleType
from typing import Annotated, Any
from urllib.parse import unquote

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
    """A failure the CLI reports with a code and a recovery command.

    ``command`` is a command the message quotes for the user to run: a terminal shows it on a line
    of its own, below the error, so a long one is never wrapped inside it.
    """

    def __init__(self, code: str, message: str, *, command: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.command = command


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
        interpret: Callable[[int, bytes], CIError | None] | None = None,
        known: dict[tuple[int, str | None], CIError] | None = None,
        subject: str = "CI jobs",
        wait: float | None = None,
        timed_out: CIError | None = None,
        retry: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """GET one CI route.

        ``missing`` replaces the job-not-found error for a 404; ``list_field``
        names a field the answer must carry as a list; ``interpret`` turns a
        route's own error answers into messages before the shared ones.
        ``known`` maps a status and the backend's exact ``detail`` text, or
        ``None`` for any detail, to the error to report; ``subject`` names what
        a refused API key can't read. ``wait`` is how many seconds the server
        may stay silent once connected, instead of the client's limit;
        ``timed_out`` is the error to report then. ``retry`` is the command
        that asks again, given when Celesto can't be reached.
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
            if retry is not None:
                raise CIError(
                    "cloud_transport_error",
                    f"Could not reach Celesto ({type(exc).__name__}). "
                    f"Check your connection, then run '{retry}' again.",
                    command=retry,
                ) from None
            raise CIError(
                "cloud_transport_error",
                f"Could not reach Celesto ({type(exc).__name__}). Check your connection and retry.",
            ) from None
        if response.status_code == 404 and missing is not None:
            raise missing
        interpreted = (
            interpret(response.status_code, response.content)
            if interpret is not None and not 200 <= response.status_code < 300
            else None
        )
        if interpreted is not None:
            raise interpreted
        # The client follows no redirects, so a 3xx is an answer we can't use, not data.
        if not 200 <= response.status_code < 300:
            raise _api_error(
                response.status_code, response.content, job_id=job_id, known=known, subject=subject
            )
        try:
            body = response.json()
        except (ValueError, RecursionError):
            # Not JSON, or JSON nested deeper than Python reads.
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
    suggested = error.command if isinstance(error, CIError) else None
    if suggested is None:
        render_error(str(error))
        return 1
    # The error's box wraps long lines, which would break the command apart: it goes below.
    render_error(str(error).replace(f"'{suggested}'", "the command below"))
    print(suggested, file=sys.stderr)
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


# ``celesto ci status``: did CI pass for one exact commit (backend: commit-status route).
VERDICT_STYLES = {
    "passed": "green",
    "failed": "red",
    "pending": "yellow",
    "no_run": "yellow",
    "permission_denied": "red",
    "indeterminate": "yellow",
}
SOURCES = {
    "sha": "the requested SHA",
    "pull_request_head": "head of pull request #{number}",
    "pull_request_merge_commit": "merge commit of pull request #{number}",
}
BRANCH_SOURCES = {
    "default_branch": "default branch",
    "requested": "--branch",
    "pull_request_base": "pull request base",
}
_CONTROL = dict.fromkeys([*range(0x20), 0x7F, *range(0x80, 0xA0)])
_FULL_SHA = re.compile(r"[0-9a-f]{40}")


def _plain(value: Any) -> str:
    """GitHub-supplied text for a terminal line: no control characters or escape sequences."""
    return str(value if value is not None else "").translate(_CONTROL)


# What Git refuses in a branch name (`git check-ref-format --branch`), as the backend checks it.
_BRANCH_FORBIDDEN = re.compile(r"[\x00-\x20\x7f~^:?*\[\\]|\.\.|//|@\{")


def _valid_branch(name: str) -> bool:
    """A branch name the backend accepts: one Git accepts (not `HEAD`), at most 255 bytes."""
    try:
        size = len(name.encode())
    except UnicodeEncodeError:
        return False
    if not 0 < size <= 255 or name in {"@", "HEAD"} or _BRANCH_FORBIDDEN.search(name):
        return False
    if name.startswith(("-", "/")) or name.endswith(("/", ".")):
        return False
    return not any(part.startswith(".") or part.endswith(".lock") for part in name.split("/"))


def _branch_ok(value: Any) -> bool:
    """A branch an answer names: none, or one the backend accepts (and so `--branch` does)."""
    return value is None or (isinstance(value, str) and _valid_branch(value))


def _quote_branch(branch: str, terminal: bool) -> str:
    """A branch for a shell command that asks for exactly it.

    JSON output quotes it as it is. A terminal never gets a control character
    (Git allows C1 ones, such as U+0085), so a branch with one is written in
    bash and zsh ANSI-C quoting, each such character as its UTF-8 bytes
    (`$'a\\xc2\\x85b'`).
    """
    if not terminal or not any(ord(char) in _CONTROL for char in branch):
        return shlex.quote(branch)
    escaped = "".join(
        "".join(f"\\x{byte:02x}" for byte in char.encode())
        if ord(char) in _CONTROL
        else "\\" + char
        if char in "\\'"
        else char
        for char in branch
    )
    return f"$'{escaped}'"


def _status_command(
    repository: str,
    sha: str | None,
    pull_request: int | None,
    target: str | None,
    branch: str | None = None,
    *,
    terminal: bool = True,
) -> str:
    parts = ["celesto", "ci", "status", "--repo", shlex.quote(repository)]
    if sha:
        parts += ["--sha", sha]
    else:
        parts += ["--pr", str(pull_request), "--target", str(target)]
    if branch:
        parts += ["--branch", _quote_branch(branch, terminal)]
    return " ".join(parts)


def _exact_command(repository: str, branch: str | None, *, terminal: bool = True) -> str:
    """The command that checks a pull request's commit by its full SHA instead: under the branch
    asked for, or else the pull request's base branch (a placeholder), since a SHA alone is
    checked against the default branch's required checks."""
    command = _status_command(repository, "<sha>", None, None, branch, terminal=terminal)
    return command if branch else f"{command} --branch <base-branch>"


def _retry_command(
    repository: str, data: dict[str, Any], requested: dict[str, Any], *, terminal: bool = True
) -> str:
    """The command that asks again about the same commit under the same rules."""
    resolved = data.get("sha")
    rules: dict[str, Any] = data["rules"] if isinstance(data.get("rules"), dict) else {}
    branch = requested["branch"]
    if branch is None and isinstance(rules.get("branch"), str):
        # The branch whose rules were read (the default or the pull request's base):
        # without it, a moved default branch or pull request base would change the rules.
        branch = rules["branch"]
    if isinstance(resolved, str) and _FULL_SHA.fullmatch(resolved):
        return _status_command(repository, resolved, None, None, branch, terminal=terminal)
    return _status_command(
        repository,
        requested["sha"],
        requested["pull_request"],
        requested["target"],
        branch,
        terminal=terminal,
    )


def _answers_request(
    data: dict[str, Any],
    repository: str,
    sha: str | None,
    pull_request: int | None,
    target: str | None,
    branch: str | None,
) -> bool:
    """Whether the answer is about the request, repository, commit and branch rules asked for.

    A passed answer must also show the rules were read and every required
    check passed, in every result given for it and in every check marked
    required: it can't pass with no required checks or with one that did not
    pass.
    """
    if (
        not isinstance(data.get("repository"), str)
        or data["repository"].lower() != repository.lower()
        or not _links_agree(data, data["repository"])
    ):
        return False
    rules, pull = data.get("rules"), data.get("pull_request")
    # The backend names only branches Git accepts; the command to ask again may give one.
    if (isinstance(rules, dict) and not _branch_ok(rules.get("branch"))) or (
        isinstance(pull, dict) and not _branch_ok(pull.get("base_branch"))
    ):
        return False
    asked = {"sha": sha, "pull_request": pull_request, "target": target, "branch": branch}
    requested = data.get("requested")
    # Compared by type too: JSON true is not pull request 1.
    if not isinstance(requested, dict) or requested.keys() != asked.keys():
        return False
    if not all(_same(requested[key], value) for key, value in asked.items()):
        return False
    if data.get("verdict") == "passed":
        required = data.get("required")
        # The rules that passed must name their branch and why it was chosen.
        if branch is not None:
            branch_source = "requested"
        else:
            branch_source = "default_branch" if sha is not None else "pull_request_base"
        if (
            not isinstance(rules, dict)
            or rules.get("status") != "ok"
            or not isinstance(rules.get("branch"), str)
            or rules.get("branch_source") != branch_source
            or not isinstance(required, list)
            or not required
            # Each required check once: the backend lists a name and app id one time.
            or len({_required_key(entry) for entry in required}) != len(required)
            # Nothing the backend read was incomplete, and it needed no permission it lacks.
            or data.get("incomplete") != []
            # Given, as null: an answer without it doesn't say no permission was missing.
            or "permission" not in data
            or data["permission"] is not None
            or not all(_required_passed(entry) for entry in required)
            or not _checks_agree(data, required)
        ):
            return False
    # Rules are read only for a resolved commit; they must be the --branch rules asked for.
    rules_asked = branch is None or (isinstance(rules, dict) and rules.get("branch") == branch)
    resolved = data.get("sha")
    if sha is not None:
        return (
            data.get("source") == "sha"
            and resolved == sha
            and rules_asked
            and data.get("pull_request") is None
        )
    source = "pull_request_head" if target == "head" else "pull_request_merge_commit"
    if data.get("source") != source:
        return False
    if resolved is None:
        # The pull request could not be read, so no commit was checked.
        # Any pull request the answer names must still be this one.
        named = pull is None or (
            isinstance(pull, dict)
            and _same(pull.get("number"), pull_request)
            and pull.get("target") == target
        )
        return named and data.get("verdict") != "passed"
    if (
        not isinstance(pull, dict)
        or not _same(pull.get("number"), pull_request)
        or pull.get("target") != target
        or (target == "merged" and pull.get("state") != "merged")
    ):
        return False
    # Without --branch the rules are the pull request's base branch's.
    if branch is None and not (
        isinstance(rules, dict)
        and isinstance(pull.get("base_branch"), str)
        and rules.get("branch") == pull["base_branch"]
    ):
        return False
    # A head that moved while the checks were read is another full SHA, and only a head moves.
    moved = pull.get("head_moved_to")
    moved_ok = moved is None or (
        target == "head"
        and isinstance(moved, str)
        and _FULL_SHA.fullmatch(moved) is not None
        and moved != resolved
    )
    return (
        rules_asked
        and moved_ok
        and isinstance(resolved, str)
        and _FULL_SHA.fullmatch(resolved) is not None
        and resolved == pull.get("head_sha" if target == "head" else "merge_commit_sha")
    )


def _required_key(entry: Any) -> Any:
    """A required check's name and app id, or the entry's identity when it is no object (an
    entry refused later)."""
    if not isinstance(entry, dict):
        return id(entry)
    return (repr(entry.get("name")), repr(entry.get("app_id")))


def _same(value: Any, expected: Any) -> bool:
    """Equal and of the same type: JSON true must not stand for 1."""
    return type(value) is type(expected) and value == expected


# GitHub counts these check run conclusions as passing a required check.
_PASSING_CONCLUSIONS = frozenset({"success", "neutral", "skipped"})


_OUTCOMES = ("passed", "failed", "pending", "unknown")
# GitHub's conclusions of a finished check run: an earlier result in none of them never finished,
# or is no result GitHub gives.
_CONCLUSIONS = _PASSING_CONCLUSIONS | frozenset(
    {"failure", "cancelled", "timed_out", "action_required", "stale", "startup_failure"}
)
# The backend reads at most this many check runs and commit statuses for a passed answer: more
# leave its evidence incomplete.
_MAX_READ = 1000
# The backend lists at most this many checks, required ones first, and counts the rest left out.
_MAX_LISTED_CHECKS = 100
_RULESET_SOURCE = re.compile(r"ruleset ([1-9][0-9]{0,18})")
# A passed answer names no check longer than this: the backend can't show the whole name.
_MAX_NAME = 255
_HOST = r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*"
# A commit status link as the backend shows it: https, a lowercase host and its port, a path and
# only a numeric build id kept (the backend's `_url`).
_STATUS_LINK = re.compile(
    rf"https://(?P<host>{_HOST})(:(?P<port>[1-9][0-9]{{0,4}}))?(?P<path>/[^?#]*)(\?buildId=[0-9]{{1,20}})?"
)
# Incoming webhooks, whose link alone lets anyone post, as the backend's `WEBHOOK_HOSTS` and
# `WEBHOOK_PATHS`: Slack's and GovSlack's, Zapier's, Microsoft Teams' and Discord's.
_DOT_SEGMENT = re.compile(r"(?:^|/)\.\.?(?:/|$)")
_WEBHOOK_HOSTS = frozenset({"hooks.slack.com", "hooks.slack-gov.com", "hooks.zapier.com"})
_DISCORD_WEBHOOK = re.compile(r"/api(?:/v[0-9]+)?/webhooks(?:/|$)", re.IGNORECASE)
# A self-hosted incoming webhook on any host, as the backend's `HOOK_KEY`: a `hooks` path segment
# followed, after one or more slashes, by a key, whatever follows it (Mattermost's `/hooks/<key>`,
# Rocket.Chat's `/hooks/<id>/<token>`).
_HOOK_KEY = re.compile(r"(?:^|/)hooks/+[A-Za-z0-9_-]{16,}", re.IGNORECASE)
# A host name inside a path, from the start of a name (never mid-word), with the path after it;
# a trailing dot ("discord.com.", the same host) is dropped.
# Read ahead without taking it, so a dotted path segment before a host ("/v1.2/go/https://...")
# never hides it.
_NESTED_HOST = re.compile(
    r"(?<![A-Za-z0-9-])(?=([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)\.*(?::[0-9]*)?(/[^?#]*)?)"
)
_WEBHOOK_PATHS = {
    "outlook.office.com": re.compile(r"/webhook(?:/|$)", re.IGNORECASE),
    **dict.fromkeys(
        ("discord.com", "discordapp.com", "ptb.discord.com", "canary.discord.com"),
        _DISCORD_WEBHOOK,
    ),
}
# What the backend never shows in a status link's path, also once or twice percent-decoded: a
# parameter name that may carry a credential, a token-shaped value, or a nested link's user info.
_SECRET_PARAMETER = re.compile(
    r"token|secret|pass|pwd|key|sig|auth|credential|session|code|jwt|bearer|hmac|otp|ticket|access"
    r"|saml|assertion|nonce|cookie|private",
    re.IGNORECASE,
)
# Values shaped like a credential (also after other text), as the backend's `SECRET_VALUE`: a JSON
# web token, or a token of GitHub, GitLab, Slack, AWS, Google, npm, PyPI, Stripe, Atlassian,
# CircleCI or Buildkite by its documented prefix.
_SECRET_VALUE = re.compile(
    r"eyJ[\w-]*\.[\w-]+\."
    r"|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{20,}"
    r"|gl(?:pat|oas|dt|rt|rtr|cbt|ptt|ft|imt|agent|soat|ffct|wt)-[\w-]{20,}"
    r"|xox[abeoprs]-[\w-]{10,}|xapp-[\w-]{10,}"
    r"|cel_(?:pat|oat|ort)_[\w-]{20,}"
    r"|(?:AKIA|ASIA)[0-9A-Z]{16}"
    r"|AIza[\w-]{35}"
    r"|npm_[A-Za-z0-9]{36}"
    r"|pypi-[\w-]{50,}"
    r"|[rs]k_(?:live|test)_[0-9A-Za-z]{16,}"
    r"|ATATT[\w-]{20,}|ATBB[\w-]{20,}"
    r"|CCIPAT_[\w-]{20,}"
    r"|bk(?:ua|ct)_[A-Za-z0-9]{20,}"
    r"|bot[0-9]{5,}:[\w-]{30,}"
)
# A nested link's user info, with or without its slashes ("//user@", ":user:password@").
_NESTED_USER = re.compile(r"//[^/?#]*@|:[^/?#@]*@")
_PARAMETER_NAME = re.compile(r"[?&#;/]([^?&#;/=]*)=")
# A word of a status link's path, split at marks and capitals ("access_token", "auth:bearer:",
# "accessToken"): one naming a credential hides the link.
_PATH_WORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+")
_SECRET_WORDS = frozenset(
    {
        *("token", "tokens", "secret", "secrets", "pass", "passwd", "password", "passwords"),
        *("passphrase", "pwd", "key", "keys", "apikey", "sig", "signature", "auth"),
        *("authorization", "credential", "credentials", "session", "sessionid", "jwt"),
        *("bearer", "hmac", "otp", "ticket", "saml", "assertion", "nonce", "cookie", "private"),
    }
)
# GitHub Actions, by the id and the name GitHub gives its app.
_ACTIONS_APP_ID, _ACTIONS_APP = 15368, "github-actions"
# An app's name (its slug) as the backend gives it; it gives none for anything else.
_SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")


def _checks_agree(data: dict[str, Any], required: list[Any]) -> bool:
    """A passed answer's checks, counts and rules agree with it and with its required checks.

    A listed check is marked required exactly when a required check counts it
    (its name, and its app when the rule names one), and then passed by its
    own evidence; the required ones come first. Each is one a required
    check's results came from, and every result's check is listed unless the
    full list left it out. The counts are at least what is listed, by outcome
    and by kind, exactly so when nothing was left out, with at least one check
    passing and room for the required checks left out; and every required
    check comes from a ruleset or the branch protection the rules name.
    """
    checks, counts, omitted = data.get("checks"), data.get("counts"), data.get("checks_omitted")
    if not isinstance(checks, list) or not isinstance(counts, dict) or type(omitted) is not int:
        return False
    if (
        omitted < 0
        or len(checks) > _MAX_LISTED_CHECKS
        or (omitted and len(checks) != _MAX_LISTED_CHECKS)
    ):
        return False
    if not all(isinstance(check, dict) for check in checks):
        return False
    marked = [check.get("required") is True for check in checks]
    if any(later and not earlier for earlier, later in zip(marked, marked[1:], strict=False)):
        return False
    tally = dict.fromkeys(_OUTCOMES, 0)
    kinds = {"check_run": 0, "status": 0}
    for check in checks:
        attempts = check.get("attempts")
        if (
            check.get("outcome") not in tally
            or check.get("kind") not in kinds
            or type(attempts) is not int
            or not 1 <= attempts <= (1 if check["kind"] == "status" else attempts)
            or not _ended_list(check.get("earlier"))
            or len(check["earlier"]) != attempts - 1
            or type(check.get("required")) is not bool
            or not isinstance(check.get("name"), str)
            # The backend lists no check whose name is blank.
            or not check["name"].strip()
            or len(check["name"]) > _MAX_NAME
            or not _app_id_ok(check.get("app_id"))
            or not _app_ok(check.get("app"))
            or (check["kind"] == "status" and not _no_app(check))
        ):
            return False
        # Every listed pass, required or not, is one its own evidence shows: a check run of one
        # app (the backend never passes one naming no app, or two), and only passing earlier runs
        # for a check not from GitHub Actions, which never reruns it (an earlier result of it may
        # count too).
        if check["outcome"] == "passed" and (
            not _result_passed(check)
            or (check["kind"] == "check_run" and not _one_app(check))
            or (not _actions_result(check) and not set(check["earlier"]) <= _PASSING_CONCLUSIONS)
        ):
            return False
        counted = any(_counts_for(entry, check) for entry in required)
        if check["required"] != counted or (counted and not _result_passed(check)):
            return False
        if counted and check["kind"] == "check_run" and not _one_app(check):
            return False
        # One no rule counts but that may be a pinned check's app's (a commit status, or a check
        # run that names no app, with its name) passed too: otherwise it can't be ruled out. The
        # backend never passes a pinned check beside a run of its name that names two apps.
        if any(_maybe_from(entry, check) for entry in required) and (
            _two_apps(check)
            or not _result_passed(check)
            or (check["kind"] == "check_run" and _no_app(check))
            # Another app's check never reruns: an earlier result of it may count too.
            or (not _actions_result(check) and not set(check["earlier"]) <= _PASSING_CONCLUSIONS)
        ):
            return False
        tally[check["outcome"]] += 1
        kinds[check["kind"]] += attempts
    numbers: dict[str, int] = {}
    for key in ("contexts", "check_runs", "statuses", *_OUTCOMES):
        number = counts.get(key)
        if type(number) is not int or number < 0:
            return False
        numbers[key] = number
    if numbers["contexts"] != len(checks) + omitted or numbers["passed"] < 1:
        return False
    if numbers["check_runs"] > _MAX_READ or numbers["statuses"] > _MAX_READ:
        return False
    if sum(numbers[outcome] for outcome in _OUTCOMES) != numbers["contexts"]:
        return False
    shown = {**tally, "check_runs": kinds["check_run"], "statuses": kinds["status"]}
    for key, value in shown.items():
        if numbers[key] < value or (not omitted and numbers[key] != value):
            return False
    # Every check left out has a check run or a status of its own.
    left_runs, left_statuses = (
        numbers["check_runs"] - kinds["check_run"],
        numbers["statuses"] - kinds["status"],
    )
    if left_runs + left_statuses < omitted:
        return False
    left_out = _results_listed(checks, required)
    if left_out is None:
        return False
    contexts, runs, statuses, elastic = left_out
    # The required checks' results not listed are among the checks left out, all passed; checks
    # are listed required first, so with one left out every listed check is required.
    if contexts > min(omitted, numbers["passed"] - tally["passed"]) or (
        contexts and not all(marked)
    ):
        return False
    if runs > left_runs or statuses > left_statuses:
        return False
    # The check runs left out hold the required check runs not listed, with a run for each other
    # check left out that isn't a status.
    if contexts - statuses > omitted - left_statuses:
        return False
    if runs + (omitted - left_statuses) - (contexts - statuses) > left_runs:
        return False
    # When every check left out that isn't a status is a required one, its check runs are exactly
    # its results' runs, unless one of them is a matrix that may have run more often.
    if not elastic and omitted - left_statuses == contexts - statuses and runs != left_runs:
        return False
    # A status left out is one check left out; any other check left out ran at least once.
    if left_statuses > omitted or (left_runs and left_statuses == omitted):
        return False
    return _rules_agree(checks, required, omitted) and _sources_agree(data, required)


def _results_listed(checks: list[Any], required: list[Any]) -> tuple[int, int, int, bool] | None:
    """How many checks the required checks' results came from are left out of the list, their
    check runs and statuses, and whether one left out may have run more often than its results say
    (a matrix, as below); None when the results and the checks listed disagree.

    A check run's check is its name and app; each result links its own run, which belongs to no
    other check, listed or not, and every required check that counts a check gives it the same
    results. A listed check's link, state and conclusion are its newest result's (the highest run
    id), and it ran at least as often as its results say, its earlier results holding every other
    result and theirs: exactly as often, with the same earlier results, when it has one or another
    app's (only GitHub Actions reruns). A result ran once more than its earlier results, and a
    status is its own check, run once. Every check marked required is one some result came from.
    """
    listed_runs: dict[tuple[str, Any], dict[str, Any]] = {}
    listed_statuses: list[dict[str, Any]] = []
    # Each listed check run's check, by its run's id.
    run_checks: dict[int, tuple[str, Any]] = {}
    # Every check listed, required or not: GitHub keeps the latest status of each context, and the
    # backend lists each context once and each check run's check (name and app) once.
    seen: set[tuple[str, str, Any]] = set()
    for check in checks:
        if (check["kind"], check["name"], check["app_id"]) in seen:
            return None
        seen.add((check["kind"], check["name"], check["app_id"]))
        if check["kind"] == "check_run":
            run_id = _run_id(check["url"])
            if run_id is None or run_id in run_checks:
                return None
            run_checks[run_id] = (check["name"], check["app_id"])
        if not check["required"]:
            continue
        if check["kind"] == "status":
            listed_statuses.append(check)
        else:
            listed_runs[(check["name"], check["app_id"])] = check
    run_results: dict[tuple[str, Any], dict[int, dict[str, Any]]] = {}
    # Each run's check, listed or not, and the runs each check's results came from.
    owners = dict(run_checks)
    counted: dict[tuple[str, Any], frozenset[int]] = {}
    matched_statuses: set[int] = set()
    # The statuses each status name's required checks give, as often as given: two required checks
    # whose names differ only in case give the same ones.
    given_statuses: dict[str, Counter[tuple[Any, Any]]] = {}
    for entry in required:
        runs: dict[tuple[str, Any], set[int]] = {}
        statuses: Counter[tuple[Any, Any]] = Counter()
        for result in entry["results"]:
            attempts, earlier = result.get("attempts"), result.get("earlier")
            if (
                type(attempts) is not int
                or attempts < 1
                or not _ended_list(earlier)
                or len(earlier) != attempts - 1
                or not _app_id_ok(result.get("app_id"))
                or not _app_ok(result.get("app"))
            ):
                return None
            if attempts > 1 and not _actions_result(result):
                # Only GitHub Actions' runs are ordered by attempt: another app's can't be reruns.
                return None
            if result.get("kind") == "status":
                if attempts != 1 or not _no_app(result):
                    return None
                same = [
                    index
                    for index, check in enumerate(listed_statuses)
                    if check["name"].lower() == entry["name"].lower()
                    and all(check.get(key) == result.get(key) for key in ("url", "status"))
                ]
                matched_statuses.update(same)
                statuses[(result.get("url"), result.get("status"))] += 1
                continue
            key, run_id = (entry["name"], result.get("app_id")), _run_id(result.get("url"))
            if run_id is None or owners.setdefault(run_id, key) != key:
                return None
            # Two required checks can count one check: its results are the same.
            if run_results.setdefault(key, {}).setdefault(run_id, result) != result:
                return None
            runs.setdefault(key, set()).add(run_id)
        for key, ids in runs.items():
            if counted.setdefault(key, frozenset(ids)) != ids:
                return None
        name = entry["name"].lower()
        given_statuses[name] = given_statuses.get(name, Counter()) | statuses
    if len(matched_statuses) != len(listed_statuses):
        return None
    # Each status given and not listed is one left out.
    left_statuses = 0
    for name, given in given_statuses.items():
        shown = Counter(
            (check.get("url"), check.get("status"))
            for check in listed_statuses
            if check["name"].lower() == name
        )
        left_statuses += (given - shown).total()
    left_runs = left_attempts = 0
    elastic = False
    for key, results in run_results.items():
        # A check's runs all come from one app: GitHub gives each check suite one.
        if len({result.get("app") for result in results.values()} - {None}) > 1:
            return None
        ran = sum(result["attempts"] for result in results.values())
        check = listed_runs.get(key)
        if check is None:
            left_runs += 1
            left_attempts += ran
            # Like a listed check (below): only a GitHub Actions matrix may have run more often.
            elastic = elastic or (
                all(_actions_result(result) for result in results.values())
                and sum(result["attempts"] == 1 for result in results.values()) >= 2
            )
            continue
        newest = results[max(results)]
        if ran > check["attempts"] or any(
            check.get(field) != newest.get(field)
            for field in ("url", "status", "conclusion", "app")
        ):
            return None
        if len(results) == 1 and (
            check["attempts"] != newest["attempts"] or check.get("earlier") != newest["earlier"]
        ):
            return None
        # Its earlier results hold every result but the newest, and every result's earlier ones.
        held = Counter(check["earlier"])
        held.update([_ended(newest)])
        for result in results.values():
            held.subtract([_ended(result), *result["earlier"]])
        if any(count < 0 for count in held.values()):
            return None
        # Another app's check never reruns: its runs are its results, so it ran exactly as often,
        # and (with the count above) holds no earlier result, a failure say, that none of them is.
        if (
            not all(_actions_result(result) for result in results.values())
            and check["attempts"] != ran
        ):
            return None
        # A run no result holds is an earlier attempt of a workflow run whose latest attempt
        # holds several checks of this name, each a result run once (a matrix): without two
        # such results, it ran exactly as often as its results say.
        if (
            check["attempts"] != ran
            and sum(result["attempts"] == 1 for result in results.values()) < 2
        ):
            return None
    if listed_runs.keys() - run_results.keys():
        return None
    return left_runs + left_statuses, left_attempts, left_statuses, elastic


def _rules_agree(checks: list[Any], required: list[Any], omitted: int) -> bool:
    """Each required check gives exactly the results it counts of all the answer shows.

    Every check run with its name (and app, when it names one) by run id, once each, wherever the
    answer shows it: another required check's results or the checks listed. A required check that
    names no app gives the same commit statuses as any other of its name ignoring case, and every
    status listed with that name: exactly those, as often, when no check was left out. Read after
    `_results_listed`, so each run belongs to one check.
    """
    runs: dict[Any, tuple[str, Any]] = {
        _run_id(check["url"]): (check["name"], check["app_id"])
        for check in checks
        if check["kind"] == "check_run"
    }
    for entry in required:
        for result in entry["results"]:
            if result.get("kind") == "check_run":
                runs[_run_id(result.get("url"))] = (entry["name"], result.get("app_id"))
    listed: dict[str, Counter[tuple[Any, Any]]] = {}
    for check in checks:
        if check["kind"] == "status":
            found = listed.setdefault(check["name"].lower(), Counter())
            found[(check.get("url"), check.get("status"))] += 1
    given: dict[str, Counter[tuple[Any, Any]]] = {}
    for entry in required:
        name, app_id, results = entry["name"], entry["app_id"], entry["results"]
        ids = [_run_id(result.get("url")) for result in results if result.get("kind") != "status"]
        counted = {
            run_id
            for run_id, (other, app) in runs.items()
            if other == name and (app_id is None or app == app_id)
        }
        if len(ids) != len(set(ids)) or set(ids) != counted:
            return False
        if app_id is not None:
            continue
        statuses = Counter(
            (result.get("url"), result.get("status"))
            for result in results
            if result.get("kind") == "status"
        )
        shown = listed.get(name.lower(), Counter())
        if given.setdefault(name.lower(), statuses) != statuses:
            return False
        if (shown - statuses) if omitted else (shown != statuses):
            return False
    return True


def _ended_list(earlier: Any) -> bool:
    """Earlier results as the backend lists them: each a word or null."""
    return isinstance(earlier, list) and all(
        item is None or isinstance(item, str) for item in earlier
    )


def _ended(result: dict[str, Any]) -> Any:
    """How a check run ended, as an earlier result shows it: its conclusion, else its state."""
    return result.get("conclusion") or result.get("status")


def _run_id(url: Any) -> int | None:
    """The id of the check run a GitHub run page links (checked against the repository already)."""
    if not isinstance(url, str):
        return None
    _, _, last = url.rpartition("/runs/")
    return int(last) if last.isdigit() and len(last) <= 20 else None


def _app_id_ok(app_id: Any) -> bool:
    """An app id as the backend gives it: a number of 1 or more, or null for none or any."""
    return app_id is None or (type(app_id) is int and app_id >= 1)


def _app_ok(app: Any) -> bool:
    """An app's name as the backend gives it: a GitHub app slug, or null for none."""
    return app is None or (isinstance(app, str) and _SLUG.fullmatch(app) is not None)


def _maybe_from(entry: dict[str, Any], check: dict[str, Any]) -> bool:
    """Whether a check a rule pinned to one app doesn't count may still be that app's: GitHub
    doesn't say which app posted a commit status, and this check run names no app id, or two apps
    (GitHub Actions' id with another app's name, which may be any app's; or another app's id with
    GitHub Actions' name)."""
    name, shown, app_id = entry.get("name"), check.get("name"), entry.get("app_id")
    if app_id is None or not isinstance(name, str) or not isinstance(shown, str):
        return False
    if check.get("kind") == "status":
        return shown.lower() == name.lower()
    if shown != name:
        return False
    return check.get("app_id") is None or (
        _two_apps(check) and _ACTIONS_APP_ID in (check.get("app_id"), app_id)
    )


def _no_app(item: dict[str, Any]) -> bool:
    """A check naming no app, by id or name: every commit status (GitHub doesn't say which app
    posted one), and a check run the backend can't place, so it never passes one beside a rule
    pinned to an app."""
    return item.get("app_id") is None and item.get("app") is None


def _actions_result(result: dict[str, Any]) -> bool:
    """A check run result from GitHub Actions, by its app id or, without one, its name."""
    app_id, app = result.get("app_id"), result.get("app")
    return (
        result.get("kind") == "check_run"
        and not _two_apps(result)
        and (app_id == _ACTIONS_APP_ID or (app_id is None and app == _ACTIONS_APP))
    )


def _two_apps(item: dict[str, Any]) -> bool:
    """A check run GitHub gave GitHub Actions' app id with another app's name, or the reverse."""
    app_id, app = item.get("app_id"), item.get("app")
    return (
        type(app_id) is int
        and isinstance(app, str)
        and ((app_id == _ACTIONS_APP_ID) != (app == _ACTIONS_APP))
    )


def _one_app(item: dict[str, Any]) -> bool:
    """A check run naming the app that reported it, by its id or name, and not two apps."""
    return (item.get("app_id") is not None or item.get("app") is not None) and not _two_apps(item)


def _sources_agree(data: dict[str, Any], required: list[Any]) -> bool:
    """Each required check comes from a ruleset or the classic branch protection the rules name."""
    rules: dict[str, Any] = data["rules"] if isinstance(data.get("rules"), dict) else {}
    rulesets, protected = rules.get("rulesets"), rules.get("branch_protection")
    if (
        not isinstance(rulesets, list)
        or not all(type(ruleset) is int and ruleset >= 1 for ruleset in rulesets)
        or type(protected) is not bool
    ):
        return False
    for entry in required:
        sources = entry.get("sources")
        if not isinstance(sources, list) or not sources:
            return False
        for source in sources:
            ruleset = _RULESET_SOURCE.fullmatch(source) if isinstance(source, str) else None
            if not (
                (source == "branch protection" and protected)
                or (ruleset is not None and int(ruleset.group(1)) in rulesets)
            ):
                return False
    return True


def _links_agree(data: dict[str, Any], repository: str) -> bool:
    """Every GitHub link in the answer is this repository's: its commit and checks pages for the
    commit answered, its pull request's page, and each check run's page (names ignoring case)."""
    page = f"https://github.com/{repository}".lower()
    links, resolved = data.get("links"), data.get("sha")
    if not isinstance(links, dict) or set(links) != {"commit", "checks"}:
        return False
    for key, path in (("commit", f"/commit/{resolved}"), ("checks", f"/commit/{resolved}/checks")):
        link = links[key]
        # Both links exactly when a commit was resolved.
        if resolved is None and link is None:
            continue
        if not (
            isinstance(resolved, str) and isinstance(link, str) and link.lower() == page + path
        ):
            return False
    pull = data.get("pull_request")
    if (
        isinstance(pull, dict)
        and pull.get("url") is not None
        and (
            not isinstance(pull["url"], str)
            or pull["url"].lower() != f"{page}/pull/{pull.get('number')}"
        )
    ):
        return False
    run_page = re.compile(re.escape(page) + r"/runs/[1-9][0-9]*")
    entries: list[Any] = data["required"] if isinstance(data.get("required"), list) else []
    results = [
        result
        for entry in entries
        if isinstance(entry, dict) and isinstance(entry.get("results"), list)
        for result in entry["results"]
    ]
    listed: list[Any] = data["checks"] if isinstance(data.get("checks"), list) else []
    return all(
        not isinstance(item, dict)
        or (
            isinstance(item.get("url"), str) and run_page.fullmatch(item["url"].lower()) is not None
            if item.get("kind") == "check_run"
            else _status_link(item.get("url"))
        )
        for item in [*results, *listed]
    )


def _webhook(host: str, path: str) -> bool:
    """Whether a host and its path are an incoming webhook's."""
    hook = _WEBHOOK_PATHS.get(host)
    return (
        _HOOK_KEY.search(path) is not None
        or host in _WEBHOOK_HOSTS
        or host.endswith(".webhook.office.com")
        # Repeated slashes reach the same page ("/api//webhooks/...").
        or (hook is not None and hook.match(re.sub("/{2,}", "/", path)) is not None)
    )


def _status_link(url: Any) -> bool:
    """A commit status's link as the backend shows it, or none: https without user info, a port
    GitHub links can have, a query of only a numeric `buildId`, no fragment, not an incoming
    webhook's nor naming one in its path, no `.` or `..` path segment, and nothing in its path
    that may carry a credential (a secret-looking parameter name or word, a token-shaped value,
    or a nested link's user info)."""
    if url is None:
        return True
    if not isinstance(url, str) or len(url) > 2048:
        return False
    found = _STATUS_LINK.fullmatch(url)
    if found is None or int(found["port"] or 1) > 65535:
        return False
    host, text = found["host"], found["path"]
    # A host name can carry a token as well as a path can ("glpat-....ci.example.org").
    if _SECRET_VALUE.search(host):
        return False
    for _ in range(3):
        if (
            re.fullmatch(r"[!-~]+", text) is None
            # A link to an incoming webhook, or naming one in its path (a CI server's redirect).
            or _webhook(host, text)
            or any(
                _webhook(nested[1].lower(), nested[2] or "/")
                for nested in _NESTED_HOST.finditer(text)
            )
            or any(_SECRET_PARAMETER.search(name) for name in _PARAMETER_NAME.findall(text))
            or _SECRET_VALUE.search(text)
            or _NESTED_USER.search(text)
            # A backslash can stand for a slash, hiding a nested link's user info.
            or "\\" in text
            # A browser resolves a `.` or `..` segment: the page it opens isn't the path checked.
            or _DOT_SEGMENT.search(text)
            or any(word.lower() in _SECRET_WORDS for word in _PATH_WORD.findall(text))
        ):
            return False
        decoded = unquote(text)
        if decoded == text:
            return True
        text = decoded
    # Encoded more than twice: the backend shows no such link.
    return False


def _unicode(value: Any) -> bool:
    """Whether every text in the answer can be written as UTF-8 (JSON can carry a lone surrogate,
    which can't). Walked without recursion: JSON can nest deeper than Python calls can."""
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            try:
                item.encode()
            except UnicodeEncodeError:
                return False
        elif isinstance(item, dict):
            stack.extend(item.keys())
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
    return True


def _counts_for(entry: dict[str, Any], check: dict[str, Any]) -> bool:
    """Whether a required check counts this listed check: its name (a status's ignoring case), and
    the rule's app when it names one."""
    name, shown = entry.get("name"), check.get("name")
    if not isinstance(name, str) or not isinstance(shown, str):
        return False
    if check.get("kind") == "status":
        return entry.get("app_id") is None and shown.lower() == name.lower()
    app_id = entry.get("app_id")
    return shown == name and (app_id is None or _same(check.get("app_id"), app_id))


def _required_passed(entry: Any) -> bool:
    """A named required check that passed, by its outcome and the evidence of each of its results.

    A check required from one app passes only on check runs that name that
    app's id: GitHub doesn't say which app posted a commit status. The app id
    must be given, as null for any app.
    """
    if not isinstance(entry, dict) or entry.get("outcome") != "passed" or "app_id" not in entry:
        return False
    name, app_id, results = entry.get("name"), entry.get("app_id"), entry.get("results")
    if not isinstance(name, str) or not name.strip() or len(name) > _MAX_NAME:
        return False
    if app_id is not None and (type(app_id) is not int or app_id < 1):
        return False
    if not isinstance(results, list) or not results or not all(map(_result_passed, results)):
        return False
    if not all(_one_app(result) for result in results if result.get("kind") == "check_run"):
        return False
    return app_id is None or all(
        result.get("kind") == "check_run" and _same(result.get("app_id"), app_id)
        for result in results
    )


def _result_passed(result: Any) -> bool:
    """A passing result whose own evidence says so: a finished check run that GitHub counts as
    passing, or a commit status in state success."""
    if not isinstance(result, dict) or result.get("outcome") != "passed":
        return False
    if result.get("kind") == "check_run":
        earlier = result.get("earlier")
        return (
            result.get("status") == "completed"
            and result.get("conclusion") in _PASSING_CONCLUSIONS
            # Every earlier run finished: GitHub reruns a workflow run only once it finished.
            and isinstance(earlier, list)
            and all(item in _CONCLUSIONS for item in earlier)
        )
    # A commit status has a state and no conclusion.
    return (
        result.get("kind") == "status"
        and result.get("status") == "success"
        and result.get("conclusion") is None
    )


def _status_errors(
    repository: str,
    sha: str | None,
    pull_request: int | None,
    target: str | None,
    branch: str | None,
    *,
    terminal: bool = True,
) -> Callable[[int, bytes], CIError | None]:
    """The commit-status route's own error codes, each with this CLI's recovery."""

    def command(
        repository: str, sha: str | None, pull_request: int | None, target: str | None
    ) -> str:
        return _status_command(repository, sha, pull_request, target, branch, terminal=terminal)

    def interpret(status_code: int, content: bytes) -> CIError | None:
        try:
            body = json.loads(content)
        except (ValueError, RecursionError):
            body = None
        detail = body.get("detail") if isinstance(body, dict) else None
        code = detail.get("error_code") if isinstance(detail, dict) else None
        if status_code == 404 and code == "repository_not_found":
            return CIError(
                code,
                f"{repository} is not a repository your Celesto organization runs on Celesto CI. "
                "Run 'celesto ci jobs list' to see your jobs and their repositories.",
            )
        if status_code == 404 and code == "repository_renamed":
            # The new name, checked as `celesto bazel setup --repo` checks one.
            from celesto.cli.bazel import valid_repository

            renamed = detail.get("repository") if isinstance(detail, dict) else None
            if isinstance(renamed, str) and valid_repository(renamed) == renamed:
                again = command(renamed, sha, pull_request, target)
                return CIError(
                    code, f"{repository} is now {renamed} on GitHub. Run '{again}'.", command=again
                )
            return CIError(
                code,
                f"{repository} has a new name on GitHub. "
                "Run 'celesto ci status' again with --repo set to its new name.",
            )
        if status_code == 404 and code == "commit_not_found" and sha is None:
            # The commit the pull request resolved to and the branch whose rules apply, when the
            # backend names them for this request (repository, pull request and target): checked,
            # and the branch asked for kept.
            named = detail if isinstance(detail, dict) else {}
            resolved, rules, asked = named.get("sha"), named.get("branch"), named.get("repository")
            # The request the backend answered, the branch asked for (or none) included.
            echoed = named.get("requested")
            request = {
                "sha": None,
                "pull_request": pull_request,
                "target": target,
                "branch": branch,
            }
            if (
                isinstance(echoed, dict)
                and echoed == request
                and type(echoed["pull_request"]) is int
                and isinstance(asked, str)
                and asked.lower() == repository.lower()
                and type(named.get("pull_request")) is int
                and named["pull_request"] == pull_request
                and named.get("target") == target
                and isinstance(resolved, str)
                and _FULL_SHA.fullmatch(resolved) is not None
                and isinstance(rules, str)
                and _valid_branch(rules)
                and branch in (None, rules)
            ):
                exact = _status_command(repository, resolved, None, None, rules, terminal=terminal)
                return CIError(
                    code,
                    f"Commit {resolved}, which pull request #{pull_request} resolves to, was not "
                    f"found in {repository} on GitHub. Check it again by its SHA once GitHub lists "
                    f"it with '{exact}'.",
                    command=exact,
                )
            exact = _exact_command(repository, branch, terminal=terminal)
            return CIError(
                code,
                f"The commit pull request #{pull_request} resolves to was not found in "
                f"{repository} on GitHub. Give the exact commit with '{exact}'.",
                command=exact,
            )
        if status_code == 404 and code == "commit_not_found":
            return CIError(
                code,
                f"Commit {sha} was not found in {repository} on GitHub. "
                "Push it, or run 'git rev-parse HEAD' to get the SHA of your checked-out commit.",
            )
        if status_code == 404 and code == "pull_request_not_found":
            exact = _exact_command(repository, branch, terminal=terminal)
            return CIError(
                code,
                f"Pull request #{pull_request} was not found in {repository}. "
                f"Check its number, or check the exact commit with '{exact}'.",
                command=exact,
            )
        if status_code == 409 and code == "pull_request_not_merged":
            head = command(repository, None, pull_request, "head")
            return CIError(
                code,
                f"Pull request #{pull_request} in {repository} is not merged, "
                f"so it has no merge commit. Run '{head}' for its head commit.",
                command=head,
            )
        again = command(repository, sha, pull_request, target)
        if status_code == 429 and code == "rate_limited":
            return CIError(
                code,
                "Too many CI status checks for your organization in the last minute. "
                f"In a minute, run '{again}' again.",
                command=again,
            )
        if status_code == 503 and code in {
            "github_rate_limited",
            "github_quota_reserved",
            "github_requests_uncounted",
        }:
            wait = detail.get("retry_after") if isinstance(detail, dict) else None
            when = (
                f"in {wait} seconds"
                if type(wait) is int and 0 < wait <= 86400
                else "in a few minutes"
            )
            why = {
                "github_rate_limited": "GitHub's rate limit for Celesto CI is used up.",
                "github_quota_reserved": "Celesto keeps half of this hour's GitHub requests for "
                "Celesto CI for your CI runners, and too few others remain to answer.",
                "github_requests_uncounted": "Celesto couldn't count its GitHub requests just "
                "now, so it stopped before using requests kept for your CI runners.",
            }[code]
            return CIError(code, f"{why} Run '{again}' again {when}.", command=again)
        if status_code == 502 and detail == GITHUB_UNAVAILABLE:
            return CIError(
                "github_unavailable",
                f"GitHub is unavailable right now. In a minute, run '{again}' again.",
                command=again,
            )
        if status_code == 504 and code == "github_timeout":
            return CIError(
                code,
                "GitHub took too long to list this commit's checks. "
                f"In a minute, run '{again}' again.",
                command=again,
            )
        if status_code == 404 and detail == "Not Found":
            # A backend without this route answers FastAPI's plain 404.
            return CIError(
                "ci_status_unavailable",
                "This Celesto server can't check CI for a commit yet. "
                "Check the commit on GitHub, or retry after Celesto updates.",
            )
        if status_code == 422 and isinstance(code, str) and code.startswith("invalid_"):
            return CIError(
                code, "Celesto refused these arguments. Run 'celesto ci status --help' for usage."
            )
        return None

    return interpret


@_handler("ci.status")
def run_status(
    *,
    repository: str,
    sha: str | None,
    pull_request: int | None,
    target: str | None,
    branch: str | None,
    json_output: bool,
) -> int:
    """Handle ``celesto ci status``: the verdict for one exact commit."""
    command = "ci.status"
    # A closed reader (`| head`) must never turn a non-passing answer or an error into success.
    # Set by _status once the answer is validated, before anything is written.
    outcome = {"exit_code": 1}
    try:
        _status(
            command,
            outcome,
            repository=repository,
            sha=sha,
            pull_request=pull_request,
            target=target,
            branch=branch,
            json_output=json_output,
        )
        sys.stdout.flush()
    except BrokenPipeError:
        from celesto.cli.main import _suppress_broken_pipe

        _suppress_broken_pipe()
    return outcome["exit_code"]


def _status(
    command: str,
    outcome: dict[str, int],
    *,
    repository: str,
    sha: str | None,
    pull_request: int | None,
    target: str | None,
    branch: str | None,
    json_output: bool,
) -> None:
    from _celesto_cloud_api.api.git_hub_actions_on_celesto import (
        commit_status_v1_integrations_github_actions_commit_status_get as endpoint,
    )
    from _celesto_cloud_api.types import UNSET

    terminal = not json_output
    code, data = _run(
        command,
        json_output,
        lambda connection: connection.get(
            endpoint,
            interpret=_status_errors(
                repository, sha, pull_request, target, branch, terminal=terminal
            ),
            subject="CI status",
            retry=_status_command(repository, sha, pull_request, target, branch, terminal=terminal),
            repository=repository,
            sha=sha or UNSET,
            pull_request=pull_request if pull_request is not None else UNSET,
            target=target or UNSET,
            branch=branch or UNSET,
        ),
    )
    if data is None:
        outcome["exit_code"] = code
        return
    verdict = data.get("verdict")
    # Only an answer about exactly the requested repository and commit may pass.
    if (
        not _unicode(data)
        or not isinstance(verdict, str)
        or verdict not in VERDICT_STYLES
        or not _answers_request(data, repository, sha, pull_request, target, branch)
    ):
        outcome["exit_code"] = _fail(command, _invalid_response(), json_output=json_output)
        return
    passed = verdict == "passed"
    exit_code = outcome["exit_code"] = 0 if passed else 1
    recovery = again = None
    summary = str(data.get("summary") or "")
    permission = data["permission"] if isinstance(data.get("permission"), dict) else {}
    if verdict == "permission_denied" and permission.get("needed") == "pull_requests:read":
        # Without Pull requests: read, the pull request can't be resolved; the commit can.
        again = _exact_command(repository, branch, terminal=terminal)
        recovery = f"Run '{again}' with the full SHA of the commit to check" + (
            "." if branch else " and the pull request's base branch."
        )
        # The backend writes the same command for a shell, under the repository's name as GitHub
        # gives it; a terminal shows it as the CLI does, never with a control character in
        # --branch dropped.
        for name in {data["repository"], repository}:
            summary = summary.replace(_exact_command(name, branch, terminal=False), again)
    requested = {"sha": sha, "pull_request": pull_request, "target": target, "branch": branch}
    if verdict == "pending":
        again = _retry_command(repository, data, requested, terminal=terminal)
        recovery = f"Run '{again}' again when the checks finish."
    if verdict == "indeterminate":
        # The summary says what is missing; GitHub may list it in a minute.
        again = _retry_command(repository, data, requested, terminal=terminal)
        recovery = f"Run '{again}' again in a minute."
    if json_output:
        error = None
        if not passed:
            error = {"code": f"ci_{verdict}", "message": str(data.get("summary") or "")}
            if recovery:
                error["recovery"] = recovery
        emit_json(command, exit_code, data=data, error=error)
        return
    _print_status(data, summary)
    if recovery and again:
        # On a line of its own, like an error's command: a quoted --branch would nest quotes.
        print(recovery.replace(f"'{again}'", "the command below"))
        print(again)


def _result_cells(result: dict[str, Any], outcome: str) -> list[str]:
    """RESULT, FROM and LINK for one check run or commit status."""
    text = outcome
    if result.get("conclusion") in {"skipped", "neutral"} and outcome == "passed":
        text += f" ({result['conclusion']})"
    if isinstance(result.get("attempts"), int) and result["attempts"] > 1:
        text += f", run {result['attempts']} times"
    return [
        text,
        _plain(result.get("app") or result.get("kind") or "-"),
        _plain(result.get("url") or "-"),
    ]


def _print_status(data: dict[str, Any], summary: str) -> None:
    console = console_stdout()
    verdict = data["verdict"]
    pull = data.get("pull_request") or {}
    # A pull request Celesto couldn't read is still the one asked about (the answer echoes it).
    number = pull.get("number") or (data.get("requested") or {}).get("pull_request") or "?"
    source = SOURCES.get(str(data.get("source")), "{number}").format(number=number)
    rows: list[tuple[str, Any]] = [
        ("Repository", data.get("repository")),
        ("Commit", f"{data.get('sha') or 'not resolved'} ({source})"),
    ]
    if pull.get("head_moved_to"):
        # Shown whatever the warnings say: this answer is not about the pull request's head now.
        rows.append(
            (
                "Head now",
                f"{pull['head_moved_to']} "
                f"(pull request #{number} moved while Celesto read its checks)",
            )
        )
    rules = data.get("rules") or {}
    if rules:
        where = BRANCH_SOURCES.get(str(rules.get("branch_source")), "")
        found = []
        if rules.get("rulesets"):
            found.append("rulesets " + ", ".join(str(r) for r in rules["rulesets"]))
        if rules.get("branch_protection"):
            found.append("branch protection")
        rows.append(
            (
                "Rules",
                f"{rules.get('branch')} ({where}): "
                + (
                    "unavailable (permission denied)"
                    if rules.get("status") == "permission_denied"
                    else "; ".join([*found, "not read whole"])
                    if rules.get("status") == "incomplete"
                    else "; ".join(found) or "no required checks"
                ),
            )
        )
    if console.is_terminal:
        console.print(Text.assemble(("CI: ", "bold"), (verdict, VERDICT_STYLES[verdict])))
    else:
        print(f"CI: {verdict}")
    print(_plain(summary))
    print()
    for label, value in rows:
        print(f"{label + ':':<12} {_plain(value)}")
    required = data.get("required") or []
    if required:
        print()
        table = [["REQUIRED CHECK", "RESULT", "FROM", "LINK"]]
        for entry in required:
            outcome = _plain(entry.get("outcome"))
            results = [result for result in entry.get("results") or [] if isinstance(result, dict)]
            # One row when a single result decides the outcome; otherwise each result
            # gets its own row, outcome and link under the check's overall outcome.
            if len(results) == 1 and _plain(results[0].get("outcome") or outcome) == outcome:
                table.append([_plain(entry.get("name")), *_result_cells(results[0], outcome)])
                continue
            table.append(
                [
                    _plain(entry.get("name")),
                    outcome,
                    "-" if not results else "",
                    "-" if not results else "",
                ]
            )
            for result in results:
                table.append(["", *_result_cells(result, _plain(result.get("outcome") or outcome))])
        widths = [max(len(row[i]) for row in table) for i in range(3)]
        for row in table:
            print(
                "  ".join(
                    [
                        *(cell.ljust(width) for cell, width in zip(row[:3], widths, strict=True)),
                        row[3],
                    ]
                ).rstrip()
            )
        for entry in required:
            # The check's note, then each other note its results carry once: a matrix's earlier
            # failure, say, is in its results' note only.
            notes = [entry.get("note")]
            notes += [
                result.get("note")
                for result in entry.get("results") or []
                if isinstance(result, dict)
            ]
            for note in dict.fromkeys(_plain(note) for note in notes if note):
                print(f"Note on {_plain(entry.get('name'))}: {note}")
    for warning in data.get("warnings") or []:
        print(f"Warning: {_plain(warning)}")
    links = data.get("links") or {}
    if links.get("checks"):
        print(f"{'Checks:':<12} {_plain(links['checks'])}")
    if pull.get("url"):
        print(f"{'PR:':<12} {_plain(pull['url'])}")
    print(_plain(data.get("note") or "CI status does not show that a commit was deployed."))
