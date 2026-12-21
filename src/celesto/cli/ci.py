"""Handlers for ``celesto ci``: Celesto CI jobs, logs and machine sizes."""

from __future__ import annotations

import json
import os
import re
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
        interpret: Callable[[int, bytes], CIError | None] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """GET one CI route.

        ``missing`` replaces the job-not-found error for a 404; ``list_field``
        names a field the answer must carry as a list; ``interpret`` turns a
        route's own error answers into messages before the shared ones.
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
        interpreted = (
            interpret(response.status_code, response.content)
            if interpret is not None and not 200 <= response.status_code < 300
            else None
        )
        if interpreted is not None:
            raise interpreted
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


def _status_command(
    repository: str,
    sha: str | None,
    pull_request: int | None,
    target: str | None,
    branch: str | None = None,
) -> str:
    parts = ["celesto", "ci", "status", "--repo", shlex.quote(repository)]
    if sha:
        parts += ["--sha", sha]
    else:
        parts += ["--pr", str(pull_request), "--target", str(target)]
    if branch:
        parts += ["--branch", shlex.quote(_plain(branch))]
    return " ".join(parts)


def _retry_command(repository: str, data: dict[str, Any], requested: dict[str, Any]) -> str:
    """The command that asks again about the same commit under the same rules."""
    resolved = data.get("sha")
    rules: dict[str, Any] = data["rules"] if isinstance(data.get("rules"), dict) else {}
    branch = requested["branch"]
    if branch is None and isinstance(rules.get("branch"), str):
        # The branch whose rules were read (the default or the pull request's base):
        # without it, a moved default branch or pull request base would change the rules.
        branch = rules["branch"]
    if isinstance(resolved, str) and _FULL_SHA.fullmatch(resolved):
        return _status_command(repository, resolved, None, None, branch)
    return _status_command(
        repository, requested["sha"], requested["pull_request"], requested["target"], branch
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
    check passed, in every result given for it: it can't pass with no
    required checks or with one that did not pass.
    """
    if (
        not isinstance(data.get("repository"), str)
        or data["repository"].lower() != repository.lower()
    ):
        return False
    asked = {"sha": sha, "pull_request": pull_request, "target": target, "branch": branch}
    requested = data.get("requested")
    # Compared by type too: JSON true is not pull request 1.
    if not isinstance(requested, dict) or requested.keys() != asked.keys():
        return False
    if not all(_same(requested[key], value) for key, value in asked.items()):
        return False
    rules = data.get("rules")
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
            or not rules["branch"].strip()
            or rules.get("branch_source") != branch_source
            or not isinstance(required, list)
            or not required
            or not all(_required_passed(entry) for entry in required)
        ):
            return False
    # Rules are read only for a resolved commit; they must be the --branch rules asked for.
    rules_asked = branch is None or (isinstance(rules, dict) and rules.get("branch") == branch)
    resolved = data.get("sha")
    if sha is not None:
        return data.get("source") == "sha" and resolved == sha and rules_asked
    source = "pull_request_head" if target == "head" else "pull_request_merge_commit"
    if data.get("source") != source:
        return False
    pull = data.get("pull_request")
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
    return (
        rules_asked
        and isinstance(resolved, str)
        and _FULL_SHA.fullmatch(resolved) is not None
        and resolved == pull.get("head_sha" if target == "head" else "merge_commit_sha")
    )


def _same(value: Any, expected: Any) -> bool:
    """Equal and of the same type: JSON true must not stand for 1."""
    return type(value) is type(expected) and value == expected


# GitHub counts these check run conclusions as passing a required check.
_PASSING_CONCLUSIONS = frozenset({"success", "neutral", "skipped"})


def _required_passed(entry: Any) -> bool:
    """A named required check that passed, by its outcome and the evidence of each of its results.

    A check required from one app passes only on that app's check runs:
    GitHub doesn't say which app posted a commit status.
    """
    if not isinstance(entry, dict) or entry.get("outcome") != "passed":
        return False
    name, app_id, results = entry.get("name"), entry.get("app_id"), entry.get("results")
    if not isinstance(name, str) or not name.strip():
        return False
    if app_id is not None and (type(app_id) is not int or app_id < 1):
        return False
    if not isinstance(results, list) or not results or not all(map(_result_passed, results)):
        return False
    return app_id is None or all(result.get("kind") == "check_run" for result in results)


def _result_passed(result: Any) -> bool:
    """A passing result whose own evidence says so: a finished check run that GitHub counts as
    passing, or a commit status in state success."""
    if not isinstance(result, dict) or result.get("outcome") != "passed":
        return False
    if result.get("kind") == "check_run":
        return (
            result.get("status") == "completed" and result.get("conclusion") in _PASSING_CONCLUSIONS
        )
    return result.get("kind") == "status" and result.get("status") == "success"


def _status_errors(
    repository: str,
    sha: str | None,
    pull_request: int | None,
    target: str | None,
    branch: str | None,
) -> Callable[[int, bytes], CIError | None]:
    """The commit-status route's own error codes, each with this CLI's recovery."""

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
        if status_code == 404 and code == "commit_not_found" and sha is None:
            return CIError(
                code,
                f"The commit pull request #{pull_request} resolves to was not found in "
                f"{repository} on GitHub. Give the exact commit with "
                f"'{_status_command(repository, '<sha>', None, None, branch)}'.",
            )
        if status_code == 404 and code == "commit_not_found":
            return CIError(
                code,
                f"Commit {sha} was not found in {repository} on GitHub. "
                "Push it, or run 'git rev-parse HEAD' to get the SHA of your checked-out commit.",
            )
        if status_code == 404 and code == "pull_request_not_found":
            return CIError(code, f"Pull request #{pull_request} was not found in {repository}.")
        if status_code == 409 and code == "pull_request_not_merged":
            return CIError(
                code,
                f"Pull request #{pull_request} in {repository} is not merged, "
                "so it has no merge commit. "
                f"Run '{_status_command(repository, None, pull_request, 'head', branch)}' "
                "for its head commit.",
            )
        again = _status_command(repository, sha, pull_request, target, branch)
        if status_code == 429 and code == "rate_limited":
            return CIError(
                code,
                "Too many CI status checks for your organization in the last minute. "
                f"In a minute, run '{again}' again.",
            )
        if status_code == 503 and code == "github_rate_limited":
            wait = detail.get("retry_after") if isinstance(detail, dict) else None
            when = (
                f"in {wait} seconds"
                if type(wait) is int and 0 < wait <= 86400
                else "in a few minutes"
            )
            return CIError(
                code,
                f"GitHub's rate limit for Celesto CI is used up. Run '{again}' again {when}.",
            )
        if status_code == 504 and code == "github_timeout":
            return CIError(
                code,
                "GitHub took too long to list this commit's checks. "
                f"In a minute, run '{again}' again.",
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

    code, data = _run(
        command,
        json_output,
        lambda connection: connection.get(
            endpoint,
            interpret=_status_errors(repository, sha, pull_request, target, branch),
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
        not isinstance(verdict, str)
        or verdict not in VERDICT_STYLES
        or not _answers_request(data, repository, sha, pull_request, target, branch)
    ):
        outcome["exit_code"] = _fail(command, _invalid_response(), json_output=json_output)
        return
    passed = verdict == "passed"
    exit_code = outcome["exit_code"] = 0 if passed else 1
    recovery = None
    permission = data["permission"] if isinstance(data.get("permission"), dict) else {}
    if verdict == "permission_denied" and permission.get("needed") == "pull_requests:read":
        # Without Pull requests: read, the pull request can't be resolved; the commit can.
        recovery = (
            f"Run '{_status_command(repository, '<sha>', None, None, branch)}' "
            "with the full SHA of the commit to check."
        )
    requested = {"sha": sha, "pull_request": pull_request, "target": target, "branch": branch}
    if verdict == "pending":
        recovery = (
            f"Run '{_retry_command(repository, data, requested)}' again when the checks finish."
        )
    if verdict == "indeterminate":
        # The summary says what is missing; GitHub may list it in a minute.
        recovery = f"Run '{_retry_command(repository, data, requested)}' again in a minute."
    if json_output:
        error = None
        if not passed:
            error = {"code": f"ci_{verdict}", "message": str(data.get("summary") or "")}
            if recovery:
                error["recovery"] = recovery
        emit_json(command, exit_code, data=data, error=error)
        return
    _print_status(data)
    if recovery:
        print(recovery)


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


def _print_status(data: dict[str, Any]) -> None:
    console = console_stdout()
    verdict = data["verdict"]
    pull = data.get("pull_request") or {}
    source = SOURCES.get(str(data.get("source")), "{number}").format(number=pull.get("number", "?"))
    rows: list[tuple[str, Any]] = [
        ("Repository", data.get("repository")),
        ("Commit", f"{data.get('sha') or 'not resolved'} ({source})"),
    ]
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
                    else "; ".join(found) or "no required checks"
                ),
            )
        )
    if console.is_terminal:
        console.print(Text.assemble(("CI: ", "bold"), (verdict, VERDICT_STYLES[verdict])))
    else:
        print(f"CI: {verdict}")
    print(_plain(data.get("summary")))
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
            if entry.get("note"):
                print(f"Note on {_plain(entry.get('name'))}: {_plain(entry['note'])}")
    for warning in data.get("warnings") or []:
        print(f"Warning: {_plain(warning)}")
    links = data.get("links") or {}
    if links.get("checks"):
        print(f"{'Checks:':<12} {_plain(links['checks'])}")
    if pull.get("url"):
        print(f"{'PR:':<12} {_plain(pull['url'])}")
    print(_plain(data.get("note") or "CI status does not show that a commit was deployed."))
