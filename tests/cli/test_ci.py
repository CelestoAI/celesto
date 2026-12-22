"""`celesto ci` reads Celesto CI from the terminal, through the real client and HTTP.

Each test logs in with stored credentials that point at a local stub of the
backend's CI routes, then runs the command as a user would. The stub records
every request, so the tests also check what the CLI asks the backend for.

Ways it can go wrong, each covered below:
- A command calls the wrong route, drops the API key, or sends wrong filters.
- Human output hides a field or `--json` breaks the standard envelope.
- An error from the backend becomes a traceback or a message without a recovery command.
- Terminal output overflows, hides a job ID/status, or interprets names as markup.
- Styling wraps or alters raw log lines, or contaminates JSON with terminal codes.
"""

from __future__ import annotations

import copy
import io
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from click.testing import CliRunner
from rich.cells import cell_len
from rich.text import Text

from celesto.cli import _credentials, ci
from celesto.cli.commands.app import build_cli
from celesto.cli.main import main

RUNNERS = {
    "runners": [
        {
            "label": "celesto-micro",
            "size": "micro",
            "vcpus": 1,
            # Legacy allocations deliberately differ from the explicit decimal sizes.
            "ram_gb": 2,
            "ram_mb": 1792,
            "disk_size_gb": 20,
            "disk_size_mb": 18432,
        },
        {
            "label": "celesto-large",
            "size": "large",
            "vcpus": 4,
            "ram_gb": 16,
            "ram_mb": 15259,
            "disk_size_gb": 60,
            "disk_size_mb": 57221,
        },
        {"label": "celesto-xl", "size": "xl", "vcpus": 8, "ram_mb": 32768, "disk_size_mb": 102400},
    ]
}


class Backend:
    """A stub of the backend's CI routes: canned answers, recorded requests.

    A route's answer is fixed, or a function of the request's query.
    """

    def __init__(self) -> None:
        self.routes: dict[str, Any] = {}
        self.requests: list[dict[str, Any]] = []
        self.silent: set[str] = set()  # paths that accept a request and never answer
        self.closing = threading.Event()
        self.url = ""

    def serve(self, path: str, body: Any, status: int = 200) -> None:
        self.routes[path] = (status, body)

    def answer(self, path: str, by_query: Callable[[dict[str, str]], tuple[int, Any]]) -> None:
        self.routes[path] = by_query


@pytest.fixture
def backend(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Backend]:
    stub = Backend()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - http.server's handler name
            parts = urlsplit(self.path)
            stub.requests.append(
                {
                    "path": parts.path,
                    "query": {key: values[-1] for key, values in parse_qs(parts.query).items()},
                    "authorization": self.headers.get("Authorization"),
                }
            )
            if parts.path in stub.silent:
                stub.closing.wait(10)  # bounded, so a client without a limit fails, not hangs
                return
            route = stub.routes.get(parts.path, (404, {"detail": "Not Found"}))
            status, body = route(stub.requests[-1]["query"]) if callable(route) else route
            payload = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - http.server's name
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    stub.url = f"http://127.0.0.1:{server.server_address[1]}"
    monkeypatch.delenv("CELESTO_API_KEY", raising=False)
    monkeypatch.setattr(_credentials, "CREDENTIALS_PATH", tmp_path / "credentials")
    _credentials.write_credentials(
        api_key="cel_test_key", email="ci@example.invalid", base_url=stub.url
    )
    try:
        yield stub
    finally:
        stub.closing.set()
        server.shutdown()
        server.server_close()


@dataclass
class Ran:
    exit_code: int
    output: str


Runner = Callable[..., Ran]


@pytest.fixture
def run(capsys: pytest.CaptureFixture[str]) -> Runner:
    """Run `celesto ci ...` through the CLI entry point, as the installed command does."""

    def invoke(*args: str) -> Ran:
        capsys.readouterr()
        code = main(["ci", *args])
        return Ran(code, capsys.readouterr().out)

    return invoke


def test_runners_list_prints_each_size(backend: Backend, run: Runner) -> None:
    backend.serve("/v1/integrations/github/actions/runners", RUNNERS)
    result = run("runners", "list")
    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    assert lines[0].split() == ["LABEL", "VCPU", "RAM", "DISK"]
    assert lines[1].split() == ["celesto-micro", "1", "2", "GB", "20", "GB"]
    assert lines[2].split() == ["celesto-large", "4", "16", "GB", "60", "GB"]
    assert lines[3].split() == ["celesto-xl", "8", "34.36", "GB", "107.37", "GB"]
    assert backend.requests == [
        {
            "path": "/v1/integrations/github/actions/runners",
            "query": {},
            "authorization": "Bearer cel_test_key",
        }
    ]


def test_runners_list_json_uses_the_standard_envelope(backend: Backend, run: Runner) -> None:
    backend.serve("/v1/integrations/github/actions/runners", RUNNERS)
    result = run("runners", "list", "--json")
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {
        "ok": True,
        "command": "ci.runners.list",
        "exit_code": 0,
        "data": RUNNERS,
        "error": None,
    }


JOBS_PAGE = "/v1/integrations/github/actions/jobs/page"


def _job(job_id: int, status: str, **extra: Any) -> dict[str, Any]:
    return {
        "job_id": job_id,
        "status": status,
        "repository": "acme/api",
        "workflow_name": "tests",
        "job_name": "pytest",
        "head_branch": "main",
        "created_at": "2026-11-03T10:00:00Z",
        **extra,
    }


def _page(items: list[dict[str, Any]], total: int) -> dict[str, Any]:
    return {"items": items, "total": total, "page": 0, "page_size": 20, "counts": {}}


@pytest.mark.parametrize("force_color", [False, True])
def test_jobs_list_sends_filters_and_prints_each_job(
    backend: Backend,
    run: Runner,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    force_color: bool,
) -> None:
    # Redirected lists must keep every field even when color is forced.
    assert not sys.stdout.isatty()
    if force_color:
        monkeypatch.setenv("FORCE_COLOR", "1")
        monkeypatch.setenv("TERM", "xterm-256color")
        monkeypatch.delenv("NO_COLOR")
    monkeypatch.setenv("COLUMNS", "60")
    backend.serve(
        JOBS_PAGE,
        _page(
            [
                _job(
                    812,
                    "failure",
                    workflow_name="integration-tests-across-all-supported-platforms",
                    job_name="pytest-with-production-configuration",
                    head_branch="fix/a-very-long-branch-name",
                ),
                _job(811, "failure"),
            ],
            total=2,
        ),
    )
    result = run(
        "jobs",
        "list",
        "--status",
        "failed",
        "--repo",
        "acme/api",
        "--workflow",
        "tests",
        "--search",
        "fix login",
        "--limit",
        "5",
    )
    (tmp_path / "jobs-piped.txt").write_text(result.output)
    assert result.exit_code == 0, result.output
    assert backend.requests[0]["query"] == {
        "tab": "failed",
        "q": "fix login",
        "repository": "acme/api",
        "workflow": "tests",
        "page": "0",
        "page_size": "5",
    }
    lines = Text.from_ansi(result.output).plain.splitlines()
    assert lines[0].split() == [
        "ID",
        "STATUS",
        "REPOSITORY",
        "WORKFLOW",
        "JOB",
        "BRANCH",
        "CREATED",
    ]
    assert lines[1].split() == [
        "812",
        "failure",
        "acme/api",
        "integration-tests-across-all-supported-platforms",
        "pytest-with-production-configuration",
        "fix/a-very-long-branch-name",
        "2026-11-03T10:00:00Z",
    ]
    assert len(lines) == 3


def test_jobs_list_maps_every_status_name(backend: Backend, run: Runner) -> None:
    backend.serve(JOBS_PAGE, _page([], total=0))
    for name, tab in (
        ("in-progress", "in_progress"),
        ("needs-action", "needs_action"),
        ("completed", "completed"),
        ("passed", "passed"),
    ):
        assert run("jobs", "list", "--status", name).exit_code == 0
        assert backend.requests[-1]["query"]["tab"] == tab
    assert run("jobs", "list").exit_code == 0
    assert backend.requests[-1]["query"]["tab"] == "all"


@pytest.mark.parametrize(
    ("width", "no_color"), [(60, False), (80, False), (120, False), (80, True)]
)
def test_terminal_jobs_are_scannable_and_point_to_details_and_logs(
    backend: Backend,
    run: Runner,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    width: int,
    no_color: bool,
) -> None:
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setenv("FORCE_COLOR", "1")
    monkeypatch.setenv("TERM", "xterm-256color")
    if not no_color:
        monkeypatch.delenv("NO_COLOR")
    monkeypatch.setenv("COLUMNS", str(width))
    backend.serve(
        JOBS_PAGE,
        _page(
            [
                _job(
                    12345678901,
                    "setup_failed",
                    repository="acme/a-repository-with-a-long-name",
                    workflow_name="Integration tests across all supported platforms",
                    job_name="pytest [linux] with the production configuration",
                    head_branch="fix/a-long-branch-name",
                ),
                _job(812, "success", job_name="[linux]"),
            ],
            total=2,
        ),
    )
    result = run("jobs", "list")
    (tmp_path / f"jobs-{width}.ansi").write_text(result.output)
    plain = Text.from_ansi(result.output).plain
    assert result.exit_code == 0, plain
    assert all(cell_len(line) <= width for line in plain.splitlines()), plain
    assert "12345678901" in plain.splitlines()[1] and "setup_failed" in plain.splitlines()[1]
    assert "[linux]" in plain
    assert "celesto ci jobs show 12345678901" in plain
    assert "celesto ci logs 12345678901" in plain
    assert "ID" in plain.splitlines()[0]
    if not no_color:
        assert "\x1b[" in result.output


def test_jobs_list_says_when_more_jobs_exist(backend: Backend, run: Runner) -> None:
    backend.serve(JOBS_PAGE, _page([_job(812, "success")], total=40))
    result = run("jobs", "list", "--limit", "1")
    assert result.exit_code == 0, result.output
    assert (
        "Showing 1 of 40 jobs. Run 'celesto ci jobs list --limit 100' to see more." in result.output
    )


def test_jobs_list_with_no_jobs_says_so(backend: Backend, run: Runner) -> None:
    backend.serve(JOBS_PAGE, _page([], total=0))
    result = run("jobs", "list", "--status", "failed")
    assert result.exit_code == 0, result.output
    assert result.output.strip() == "No CI jobs match."


@pytest.mark.parametrize("limit", ["0", "101"])
def test_jobs_list_rejects_a_limit_outside_1_to_100(backend: Backend, limit: str) -> None:
    result = CliRunner().invoke(build_cli(), ["ci", "jobs", "list", "--limit", limit])
    assert result.exit_code == 2
    assert "--limit" in result.output and "1<=x<=100" in result.output
    assert backend.requests == []


def test_jobs_list_has_no_more_jobs_line_when_all_are_shown(backend: Backend, run: Runner) -> None:
    backend.serve(JOBS_PAGE, _page([_job(812, "success")], total=1))
    result = run("jobs", "list")
    assert "Showing" not in result.output


@pytest.mark.parametrize("terminal", [False, True])
def test_jobs_list_json_returns_jobs_and_total(
    backend: Backend, run: Runner, monkeypatch: pytest.MonkeyPatch, terminal: bool
) -> None:
    if terminal:
        monkeypatch.setenv("FORCE_COLOR", "1")
        monkeypatch.setenv("TERM", "xterm-256color")
        monkeypatch.delenv("NO_COLOR")
    job = _job(812, "failure")
    backend.serve(JOBS_PAGE, _page([job], total=1))
    result = run("jobs", "list", "--json")
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["command"] == "ci.jobs.list"
    assert payload["data"] == {"jobs": [job], "total": 1}
    assert "\x1b" not in result.output


DETAIL = _job(
    812,
    "failure",
    status_message="The job failed.",
    head_sha="abc1234",
    size_id="standard",
    execution_started_at="2026-11-03T10:00:05Z",
    execution_completed_at="2026-11-03T10:02:05Z",
    github_job_url="https://github.com/acme/api/actions/runs/9/job/812",
)


@pytest.mark.parametrize("terminal", [False, True])
def test_jobs_show_prints_the_job(
    backend: Backend,
    run: Runner,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    terminal: bool,
) -> None:
    if terminal:
        monkeypatch.setenv("FORCE_COLOR", "1")
        monkeypatch.setenv("TERM", "xterm-256color")
        monkeypatch.delenv("NO_COLOR")
    backend.serve(
        "/v1/integrations/github/actions/jobs/812", {**DETAIL, "job_name": "pytest [linux]"}
    )
    result = run("jobs", "show", "812")
    (tmp_path / "job-show.ansi").write_text(result.output)
    assert result.exit_code == 0, result.output
    expected = [
        "Job:         812",
        "Status:      failure (The job failed.)",
        "Repository:  acme/api",
        "Workflow:    tests",
        "Job name:    pytest [linux]",
        "Branch:      main",
        "Commit:      abc1234",
        "Machine:     standard",
        "Created:     2026-11-03T10:00:00Z",
        "Started:     2026-11-03T10:00:05Z",
        "Finished:    2026-11-03T10:02:05Z",
        "GitHub:      https://github.com/acme/api/actions/runs/9/job/812",
    ]
    if terminal:
        expected.append("Logs: celesto ci logs 812")
    assert Text.from_ansi(result.output).plain.splitlines() == expected
    assert backend.requests[0]["path"] == "/v1/integrations/github/actions/jobs/812"


def test_jobs_show_json_returns_the_backend_fields(backend: Backend, run: Runner) -> None:
    backend.serve("/v1/integrations/github/actions/jobs/812", DETAIL)
    result = run("jobs", "show", "812", "--json")
    assert json.loads(result.output)["data"] == DETAIL


def test_jobs_show_unknown_job_names_the_recovery_command(backend: Backend, run: Runner) -> None:
    result = run("jobs", "show", "999", "--json")
    assert result.exit_code == 1
    assert json.loads(result.output)["error"] == {
        "code": "ci_job_not_found",
        "message": "CI job 999 was not found. Run 'celesto ci jobs list' to see your jobs.",
    }


JOB_812 = "/v1/integrations/github/actions/jobs/812"
STEPS = {
    "steps": [
        {"number": 1, "name": "Set up job", "status": "completed", "conclusion": "success"},
        {"number": 4, "name": "Run tests", "status": "completed", "conclusion": "failure"},
    ]
}


def _lines(*texts: str) -> list[dict[str, str]]:
    return [{"at": "2026-11-03T10:00:00Z", "text": text} for text in texts]


@pytest.fixture
def finished_job(backend: Backend) -> Backend:
    # `status` is Celesto's word and can lag; only GitHub's `native_status` says it finished.
    backend.serve(JOB_812, _job(812, "running", native_status="completed"))
    backend.serve(f"{JOB_812}/steps", STEPS)
    backend.serve(f"{JOB_812}/steps/1/log", {"lines": _lines("Runner ready"), "truncated": False})
    backend.serve(
        f"{JOB_812}/steps/4/log",
        {"lines": _lines("collected 3 items", "FAILED test_login"), "truncated": True},
    )
    return backend


@pytest.mark.parametrize("terminal", [False, True])
def test_logs_prints_every_step_in_order(
    finished_job: Backend,
    run: Runner,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    terminal: bool,
) -> None:
    if terminal:
        monkeypatch.setenv("FORCE_COLOR", "1")
        monkeypatch.setenv("TERM", "xterm-256color")
        monkeypatch.delenv("NO_COLOR")
        monkeypatch.setenv("COLUMNS", "60")
    raw_line = "[red] literal log [/red] https://example.com/" + "x" * 160
    finished_job.serve(
        f"{JOB_812}/steps/1/log", {"lines": _lines("Runner ready", raw_line), "truncated": False}
    )
    result = run("logs", "812")
    (tmp_path / "logs.ansi").write_text(result.output)
    assert result.exit_code == 0, result.output
    assert raw_line + "\n" in result.output
    assert Text.from_ansi(result.output).plain.splitlines() == [
        "── Step 1: Set up job (success) ──",
        "Runner ready",
        raw_line,
        "── Step 4: Run tests (failure) ──",
        "Only the last 5,000 lines of this step are shown.",
        "collected 3 items",
        "FAILED test_login",
    ]


def test_logs_step_prints_one_step(finished_job: Backend, run: Runner) -> None:
    result = run("logs", "812", "--step", "4")
    assert result.exit_code == 0, result.output
    assert result.output.splitlines()[0] == "── Step 4: Run tests (failure) ──"
    assert "Runner ready" not in result.output
    assert "FAILED test_login" in result.output
    paths = [request["path"] for request in finished_job.requests]
    assert f"{JOB_812}/steps/4/log" in paths
    assert f"{JOB_812}/steps/1/log" not in paths


def test_logs_unknown_step_names_the_recovery_command(finished_job: Backend, run: Runner) -> None:
    result = run("logs", "812", "--step", "9", "--json")
    assert result.exit_code == 1
    assert json.loads(result.output)["error"] == {
        "code": "ci_step_not_found",
        "message": "Job 812 has no step 9. Run 'celesto ci logs 812' to see all steps.",
    }


def test_logs_json_returns_each_step_with_its_lines(finished_job: Backend, run: Runner) -> None:
    result = run("logs", "812", "--json")
    payload = json.loads(result.output)
    assert payload["command"] == "ci.logs"
    assert payload["data"]["job_id"] == 812
    assert payload["data"]["warnings"] == []
    assert [
        (step["number"], step["name"], step["conclusion"], step["truncated"])
        for step in payload["data"]["steps"]
    ] == [(1, "Set up job", "success", False), (4, "Run tests", "failure", True)]
    assert payload["data"]["steps"][1]["lines"] == _lines("collected 3 items", "FAILED test_login")


def test_logs_unknown_job_names_the_recovery_command(backend: Backend, run: Runner) -> None:
    result = run("logs", "999", "--json")
    assert result.exit_code == 1
    assert json.loads(result.output)["error"]["message"] == (
        "CI job 999 was not found. Run 'celesto ci jobs list' to see your jobs."
    )


RUNNING_NOTE = (
    "Job 812 is still running, so its log may be incomplete. "
    "Run 'celesto ci logs 812' again when it finishes."
)


@pytest.fixture
def running_job(backend: Backend) -> Backend:
    # Celesto gave up on setup, but GitHub reports the job unfinished; the note follows GitHub.
    backend.serve(JOB_812, _job(812, "setup_failed", native_status="in_progress"))
    backend.serve(
        f"{JOB_812}/steps",
        {
            "steps": [
                {"number": 1, "name": "Set up job", "status": "in_progress", "conclusion": None}
            ]
        },
    )
    backend.serve(f"{JOB_812}/steps/1/log", {"lines": [], "truncated": False})
    return backend


def test_logs_of_a_running_job_add_a_note(
    running_job: Backend, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()
    code = main(["ci", "logs", "812"])
    out, err = capsys.readouterr()
    assert code == 0
    assert out.splitlines() == ["── Step 1: Set up job (in_progress) ──"]
    assert RUNNING_NOTE in " ".join(err.split())


def test_logs_of_a_running_job_warn_in_json(running_job: Backend, run: Runner) -> None:
    result = run("logs", "812", "--json")
    assert result.exit_code == 0
    assert json.loads(result.output)["data"]["warnings"] == [RUNNING_NOTE]


NAMED_KEY_REFUSAL = {
    "detail": {
        "error_code": "api_key_endpoint_not_allowed",
        "message": "This API key cannot access this endpoint; use the dashboard's default API key.",
    }
}
NAMED_KEY_MESSAGE = (
    "This API key can't read CI jobs. "
    "Run 'celesto auth login' with your dashboard's default API key."
)


@pytest.mark.parametrize(
    ("args", "route"),
    [
        (("jobs", "list"), JOBS_PAGE),
        (("jobs", "show", "812"), JOB_812),
        (("logs", "812"), JOB_812),
        (("runners", "list"), "/v1/integrations/github/actions/runners"),
    ],
)
def test_named_key_gets_the_recovery_message_in_json(
    backend: Backend, run: Runner, args: tuple[str, ...], route: str
) -> None:
    backend.serve(route, NAMED_KEY_REFUSAL, status=403)
    result = run(*args, "--json")
    assert result.exit_code == 1
    assert json.loads(result.output)["error"] == {
        "code": "api_key_endpoint_not_allowed",
        "message": NAMED_KEY_MESSAGE,
    }


def test_named_key_gets_the_recovery_message_for_people(
    backend: Backend, capsys: pytest.CaptureFixture[str]
) -> None:
    backend.serve("/v1/integrations/github/actions/runners", NAMED_KEY_REFUSAL, status=403)
    capsys.readouterr()
    code = main(["ci", "runners", "list"])
    assert code == 1
    assert NAMED_KEY_MESSAGE in " ".join(capsys.readouterr().err.replace("│", " ").split())


def _error(result: Ran) -> dict[str, Any]:
    assert result.exit_code == 1, result.output
    error: dict[str, Any] = json.loads(result.output)["error"]
    return error


def test_missing_login_says_to_log_in(backend: Backend, run: Runner) -> None:
    _credentials.CREDENTIALS_PATH.unlink()
    assert _error(run("runners", "list", "--json")) == {
        "code": "not_logged_in",
        "message": "Your Celesto login is missing or invalid. Run 'celesto auth login'.",
    }
    assert backend.requests == []


def test_unreadable_login_says_to_log_in(backend: Backend, run: Runner) -> None:
    _credentials.CREDENTIALS_PATH.write_text(
        json.dumps({"api_key": "cel_test_key", "email": "ci@example.invalid", "base_url": 7})
    )
    assert _error(run("runners", "list", "--json")) == {
        "code": "not_logged_in",
        "message": "Your Celesto login is missing or invalid. Run 'celesto auth login'.",
    }


def test_refused_key_says_to_log_in_again(backend: Backend, run: Runner) -> None:
    backend.serve("/v1/integrations/github/actions/runners", {"detail": "Unauthorized."}, 401)
    assert _error(run("runners", "list", "--json")) == {
        "code": "unauthorized",
        "message": "Your Celesto API key was refused. Run 'celesto auth login'.",
    }


@pytest.mark.parametrize("route", [f"{JOB_812}/steps", f"{JOB_812}/steps/4/log"])
def test_log_github_no_longer_has_points_at_github(
    finished_job: Backend, run: Runner, route: str
) -> None:
    finished_job.serve(
        JOB_812,
        _job(812, "failure", native_status="completed", github_job_url="https://github.com/j/812"),
    )
    finished_job.serve(route, {"detail": "GitHub no longer has this job"}, 404)
    assert _error(run("logs", "812", "--step", "4", "--json")) == {
        "code": "ci_log_unavailable",
        "message": "GitHub no longer has the log for job 812. "
        "Open https://github.com/j/812 to check it.",
    }


def test_github_outage_says_to_retry(finished_job: Backend, run: Runner) -> None:
    finished_job.serve(f"{JOB_812}/steps", {"detail": "GitHub is unavailable. Try again."}, 502)
    assert _error(run("logs", "812", "--json")) == {
        "code": "github_unavailable",
        "message": "GitHub is unavailable right now. Retry in a minute.",
    }


def test_lost_github_app_access_says_to_check_the_installation(
    finished_job: Backend, run: Runner
) -> None:
    finished_job.serve(
        f"{JOB_812}/steps",
        {"detail": "GitHub access is unavailable. Check the App installation."},
        502,
    )
    assert _error(run("logs", "812", "--json")) == {
        "code": "github_access_denied",
        "message": "Celesto's GitHub App can't read this repository. "
        "Check its installation in your GitHub organization's settings.",
    }


def test_a_gateway_502_is_not_blamed_on_github(backend: Backend, run: Runner) -> None:
    backend.serve(JOBS_PAGE, {"detail": "Bad Gateway"}, 502)
    assert _error(run("jobs", "list", "--json")) == {
        "code": "http_502",
        "message": "Celesto CI returned HTTP 502. Retry, then check 'celesto auth status'.",
    }


def test_runners_with_a_null_list_is_an_invalid_response(backend: Backend, run: Runner) -> None:
    backend.serve("/v1/integrations/github/actions/runners", {"runners": None})
    human = run("runners", "list")
    assert human.exit_code == 1 and "Traceback" not in human.output
    assert _error(run("runners", "list", "--json"))["code"] == "cloud_invalid_response"


def test_jobs_with_a_null_list_is_an_invalid_response(backend: Backend, run: Runner) -> None:
    backend.serve(JOBS_PAGE, {"items": None, "total": 0})
    assert _error(run("jobs", "list", "--json"))["code"] == "cloud_invalid_response"


def test_logs_with_a_null_step_list_is_an_invalid_response(
    finished_job: Backend, run: Runner
) -> None:
    finished_job.serve(f"{JOB_812}/steps", {"steps": None})
    assert _error(run("logs", "812", "--json"))["code"] == "cloud_invalid_response"


def test_logs_piped_into_a_reader_that_exits_early_ends_quietly(
    finished_job: Backend, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sink = (tmp_path / "closed").open("w")

    class ClosedPipe(io.TextIOWrapper):
        def write(self, _text: str) -> int:
            raise BrokenPipeError

    monkeypatch.setattr(sys, "stdout", ClosedPipe(io.FileIO(sink.fileno(), "w", closefd=False)))
    assert main(["ci", "logs", "812"]) == 0
    sink.close()


@pytest.mark.parametrize(
    ("args", "route", "body"),
    [
        (("runners", "list"), "/v1/integrations/github/actions/runners", {"runners": [None]}),
        (("runners", "list"), "/v1/integrations/github/actions/runners", {"runners": [{}]}),
        (("jobs", "list"), JOBS_PAGE, {"items": ["812"], "total": 1}),
        (("logs", "812"), f"{JOB_812}/steps", {"steps": [None]}),
    ],
)
def test_malformed_items_are_an_invalid_response_not_a_traceback(
    backend: Backend, run: Runner, args: tuple[str, ...], route: str, body: Any
) -> None:
    backend.serve(JOB_812, _job(812, "failure", native_status="completed"))
    backend.serve(route, body)
    human = run(*args)
    assert human.exit_code == 1 and "Traceback" not in human.output
    # Items that aren't objects fail in --json too; an object missing fields
    # passes through there, since --json returns the backend's objects as-is.
    if body != {"runners": [{}]}:
        assert _error(run(*args, "--json"))["code"] == "cloud_invalid_response"


@pytest.mark.parametrize(
    ("args", "route", "body"),
    [
        (("runners", "list"), "/v1/integrations/github/actions/runners", RUNNERS),
        (
            ("jobs", "list"),
            JOBS_PAGE,
            {"items": [{"job_id": 812, "status": "failure"}], "total": 1},
        ),
        (("jobs", "show", "812"), JOB_812, {"job_id": 812, "status": "failure"}),
    ],
)
def test_text_output_into_a_closed_pipe_ends_quietly(
    backend: Backend,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    args: tuple[str, ...],
    route: str,
    body: Any,
) -> None:
    backend.serve(route, body)
    sink = (tmp_path / "closed").open("w")

    class ClosedPipe(io.TextIOWrapper):
        def write(self, _text: str) -> int:
            raise BrokenPipeError

    monkeypatch.setattr(sys, "stdout", ClosedPipe(io.FileIO(sink.fileno(), "w", closefd=False)))
    assert main(["ci", *args]) == 0
    sink.close()


def test_logs_into_a_pipe_that_closed_early_exits_cleanly(
    finished_job: Backend, tmp_path: Path
) -> None:
    """`celesto ci logs 812 | head -1` in a real process.

    Short output sits in Python's stdout buffer, so the broken pipe surfaces
    only at the final flush; a reader already gone makes that deterministic.
    """
    home = tmp_path / "home"
    (home / ".celesto").mkdir(parents=True)
    (home / ".celesto" / "credentials").write_text(_credentials.CREDENTIALS_PATH.read_text())
    env = {key: value for key, value in os.environ.items() if key != "CELESTO_API_KEY"}
    env["HOME"] = str(home)
    read_end, write_end = os.pipe()
    os.close(read_end)
    try:
        process = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; from celesto.cli.main import main; sys.exit(main())",
                "ci",
                "logs",
                "812",
            ],
            stdout=write_end,
            stderr=subprocess.PIPE,
            env=env,
            timeout=60,
        )
    finally:
        os.close(write_end)
    stderr = process.stderr.decode()
    assert process.returncode == 0, stderr
    assert "BrokenPipeError" not in stderr and "Traceback" not in stderr


def test_a_redirect_is_not_read_as_job_data(backend: Backend, run: Runner) -> None:
    backend.serve(JOB_812, {"job_id": 812, "status": "success"}, 302)
    assert _error(run("jobs", "show", "812", "--json")) == {
        "code": "http_302",
        "message": "Celesto CI returned HTTP 302. Retry, then check 'celesto auth status'.",
    }


@pytest.mark.parametrize("total", [None, "40", True])
def test_jobs_page_without_an_integer_total_is_an_invalid_response(
    backend: Backend, run: Runner, total: Any
) -> None:
    body: dict[str, Any] = {"items": [_job(812, "success")]}
    if total is not None:
        body["total"] = total
    backend.serve(JOBS_PAGE, body)
    assert _error(run("jobs", "list", "--json"))["code"] == "cloud_invalid_response"


def test_unreachable_backend_says_to_check_the_connection(backend: Backend, run: Runner) -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        closed = probe.getsockname()[1]
    _credentials.write_credentials(
        api_key="cel_test_key", email="ci@example.invalid", base_url=f"http://127.0.0.1:{closed}"
    )
    assert _error(run("runners", "list", "--json")) == {
        "code": "cloud_transport_error",
        "message": "Could not reach Celesto (ConnectError). Check your connection and retry.",
    }


def test_unreadable_answer_says_to_retry_or_update(backend: Backend, run: Runner) -> None:
    backend.serve("/v1/integrations/github/actions/runners", ["not", "an", "object"])
    assert _error(run("runners", "list", "--json")) == {
        "code": "cloud_invalid_response",
        "message": "Celesto returned an invalid response. "
        "Retry, or run 'celesto update' if it keeps happening.",
    }


def test_other_statuses_name_the_status(backend: Backend, run: Runner) -> None:
    backend.serve(JOBS_PAGE, {"detail": "boom"}, 500)
    assert _error(run("jobs", "list", "--json")) == {
        "code": "http_500",
        "message": "Celesto CI returned HTTP 500. Retry, then check 'celesto auth status'.",
    }


@pytest.mark.parametrize(
    ("flag", "length", "limit"),
    [("--search", 201, 200), ("--repo", 256, 255), ("--workflow", 256, 255)],
)
def test_filters_longer_than_the_backend_allows_are_refused(
    backend: Backend, flag: str, length: int, limit: int
) -> None:
    result = CliRunner().invoke(build_cli(), ["ci", "jobs", "list", flag, "x" * length])
    assert result.exit_code == 2
    assert f"{flag} can be at most {limit} characters." in result.output
    assert backend.requests == []


def test_jobs_list_at_100_suggests_narrowing(backend: Backend, run: Runner) -> None:
    backend.serve(JOBS_PAGE, _page([_job(n, "success") for n in range(100)], total=340))
    result = run("jobs", "list", "--limit", "100")
    assert result.output.splitlines()[-1] == (
        "Showing 100 of 340 jobs. Narrow the list with --status, --repo or --search."
    )


ENV_NAMED_KEY_MESSAGE = (
    "This API key can't read CI jobs. Set CELESTO_API_KEY to your dashboard's "
    "default API key, or unset it and run 'celesto auth login'."
)


def _use_environment_key(monkeypatch: pytest.MonkeyPatch, backend: Backend, key: str) -> None:
    """Set CELESTO_API_KEY and point the transport's default base URL at the stub.

    With the variable set, the transport ignores the stored login's base URL,
    so its keyword default must change, or the request would go to production.
    """
    from celesto._cloud import _CloudComputer

    defaults = _CloudComputer.__init__.__kwdefaults__
    assert defaults is not None
    monkeypatch.setitem(defaults, "base_url", backend.url)
    monkeypatch.setenv("CELESTO_API_KEY", key)


def test_named_key_from_the_environment_says_to_replace_it(
    backend: Backend, run: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use_environment_key(monkeypatch, backend, "cel_named_key")
    backend.serve(JOBS_PAGE, NAMED_KEY_REFUSAL, status=403)
    assert _error(run("jobs", "list", "--json"))["message"] == ENV_NAMED_KEY_MESSAGE


def test_refused_key_from_the_environment_says_to_replace_it(
    backend: Backend, run: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use_environment_key(monkeypatch, backend, "cel_bad_key")
    backend.serve(JOBS_PAGE, {"detail": "Unauthorized."}, 401)
    assert _error(run("jobs", "list", "--json"))["message"] == (
        "Your Celesto API key was refused. Set CELESTO_API_KEY to a valid key, "
        "or unset it and run 'celesto auth login'."
    )


def test_more_jobs_hint_keeps_the_filters(backend: Backend, run: Runner) -> None:
    backend.serve(JOBS_PAGE, _page([_job(812, "failure")], total=9))
    result = run(
        "jobs",
        "list",
        "--status",
        "failed",
        "--repo",
        "acme/api",
        "--search",
        "fix login",
        "--limit",
        "1",
    )
    assert result.output.splitlines()[-1] == (
        "Showing 1 of 9 jobs. Run 'celesto ci jobs list --status failed --repo acme/api "
        "--search 'fix login' --limit 100' to see more."
    )


@pytest.mark.parametrize(
    ("args", "command", "recovery"),
    [
        (["ci", "jobs", "list", "--limit", "101"], "ci.jobs.list", "celesto ci jobs list --help"),
        (["ci", "runners", "list", "--bogus"], "ci.runners.list", "celesto ci runners list --help"),
        (["ci", "logs", "abc"], "ci.logs", "celesto ci logs --help"),
    ],
)
def test_usage_errors_name_the_ci_command(
    capsys: pytest.CaptureFixture[str], args: list[str], command: str, recovery: str
) -> None:
    capsys.readouterr()
    assert main([*args, "--json"]) == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["command"] == command
    assert payload["error"]["recovery"] == f"Run '{recovery}' for usage."


CI_USAGE = "/v1/billing/usage/ci"
# The backend's answer for the rows in its own CI usage test (backend
# tests/e2e/test_ci_usage.py): money is a decimal string with every digit.
USAGE: dict[str, Any] = {
    "from_day": "2026-11-29",
    "to_day": "2026-12-02",
    "billed_seconds": 6900,
    "estimated_cost_usd": "0.3500000000000",
    "daily": [
        {"day": "2026-11-29", "seconds": 1800, "estimated_cost_usd": "0.1800000000"},
        {"day": "2026-11-30", "seconds": 3600, "estimated_cost_usd": "0.1200000000"},
        {"day": "2026-12-01", "seconds": 900, "estimated_cost_usd": "0.0300000000"},
        {"day": "2026-12-02", "seconds": 600, "estimated_cost_usd": "0.0200000000"},
    ],
    "by_repository": [
        {"repository": "example/api", "seconds": 2400, "estimated_cost_usd": "0.2000000000000"},
        {"repository": "example/web", "seconds": 3600, "estimated_cost_usd": "0.1200000000"},
        {"repository": None, "seconds": 900, "estimated_cost_usd": "0.0300000000"},
    ],
    "running_now": [
        {
            "size_id": "standard",
            "started_at": "2026-12-02T10:00:00Z",
            "hourly_cost_usd": "0.36",
            "accrued_cost_usd": "0.054",
        }
    ],
}
USAGE_FOOTER = [
    (
        "Runners are billed only while they run a job. Totals update about every 15 minutes "
        "and are estimates before credit, not an invoice."
    ),
    "Daily figures: add --json. Credit balance: celesto billing balance",
]


def test_usage_prints_billed_runtime_and_cost_by_repository(backend: Backend, run: Runner) -> None:
    backend.serve(CI_USAGE, USAGE)
    result = run("usage", "--from", "2026-11-29", "--to", "2026-12-02")
    assert result.exit_code == 0, result.output
    assert result.output.splitlines() == [
        "CI usage from 2026-11-29 to 2026-12-02 (UTC)",
        "Billed runtime:  1h 55m",
        "Estimated cost:  $0.35",
        "",
        "REPOSITORY             RUNTIME  ESTIMATED COST",
        "example/api             40m 0s           $0.20",
        "example/web              1h 0m           $0.12",
        "Unattributed CI usage   15m 0s           $0.03",
        "",
        "Running now: 1 CI runner on a job. Part of its time may already be in the totals above.",
        "",
        *USAGE_FOOTER,
    ]
    assert backend.requests == [
        {
            "path": CI_USAGE,
            "query": {"from": "2026-11-29", "to": "2026-12-02"},
            "authorization": "Bearer cel_test_key",
        }
    ]


def test_usage_json_is_the_backend_answer_unchanged(backend: Backend, run: Runner) -> None:
    backend.serve(CI_USAGE, USAGE)
    result = run("usage", "--json")
    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert (payload["ok"], payload["command"], payload["error"]) == (True, "ci.usage", None)
    # The same body the hosted MCP's ci_usage tool returns: no rounding, no floats.
    assert payload["data"] == USAGE
    # No dates given: the backend picks this UTC month so far.
    assert backend.requests[0]["query"] == {}


@pytest.mark.parametrize(
    ("amount", "shown"),
    [
        ("123456789012345678901234567.125", "$123,456,789,012,345,678,901,234,567.13"),
        ("99999999999999999999999999.995", "$100,000,000,000,000,000,000,000,000.00"),
        ("1E+30", "$1,000,000,000,000,000,000,000,000,000,000.00"),
    ],
)
def test_usage_keeps_precise_times_and_large_amounts(
    backend: Backend, run: Runner, amount: str, shown: str
) -> None:
    runner = {**USAGE["running_now"][0], "started_at": "2026-12-02T10:00:00.123456+05:30"}
    answer = {**USAGE, "estimated_cost_usd": amount, "running_now": [runner]}
    backend.serve(CI_USAGE, answer)
    assert json.loads(run("usage", "--json").output)["data"] == answer
    result = run("usage")
    assert result.exit_code == 0
    assert f"Estimated cost:  {shown}" in result.output


def test_usage_without_ci_runtime_says_so(backend: Backend, run: Runner) -> None:
    nothing = {
        **USAGE,
        "billed_seconds": 0,
        "estimated_cost_usd": "0",
        "daily": [],
        "by_repository": [],
        "running_now": [],
    }
    backend.serve(CI_USAGE, nothing)
    result = run("usage", "--to", "2026-12-02")
    assert result.exit_code == 0
    assert result.output.splitlines() == [
        "No billed CI runtime from 2026-11-29 to 2026-12-02 (UTC).",
        "",
        *USAGE_FOOTER,
    ]
    assert backend.requests[0]["query"] == {"to": "2026-12-02"}
    assert json.loads(run("usage", "--json").output)["data"] == nothing


def test_usage_shows_a_cost_even_without_runtime(backend: Backend, run: Runner) -> None:
    answer = {**USAGE, "billed_seconds": 0, "estimated_cost_usd": "1.23", "by_repository": []}
    backend.serve(CI_USAGE, {**answer, "daily": [], "running_now": []})
    lines = run("usage").output.splitlines()
    assert lines[1:3] == ["Billed runtime:  0s", "Estimated cost:  $1.23"]
    assert not any(line.startswith("REPOSITORY") for line in lines)


def test_usage_with_no_totals_shows_a_live_runner_alone(backend: Backend, run: Runner) -> None:
    empty = {**USAGE, "billed_seconds": 0, "estimated_cost_usd": "0", "daily": []}
    backend.serve(CI_USAGE, {**empty, "by_repository": []})
    assert run("usage").output.splitlines() == [
        "No billed CI runtime from 2026-11-29 to 2026-12-02 (UTC).",
        "",
        "Running now: 1 CI runner on a job.",
        "",
        *USAGE_FOOTER,
    ]


def test_usage_rounds_only_for_people(backend: Backend, run: Runner) -> None:
    repositories = [
        {"repository": "acme/big", "seconds": 4_000_000, "estimated_cost_usd": "1234.565"},
        {"repository": "acme/tiny", "seconds": 7, "estimated_cost_usd": "0.0007"},
    ]
    backend.serve(
        CI_USAGE,
        {
            **USAGE,
            "billed_seconds": 4_000_007,
            "estimated_cost_usd": "1234.5657",
            "by_repository": repositories,
            "running_now": [],
        },
    )
    lines = run("usage").output.splitlines()
    assert lines[1:3] == ["Billed runtime:  1111h 6m", "Estimated cost:  $1,234.57"]
    assert lines[5:7] == [
        "acme/big    1111h 6m       $1,234.57",
        "acme/tiny         7s          <$0.01",
    ]
    assert json.loads(run("usage", "--json").output)["data"]["by_repository"] == repositories


@pytest.mark.parametrize(
    ("args", "status", "detail", "code", "message"),
    [
        (
            ("--from", "2026-12-02", "--to", "2026-12-01"),
            422,
            "to must not be before from",
            "invalid_date_range",
            "--from 2026-12-02 is after --to 2026-12-01. "
            "Run 'celesto ci usage --from 2026-12-01 --to 2026-12-02'.",
        ),
        (
            ("--from", "2026-12-31", "--to", "2026-01-01"),
            422,
            "to must not be before from",
            "invalid_date_range",
            "--from 2026-12-31 is after --to 2026-01-01. "
            "Run 'celesto ci usage --from 2026-01-01 --to 2026-04-02'. "
            "A range can cover at most 92 days, so read the rest in further ranges.",
        ),
        (
            ("--from", "2026-01-01", "--to", "2026-12-31"),
            422,
            "Date range is limited to 92 days",
            "date_range_too_long",
            "A range can cover at most 92 days. Start with 'celesto ci usage --from 2026-01-01 "
            "--to 2026-04-02', then read the rest in further ranges of up to 92 days.",
        ),
        # The deployed API hides why: rollup history is being prepared, or prices are unavailable.
        (
            (),
            502,
            "Upstream service unavailable",
            "ci_usage_unavailable",
            "CI usage is temporarily unavailable. Retry in a few minutes.",
        ),
        (
            (),
            503,
            "Service temporarily unavailable",
            "ci_usage_unavailable",
            "CI usage is temporarily unavailable. Retry in a few minutes.",
        ),
        (
            (),
            503,
            "Spend history is being prepared",
            "ci_usage_unavailable",
            "CI usage is temporarily unavailable. Retry in a few minutes.",
        ),
        (
            (),
            404,
            "Not Found",
            "ci_usage_unsupported",
            "This Celesto server doesn't report CI usage yet. "
            "See CI usage on the dashboard's Usage page.",
        ),
        (
            (),
            403,
            NAMED_KEY_REFUSAL["detail"],
            "api_key_endpoint_not_allowed",
            "This API key can't read CI usage. "
            "Run 'celesto auth login' with your dashboard's default API key.",
        ),
        (
            (),
            500,
            "Internal Server Error",
            "http_500",
            "Celesto CI returned HTTP 500. Retry, then check 'celesto auth status'.",
        ),
    ],
)
def test_usage_refusals_are_errors_with_a_next_step(
    backend: Backend,
    run: Runner,
    args: tuple[str, ...],
    status: int,
    detail: Any,
    code: str,
    message: str,
) -> None:
    backend.serve(CI_USAGE, {"detail": detail}, status=status)
    assert _error(run("usage", *args, "--json")) == {"code": code, "message": message}


def test_usage_json_prints_only_the_fields_it_checked(backend: Backend, run: Runner) -> None:
    backend.serve(CI_USAGE, {**USAGE, "internal_note": "not for output"})
    assert json.loads(run("usage", "--json").output)["data"] == USAGE


def test_usage_json_writes_values_exactly_as_sent(backend: Backend, run: Runner) -> None:
    runner = {**USAGE["running_now"][0], "started_at": "2026-12-02T10:00:00.123+00:00"}
    day = {**USAGE["daily"][0], "estimated_cost_usd": "0.00000001", "note": "dropped"}
    answer = {**USAGE, "daily": [day], "running_now": [runner]}
    backend.serve(CI_USAGE, answer)
    data = json.loads(run("usage", "--json").output)["data"]
    assert data["running_now"][0]["started_at"] == "2026-12-02T10:00:00.123+00:00"
    assert data["daily"] == [{key: value for key, value in day.items() if key != "note"}]


@pytest.mark.parametrize("args", [("--from", "9999-12-31"), ("--to", "9999-12-31")])
def test_usage_handles_the_last_representable_day(
    backend: Backend, run: Runner, args: tuple[str, ...]
) -> None:
    backend.serve(CI_USAGE, {"detail": "to must not be before from"}, status=422)
    assert _error(run("usage", *args, "--json"))["code"] == "invalid_date_range"


def test_usage_after_today_suggests_this_month(backend: Backend, run: Runner) -> None:
    from datetime import UTC, datetime

    backend.serve(CI_USAGE, {"detail": "to must not be before from"}, status=422)
    today = datetime.now(UTC).date()
    assert _error(run("usage", "--from", "2999-01-01", "--json"))["message"] == (
        f"--from 2999-01-01 is after today ({today}, UTC). "
        "Run 'celesto ci usage' for this month so far."
    )


@pytest.mark.parametrize(
    "broken",
    [
        {"estimated_cost_usd": "-1"},
        {"estimated_cost_usd": "NaN"},
        {"estimated_cost_usd": "lots"},
        {"estimated_cost_usd": "1_2.3"},
        {"estimated_cost_usd": "-0.00"},
        {"estimated_cost_usd": " 0.35"},
        {"estimated_cost_usd": "1E+31"},
        {"estimated_cost_usd": "0E+999999999999999999"},
        {"billed_seconds": True},
        {"billed_seconds": "6900"},
        {"estimated_cost_usd": 0.35},
        {"from_day": 0},
        {"to_day": "2026-12-02T00:00:00"},
        {"from_day": "2026-W49"},
        {"to_day": "20261202"},
        {"daily": [{"day": "2026-W49-1", "seconds": 1800, "estimated_cost_usd": "0.18"}]},
        {"daily": [{"day": 0, "seconds": 1800, "estimated_cost_usd": "0.18"}]},
        {"running_now": [{**USAGE["running_now"][0], "started_at": "0"}]},
        {"running_now": [{**USAGE["running_now"][0], "started_at": 1764669600}]},
        {"running_now": [{**USAGE["running_now"][0], "started_at": "2026-12-02T10:00:00"}]},
        {"running_now": [{**USAGE["running_now"][0], "started_at": "2026-12-02T10:00:00+00:90"}]},
        {"running_now": [{**USAGE["running_now"][0], "started_at": "2026-12-02T24:00:00Z"}]},
        {"running_now": [{**USAGE["running_now"][0], "started_at": "2026-12-02 10:00:00Z"}]},
        {"running_now": [{**USAGE["running_now"][0], "started_at": "2026-W49-3T10:00:00Z"}]},
        {"daily": [{"day": "2026-11-29", "seconds": 1800, "estimated_cost_usd": 0.18}]},
        {"by_repository": [{"repository": "acme/api", "seconds": 1}]},
        *(
            {"by_repository": [{"repository": name, "seconds": 1, "estimated_cost_usd": "0.01"}]}
            for name in (
                "",
                "   ",
                "acme/é",
                "acme/\x1b[31mapi",
                "acme/api\nTotal: $0",
                "acme/\ud800",
            )
        ),
        {"running_now": None},
    ],
)
def test_usage_rejects_answers_it_cannot_trust(
    backend: Backend, run: Runner, broken: dict[str, Any]
) -> None:
    backend.serve(CI_USAGE, {**USAGE, **broken})
    for args in (("usage", "--json"), ("usage",)):
        result = run(*args)
        assert result.exit_code == 1
    assert _error(run("usage", "--json"))["code"] == "cloud_invalid_response"


@pytest.mark.parametrize("value", ["2026-13-01", "2026-02-30", "12/01/2026", "2026-1-1", "today"])
def test_usage_refuses_a_date_it_cannot_read(
    backend: Backend, capsys: pytest.CaptureFixture[str], value: str
) -> None:
    capsys.readouterr()
    assert main(["ci", "usage", "--from", value, "--json"]) == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["command"] == "ci.usage"
    assert payload["error"]["message"] == (
        "Invalid value for '--from': use a date as YYYY-MM-DD, for example 2026-12-01."
    )
    assert payload["error"]["recovery"] == "Run 'celesto ci usage --help' for usage."
    assert backend.requests == []


def test_usage_waits_longer_for_an_answer_than_other_ci_commands(
    backend: Backend, run: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    waits: dict[str, dict[str, float]] = {}
    send = httpx.HTTPTransport.handle_request

    def record(transport: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        waits[request.url.path] = request.extensions["timeout"]
        return send(transport, request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", record)
    backend.serve(CI_USAGE, USAGE)
    backend.serve(JOBS_PAGE, _page([], 0))
    assert run("usage").exit_code == 0
    assert run("jobs", "list").exit_code == 0
    # Only the wait for an answer grows: an unreachable server still fails at 30 seconds.
    assert waits == {
        CI_USAGE: {"connect": 30, "read": 60, "write": 30, "pool": 30},
        JOBS_PAGE: {"connect": 30, "read": 30, "write": 30, "pool": 30},
    }


@pytest.mark.parametrize(
    "dates",
    [(), ("--from", "2026-11-29"), ("--from", "2026-11-29", "--to", "2026-12-02")],
)
def test_usage_that_gets_no_answer_gives_the_command_to_run_again(
    backend: Backend,
    run: Runner,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    dates: tuple[str, ...],
) -> None:
    monkeypatch.setattr(ci, "USAGE_WAIT_SECONDS", 0.2)
    backend.silent.add(CI_USAGE)
    message = (
        "Celesto didn't respond for 0.2 seconds. "
        f"Wait a minute, then run '{' '.join(('celesto ci usage', *dates))}' again."
    )
    assert _error(run("usage", *dates, "--json")) == {
        "code": "ci_usage_timeout",
        "message": message,
    }
    assert main(["ci", "usage", *dates]) == 1
    assert message in " ".join(capsys.readouterr().err.replace("│", " ").split())


def test_usage_that_cannot_connect_in_time_still_says_to_check_the_connection(
    backend: Backend, run: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(transport: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("timed out", request=request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse)
    assert _error(run("usage", "--json")) == {
        "code": "cloud_transport_error",
        "message": "Could not reach Celesto (ConnectTimeout). Check your connection and retry.",
    }


# `celesto ci status`: did CI pass for one exact commit.
#
# Ways it can go wrong, each covered below:
# - The CLI asks about another commit (a branch, a short SHA, the PR head when
#   the merge commit was asked for) or accepts an answer about one.
# - Any verdict but `passed` exits 0, or `--json` hides the verdict or the data.
# - A non-passing verdict, or an error, comes without the reason or a recovery.
# - GitHub-supplied names reach the terminal with control characters.

STATUS = "/v1/integrations/github/actions/commit-status"
PRE_MERGE, POST_MERGE = "1" * 40, "2" * 40
CHECKS_URL = "https://github.com/acme/api/runs/"
RERUN_WARNING = (
    "Required check 'tests' ran 2 times in one workflow run (failure, then success); "
    "the latest attempt counts."
)
NOT_DEPLOYMENT = (
    "This describes the CI checks GitHub reports for this commit. "
    "It does not show that the commit was deployed."
)


def _required(
    name: str, outcome: str, conclusion: str | None, run_id: int, **extra: Any
) -> dict[str, Any]:
    return {
        "name": name,
        "app_id": 15368,
        "sources": ["ruleset 77"],
        "outcome": outcome,
        "note": None,
        "results": [
            {
                "kind": "check_run",
                "app_id": 15368,
                "app": "github-actions",
                "status": "completed" if conclusion else "in_progress",
                "conclusion": conclusion,
                "outcome": outcome,
                "url": f"{CHECKS_URL}{run_id}",
                "attempts": extra.pop("attempts", 1),
                "earlier": extra.pop("earlier", []),
                "note": None,
            }
        ],
        **extra,
    }


def _listed(required: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The backend's `checks` for these required checks: one context per result, marked required."""
    keys = ("kind", "app_id", "app", "status", "conclusion", "outcome", "note", "url")
    return [
        {
            "name": entry["name"],
            **{key: result.get(key) for key in keys},
            "started_at": "2026-12-21T10:00:00Z",
            "completed_at": "2026-12-21T10:05:00Z",
            "attempts": result.get("attempts", 1),
            "earlier": result.get("earlier", []),
            "required": True,
        }
        for entry in required
        for result in entry["results"]
    ]


def _counts(checks: list[dict[str, Any]]) -> dict[str, int]:
    """The backend's `counts` for these checks."""
    runs = [check for check in checks if check["kind"] == "check_run"]
    return {
        "check_runs": sum(check["attempts"] for check in runs),
        "statuses": len(checks) - len(runs),
        "contexts": len(checks),
        **{
            outcome: sum(check["outcome"] == outcome for check in checks)
            for outcome in ("passed", "failed", "pending", "unknown")
        },
    }


def _answer(
    verdict: str, sha: str | None, summary: str, required: list[dict[str, Any]], **extra: Any
) -> dict[str, Any]:
    """The backend's commit-status answer (github_commit_ci_status.py), as the route returns it."""
    checks = extra.pop("checks", None)
    checks = _listed(required) if checks is None else checks
    return {
        "repository": "acme/api",
        "requested": {"sha": sha, "pull_request": None, "target": None, "branch": None},
        "sha": sha,
        "source": "sha",
        "pull_request": None,
        "verdict": verdict,
        "summary": summary,
        "rules": {
            "branch": "main",
            "branch_source": "default_branch",
            "rulesets": [77],
            "branch_protection": False,
            "status": "ok",
        },
        "required": required,
        "checks": checks,
        "checks_omitted": 0,
        "incomplete": [],
        "counts": _counts(checks),
        "permission": None,
        "warnings": [],
        # The backend links a commit only once it resolved one.
        "links": {
            "commit": f"https://github.com/acme/api/commit/{sha}" if sha else None,
            "checks": f"https://github.com/acme/api/commit/{sha}/checks" if sha else None,
        },
        "checked_at": "2026-12-21T10:00:00Z",
        "note": NOT_DEPLOYMENT,
        **extra,
    }


PASSED = _answer(
    "passed",
    POST_MERGE,
    "All 2 required checks passed for 2222222 in acme/api (rules of branch main).",
    [
        _required("tests", "passed", "success", 13, attempts=2, earlier=["failure"]),
        _required("build", "passed", "skipped", 11),
    ],
    warnings=[
        RERUN_WARNING,
        "Required check 'build' ended skipped; GitHub counts that as passing.",
    ],
)
FAILED = _answer(
    "failed",
    PRE_MERGE,
    "1 of 2 required checks failed for 1111111 in acme/api: tests.",
    [_required("tests", "failed", "failure", 1), _required("build", "passed", "success", 2)],
)


def _asked(
    answer: dict[str, Any],
    pull_request: int | None = None,
    target: str | None = None,
    branch: str | None = None,
    sha: str | None = None,
) -> dict[str, Any]:
    """The answer, echoing the request the CLI made (the backend's `requested`)."""
    requested = {"sha": sha, "pull_request": pull_request, "target": target, "branch": branch}
    return {**answer, "requested": requested}


def _by_sha(query: dict[str, str]) -> tuple[int, Any]:
    answers = {POST_MERGE: PASSED, PRE_MERGE: FAILED}
    sha = query.get("sha")
    if sha in answers:
        return 200, answers[sha]
    return 404, {
        "detail": {
            "error_code": "commit_not_found",
            "message": f"Commit {sha} was not found in acme/api.",
        }
    }


def test_status_passes_only_for_the_exact_commit_asked(backend: Backend, run: Runner) -> None:
    backend.answer(STATUS, _by_sha)
    passed = run("status", "--repo", "acme/api", "--sha", POST_MERGE.upper())
    assert passed.exit_code == 0, passed.output
    assert passed.output.splitlines() == [
        "CI: passed",
        "All 2 required checks passed for 2222222 in acme/api (rules of branch main).",
        "",
        "Repository:  acme/api",
        f"Commit:      {POST_MERGE} (the requested SHA)",
        "Rules:       main (default branch): rulesets 77",
        "",
        "REQUIRED CHECK  RESULT               FROM            LINK",
        f"tests           passed, run 2 times  github-actions  {CHECKS_URL}13",
        f"build           passed (skipped)     github-actions  {CHECKS_URL}11",
        f"Warning: {RERUN_WARNING}",
        "Warning: Required check 'build' ended skipped; GitHub counts that as passing.",
        f"Checks:      https://github.com/acme/api/commit/{POST_MERGE}/checks",
        NOT_DEPLOYMENT,
    ]
    # The pre-merge commit has its own, opposite answer: never the other commit's.
    failed = run("status", "--repo", "acme/api", "--sha", PRE_MERGE, "--json")
    assert failed.exit_code == 1
    assert json.loads(failed.output) == {
        "ok": False,
        "command": "ci.status",
        "exit_code": 1,
        "data": FAILED,
        "error": {
            "code": "ci_failed",
            "message": "1 of 2 required checks failed for 1111111 in acme/api: tests.",
        },
    }
    assert [request["query"] for request in backend.requests] == [
        {"repository": "acme/api", "sha": POST_MERGE},
        {"repository": "acme/api", "sha": PRE_MERGE},
    ]
    assert {request["authorization"] for request in backend.requests} == {"Bearer cel_test_key"}


INVALID_RESPONSE = {
    "code": "cloud_invalid_response",
    "message": "Celesto returned an invalid response. "
    "Retry, or run 'celesto update' if it keeps happening.",
}


def test_status_refuses_an_answer_about_another_commit(backend: Backend, run: Runner) -> None:
    # Whatever the server says, an answer for another commit or repository must not pass.
    backend.serve(STATUS, PASSED)
    assert (
        _error(run("status", "--repo", "acme/api", "--sha", PRE_MERGE, "--json"))
        == INVALID_RESPONSE
    )
    backend.serve(STATUS, {**PASSED, "repository": "acme/other"})
    assert (
        _error(run("status", "--repo", "acme/api", "--sha", POST_MERGE, "--json"))
        == INVALID_RESPONSE
    )
    # An answer without a readable verdict is refused, not a crash.
    without = {key: value for key, value in PASSED.items() if key != "verdict"}
    for broken in (without, {**PASSED, "verdict": ["passed"]}):
        backend.serve(STATUS, _asked(broken, sha=POST_MERGE))
        answer = run("status", "--repo", "acme/api", "--sha", POST_MERGE, "--json")
        assert (answer.exit_code, _error(answer)) == (1, INVALID_RESPONSE)
    # Asked for a merge commit, answered about the pull request head: refused.
    # An answer to another request, even about the same commit: refused.
    backend.serve(STATUS, _asked(PASSED, sha=PRE_MERGE))
    assert (
        _error(run("status", "--repo", "acme/api", "--sha", POST_MERGE, "--json"))
        == INVALID_RESPONSE
    )
    pull = {
        "number": 7,
        "target": "head",
        "head_sha": POST_MERGE,
        "merge_commit_sha": None,
        "base_branch": "main",
    }
    head = {**PASSED, "source": "pull_request_head", "pull_request": pull}
    backend.serve(STATUS, _asked(head, 7, "merged"))
    merged = run("status", "--repo", "acme/api", "--pr", "7", "--target", "merged", "--json")
    assert _error(merged) == INVALID_RESPONSE
    # The right target but another commit than the pull request's own.
    backend.serve(
        STATUS, _asked({**head, "pull_request": {**pull, "head_sha": PRE_MERGE}}, 7, "head")
    )
    moved = run("status", "--repo", "acme/api", "--pr", "7", "--target", "head", "--json")
    assert _error(moved) == INVALID_RESPONSE
    # An unresolved answer may not describe another pull request's results.
    unresolved: dict[str, Any] = {
        **PASSED,
        "verdict": "permission_denied",
        "summary": "Celesto's GitHub App can't read pull request #7 in acme/api.",
        "sha": None,
        "source": "pull_request_head",
        "rules": None,
        "required": [],
        "permission": {"needed": "pull_requests:read", "reading": "pull request #7"},
        "links": {"commit": None, "checks": None},
    }
    backend.serve(STATUS, _asked({**unresolved, "pull_request": {**pull, "number": 9}}, 7, "head"))
    other_pr = run("status", "--repo", "acme/api", "--pr", "7", "--target", "head", "--json")
    assert _error(other_pr) == INVALID_RESPONSE
    backend.serve(STATUS, _asked({**unresolved, "pull_request": None}, 9, "head"))
    asked_other = run("status", "--repo", "acme/api", "--pr", "7", "--target", "head", "--json")
    assert _error(asked_other) == INVALID_RESPONSE
    # A real denial says how to check the exact commit instead, with or without --branch.
    backend.serve(STATUS, _asked({**unresolved, "pull_request": None}, 7, "head"))
    unread = run("status", "--repo", "acme/api", "--pr", "7", "--target", "head", "--json")
    assert json.loads(unread.output)["error"] == {
        "code": "ci_permission_denied",
        "message": "Celesto's GitHub App can't read pull request #7 in acme/api.",
        "recovery": "Run 'celesto ci status --repo acme/api --sha <sha> --branch <base-branch>' "
        "with the full SHA of the commit to check and the pull request's base branch.",
    }
    backend.serve(STATUS, _asked({**unresolved, "pull_request": None}, 7, "head", "release"))
    args = ["--pr", "7", "--target", "head", "--branch", "release"]
    text = run("status", "--repo", "acme/api", *args)
    assert (text.exit_code, text.output.splitlines()[-2:]) == (
        1,
        [
            "Run the command below with the full SHA of the commit to check.",
            "celesto ci status --repo acme/api --sha <sha> --branch release",
        ],
    )
    # The commit it couldn't resolve is named by the pull request asked about.
    assert "Commit:      not resolved (head of pull request #7)" in text.output
    # A capitalised repository name is still the same repository.
    backend.serve(STATUS, {**PASSED, "repository": "Acme/API"})
    assert run("status", "--repo", "acme/api", "--sha", POST_MERGE).exit_code == 0


def test_status_refuses_a_pass_without_passing_required_checks_or_asked_rules(
    backend: Backend, run: Runner
) -> None:
    def refused(answer: dict[str, Any], *args: str) -> bool:
        backend.serve(STATUS, answer)
        return _error(run("status", "--repo", "acme/api", *args, "--json")) == INVALID_RESPONSE

    exact = ("--sha", POST_MERGE)
    # "passed" needs at least one required check, and every one passed.
    assert refused({**PASSED, "required": []}, *exact)
    pending = _required("tests", "pending", None, 13)
    assert refused({**PASSED, "required": [pending, PASSED["required"][1]]}, *exact)
    # Rules of another branch than --branch asked for.
    assert refused(
        _asked(PASSED, sha=POST_MERGE, branch="release/v2"), *exact, "--branch", "release/v2"
    )
    released = {**PASSED["rules"], "branch": "release/v2", "branch_source": "requested"}
    backend.serve(
        STATUS, _asked({**PASSED, "rules": released}, sha=POST_MERGE, branch="release/v2")
    )
    assert run("status", "--repo", "acme/api", *exact, "--branch", "release/v2").exit_code == 0
    # A merge commit from a pull request that is not merged.
    pull = {
        "number": 7,
        "target": "merged",
        "state": "open",
        "head_sha": PRE_MERGE,
        "merge_commit_sha": POST_MERGE,
        "base_branch": "main",
    }
    based_rules = {**PASSED["rules"], "branch_source": "pull_request_base"}
    merged = _asked(
        {
            **PASSED,
            "source": "pull_request_merge_commit",
            "pull_request": pull,
            "rules": based_rules,
        },
        7,
        "merged",
    )
    by_merge = ("--pr", "7", "--target", "merged")
    assert refused(merged, *by_merge)
    backend.serve(STATUS, {**merged, "pull_request": {**pull, "state": "merged"}})
    assert run("status", "--repo", "acme/api", *by_merge).exit_code == 0
    # A resolved commit that is not a full SHA.
    short = {**pull, "state": "merged", "merge_commit_sha": "2222222"}
    assert refused({**merged, "sha": "2222222", "pull_request": short}, *by_merge)
    # Without --branch, rules of another branch than the pull request's base.
    based = {**merged, "pull_request": {**pull, "state": "merged", "base_branch": "release/v2"}}
    assert refused(based, *by_merge)
    # Rules that don't name their branch, or name another reason it was chosen.
    shipped = {**merged, "pull_request": {**pull, "state": "merged"}}
    for rules in (
        {"status": "ok"},
        {**based_rules, "branch": ""},
        {**based_rules, "branch_source": "default_branch"},
    ):
        assert refused({**shipped, "rules": rules}, *by_merge), rules
    sha_rules = PASSED["rules"]
    for rules in (
        {**sha_rules, "branch": None},
        {**sha_rules, "branch": ""},
        {**sha_rules, "branch_source": None},
    ):
        assert refused({**PASSED, "rules": rules}, *exact), rules
    # JSON true is not pull request 1, in the echoed request or in the pull request read.
    first = _asked(
        {**shipped, "pull_request": {**pull, "number": 1, "state": "merged"}}, 1, "merged"
    )
    backend.serve(STATUS, first)
    first_pr = ("--pr", "1", "--target", "merged")
    assert run("status", "--repo", "acme/api", *first_pr).exit_code == 0
    assert refused({**first, "requested": {**first["requested"], "pull_request": True}}, *first_pr)
    truthy = {**first, "pull_request": {**first["pull_request"], "number": True}}
    assert refused(truthy, *first_pr)
    # Rules that weren't read, or a required check passed overall while one of its results did not.
    for status in ("permission_denied", "none_configured"):
        assert refused({**PASSED, "rules": {**PASSED["rules"], "status": status}}, *exact)
    tests = PASSED["required"][0]
    failing = {**tests["results"][0], "outcome": "failed", "conclusion": "failure"}
    mixed = {**tests, "results": [*tests["results"], failing]}
    assert refused({**PASSED, "required": [mixed, PASSED["required"][1]]}, *exact)
    assert refused(
        {**PASSED, "required": [{**tests, "results": []}, PASSED["required"][1]]}, *exact
    )
    # A result marked passed whose own evidence says otherwise, or gives none.
    shown = tests["results"][0]
    for contradiction in (
        {**shown, "conclusion": "failure"},
        {**shown, "status": "in_progress"},
        {**shown, "kind": "status", "status": "failure", "conclusion": None},
        {"outcome": "passed"},
    ):
        claimed = {**tests, "results": [contradiction]}
        assert refused({**PASSED, "required": [claimed, PASSED["required"][1]]}, *exact), (
            contradiction
        )
    # A check required from any app may pass on a commit status; one required from an app may not,
    # since GitHub doesn't say which app posted a status.
    status_pass: dict[str, Any] = {
        **shown,
        "kind": "status",
        "app_id": None,
        "app": None,
        "status": "success",
        "conclusion": None,
        "url": "https://ci.example.com/tests/2222222",
        "attempts": 1,
        "earlier": [],
    }
    by_status = {**tests, "results": [status_pass]}
    assert refused({**PASSED, "required": [by_status, PASSED["required"][1]]}, *exact)
    any_app = [{**by_status, "app_id": None}, PASSED["required"][1]]
    listed_any = _listed(any_app)
    backend.serve(
        STATUS, {**PASSED, "required": any_app, "checks": listed_any, "counts": _counts(listed_any)}
    )
    assert run("status", "--repo", "acme/api", *exact).exit_code == 0
    # A check run from another app, or one that doesn't name its app, can't pass a pinned check.
    for app in (999, None, "15368"):
        elsewhere = {**tests, "results": [{**shown, "app_id": app}]}
        assert refused({**PASSED, "required": [elsewhere, PASSED["required"][1]]}, *exact), app
    # A required check that doesn't say which app it is required from is not "any app".
    unpinned = {key: value for key, value in tests.items() if key != "app_id"}
    assert refused({**PASSED, "required": [unpinned, PASSED["required"][1]]}, *exact)
    # A check marked required that didn't pass, by its outcome or its own evidence, isn't the
    # required app's, or isn't listed as required; or counts that don't add up to the checks listed.
    listed, built = PASSED["checks"]
    counts = PASSED["counts"]
    for checks, counted in (
        ([{**listed, "outcome": "failed"}, built], counts),
        ([{**listed, "required": None, "outcome": "unknown"}, built], counts),
        ([{**listed, "conclusion": "failure"}, built], counts),
        ([{**listed, "status": "in_progress", "conclusion": None}, built], counts),
        ([{**listed, "app_id": 999}, built], counts),
        ([{**listed, "name": "other"}, built], counts),
        (
            [{**listed, "required": False, "outcome": "failed", "conclusion": "failure"}, built],
            counts,
        ),
        ([listed, built], {**counts, "passed": 0}),
        ([listed, built], {**counts, "passed": 3}),
        ([listed, built], {**counts, "contexts": None}),
        ([listed, built], {**counts, "contexts": 1, "passed": 1, "failed": 4}),
        ([listed, built], {**counts, "failed": 1}),
        ([listed], counts),
        (None, counts),
    ):
        assert refused({**PASSED, "checks": checks, "counts": counted}, *exact), (checks, counted)
    # The backend lists 100 checks, required ones first, and counts the ones it left out.
    pad: list[dict[str, Any]] = [
        {
            **listed,
            "name": f"docs-{n}",
            "app_id": 999,
            "app": None,
            "attempts": 1,
            "earlier": [],
            "required": False,
            "url": f"{CHECKS_URL}{200 + n}",
        }
        for n in range(98)
    ]
    full = [listed, built, *pad]

    def left_out(checks: list[dict[str, Any]], **changed: int) -> dict[str, Any]:
        counted = _counts(checks)
        counted.update(
            contexts=counted["contexts"] + 1,
            passed=counted["passed"] + 1,
            check_runs=counted["check_runs"] + 1,
        )
        return {**PASSED, "checks": checks, "checks_omitted": 1, "counts": {**counted, **changed}}

    backend.serve(STATUS, left_out(full))
    assert run("status", "--repo", "acme/api", *exact).exit_code == 0
    # Each rule on its own: counts that add up but don't match the outcomes listed, a required check
    # not among the checks; and with checks left out, a list that isn't full, too few contexts,
    # counts that don't add up or are below the checks listed, a required check listed after
    # another or not at all, or a check marked required that no required check counts.
    for answer in (
        {**PASSED, "counts": {**counts, "passed": 1, "failed": 1}},
        {**PASSED, "checks": [listed], "counts": {**counts, "contexts": 1, "passed": 1}},
        left_out(full[:99]),
        left_out(full, contexts=100),
        left_out(full, failed=1),
        left_out(full, passed=99, failed=2),
        left_out(full, check_runs=99),
        left_out(full, contexts=102, passed=_counts(full)["passed"] + 2),
        left_out([listed, *pad, built]),
        left_out([listed, *pad, {**pad[0], "name": "docs-98"}]),
        left_out([{**listed, "app_id": 999}, built, *pad]),
    ):
        assert refused(answer, *exact), answer
    assert refused({**PASSED, "checks_omitted": -1}, *exact)
    assert refused({**PASSED, "checks_omitted": None}, *exact)
    # A commit status that passed has a state and no conclusion.
    by_status = _required("lint", "passed", None, 0)["results"][0]
    by_status.update(kind="status", app_id=None, app=None, status="success")
    lint = {**_required("lint", "passed", None, 0), "app_id": None, "results": [by_status]}
    with_status = [*PASSED["required"], lint]
    backend.serve(STATUS, _answer("passed", POST_MERGE, "All 3 passed.", with_status))
    assert run("status", "--repo", "acme/api", *exact).exit_code == 0
    concluded = {**lint, "results": [{**by_status, "conclusion": "failure"}]}
    contradicted = [*PASSED["required"], concluded]
    assert refused(_answer("passed", POST_MERGE, "All 3 passed.", contradicted), *exact)
    # A failing check no rule requires doesn't contradict a pass; checks left out of the list count.
    optional = {**listed, "name": "docs", "outcome": "failed", "conclusion": "failure"}
    optional.update(required=False, url=f"{CHECKS_URL}99")
    with_optional = [listed, built, optional]
    backend.serve(STATUS, {**PASSED, "checks": with_optional, "counts": _counts(with_optional)})
    assert run("status", "--repo", "acme/api", *exact).exit_code == 0
    backend.serve(STATUS, left_out([listed, built, *pad[:-1], optional]))
    assert run("status", "--repo", "acme/api", *exact).exit_code == 0
    # A required check without a name or with an app id GitHub never uses, or a blank rules branch.
    for entry in ({**tests, "name": " "}, {**tests, "name": None}, {**tests, "app_id": True}):
        unnamed = {**PASSED, "required": [entry, PASSED["required"][1]]}
        assert refused(unnamed, *exact), entry
    assert refused({**PASSED, "rules": {**PASSED["rules"], "branch": "  "}}, *exact)


def _contradicted(mode: str) -> dict[str, Any]:
    """PASSED with its required results and listed checks made to disagree in one way."""
    data = copy.deepcopy(PASSED)
    listed, entry = data["checks"][0], data["required"][0]
    result = entry["results"][0]
    as_status: dict[str, Any] = {
        "kind": "status",
        "status": "success",
        "conclusion": None,
        "app": None,
        "app_id": None,
        "attempts": 1,
        "earlier": [],
    }
    if mode == "listed link of another run":
        listed["url"] = f"{CHECKS_URL}99"
    elif mode == "same run listed again, failing":
        data["checks"].append({**listed, "name": "docs", "required": False, "outcome": "failed"})
        data["checks"][-1]["conclusion"] = "failure"
    elif mode == "status result for a listed check run":
        entry["app_id"] = None
        result.update(as_status, url="https://ci.example.com/build/7")
    elif mode == "more attempts than the check ran":
        result.update(attempts=12, earlier=["failure"] * 11)
    elif mode == "app id as text":
        failing = {**listed, "app_id": "15368", "required": False, "outcome": "failed"}
        data["checks"].append({**failing, "conclusion": "failure", "url": f"{CHECKS_URL}99"})
    elif mode == "no links":
        listed["url"] = result["url"] = data["links"]["checks"] = data["links"]["commit"] = None
    elif mode == "no commit links":
        data["links"]["checks"] = data["links"]["commit"] = None
    elif mode == "check run marked required that no result came from":
        entry["app_id"] = None
        data["checks"].insert(
            1, {**listed, "app_id": 999, "app": "other", "url": f"{CHECKS_URL}99"}
        )
    elif mode == "status marked required that no result came from":
        entry["app_id"] = None
        data["checks"].insert(
            1, {**listed, **as_status, "url": "https://ci.example.com/tests/2222222"}
        )
    elif mode == "status link with a query":
        entry["app_id"] = None
        for item in (result, listed):
            item.update(as_status, url="https://ci.example.com/show?token=bogus")
    elif mode in ("status link with a credential in its path", "status link with an encoded one"):
        entry["app_id"] = None
        path = (
            "token=bogus"
            if mode == "status link with a credential in its path"
            else "%2574oken=bogus"
        )
        for item in (result, listed):
            item.update(as_status, url=f"https://ci.example.com/show/{path}")
    elif mode == "status link with a port links can't have":
        entry["app_id"] = None
        for item in (result, listed):
            item.update(as_status, url="https://ci.example.com:99999/show")
    elif mode == "status run twice":
        entry["app_id"] = None
        for item in (result, listed):
            item.update(as_status, url="https://ci.example.com/show")
        result.update(attempts=2, earlier=["failure"])
    elif mode in ("run listed as a failed check of another name", "run listed as a passed one"):
        # The newest result is listed; an earlier one is listed as "docs".
        result.update(attempts=1, earlier=[])
        entry["results"].insert(0, {**result, "url": f"{CHECKS_URL}10"})
        listed["earlier"] = ["success"]
        docs = {**listed, "name": "docs", "required": False, "url": f"{CHECKS_URL}10"}
        docs.update(attempts=1, earlier=[])
        if mode == "run listed as a failed check of another name":
            docs.update(outcome="failed", conclusion="failure")
        data["checks"].append(docs)
    elif mode == "listed link not the newest result's":
        result.update(attempts=1, earlier=[])
        entry["results"].insert(0, {**result, "url": f"{CHECKS_URL}10"})
        listed.update(earlier=["success"], url=f"{CHECKS_URL}10")
    elif mode == "listed earlier results not its result's":
        result["earlier"] = ["success"]
    elif mode == "listed conclusion not its result's":
        listed["conclusion"] = "skipped"
    elif mode == "required name longer than 255 characters":
        # Shown cut to 255 characters, a name can't say which check it is.
        listed["name"] = "x" * 255
        entry["name"] = listed["name"] + "extra"
    elif mode == "listed name longer than 255 characters":
        data["checks"].append(
            {**listed, "name": "y" * 256, "required": False, "url": f"{CHECKS_URL}98"}
        )
    elif mode == "optional run listed twice":
        docs = {**listed, "name": "docs", "required": False, "url": f"{CHECKS_URL}98"}
        data["checks"] += [docs, dict(docs)]
    elif mode == "fewer earlier results than attempts":
        result["earlier"] = listed["earlier"] = []
    elif mode == "listed more attempts than its one result":
        listed["attempts"] = 3
    elif mode == "earlier result that isn't a word":
        listed["earlier"] = [{"conclusion": "failure"}]
    elif mode == "optional check with fewer earlier results than attempts":
        docs = {**listed, "name": "docs", "required": False, "url": f"{CHECKS_URL}98"}
        data["checks"].append({**docs, "attempts": 2, "earlier": []})
    elif mode == "optional check's earlier result that isn't a word":
        docs = {**listed, "name": "docs", "required": False, "url": f"{CHECKS_URL}98"}
        data["checks"].append({**docs, "attempts": 2, "earlier": [{"conclusion": "failure"}]})
    elif mode == "required result naming no app":
        entry["app_id"] = None
        result.update(app_id=None, app=None)
        listed["app_id"] = None
    elif mode == "listed required check naming no app":
        entry["app_id"] = None
        result["app_id"] = listed["app_id"] = None
        listed["app"] = None
    elif mode == "required result naming two apps":
        result["app"] = "other-ci"
    elif mode == "listed required check naming two apps":
        listed["app"] = "other-ci"
    elif mode == "same-name check run with another app's id and GitHub Actions' name":
        # Not passing, and it may be GitHub Actions', the app the rule requires.
        data["checks"].append(
            {**listed, "app_id": 999, "required": False, "url": f"{CHECKS_URL}99"}
            | {"outcome": "unknown", "conclusion": "failure"}
        )
    elif mode == "same-name check run with GitHub Actions' id and another app's name":
        # The rule requires app 999; GitHub didn't give the id of the app this name is.
        entry["app_id"] = result["app_id"] = listed["app_id"] = 999
        result["app"] = listed["app"] = "other-ci"
        data["checks"].append(
            {**listed, "app_id": 15368, "required": False, "url": f"{CHECKS_URL}99"}
            | {"outcome": "unknown", "conclusion": "failure"}
        )
    elif mode == "permission it lacks":
        data["permission"] = {"needed": "checks:read", "reading": "check runs"}
    elif mode in (
        "status link with a credential word in its path",
        "status link with credential words between colons",
        "status link with a credential word in capitals",
        "status link with a credential word in upper case",
        "status link with an encoded credential word",
    ):
        entry["app_id"] = None
        path = {
            "status link with a credential word in its path": "access_token/bogus",
            "status link with credential words between colons": "auth:bearer:bogus",
            "status link with a credential word in capitals": "accessToken/bogus",
            "status link with a credential word in upper case": "API_KEY/bogus",
            "status link with an encoded credential word": "%2561pi_key/bogus",
        }[mode]
        for item in (result, listed):
            item.update(as_status, url=f"https://ci.example.com/builds/1/{path}")
    elif mode == "any-app rule without a run a pinned rule gives":
        # "tests" from GitHub Actions is run 13; a rule for "tests" from any app must count it.
        other = _required("tests", "passed", "success", 8, app_id=None)
        other["results"][0].update(app_id=999, app="other-ci")
        data["required"].append(other)
        data["checks"].insert(2, _listed([other])[0])
    elif mode == "result repeated":
        entry["results"] *= 2
    elif mode == "same run's results disagree":
        twin = copy.deepcopy(entry)
        twin["app_id"] = None
        twin["results"][0]["earlier"] = ["cancelled"]
        data["required"].append(twin)
    elif mode in (
        "status link with a name and password in its path",
        "status link with an encoded name and password",
    ):
        entry["app_id"] = None
        path = (
            "https:robot:hunter2@ci.example.com"
            if mode == "status link with a name and password in its path"
            else "robot%3Ahunter2%40ci.example.com"
        )
        for item in (result, listed):
            item.update(as_status, url=f"https://ci.example.com/go/{path}/log")
    elif mode in (
        "status link with a nested link's user info after backslashes",
        "status link with a backslash in its path",
        "status link with a twice-encoded backslash",
    ):
        entry["app_id"] = None
        path = {
            "status link with a nested link's user info after backslashes": (
                "redirect=https:%5C%5Crobot:hunter2@ci.example.com/"
            ),
            "status link with a backslash in its path": "builds\\1",
            "status link with a twice-encoded backslash": "builds%255C1",
        }[mode]
        for item in (result, listed):
            item.update(as_status, url=f"https://ci.example.com/builds/123/{path}")
    elif mode in ("required result naming an empty app", "required result naming a malformed app"):
        entry["app_id"] = None
        app = "" if mode == "required result naming an empty app" else "other ci"
        for item in (result, listed):
            item.update(app_id=None, app=app)
    elif mode == "optional check naming a malformed app":
        docs = {**listed, "name": "docs", "required": False, "url": f"{CHECKS_URL}98"}
        data["checks"].append({**docs, "app_id": 999, "app": "-ci"})
    elif mode == "listed check naming another app than its result":
        entry["app_id"] = None
        result.update(app_id=None, app="other-ci")
        listed.update(app_id=None, app="github-actions")
    elif mode == "passing same-name check run with another app's id and GitHub Actions' name":
        # Passing, but GitHub named two apps: the backend never passes the pinned check beside it.
        data["checks"].append(
            {**listed, "app_id": 999, "required": False, "url": f"{CHECKS_URL}99"}
        )
    data["counts"] = _counts(data["checks"])
    return data


@pytest.mark.parametrize(
    "mode",
    [
        "listed link of another run",
        "same run listed again, failing",
        "status result for a listed check run",
        "more attempts than the check ran",
        "app id as text",
        "no links",
        "no commit links",
        "check run marked required that no result came from",
        "status marked required that no result came from",
        "status link with a query",
        "status link with a credential in its path",
        "status link with an encoded one",
        "status link with a port links can't have",
        "status run twice",
        "run listed as a failed check of another name",
        "run listed as a passed one",
        "listed link not the newest result's",
        "listed earlier results not its result's",
        "listed conclusion not its result's",
        "required name longer than 255 characters",
        "same run's results disagree",
        "listed name longer than 255 characters",
        "optional run listed twice",
        "fewer earlier results than attempts",
        "listed more attempts than its one result",
        "earlier result that isn't a word",
        "optional check with fewer earlier results than attempts",
        "optional check's earlier result that isn't a word",
        "required result naming no app",
        "listed required check naming no app",
        "required result naming two apps",
        "listed required check naming two apps",
        "same-name check run with another app's id and GitHub Actions' name",
        "same-name check run with GitHub Actions' id and another app's name",
        "permission it lacks",
        "status link with a credential word in its path",
        "status link with credential words between colons",
        "status link with a credential word in capitals",
        "status link with a credential word in upper case",
        "status link with an encoded credential word",
        "any-app rule without a run a pinned rule gives",
        "result repeated",
        "status link with a nested link's user info after backslashes",
        "status link with a backslash in its path",
        "status link with a twice-encoded backslash",
        "status link with a name and password in its path",
        "status link with an encoded name and password",
        "required result naming an empty app",
        "required result naming a malformed app",
        "optional check naming a malformed app",
        "listed check naming another app than its result",
        "passing same-name check run with another app's id and GitHub Actions' name",
    ],
)
def test_status_refuses_a_pass_whose_results_and_listed_checks_disagree(
    backend: Backend, run: Runner, mode: str
) -> None:
    backend.serve(STATUS, _contradicted(mode))
    result = run("status", "--repo", "acme/api", "--sha", POST_MERGE, "--json")
    assert (result.exit_code, _error(result)) == (1, INVALID_RESPONSE), mode


@pytest.mark.parametrize(
    "mode",
    [
        "no run for the check left out",
        "a status, not a run, for the check left out",
        "no run for an optional check left out",
        "two required checks left out",
        "failure left out",
        "required check left out after optional ones",
        "two statuses for one check left out",
        "a status beside the run of the one check left out",
        "required name longer than 255 characters left out",
        "required check left out naming an empty app",
    ],
)
def test_status_refuses_a_pass_whose_checks_left_out_cant_hold_its_required_checks(
    backend: Backend, run: Runner, mode: str
) -> None:
    """100 checks listed, every one required and passing, and one left out: it must have a run or
    status of its own, and can hold one passing required check not listed, not two or a failure."""
    data = copy.deepcopy(PASSED)
    for n in range(98):
        rule = _required(f"build-{n}", "passed", "success", n + 100)
        data["required"].append(rule)
        data["checks"].extend(_listed([rule]))
    data["checks_omitted"] = 1
    data["counts"] = counts = _counts(data["checks"])
    counts["contexts"] += 1
    counts["passed"] += 1
    counts["check_runs"] += 1
    data["required"].append(_required("security", "passed", "success", 211))
    backend.serve(STATUS, data)
    assert run("status", "--repo", "acme/api", "--sha", POST_MERGE).exit_code == 0
    if mode == "no run for the check left out":
        counts["check_runs"] -= 1
    elif mode == "a status, not a run, for the check left out":
        counts["check_runs"] -= 1
        counts["statuses"] += 1
    elif mode == "no run for an optional check left out":
        data["required"].pop()
        backend.serve(STATUS, data)
        assert run("status", "--repo", "acme/api", "--sha", POST_MERGE).exit_code == 0
        counts["check_runs"] -= 1
    elif mode == "two required checks left out":
        data["required"].append(_required("security-2", "passed", "success", 212))
    elif mode == "required check left out after optional ones":
        # Required checks are listed first: none can be left out while an optional one is listed.
        for check in data["checks"][2:]:
            check["required"] = False
        data["required"][2:-1] = []
    elif mode == "two statuses for one check left out":
        counts["statuses"] += 2
    elif mode == "a status beside the run of the one check left out":
        counts["statuses"] += 1
    elif mode == "required name longer than 255 characters left out":
        data["required"][-1]["name"] = "s" * 256
    elif mode == "required check left out naming an empty app":
        data["required"][-1]["app_id"] = None
        data["required"][-1]["results"][0].update(app_id=None, app="")
    else:
        counts.update(passed=counts["passed"] - 1, failed=1)
    backend.serve(STATUS, data)
    result = run("status", "--repo", "acme/api", "--sha", POST_MERGE, "--json")
    assert (result.exit_code, _error(result)) == (1, INVALID_RESPONSE), mode


def test_status_accepts_two_required_checks_that_share_one_status_left_out(
    backend: Backend, run: Runner
) -> None:
    """Rules requiring "lint" and "LINT" both count one "lint" status: left out of the 100 checks
    listed, it is one check left out, not two."""
    status: dict[str, Any] = {
        "kind": "status",
        "app_id": None,
        "app": None,
        "status": "success",
        "conclusion": None,
        "outcome": "passed",
        "url": "https://ci.example.com/lint",
        "attempts": 1,
        "earlier": [],
        "note": None,
    }
    builds = [{**_required(f"build-{n:02}", "passed", None, 0), "app_id": None} for n in range(100)]
    for n, rule in enumerate(builds):
        rule["results"] = [{**status, "url": f"https://ci.example.com/build/{n}"}]
    rules = [
        *builds,
        *({**_required(name, "passed", None, 0), "app_id": None} for name in ("lint", "LINT")),
    ]
    for rule in rules[100:]:
        rule["results"] = [status]
    data = _answer("passed", POST_MERGE, "All 102 required checks passed.", rules)
    data["checks"] = _listed(builds)
    data["checks_omitted"] = 1
    data["counts"] = counts = _counts(data["checks"])
    for key in ("contexts", "statuses", "passed"):
        counts[key] += 1
    backend.serve(STATUS, data)
    assert run("status", "--repo", "acme/api", "--sha", POST_MERGE).exit_code == 0
    # Two statuses, one for each name, are two checks left out: more than the one left out.
    rules[-1]["results"] = [{**status, "url": "https://ci.example.com/LINT"}]
    backend.serve(STATUS, data)
    result = run("status", "--repo", "acme/api", "--sha", POST_MERGE, "--json")
    assert (result.exit_code, _error(result)) == (1, INVALID_RESPONSE)


def test_status_refuses_checks_left_out_without_a_run_each(backend: Backend, run: Runner) -> None:
    """100 checks listed and two left out, with 102 check runs in all: a required check left out
    that ran twice leaves no run for the other check left out."""
    rules = [_required(f"test-{n:03}", "passed", "success", n + 1) for n in range(100)]
    data = _answer("passed", POST_MERGE, "Passed.", rules)
    data["required"].append(_required("test-100", "passed", "success", 102))
    data["checks_omitted"] = 2
    data["counts"].update(contexts=102, check_runs=102, passed=101, failed=1)
    backend.serve(STATUS, data)
    assert run("status", "--repo", "acme/api", "--sha", POST_MERGE).exit_code == 0
    data["required"][-1] = _required(
        "test-100", "passed", "success", 102, attempts=2, earlier=["failure"]
    )
    assert _verdict(backend, run, data) == (1, "cloud_invalid_response")


def _two_status_rules(*given: list[str]) -> dict[str, Any]:
    """A passed answer whose rules "lint" and "Lint" count the statuses "lint" (link /0) and "Lint"
    (link /1), each rule giving the statuses at the links named."""
    status: dict[str, Any] = {
        "kind": "status",
        "app_id": None,
        "app": None,
        "status": "success",
        "conclusion": None,
        "outcome": "passed",
        "attempts": 1,
        "earlier": [],
        "note": None,
    }
    rules = []
    for name, links in zip(("lint", "Lint"), given, strict=True):
        rule = {**_required(name, "passed", None, 0), "app_id": None}
        rule["results"] = [{**status, "url": f"https://ci.example.com/{link}"} for link in links]
        rules.append(rule)
    data = _answer("passed", POST_MERGE, "Passed.", rules)
    data["checks"] = [
        {**_listed([rule])[0], "name": name, "url": f"https://ci.example.com/{n}"}
        for n, (name, rule) in enumerate(zip(("lint", "Lint"), rules, strict=True))
    ]
    data["counts"] = _counts(data["checks"])
    return data


def test_status_refuses_rules_for_one_status_name_that_give_other_statuses(
    backend: Backend, run: Runner
) -> None:
    """Status names ignore case: rules "lint" and "Lint" both count both statuses, every one listed
    with that name."""
    assert _verdict(backend, run, _two_status_rules(["0", "1"], ["0", "1"])) == (0, "passed")
    for given in ((["0", "1"], ["1"]), (["0"], ["0"]), (["0", "1", "1"], ["0", "1", "1"])):
        assert _verdict(backend, run, _two_status_rules(*given)) == (
            1,
            "cloud_invalid_response",
        ), given


def _statuses_left_out(lint: list[str], upper: list[str], listed: int = 0) -> dict[str, Any]:
    """A passed answer listing 100 checks, all required statuses, and leaving out 3 (2 statuses and
    a check run): rules "lint" and "LINT" give the statuses at the links named, and the first
    `listed` of the statuses "lint" and "Lint" at link "a" are listed first."""
    status = {**_listed([_required("x", "passed", None, 0)])[0], "kind": "status"}
    status.update(app_id=None, app=None, status="success", conclusion=None)
    builds = []
    for n in range(100 - listed):
        rule = {**_required(f"build-{n:02}", "passed", None, 0), "app_id": None}
        rule["results"] = [{**status, "url": f"https://ci.example.com/build/{n}"}]
        builds.append(rule)
    rules = [*builds]
    for name, links in (("lint", lint), ("LINT", upper)):
        rule = {**_required(name, "passed", None, 0), "app_id": None}
        rule["results"] = [{**status, "url": f"https://ci.example.com/{link}"} for link in links]
        rules.append(rule)
    data = _answer("passed", POST_MERGE, "Passed.", rules)
    shown = [
        {**status, "name": name, "url": "https://ci.example.com/a"} for name in ("lint", "Lint")
    ]
    shown = shown[:listed]
    data["checks"] = [{**check, "required": True} for check in [*shown, *_listed(builds)]]
    data["checks_omitted"] = 3
    data["counts"] = counts = _counts(data["checks"])
    counts.update(contexts=103, statuses=counts["statuses"] + 2, check_runs=1)
    counts["passed"] += 3
    return data


def test_status_refuses_rules_for_one_status_name_disagreeing_about_statuses_left_out(
    backend: Backend, run: Runner
) -> None:
    """Statuses "lint" and "Lint" are left out of the 100 checks listed: rules "lint" and "LINT"
    both count both, so they give the same statuses."""
    assert _verdict(backend, run, _statuses_left_out(["a", "b"], ["a", "b"])) == (0, "passed")
    assert _verdict(backend, run, _statuses_left_out(["a", "b"], ["b"])) == (
        1,
        "cloud_invalid_response",
    )


def test_status_counts_every_status_left_out_even_at_one_link(
    backend: Backend, run: Runner
) -> None:
    """Statuses "lint", "Lint" and "LiNT" with one link and state are three checks: left out of the
    100 listed, they need three statuses left out, and only two are."""
    assert _verdict(backend, run, _statuses_left_out(["a"] * 2, ["a"] * 2)) == (0, "passed")
    # One of the three listed leaves two out.
    assert _verdict(backend, run, _statuses_left_out(["a"] * 3, ["a"] * 3, listed=1)) == (
        0,
        "passed",
    )
    assert _verdict(backend, run, _statuses_left_out(["a"] * 3, ["a"] * 3)) == (
        1,
        "cloud_invalid_response",
    )
    # A status of another name listed with that link and state is none of them.
    for lint, verdict in ((["a"] * 2, (0, "passed")), (["a"] * 3, (1, "cloud_invalid_response"))):
        data = _statuses_left_out(lint, lint)
        for item in (data["required"][0]["results"][0], data["checks"][0]):
            item["url"] = "https://ci.example.com/a"
        assert _verdict(backend, run, data) == verdict


def test_status_refuses_a_rule_giving_fewer_of_the_statuses_listed_with_its_name(
    backend: Backend, run: Runner
) -> None:
    """Two statuses named "lint" in different case, with one link, are listed: a rule for "lint"
    gives both, even when other checks were left out."""
    assert _verdict(backend, run, _statuses_left_out(["a", "a"], ["a", "a"], listed=2)) == (
        0,
        "passed",
    )
    assert _verdict(backend, run, _statuses_left_out(["a"], ["a"], listed=2)) == (
        1,
        "cloud_invalid_response",
    )


def test_status_accepts_a_pinned_check_beside_a_passing_status_of_its_name(
    backend: Backend, run: Runner
) -> None:
    """A rule requiring "tests" from GitHub Actions never counts a commit status: one named "tests"
    that passed is listed, not required, and the pass stands."""
    data = copy.deepcopy(PASSED)
    status = {**data["checks"][0], "kind": "status", "app_id": None, "app": None}
    status.update(status="success", conclusion=None, required=False, attempts=1, earlier=[])
    data["checks"].append({**status, "url": "https://ci.example.com/tests"})
    data["counts"] = _counts(data["checks"])
    assert _verdict(backend, run, data) == (0, "passed")


def test_status_accepts_a_check_run_naming_two_apps_the_pinned_app_cant_be(
    backend: Backend, run: Runner
) -> None:
    """A rule requires "tests" from app 999. A failed "tests" naming app 777's id and GitHub
    Actions' name is either of those two apps, so it can't be 999's and doesn't block the pass."""
    data = copy.deepcopy(PASSED)
    entry, listed = data["required"][0], data["checks"][0]
    entry["app_id"] = entry["results"][0]["app_id"] = listed["app_id"] = 999
    entry["results"][0]["app"] = listed["app"] = "other-ci"
    # Another app's check runs are never ordered as reruns: one run.
    for item in (entry["results"][0], listed):
        item.update(attempts=1, earlier=[])
    stray = {**listed, "app_id": 777, "app": "github-actions", "required": False}
    data["checks"].append(
        stray | {"url": f"{CHECKS_URL}99", "outcome": "unknown", "conclusion": "failure"}
    )
    data["counts"] = _counts(data["checks"])
    assert _verdict(backend, run, data) == (0, "passed")


def test_status_accepts_status_links_whose_words_only_contain_credential_words(
    backend: Backend, run: Runner
) -> None:
    """Only a whole word of the path names a credential: "passport", "keycloak" and "monkey" don't,
    so their links are shown and the pass stands."""
    data = copy.deepcopy(PASSED)
    entry, listed = data["required"][0], data["checks"][0]
    entry["app_id"] = None
    for item in (entry["results"][0], listed):
        item.update(
            kind="status",
            status="success",
            conclusion=None,
            app=None,
            app_id=None,
            attempts=1,
            earlier=[],
            url="https://ci.example.com/passport/keycloak/monkey/BuildPage/1",
        )
    data["counts"] = _counts(data["checks"])
    assert _verdict(backend, run, data) == (0, "passed")


@pytest.mark.parametrize(
    "url",
    [
        "https://ci.example.com/job/lint:7/console",
        "https://ci.example.com/@robot/build/7",
        "https://ci.example.com/job/lint:7/@robot",
    ],
)
def test_status_accepts_status_links_with_a_colon_or_at_sign_but_no_user_info(
    backend: Backend, run: Runner, url: str
) -> None:
    """A colon and an at sign are user info only together, between slashes ("/robot:hunter2@"):
    links with a build number after a colon, or an at sign alone, are shown and the pass stands."""
    data = copy.deepcopy(PASSED)
    entry, listed = data["required"][0], data["checks"][0]
    entry["app_id"] = None
    for item in (entry["results"][0], listed):
        item.update(
            kind="status",
            status="success",
            conclusion=None,
            app=None,
            app_id=None,
            attempts=1,
            earlier=[],
            url=url,
        )
    data["counts"] = _counts(data["checks"])
    assert _verdict(backend, run, data) == (0, "passed")


def _two_results() -> dict[str, Any]:
    """A passed answer whose one required check, "lint", passed in workflow runs 10 and 13."""
    first = _required("lint", "passed", "success", 10)
    rule = _required("lint", "passed", "success", 13)
    rule["results"].insert(0, first["results"][0])
    check = _listed([rule])[-1]
    check.update(attempts=2, earlier=["success"])
    return _answer("passed", POST_MERGE, "lint passed.", [rule], checks=[check])


def _verdict(backend: Backend, run: Runner, data: dict[str, Any]) -> tuple[int, str]:
    backend.serve(STATUS, data)
    result = run("status", "--repo", "acme/api", "--sha", POST_MERGE, "--json")
    output = json.loads(result.output)
    return result.exit_code, output["data"]["verdict"] if output.get("data") else output["error"][
        "code"
    ]


def test_status_refuses_a_check_whose_runs_name_two_apps(backend: Backend, run: Runner) -> None:
    """A check suite belongs to one app, so one check's runs name one app: "lint" from any app,
    passed in runs 10 and 13, can't pass when one run names "other-ci" and the other "third-ci"."""
    data = _two_results()
    data["required"][0]["app_id"] = None
    for item in (*data["required"][0]["results"], data["checks"][0]):
        item.update(app_id=None, app="other-ci")
    assert _verdict(backend, run, data) == (0, "passed")
    data["required"][0]["results"][0]["app"] = "third-ci"
    assert _verdict(backend, run, data) == (1, "cloud_invalid_response")
    # A run naming GitHub Actions only by its id names the same app as one naming its id and name.
    data = _two_results()
    data["required"][0]["results"][0]["app"] = None
    assert _verdict(backend, run, data) == (0, "passed")


@pytest.mark.parametrize(
    ("attempts", "earlier", "code"),
    [
        (2, ["success"], (0, "passed")),
        (3, ["failure", "success"], (1, "cloud_invalid_response")),
        (3, ["success", "success"], (1, "cloud_invalid_response")),
        (2, ["failure"], (1, "cloud_invalid_response")),
    ],
)
def test_status_refuses_another_apps_check_with_a_result_none_of_its_runs_is(
    backend: Backend, run: Runner, attempts: int, earlier: list[str], code: tuple[int, str]
) -> None:
    """Only GitHub Actions reruns a check: another app's "lint", passed in runs 10 and 13, ran
    exactly twice, so a listed check saying it ran a third time, or failed once, holds a result
    none of its runs is."""
    data = _two_results()
    data["required"][0]["app_id"] = 999
    for item in [*data["required"][0]["results"], data["checks"][0]]:
        item.update(app_id=999, app="other-ci")
    data["checks"][0].update(attempts=attempts, earlier=earlier)
    data["counts"] = _counts(data["checks"])
    assert _verdict(backend, run, data) == code


@pytest.mark.parametrize(
    ("each", "attempts", "earlier", "code"),
    [
        # Two workflow runs each ran "lint" twice: four runs, the earlier ones all passed.
        ((2, 2), 4, ["success"] * 3, (0, "passed")),
        ((2, 2), 5, ["success"] * 3 + ["failure"], (1, "cloud_invalid_response")),
        ((2, 2), 5, ["success"] * 4, (1, "cloud_invalid_response")),
        # One ran once, the other twice: no matrix, so no room for a fourth run.
        ((1, 2), 4, ["success", "success", "failure"], (1, "cloud_invalid_response")),
        # Two jobs of one latest attempt (a matrix), each run once: an earlier attempt failed.
        ((1, 1), 3, ["failure", "success"], (0, "passed")),
    ],
)
def test_status_refuses_a_github_actions_check_that_ran_more_often_than_its_results_say(
    backend: Backend,
    run: Runner,
    each: tuple[int, int],
    attempts: int,
    earlier: list[str],
    code: tuple[int, str],
) -> None:
    """GitHub Actions' "lint" passed in runs 10 and 13. When each result holds its own reruns, the
    listed check ran exactly as often as they say: a run more (a failure, say) is no run of
    theirs. Only results run once each (a matrix's jobs, whose earlier attempts no result holds)
    leave room for more."""
    data = _two_results()
    for result, ran in zip(data["required"][0]["results"], each, strict=True):
        result.update(attempts=ran, earlier=["success"] * (ran - 1))
    data["checks"][0].update(attempts=attempts, earlier=earlier)
    data["counts"] = _counts(data["checks"])
    assert _verdict(backend, run, data) == code


@pytest.mark.parametrize(("app_id", "slug"), [(15368, "github-actions"), (999, "other-ci")])
def test_status_refuses_an_unexplained_run_of_a_required_check_left_out(
    backend: Backend, run: Runner, app_id: int, slug: str
) -> None:
    """101 required checks passed, one result each, run once; the list shows the first 100 and
    leaves "test-100" out. The only check left out is that required one, so the check runs are
    exactly 101: one more is a run no check explains, from GitHub Actions or another app."""
    rules = [_required(f"test-{n:03}", "passed", "success", n + 1) for n in range(101)]
    rules[-1]["app_id"] = app_id
    rules[-1]["results"][0].update(app_id=app_id, app=slug)
    data = _answer("passed", POST_MERGE, "All 101 required checks passed.", rules)
    data["checks"] = data["checks"][:100]
    data["checks_omitted"] = 1
    assert _verdict(backend, run, data) == (0, "passed")
    data["counts"]["check_runs"] += 1
    assert _verdict(backend, run, data) == (1, "cloud_invalid_response")


def test_status_accepts_more_runs_of_a_matrix_left_out_than_its_results_say(
    backend: Backend, run: Runner
) -> None:
    """The required check left out, "test-100", is a GitHub Actions matrix: two jobs of its
    workflow run's latest attempt, run once each. An earlier attempt may have run it again, so a
    check run more than its results say is no contradiction."""
    rules = [_required(f"test-{n:03}", "passed", "success", n + 1) for n in range(101)]
    rules[-1]["results"].append({**rules[-1]["results"][0], "url": f"{CHECKS_URL}500"})
    data = _answer("passed", POST_MERGE, "All 101 required checks passed.", rules)
    data["checks"] = data["checks"][:100]
    data["checks_omitted"] = 1
    # The 100 listed, and "test-100" left out with its two check runs.
    counts = _counts(data["checks"])
    counts.update(contexts=101, passed=101, check_runs=102)
    data["counts"] = counts
    assert _verdict(backend, run, data) == (0, "passed")
    data["counts"]["check_runs"] += 1
    assert _verdict(backend, run, data) == (0, "passed")


def test_status_shows_the_earlier_failure_only_a_matrix_s_results_note(
    backend: Backend, run: Runner
) -> None:
    """Two "lint" jobs of one workflow run's latest attempt passed (runs 10 and 13); an earlier
    attempt failed, which only their results' note says. The terminal output shows that note
    once."""
    data = _two_results()
    note = (
        "2 checks with this name count in the latest attempt of one workflow run "
        "(earlier: failure)."
    )
    for result in data["required"][0]["results"]:
        result["note"] = note
    data["checks"][0].update(attempts=3, earlier=["failure", "success"])
    data["counts"] = _counts(data["checks"])
    backend.serve(STATUS, data)
    result = run("status", "--repo", "acme/api", "--sha", POST_MERGE)
    assert result.exit_code == 0, result.output
    assert result.output.count(f"Note on lint: {note}") == 1


@pytest.mark.parametrize(
    ("earlier", "code"),
    [(["success"], (0, "passed")), (["failure"], (1, "cloud_invalid_response"))],
)
def test_status_refuses_an_unpinned_check_of_another_app_that_failed_before(
    backend: Backend, run: Runner, earlier: list[str], code: tuple[int, str]
) -> None:
    """A rule requires "lint" from app 999 ("other-ci"). Another "lint" check names that app
    without its id, so it may be the pinned app's; another app never reruns a check, so its
    earlier run's result may count too: a failure there is never passed."""
    data = _two_results()
    data["required"][0]["app_id"] = 999
    for item in [data["checks"][0], *data["required"][0]["results"]]:
        item.update(app_id=999, app="other-ci")
    check = _optional("check_run", "lint", None, f"{CHECKS_URL}20", "passed")
    check.update(app="other-ci", attempts=2, earlier=earlier)
    data["checks"].append(check)
    data["counts"] = _counts(data["checks"])
    assert _verdict(backend, run, data) == code


def test_status_refuses_one_run_counted_for_two_checks_or_two_runs_for_one(
    backend: Backend, run: Runner
) -> None:
    """A run belongs to one check, listed or not, and every rule that counts a check gives it the
    same results."""
    data = _two_results()
    security = _required("security", "passed", "success", 15)
    data["required"].append(security)
    data["checks"].extend(_listed([security]))
    data["counts"] = _counts(data["checks"])
    assert _verdict(backend, run, data) == (0, "passed")
    # Run 10, not listed, is also a result of "security".
    security["results"].insert(0, {**security["results"][0], "url": f"{CHECKS_URL}10"})
    data["checks"][1].update(attempts=2, earlier=["success"])
    data["counts"] = _counts(data["checks"])
    assert _verdict(backend, run, data) == (1, "cloud_invalid_response")
    # A rule pinned to GitHub Actions and one for any app count the same "lint": the same runs.
    data = _two_results()
    data["required"].append(copy.deepcopy(data["required"][0]))
    data["required"][1]["app_id"] = None
    assert _verdict(backend, run, data) == (0, "passed")
    data["required"][0]["results"].pop(1)
    data["required"][1]["results"].pop(0)
    assert _verdict(backend, run, data) == (1, "cloud_invalid_response")


def test_status_refuses_a_pass_listing_more_checks_than_the_backend_lists(
    backend: Backend, run: Runner
) -> None:
    """The backend lists at most 100 checks and counts the rest as left out: a passed answer
    listing 101, with none left out, is not its."""
    rules = [_required(f"test-{n:03}", "passed", "success", n + 1) for n in range(101)]
    assert _verdict(backend, run, _answer("passed", POST_MERGE, "Passed.", rules)) == (
        1,
        "cloud_invalid_response",
    )
    assert _verdict(backend, run, _answer("passed", POST_MERGE, "Passed.", rules[:100])) == (
        0,
        "passed",
    )


@pytest.mark.parametrize("earlier", [["failure"], []])
def test_status_refuses_earlier_results_that_cant_hold_the_other_results(
    backend: Backend, run: Runner, earlier: list[str]
) -> None:
    """Listed "lint" ran twice, as its two results say: its earlier result is the other one's."""
    data = _two_results()
    assert _verdict(backend, run, data) == (0, "passed")
    data["checks"][0]["earlier"] = earlier
    assert _verdict(backend, run, data) == (1, "cloud_invalid_response")


@pytest.mark.parametrize("mode", ["a run claimed by two checks", "a status in the room left"])
def test_status_refuses_checks_left_out_that_cant_be_its_required_checks(
    backend: Backend, run: Runner, mode: str
) -> None:
    """102 passing required checks, 100 listed: the 2 left out are their own 2 check runs."""
    rules = [_required(f"test-{n:03}", "passed", "success", n + 1) for n in range(102)]
    data = _answer("passed", POST_MERGE, "All 102 required checks passed.", rules)
    data["checks"] = data["checks"][:100]
    data["checks_omitted"] = 2
    assert _verdict(backend, run, data) == (0, "passed")
    if mode == "a run claimed by two checks":
        rules[101]["results"][0]["url"] = f"{CHECKS_URL}101"
    else:
        # Two required check runs and a status can't be the 2 checks left out.
        data["counts"]["statuses"] = 1
    assert _verdict(backend, run, data) == (1, "cloud_invalid_response")


def test_status_refuses_a_pass_on_evidence_the_backend_found_incomplete(
    backend: Backend, run: Runner
) -> None:
    data = copy.deepcopy(PASSED)
    data["incomplete"] = ["GitHub returned 1 commit status for another commit"]
    assert _verdict(backend, run, data) == (1, "cloud_invalid_response")
    del data["incomplete"]
    assert _verdict(backend, run, data) == (1, "cloud_invalid_response")


def test_status_accepts_a_pull_request_base_branch_of_non_breaking_spaces(
    backend: Backend, run: Runner
) -> None:
    """Git and the backend accept a branch of non-breaking spaces; ASCII spaces they don't."""
    data = _asked(_answer("passed", POST_MERGE, "Passed.", PASSED["required"]), 42, "head")
    data.update(
        source="pull_request_head",
        pull_request={
            "number": 42,
            "target": "head",
            "state": "open",
            "head_sha": POST_MERGE,
            "merge_commit_sha": None,
            "base_branch": "\u00a0",
            "url": "https://github.com/acme/api/pull/42",
        },
    )
    data["rules"].update(branch="\u00a0", branch_source="pull_request_base")
    backend.serve(STATUS, data)
    passed = run("status", "--repo", "acme/api", "--pr", "42", "--target", "head", "--json")
    assert passed.exit_code == 0, passed.output
    data["rules"]["branch"] = data["pull_request"]["base_branch"] = " "
    backend.serve(STATUS, data)
    refused = run("status", "--repo", "acme/api", "--pr", "42", "--target", "head", "--json")
    assert (refused.exit_code, _error(refused)) == (1, INVALID_RESPONSE)


@pytest.mark.parametrize("branch", ["\u00a0", "a\x85b", "it's", "it's\x85"])
def test_status_retry_command_asks_for_exactly_the_pull_request_base_branch(
    backend: Backend, run: Runner, branch: str
) -> None:
    """Git allows a base branch of non-breaking spaces or with a C1 control character: the command
    to ask again names exactly that branch. JSON gives it as it is; a terminal never gets the
    control character, so the command writes it in bash and zsh ANSI-C quoting."""
    data = _asked(_answer("pending", POST_MERGE, "Pending.", []), 42, "head")
    data.update(
        source="pull_request_head",
        pull_request={
            "number": 42,
            "target": "head",
            "state": "open",
            "head_sha": POST_MERGE,
            "merge_commit_sha": None,
            "base_branch": branch,
            "url": "https://github.com/acme/api/pull/42",
        },
    )
    data["rules"].update(branch=branch, branch_source="pull_request_base")
    backend.serve(STATUS, data)
    args = ["status", "--repo", "acme/api", "--pr", "42", "--target", "head"]
    recovery = _error(run(*args, "--json"))["recovery"]
    command = recovery.removeprefix("Run '").removesuffix("' again when the checks finish.")
    assert shlex.split(command)[-2:] == ["--branch", branch]
    backend.serve(STATUS, _asked({**data, "pull_request": None}, sha=POST_MERGE, branch=branch))
    assert run(*shlex.split(command)[2:], "--json").exit_code == 1
    assert backend.requests[-1]["query"] == {
        "repository": "acme/api",
        "sha": POST_MERGE,
        "branch": branch,
    }
    backend.serve(STATUS, data)
    text = run(*args).output.splitlines()[-2:]
    quoted = {"a\x85b": "$'a\\xc2\\x85b'", "it's\x85": "$'it\\'s\\xc2\\x85'"}
    if branch in quoted:
        command = f"celesto ci status --repo acme/api --sha {POST_MERGE} --branch {quoted[branch]}"
    assert text == ["Run the command below again when the checks finish.", command]


@pytest.mark.parametrize(
    "branch",
    [
        " ",
        "release v2",
        "a..b",
        "-x",
        "x.lock",
        "x/.y",
        "@",
        "HEAD",
        "x/",
        "x.",
        "a~b",
        "a\\b",
        "é" * 128,
    ],
)
def test_status_refuses_a_branch_git_refuses_before_asking(
    backend: Backend, capsys: pytest.CaptureFixture[str], branch: str
) -> None:
    """The backend accepts only a branch name Git accepts, of at most 255 bytes: so does --branch,
    and so the command to ask again never names a branch the CLI would refuse."""
    capsys.readouterr()
    args = ["ci", "status", "--repo", "acme/api", "--sha", POST_MERGE, "--branch", branch]
    assert main([*args, "--json"]) == 2
    assert (
        "--branch needs a branch name Git accepts"
        in json.loads(capsys.readouterr().out)["error"]["message"]
    )
    assert backend.requests == []


@pytest.mark.parametrize("branch", ["main..prod", "release v2", "HEAD", 7])
def test_status_refuses_an_answer_naming_a_branch_git_refuses(
    backend: Backend, run: Runner, branch: Any
) -> None:
    """The backend names only branches Git accepts, as --branch takes them: an answer naming
    another can't pass, and the command to ask again would need a --branch the CLI refuses."""
    unchecked = _answer("indeterminate", POST_MERGE, "Unable to check.", [])
    assert _verdict(backend, run, unchecked) == (1, "indeterminate")
    for data in (copy.deepcopy(PASSED), unchecked):
        data["rules"]["branch"] = branch
        backend.serve(STATUS, data)
        result = run("status", "--repo", "acme/api", "--sha", POST_MERGE, "--json")
        assert (result.exit_code, _error(result)) == (1, INVALID_RESPONSE), data["verdict"]


def test_status_refuses_a_pull_request_base_branch_git_refuses(
    backend: Backend, run: Runner
) -> None:
    """A pull request's base branch is one Git accepts, even when --branch chose the rules."""
    pending = _answer("pending", PRE_MERGE, "Still running.", [])
    pull = {"number": 8, "target": "head", "head_sha": PRE_MERGE, "merge_commit_sha": None}
    rules = {**pending["rules"], "branch": "release/v1", "branch_source": "requested"}
    args = ["--pr", "8", "--target", "head", "--branch", "release/v1", "--json"]
    for base, verdict in (("main", "pending"), ("main..prod", "cloud_invalid_response")):
        data = {**pending, "source": "pull_request_head", "rules": rules}
        data["pull_request"] = {**pull, "base_branch": base}
        backend.serve(STATUS, _asked(data, 8, "head", "release/v1"))
        output = json.loads(run("status", "--repo", "acme/api", *args).output)
        assert (output["data"] or {}).get("verdict", output["error"]["code"]) == verdict


def _says_in_a_terminal(capsys: pytest.CaptureFixture[str], args: list[str], message: str) -> None:
    """`celesto ci ARGS` in a terminal shows MESSAGE, with any `celesto ci status` command it quotes
    on a line of its own below the error, where the error's box can't wrap it."""
    capsys.readouterr()
    assert main(["ci", *args]) == 1
    err = capsys.readouterr().err
    shown = " ".join(err.replace("│", " ").split())
    quoted = re.search(r"'(celesto ci status [^']*)'", message)
    if quoted is None:
        assert message in shown
        return
    assert err.splitlines()[-1] == quoted.group(1)
    assert message.replace(quoted.group(0), "the command below") in shown


def test_status_prints_a_long_command_to_run_again_on_one_line(
    backend: Backend, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A long --branch makes the command to ask again longer than the terminal: it is printed whole
    on a line of its own, and JSON keeps it in the message."""
    branch = "release/" + "x" * 86 + "z"
    monkeypatch.setenv("COLUMNS", "80")
    detail = {"error_code": "github_requests_uncounted", "retry_after": 60}
    backend.serve(STATUS, {"detail": detail}, status=503)
    args = ["status", "--repo", "acme/api", "--sha", POST_MERGE, "--branch", branch]
    message = (
        "Celesto couldn't count its GitHub requests just now, so it stopped before using "
        "requests kept for your CI runners. Run "
        f"'celesto ci status --repo acme/api --sha {POST_MERGE} --branch {branch}' "
        "again in 60 seconds."
    )
    _says_in_a_terminal(capsys, args, message)
    assert main(["ci", *args, "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["error"]["message"] == message


def test_status_gives_the_exact_command_to_retry_when_celesto_cant_be_reached(
    backend: Backend,
    run: Runner,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def unreachable(_transport: Any, request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", unreachable)
    args = ["status", "--repo", "acme/api", "--sha", POST_MERGE, "--branch", "release/v1"]
    message = (
        "Could not reach Celesto (ReadTimeout). Check your connection, then run "
        f"'celesto ci status --repo acme/api --sha {POST_MERGE} --branch release/v1' again."
    )
    assert _error(run(*args, "--json")) == {"code": "cloud_transport_error", "message": message}
    _says_in_a_terminal(capsys, args, message)


def test_status_gives_the_exact_command_to_retry_when_github_is_unavailable(
    backend: Backend, run: Runner, capsys: pytest.CaptureFixture[str]
) -> None:
    backend.serve(STATUS, {"detail": "GitHub is unavailable. Try again."}, status=502)
    result = run("status", "--repo", "acme/api", "--sha", POST_MERGE, "--json")
    message = (
        "GitHub is unavailable right now. In a minute, run "
        f"'celesto ci status --repo acme/api --sha {POST_MERGE}' again."
    )
    assert (result.exit_code, json.loads(result.output)["error"]) == (
        1,
        {"code": "github_unavailable", "message": message},
    )
    _says_in_a_terminal(capsys, ["status", "--repo", "acme/api", "--sha", POST_MERGE], message)


def test_status_refuses_rules_and_bodies_it_cant_read_without_crashing(
    backend: Backend, run: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    for sources, rulesets in ((["ruleset 1"], [True]), (["ruleset " + "9" * 5000], [77])):
        data = copy.deepcopy(PASSED)
        data["rules"]["rulesets"] = rulesets
        for entry in data["required"]:
            entry["sources"] = sources
        backend.serve(STATUS, data)
        result = run("status", "--repo", "acme/api", "--sha", POST_MERGE, "--json")
        assert (result.exit_code, _error(result)) == (1, INVALID_RESPONSE), sources[0][:20]
    # JSON nested deeper than Python reads.
    deep = b'{"extra":' + b"[" * 100000 + b"0" + b"]" * 100000 + b"}"
    monkeypatch.setattr(httpx.Client, "request", lambda *_, **__: httpx.Response(200, content=deep))
    result = run("status", "--repo", "acme/api", "--sha", POST_MERGE, "--json")
    assert (result.exit_code, _error(result)) == (1, INVALID_RESPONSE)


def test_status_retry_asks_about_the_same_commit_and_rules(backend: Backend, run: Runner) -> None:
    pending = _answer("pending", PRE_MERGE, "Still running.", [])
    pull = {
        "number": 8,
        "target": "head",
        "head_sha": PRE_MERGE,
        "merge_commit_sha": None,
        "base_branch": "release/v2",
    }
    backend.serve(
        STATUS,
        _asked(
            {
                **pending,
                "source": "pull_request_head",
                "pull_request": pull,
                "rules": {
                    **pending["rules"],
                    "branch": "release/v2",
                    "branch_source": "pull_request_base",
                },
            },
            8,
            "head",
        ),
    )
    by_pr = json.loads(
        run("status", "--repo", "acme/api", "--pr", "8", "--target", "head", "--json").output
    )
    # Pinned to the commit read and the PR's base, so a moved head can't change the answer.
    assert by_pr["error"]["recovery"] == (
        f"Run 'celesto ci status --repo acme/api --sha {PRE_MERGE} --branch release/v2' "
        "again when the checks finish."
    )
    backend.serve(
        STATUS,
        _asked(
            {
                **pending,
                "rules": {
                    **pending["rules"],
                    "branch": "release(v2)",
                    "branch_source": "requested",
                },
            },
            sha=PRE_MERGE,
            branch="release(v2)",
        ),
    )
    args = ["--sha", PRE_MERGE, "--branch", "release(v2)", "--json"]
    by_sha = json.loads(run("status", "--repo", "acme/api", *args).output)
    assert by_sha["error"]["recovery"] == (
        f"Run 'celesto ci status --repo acme/api --sha {PRE_MERGE} --branch 'release(v2)'' "
        "again when the checks finish."
    )
    assert backend.requests[-1]["query"]["branch"] == "release(v2)"
    # Text output gives the same command, on a line of its own: quoted, it would nest quotes.
    text = run("status", "--repo", "acme/api", "--sha", PRE_MERGE, "--branch", "release(v2)")
    assert (text.exit_code, text.output.splitlines()[-2:]) == (
        1,
        [
            "Run the command below again when the checks finish.",
            f"celesto ci status --repo acme/api --sha {PRE_MERGE} --branch 'release(v2)'",
        ],
    )


def test_status_shows_each_result_of_a_check_with_its_own_outcome(
    backend: Backend, run: Runner
) -> None:
    check = _required("build", "unknown", "success", 2)
    check["results"][0]["outcome"] = "passed"
    check["results"].append(
        {
            "kind": "status",
            "app_id": None,
            "app": None,
            "status": "failure",
            "conclusion": None,
            "outcome": "failed",
            "url": "https://ci.example.com/build",
            "attempts": 1,
            "earlier": [],
        }
    )
    check["note"] = "A commit status with this name is not passing."
    backend.serve(STATUS, _answer("indeterminate", POST_MERGE, "Can't tell.", [check]))
    lines = run("status", "--repo", "acme/api", "--sha", POST_MERGE).output.splitlines()
    table = lines[lines.index("") + 5 :][:4]
    assert table == [
        "REQUIRED CHECK  RESULT   FROM            LINK",
        "build           unknown",
        f"                passed   github-actions  {CHECKS_URL}2",
        "                failed   status          https://ci.example.com/build",
    ]


def test_status_keeps_a_failing_exit_code_when_the_reader_closes(
    backend: Backend, tmp_path: Path
) -> None:
    """`celesto ci status ... | head -0` must still fail a release script for a failed commit."""
    broken_sha = "a" * 40
    # An answer whose verdict isn't a string must fail quietly too, not crash on the closed pipe.
    broken = {**_asked(PASSED, sha=broken_sha), "sha": broken_sha, "verdict": ["passed"]}
    backend.answer(
        STATUS, lambda query: (200, broken) if query.get("sha") == broken_sha else _by_sha(query)
    )
    home = tmp_path / "home"
    (home / ".celesto").mkdir(parents=True)
    (home / ".celesto" / "credentials").write_text(_credentials.CREDENTIALS_PATH.read_text())
    env = {key: value for key, value in os.environ.items() if key != "CELESTO_API_KEY"}
    env["HOME"] = str(home)
    command = [
        sys.executable,
        "-c",
        "import sys; from celesto.cli.main import main; sys.exit(main())",
        "ci",
        "status",
        "--repo",
        "acme/api",
    ]
    codes = {}
    for name, sha, output in [
        ("failed", PRE_MERGE, []),
        ("passed", POST_MERGE, []),
        ("failed json", PRE_MERGE, ["--json"]),
        ("passed json", POST_MERGE, ["--json"]),
        ("broken json", broken_sha, ["--json"]),
    ]:
        read, write = os.pipe()
        os.close(read)  # The reader is gone before anything is written.
        try:
            process = subprocess.run(
                [*command, "--sha", sha, *output],
                stdout=write,
                stderr=subprocess.PIPE,
                env=env,
                timeout=60,
                check=False,
            )
        finally:
            os.close(write)
        codes[name] = process.returncode
        assert b"Traceback" not in process.stderr, (name, process.stderr)
    # The validated verdict decides the exit code, however far the output got.
    assert codes == {
        "failed": 1,
        "passed": 0,
        "failed json": 1,
        "passed json": 0,
        "broken json": 1,
    }


@pytest.mark.parametrize(
    ("verdict", "code"),
    [
        ("pending", "ci_pending"),
        ("no_run", "ci_no_run"),
        ("permission_denied", "ci_permission_denied"),
        ("indeterminate", "ci_indeterminate"),
    ],
)
def test_status_exits_non_zero_unless_ci_passed(
    backend: Backend, run: Runner, verdict: str, code: str
) -> None:
    answer = _answer(verdict, POST_MERGE, f"Why it is {verdict}.", [])
    backend.serve(STATUS, answer)
    human = run("status", "--repo", "acme/api", "--sha", POST_MERGE)
    assert human.exit_code == 1
    assert human.output.splitlines()[:2] == [f"CI: {verdict}", f"Why it is {verdict}."]
    result = run("status", "--repo", "acme/api", "--sha", POST_MERGE, "--json")
    payload = json.loads(result.output)
    assert (result.exit_code, payload["ok"], payload["data"]) == (1, False, answer)
    expected: dict[str, Any] = {"code": code, "message": f"Why it is {verdict}."}
    again = f"celesto ci status --repo acme/api --sha {POST_MERGE} --branch main"
    if verdict == "pending":
        expected["recovery"] = f"Run '{again}' again when the checks finish."
    if verdict == "indeterminate":
        expected["recovery"] = f"Run '{again}' again in a minute."
        assert human.output.splitlines()[-2:] == ["Run the command below again in a minute.", again]
    assert payload["error"] == expected


def test_status_resolves_a_pull_request_only_to_the_named_target(
    backend: Backend, run: Runner, capsys: pytest.CaptureFixture[str]
) -> None:
    pull = {
        "number": 8,
        "target": "merged",
        "state": "merged",
        "head_sha": PRE_MERGE,
        "merge_commit_sha": POST_MERGE,
        "base_branch": "main",
        "url": "https://github.com/acme/api/pull/8",
        "head_moved_to": None,
    }
    merged = {
        **PASSED,
        "requested": {"sha": None, "pull_request": 8, "target": "merged", "branch": None},
        "source": "pull_request_merge_commit",
        "pull_request": pull,
        "rules": {**PASSED["rules"], "branch_source": "pull_request_base"},
    }
    backend.serve(STATUS, merged)
    result = run("status", "--repo", "acme/api", "--pr", "8", "--target", "merged")
    assert result.exit_code == 0, result.output
    assert f"Commit:      {POST_MERGE} (merge commit of pull request #8)" in result.output
    assert "Rules:       main (pull request base): rulesets 77" in result.output
    assert "PR:          https://github.com/acme/api/pull/8" in result.output
    assert backend.requests[-1]["query"] == {
        "repository": "acme/api",
        "pull_request": "8",
        "target": "merged",
    }

    backend.serve(
        STATUS,
        {"detail": {"error_code": "pull_request_not_merged", "message": "server text"}},
        409,
    )
    not_merged = (
        "Pull request #7 in acme/api is not merged, so it has no merge commit. "
        "Run 'celesto ci status --repo acme/api --pr 7 --target head' for its head commit."
    )
    assert _error(
        run("status", "--repo", "acme/api", "--pr", "7", "--target", "merged", "--json")
    ) == {"code": "pull_request_not_merged", "message": not_merged}
    _says_in_a_terminal(
        capsys, ["status", "--repo", "acme/api", "--pr", "7", "--target", "merged"], not_merged
    )


@pytest.mark.parametrize(
    ("status", "detail", "code", "message"),
    [
        (
            404,
            {"error_code": "repository_not_found", "message": "server text"},
            "repository_not_found",
            "acme/api is not a repository your Celesto organization runs on Celesto CI. "
            "Run 'celesto ci jobs list' to see your jobs and their repositories.",
        ),
        (
            404,
            {
                "error_code": "repository_renamed",
                "message": "server text",
                "repository": "acme/api-v2",
            },
            "repository_renamed",
            "acme/api is now acme/api-v2 on GitHub. "
            f"Run 'celesto ci status --repo acme/api-v2 --sha {POST_MERGE}'.",
        ),
        (
            404,
            {
                "error_code": "repository_renamed",
                "message": "server text",
                "repository": "dev_acme/api-v2",
            },
            "repository_renamed",
            "acme/api is now dev_acme/api-v2 on GitHub. "
            f"Run 'celesto ci status --repo dev_acme/api-v2 --sha {POST_MERGE}'.",
        ),
        (
            404,
            {
                "error_code": "repository_renamed",
                "message": "server text",
                "repository": "x; rm -rf /",
            },
            "repository_renamed",
            "acme/api has a new name on GitHub. "
            "Run 'celesto ci status' again with --repo set to its new name.",
        ),
        (
            404,
            {"error_code": "commit_not_found", "message": "server text"},
            "commit_not_found",
            f"Commit {POST_MERGE} was not found in acme/api on GitHub. "
            "Push it, or run 'git rev-parse HEAD' to get the SHA of your checked-out commit.",
        ),
        (
            429,
            {"error_code": "rate_limited", "message": "server text"},
            "rate_limited",
            "Too many CI status checks for your organization in the last minute. "
            f"In a minute, run 'celesto ci status --repo acme/api --sha {POST_MERGE}' again.",
        ),
        (
            503,
            {"error_code": "github_rate_limited", "message": "server text"},
            "github_rate_limited",
            "GitHub's rate limit for Celesto CI is used up. "
            f"Run 'celesto ci status --repo acme/api --sha {POST_MERGE}' again in a few minutes.",
        ),
        (
            503,
            {"error_code": "github_rate_limited", "message": "server text", "retry_after": 120},
            "github_rate_limited",
            "GitHub's rate limit for Celesto CI is used up. "
            f"Run 'celesto ci status --repo acme/api --sha {POST_MERGE}' again in 120 seconds.",
        ),
        (
            503,
            {"error_code": "github_quota_reserved", "message": "server text", "retry_after": 900},
            "github_quota_reserved",
            "Celesto keeps half of this hour's GitHub requests for Celesto CI for your CI runners, "
            "and too few others remain to answer. "
            f"Run 'celesto ci status --repo acme/api --sha {POST_MERGE}' again in 900 seconds.",
        ),
        (
            503,
            {
                "error_code": "github_requests_uncounted",
                "message": "server text",
                "retry_after": 60,
            },
            "github_requests_uncounted",
            "Celesto couldn't count its GitHub requests just now, so it stopped before using "
            "requests kept for your CI runners. "
            f"Run 'celesto ci status --repo acme/api --sha {POST_MERGE}' again in 60 seconds.",
        ),
        (
            504,
            {"error_code": "github_timeout", "message": "server text"},
            "github_timeout",
            "GitHub took too long to list this commit's checks. In a minute, run "
            f"'celesto ci status --repo acme/api --sha {POST_MERGE}' again.",
        ),
        (
            403,
            {"error_code": "api_key_endpoint_not_allowed", "message": "server text"},
            "api_key_endpoint_not_allowed",
            "This API key can't read CI status. "
            "Run 'celesto auth login' with your dashboard's default API key.",
        ),
        (
            502,
            "GitHub access is unavailable. Check the App installation.",
            "github_access_denied",
            "Celesto's GitHub App can't read this repository. "
            "Check its installation in your GitHub organization's settings.",
        ),
        (
            404,
            "Not Found",
            "ci_status_unavailable",
            "This Celesto server can't check CI for a commit yet. "
            "Check the commit on GitHub, or retry after Celesto updates.",
        ),
    ],
)
def test_status_errors_say_what_to_do(
    backend: Backend,
    run: Runner,
    capsys: pytest.CaptureFixture[str],
    status: int,
    detail: Any,
    code: str,
    message: str,
) -> None:
    backend.serve(STATUS, {"detail": detail}, status)
    assert _error(run("status", "--repo", "acme/api", "--sha", POST_MERGE, "--json")) == {
        "code": code,
        "message": message,
    }
    _says_in_a_terminal(capsys, ["status", "--repo", "acme/api", "--sha", POST_MERGE], message)


def test_status_names_a_pull_requests_missing_commit_and_unreadable_rules(
    backend: Backend, run: Runner, capsys: pytest.CaptureFixture[str]
) -> None:
    backend.serve(
        STATUS, {"detail": {"error_code": "commit_not_found", "message": "server text"}}, 404
    )
    by_pr = run("status", "--repo", "acme/api", "--pr", "8", "--target", "head", "--json")
    missing = (
        "The commit pull request #8 resolves to was not found in acme/api on GitHub. "
        "Give the exact commit with "
        "'celesto ci status --repo acme/api --sha <sha> --branch <base-branch>'."
    )
    assert _error(by_pr) == {"code": "commit_not_found", "message": missing}
    _says_in_a_terminal(
        capsys, ["status", "--repo", "acme/api", "--pr", "8", "--target", "head"], missing
    )
    # The commit the pull request resolved to and the base branch, when the backend names them
    # for this request.
    request: dict[str, Any] = {"sha": None, "pull_request": 8, "target": "head", "branch": None}
    named = {
        "error_code": "commit_not_found",
        "message": "server text",
        "repository": "Acme/API",
        "pull_request": 8,
        "target": "head",
        "sha": PRE_MERGE,
        "requested": request,
    }
    backend.serve(STATUS, {"detail": {**named, "branch": "release/a'b$1"}}, 404)
    by_pr = run("status", "--repo", "acme/api", "--pr", "8", "--target", "head", "--json")
    exact = f"celesto ci status --repo acme/api --sha {PRE_MERGE} --branch 'release/a'\"'\"'b$1'"
    assert _error(by_pr) == {
        "code": "commit_not_found",
        "message": f"Commit {PRE_MERGE}, which pull request #8 resolves to, was not found in "
        f"acme/api on GitHub. Check it again by its SHA once GitHub lists it with '{exact}'.",
    }
    # Not a full SHA, a branch Git refuses, another branch than the one asked for, or another
    # request's commit (repository, pull request or target): placeholders.
    for detail, asked in (
        ({**named, "sha": PRE_MERGE[:7], "branch": "main"}, []),
        ({**named, "branch": "a..b"}, []),
        ({**named, "branch": "main"}, ["--branch", "release/v2"]),
        ({**named, "branch": "main", "repository": "acme/web"}, []),
        ({**named, "branch": "main", "repository": None}, []),
        ({**named, "branch": "main", "pull_request": 9}, []),
        ({**named, "branch": "main", "pull_request": "8"}, []),
        ({**named, "branch": "main", "pull_request": True}, []),
        ({**named, "branch": "main", "target": "merged"}, []),
        ({key: value for key, value in named.items() if key != "target"} | {"branch": "main"}, []),
        # An answer to another request: one that asked for a branch, or none at all.
        (
            {
                **named,
                "branch": "release/v2",
                "requested": {**request, "branch": "release/v2"},
            },
            [],
        ),
        (
            {**named, "branch": "main", "requested": {**request, "pull_request": True}},
            [],
        ),
        ({**named, "branch": "main", "requested": {**request, "extra": 1}}, []),
        (
            {key: value for key, value in named.items() if key != "requested"} | {"branch": "main"},
            [],
        ),
    ):
        backend.serve(STATUS, {"detail": detail}, 404)
        by_pr = run(
            "status", "--repo", "acme/api", "--pr", "8", "--target", "head", *asked, "--json"
        )
        assert "--sha <sha>" in _error(by_pr)["message"], detail
    # Rules GitHub refused to show are unknown, not "no required checks".
    denied = _answer(
        "permission_denied",
        POST_MERGE,
        "Celesto's GitHub App can't read branch rulesets in acme/api (metadata:read).",
        [],
        rules={
            "branch": "main",
            "branch_source": "default_branch",
            "rulesets": [],
            "branch_protection": False,
            "status": "permission_denied",
        },
    )
    backend.serve(STATUS, denied)
    text = run("status", "--repo", "acme/api", "--sha", POST_MERGE)
    assert text.exit_code == 1
    assert "Rules:       main (default branch): unavailable (permission denied)" in text.output


def test_status_strips_control_characters_from_github_names(backend: Backend, run: Runner) -> None:
    answer = _answer(
        "failed",
        PRE_MERGE,
        "1 of 1 required checks failed for 1111111 in acme/api: \x1b[2Jtests.",
        [
            {
                **_required("\x1b]0;owned\x07tests\r", "failed", "failure", 1),
                "outcome": "\x1b[2Jfailed",
            }
        ],
        warnings=["\x1b[31mred\x1b[0m"],
    )
    backend.serve(STATUS, answer)
    result = run("status", "--repo", "acme/api", "--sha", PRE_MERGE)
    assert result.exit_code == 1
    assert "\x1b" not in result.output and "\r" not in result.output and "\x07" not in result.output
    assert "Warning: [31mred[0m" in result.output


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--sha", "main"], "--sha must be the full 40-character commit SHA"),
        (["--sha", "0e111dd"], "--sha must be the full 40-character commit SHA"),
        (
            ["--sha", POST_MERGE, "--pr", "8", "--target", "head"],
            "Give either --sha SHA or --pr NUMBER",
        ),
        (["--pr", "8"], "--pr needs --target head"),
        (["--sha", POST_MERGE, "--target", "head"], "--target only applies with --pr"),
        (["--pr", "8", "--target", "test-merge"], "'test-merge' is not one of 'head', 'merged'"),
        (["--sha", POST_MERGE, "--branch", " "], "--branch needs a branch name"),
        ([], "Give either --sha SHA or --pr NUMBER"),
    ],
)
def test_status_refuses_anything_but_one_exact_commit_before_asking(
    backend: Backend, capsys: pytest.CaptureFixture[str], args: list[str], message: str
) -> None:
    capsys.readouterr()
    assert main(["ci", "status", "--repo", "acme/api", *args, "--json"]) == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["command"] == "ci.status"
    assert message in payload["error"]["message"]
    assert payload["error"]["recovery"] == "Run 'celesto ci status --help' for usage."
    assert backend.requests == []


def test_status_refuses_a_repository_that_is_not_owner_slash_name(
    backend: Backend, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()
    assert main(["ci", "status", "--repo", "acme", "--sha", POST_MERGE, "--json"]) == 2
    assert (
        "--repo must be OWNER/REPO, for example acme/api."
        in json.loads(capsys.readouterr().out)["error"]["message"]
    )
    assert backend.requests == []


def test_status_runs_as_the_installed_command(backend: Backend, tmp_path: Path) -> None:
    """`celesto ci status` in a real process, the way a release script calls it."""
    backend.answer(STATUS, _by_sha)
    home = tmp_path / "home"
    (home / ".celesto").mkdir(parents=True)
    (home / ".celesto" / "credentials").write_text(_credentials.CREDENTIALS_PATH.read_text())
    env = {key: value for key, value in os.environ.items() if key != "CELESTO_API_KEY"}
    env["HOME"] = str(home)
    command = [
        sys.executable,
        "-c",
        "import sys; from celesto.cli.main import main; sys.exit(main())",
    ]
    passed = subprocess.run(
        [*command, "ci", "status", "--repo", "acme/api", "--sha", POST_MERGE],
        capture_output=True, text=True, env=env, timeout=60, check=False,
    )  # fmt: skip
    failed = subprocess.run(
        [*command, "ci", "status", "--repo", "acme/api", "--sha", PRE_MERGE, "--json"],
        capture_output=True, text=True, env=env, timeout=60, check=False,
    )  # fmt: skip
    assert (passed.returncode, passed.stdout.splitlines()[0]) == (0, "CI: passed"), passed.stderr
    assert (failed.returncode, json.loads(failed.stdout)["data"]["verdict"]) == (1, "failed")


def test_status_refuses_a_pass_its_own_checks_counts_rules_or_links_contradict(
    backend: Backend, run: Runner
) -> None:
    def refused(answer: dict[str, Any]) -> bool:
        backend.serve(STATUS, answer)
        return _error(run("status", "--repo", "acme/api", "--sha", POST_MERGE, "--json")) == (
            INVALID_RESPONSE
        )

    checks = PASSED["checks"]
    tests = checks[0]
    # A failing result of a required check's name and app that the answer doesn't mark required.
    unmarked = [*checks, {**tests, "outcome": "failed", "conclusion": "failure", "required": False}]
    # A failing commit status or check run named like a check required from one app: GitHub doesn't
    # say which app posted the status, and the run names no app, so either may be that app's.
    status = {**tests, "kind": "status", "name": "TESTS", "app_id": None, "app": None}
    status.update(status="failure", conclusion=None, outcome="failed", required=False)
    appless = {**tests, "app_id": None, "app": None, "outcome": "failed", "conclusion": "failure"}
    # A passing result a required check counts that the answer doesn't mark required either.
    passing = [*checks, {**tests, "url": "https://github.com/acme/api/runs/99", "required": False}]
    for listed in (unmarked, passing, [*checks, status], [*checks, {**appless, "required": False}]):
        assert refused({**PASSED, "checks": listed, "counts": _counts(listed)}), listed[-1]
    for answer in (
        # Counts of each kind below or, with nothing left out, above the checks listed.
        {**PASSED, "counts": {**PASSED["counts"], "check_runs": 0, "statuses": 0}},
        {**PASSED, "counts": {**PASSED["counts"], "check_runs": 2}},
        {
            **PASSED,
            "counts": {**PASSED["counts"], "check_runs": PASSED["counts"]["check_runs"] + 1},
        },
        {**PASSED, "counts": {**PASSED["counts"], "statuses": PASSED["counts"]["statuses"] + 1}},
        # Required checks from no ruleset or branch protection the rules name.
        {**PASSED, "rules": {**PASSED["rules"], "rulesets": [], "branch_protection": False}},
        {**PASSED, "rules": {**PASSED["rules"], "rulesets": [78]}},
        {**PASSED, "required": [{**PASSED["required"][0], "sources": []}, PASSED["required"][1]]},
        {
            **PASSED,
            "required": [
                {**PASSED["required"][0], "sources": ["branch protection"]},
                PASSED["required"][1],
            ],
        },
        # Links to another commit, pull request or repository.
        {
            **PASSED,
            "links": {k: v.replace(POST_MERGE, PRE_MERGE) for k, v in PASSED["links"].items()},
        },
        {**PASSED, "checks": [{**tests, "url": "https://github.com/beta/app/runs/13"}, checks[1]]},
        # A pull request on an answer about a SHA.
        {**PASSED, "pull_request": {"number": 7, "target": "head", "head_sha": PRE_MERGE}},
    ):
        assert refused(answer), answer
    # Text that can't be written out is never written, as text or JSON.
    backend.serve(STATUS, {**PASSED, "summary": "invalid \ud800"})
    for args in ((), ("--json",)):
        broken = run("status", "--repo", "acme/api", "--sha", POST_MERGE, *args)
        assert broken.exit_code == 1, broken.output
    assert _error(broken) == INVALID_RESPONSE


def test_status_accepts_branches_named_like_head_but_not_head(
    backend: Backend, run: Runner
) -> None:
    """Git refuses only the branch `HEAD` itself."""
    for branch in ("HEADS", "x/HEAD", "head"):
        data = copy.deepcopy(PASSED)
        data["rules"] = {**data["rules"], "branch": branch, "branch_source": "requested"}
        data["requested"] = {**data["requested"], "branch": branch}
        backend.serve(STATUS, data)
        args = ["--sha", POST_MERGE, "--branch", branch, "--json"]
        result = run("status", "--repo", "acme/api", *args)
        assert result.exit_code == 0, (branch, result.output)


@pytest.mark.parametrize(
    "value",
    [
        "glpat-" + "x" * 20,
        "gloas-" + "x" * 20,
        "xoxb-" + "1" * 10,
        "xapp-" + "1-A0000000000-1000000000000-" + "a" * 64,
        "AKIA" + "A" * 16,
        "ASIA" + "B" * 16,
        "AIza" + "x" * 35,
        "npm_" + "a" * 36,
        "pypi-" + "x" * 50,
        "sk_live_" + "a" * 16,
        "rk_test_" + "a" * 16,
        "ATATT" + "x" * 20,
        "ATBB" + "x" * 20,
        "CCIPAT_" + "x" * 20,
        "bkua_" + "a" * 20,
        "build-" + "glpat-" + "x" * 20,
        "cel_pat_" + "Ab9_-" * 17 + "x",
        "cel_oat_" + "Ab9_-" * 12 + "xyzw",
        "cel_ort_" + "Ab9_-" * 12 + "xyzw",
    ],
)
def test_status_refuses_a_status_link_holding_a_token_the_backend_hides(
    backend: Backend, run: Runner, value: str
) -> None:
    """The backend never shows a status link holding a token of GitHub, GitLab, Slack (an
    app-level token too), AWS, Google, npm, PyPI, Stripe, Atlassian, CircleCI, Buildkite or
    Celesto (an API key or OAuth token) by its documented prefix, also after other text: an
    answer showing one is not the backend's."""
    data = _two_status_rules(["0", "1"], ["0", "1"])
    for item in [data["checks"][0], *(entry["results"][0] for entry in data["required"])]:
        item["url"] = f"https://ci.example.com/download/{value}"
    assert _verdict(backend, run, data) == (1, "cloud_invalid_response")


@pytest.mark.parametrize(
    "value", ["glossary-" + "x" * 20, "npm_install", "skeleton_live_x", "cel_patch_" + "x" * 20]
)
def test_status_accepts_a_status_link_with_words_like_token_prefixes(
    backend: Backend, run: Runner, value: str
) -> None:
    data = _two_status_rules(["0", "1"], ["0", "1"])
    for item in [data["checks"][0], *(entry["results"][0] for entry in data["required"])]:
        item["url"] = f"https://ci.example.com/download/{value}"
    assert _verdict(backend, run, data) == (0, "passed")


@pytest.mark.parametrize(
    "where",
    ["result's app id", "result's app name", "listed status's app id", "listed app on both"],
)
def test_status_refuses_a_commit_status_naming_an_app(
    backend: Backend, run: Runner, where: str
) -> None:
    """GitHub doesn't say which app posted a commit status, and the backend names none for one:
    a status result or listed status naming an app is not the backend's."""
    data = _two_status_rules(["0", "1"], ["0", "1"])
    result, listed = data["required"][0]["results"][0], data["checks"][0]
    if where == "result's app id":
        result["app_id"] = 15368
    elif where == "result's app name":
        result["app"] = "github-actions"
    elif where == "listed status's app id":
        listed["app_id"] = 999
    else:
        for item in [listed, *(entry["results"][0] for entry in data["required"])]:
            item.update(app_id=999, app="other-ci")
    assert _verdict(backend, run, data) == (1, "cloud_invalid_response")


def test_status_refuses_two_listed_statuses_with_one_context(backend: Backend, run: Runner) -> None:
    """GitHub keeps one status per context and the backend lists each once: "lint" twice is not
    its answer, while "lint" beside "Lint" is."""
    data = _two_status_rules(["0", "1"], ["0", "1"])
    assert _verdict(backend, run, data) == (0, "passed")
    data["checks"][1]["name"] = "lint"
    assert _verdict(backend, run, data) == (1, "cloud_invalid_response")


@pytest.mark.parametrize(
    ("app_id", "app", "verdict"),
    [
        (None, None, "cloud_invalid_response"),
        (None, "github-actions", "passed"),
    ],
)
def test_status_refuses_a_same_name_check_run_naming_no_app_beside_a_pinned_rule(
    backend: Backend, run: Runner, app_id: Any, app: Any, verdict: str
) -> None:
    """The backend can't tell whose a same-name check run naming no app (neither id nor name) is,
    so it never passes the pinned rule beside one; a run named by its app's name alone may pass."""
    data = copy.deepcopy(PASSED)
    data["checks"].append(
        dict(data["checks"][0], app_id=app_id, app=app, url=f"{CHECKS_URL}99", required=False)
    )
    data["counts"] = _counts(data["checks"])
    assert _verdict(backend, run, data)[1] == verdict


def _optional(kind: str, name: str, app_id: Any, url: str, outcome: str) -> dict[str, Any]:
    """A listed check no required check counts, as the backend lists it."""
    status = kind == "status"
    return {
        "name": name,
        "kind": kind,
        "app_id": None if status else app_id,
        "app": "github-actions" if not status and app_id == 15368 else None,
        "status": {"passed": "success", "failed": "failure"}[outcome] if status else "completed",
        "conclusion": None if status else {"passed": "success", "failed": "failure"}[outcome],
        "outcome": outcome,
        "note": None,
        "url": url,
        "started_at": "2026-12-21T10:00:00Z",
        "completed_at": "2026-12-21T10:05:00Z",
        "attempts": 1,
        "earlier": [],
        "required": False,
    }


@pytest.mark.parametrize(
    ("first", "second", "verdict"),
    [
        (("status", "docs", None), ("status", "docs", None), "cloud_invalid_response"),
        (("check_run", "docs", 999), ("check_run", "docs", 999), "cloud_invalid_response"),
        (("check_run", "docs", None), ("check_run", "docs", None), "cloud_invalid_response"),
        (("status", "docs", None), ("status", "Docs", None), "passed"),
        (("check_run", "docs", 999), ("check_run", "docs", 15368), "passed"),
        (("status", "docs", None), ("check_run", "docs", None), "passed"),
    ],
)
def test_status_refuses_two_checks_listed_as_one_context_also_when_no_rule_counts_them(
    backend: Backend,
    run: Runner,
    first: tuple[str, str, Any],
    second: tuple[str, str, Any],
    verdict: str,
) -> None:
    """The backend lists each status context once and each check run's check (name and app) once,
    required or not: two "docs" statuses, or two "docs" check runs of one app, are not its
    answer. Names that differ in case, two apps, or a status and a check run of one name are two
    contexts."""
    data = copy.deepcopy(PASSED)
    for index, (kind, name, app_id) in enumerate([first, second]):
        url = (
            f"{CHECKS_URL}{90 + index}"
            if kind == "check_run"
            else f"https://ci.example.com/{index}"
        )
        data["checks"].append(_optional(kind, name, app_id, url, "passed"))
    data["counts"] = _counts(data["checks"])
    assert _verdict(backend, run, data)[1] == verdict


@pytest.mark.parametrize("name", [" ", "\u3000", "\t"])
@pytest.mark.parametrize("kind", ["status", "check_run"])
def test_status_refuses_a_listed_check_whose_name_is_blank(
    backend: Backend, run: Runner, kind: str, name: str
) -> None:
    """The backend lists no check or status whose name is blank, required or not, passed or
    failed."""
    for outcome in ("passed", "failed"):
        data = copy.deepcopy(PASSED)
        url = f"{CHECKS_URL}99" if kind == "check_run" else "https://ci.example.com/blank"
        data["checks"].append(_optional(kind, "docs", 999, url, outcome))
        data["counts"] = _counts(data["checks"])
        assert _verdict(backend, run, data) == (0, "passed")
        data["checks"][-1]["name"] = name
        assert _verdict(backend, run, data) == (1, "cloud_invalid_response")


# A made-up incoming webhook path, built in parts so secret scanners don't read it as a real one.
_SLACK_HOOK = "/services/" + "T00000000/" + "B00000000/" + "X" * 24


@pytest.mark.parametrize(
    ("link", "shown"),
    [
        (f"https://hooks.slack.com{_SLACK_HOOK}", False),
        (f"https://hooks.slack-gov.com{_SLACK_HOOK}", False),
        ("https://hooks.zapier.com/hooks/catch/123456/abcdef/", False),
        ("https://acme.webhook.office.com/webhookb2/0000-1111/IncomingWebhook/2222/3333", False),
        ("https://outlook.office.com/webhook/0000-1111/IncomingWebhook/2222/3333", False),
        ("https://discord.com/api/webhooks/123456789/abcdefghijklmnop", False),
        ("https://discordapp.com/api/v10/webhooks/123456789/abcdefghijklmnop", False),
        ("https://discord.com/api/%77ebhooks/123456789/abcdefghijklmnop", False),
        ("https://discord.com/channels/123/456", True),
        ("https://outlook.office.com/mail/inbox", True),
        # Named inside a CI link's path, raw or percent-encoded once or twice.
        (
            "https://ci.example.com/redirect/https%3A%2F%2Fhooks.slack.com%2Fservices%2FT0%2FB0",
            False,
        ),
        ("https://ci.example.com/redirect/https://hooks.zapier.com/hooks/catch/1/a", False),
        (
            "https://ci.example.com/redirect/https%253A%252F%252FHOOKS.SLACK-GOV.COM%252Fservices",
            False,
        ),
        ("https://ci.example.com/go/discord.com/api/v10/webhooks/123/abc", False),
        ("https://ci.example.com/go/acme.webhook.office.com/webhookb2/0000", False),
        ("https://ci.example.com/go/outlook.office.com:443/webhook/0000", False),
        ("https://ci.example.com/go/discord.com/channels/123/456", True),
        ("https://ci.example.com/go/myhooks.slack.com/builds/1", True),
        # After a dotted path segment, which reads as a host name too.
        ("https://ci.example.com/v1.2/go/https://hooks.zapier.com/hooks/catch/123/abc", False),
        ("https://ci.example.com/v1.2/go/discord.com/api/webhooks/1/a", False),
        ("https://ci.example.com/v1.2/go/discord.com/channels/123/456", True),
        # With a trailing dot, the same host.
        ("https://ci.example.com/go/https://discord.com./api/webhooks/123/abc", False),
        ("https://ci.example.com/go/https://outlook.office.com.:443/webhook/123/abc", False),
        ("https://ci.example.com/go/https://discord.com./channels/123/456", True),
        # A self-hosted incoming webhook on any host (Mattermost's, Rocket.Chat's), also named
        # inside a path; a hooks page without a key is shown.
        ("https://chat.example.org/hooks/abcdefghijklmnopqrstuvwxyz", False),
        ("https://chat.example.org/HOOKS/AbCdEfGhIjKlMnOpQ/abcdefghijklmnopqrstuvwxyz0123", False),
        (
            "https://ci.example.com/go/https%3A%2F%2Fchat.example.org%2Fhooks%2Fabcdefghijklmnop",
            False,
        ),
        # However the key ends (an encoded query or fragment, a file name), after any slashes.
        (
            "https://ci.example.com/go/https%3A%2F%2Fchat.example.org%2Fhooks%2Fabcdefghijklmnop%3Fx%3D1",
            False,
        ),
        (
            "https://ci.example.com/go/https%3A%2F%2Fchat.example.org%2Fhooks%2Fabcdefghijklmnop%23build",
            False,
        ),
        ("https://ci.example.com/go/https%3A%2F%2Fchat%2Fhooks%2Fabcdefghijklmnop%23build", False),
        ("https://chat.example.org/hooks/abcdefghijklmnopqrstuvwxyz.json", False),
        ("https://chat.example.org/hooks//abcdefghijklmnopqrstuvwxyz", False),
        # Discord's after repeated slashes, raw or nested; a token as a host name; a Telegram
        # bot's token.
        ("https://discord.com/api//webhooks/123456789/abcdefghijklmnop", False),
        (
            "https://ci.example.com/go/https://discord.com//api/v10/webhooks/123456789/abcdefghijklmnop",
            False,
        ),
        ("https://glpat-abcdefghijklmnopqrstuvwxyz.build.example.org/result", False),
        (
            "https://api.telegram.org/bot123456789:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA/sendMessage",
            False,
        ),
        ("https://ci.example.com/hooks/lint/42", True),
    ],
)
def test_status_refuses_a_status_link_to_an_incoming_webhook(
    backend: Backend, run: Runner, link: str, shown: bool
) -> None:
    """The backend never shows a link to an incoming webhook, which lets anyone post with the link
    alone, also through a CI server's redirect: an answer showing one, on a required result or a
    listed status, is not the backend's."""
    data = _two_status_rules(["0", "1"], ["0", "1"])
    for item in [data["checks"][0], *(entry["results"][0] for entry in data["required"])]:
        item["url"] = link
    assert _verdict(backend, run, data) == (
        (0, "passed") if shown else (1, "cloud_invalid_response")
    )
    if not shown:
        data = copy.deepcopy(PASSED)
        data["checks"].append(_optional("status", "docs", None, link, "passed"))
        data["counts"] = _counts(data["checks"])
        assert _verdict(backend, run, data) == (1, "cloud_invalid_response")


@pytest.mark.parametrize(
    ("app_id", "app", "code"),
    [
        (999, "other-ci", (1, "cloud_invalid_response")),
        (None, "other-ci", (1, "cloud_invalid_response")),
        (None, "github-actions", (0, "passed")),
    ],
)
def test_status_refuses_a_rerun_from_an_app_other_than_github_actions(
    backend: Backend, run: Runner, app_id: Any, app: str, code: tuple[int, str]
) -> None:
    """Only GitHub Actions' check runs are ordered by attempt, so only its result may say an
    earlier failure was replaced by a rerun; another app's two results are never a pass."""
    data = copy.deepcopy(PASSED)
    entry = data["required"][0]
    entry["app_id"] = app_id
    for item in (entry["results"][0], data["checks"][0]):
        item.update(app_id=app_id, app=app)
    data["warnings"] = []
    assert data["required"][0]["results"][0]["attempts"] == 2
    assert _verdict(backend, run, data) == code


def test_status_refuses_a_required_check_listed_twice(backend: Backend, run: Runner) -> None:
    """The backend lists each required check (name and app id) once: two entries for one are
    no pass, even when the listed checks and counts are unchanged."""
    data = copy.deepcopy(PASSED)
    data["required"].append(copy.deepcopy(data["required"][0]))
    assert _verdict(backend, run, data) == (1, "cloud_invalid_response")


@pytest.mark.parametrize(
    "path",
    [
        "/a/%2e%2e/api/v10/webhooks/123456789/abcdefghijklmnop",
        "/a/../api/webhooks/123456789/abcdefghijklmnop",
        "/a/.%2E/ci/lint",
        "/./ci/lint",
    ],
)
def test_status_refuses_a_status_link_with_a_dot_segment(
    backend: Backend, run: Runner, path: str
) -> None:
    """A browser resolves `.` and `..` segments, so the page a link opens isn't the path the
    backend checked; it hides such links, and a pass with one is refused."""
    data = _two_status_rules(["0", "1"], ["0", "1"])
    for item in [data["checks"][0], *(entry["results"][0] for entry in data["required"])]:
        item["url"] = f"https://discord.com{path}"
    assert _verdict(backend, run, data) == (1, "cloud_invalid_response")
    # Dots inside a segment are no dot segment.
    for item in [data["checks"][0], *(entry["results"][0] for entry in data["required"])]:
        item["url"] = "https://ci.example.com/builds/v1.2..3/.well/lint"
    assert _verdict(backend, run, data) == (0, "passed")


@pytest.mark.parametrize(
    ("args", "command"),
    [
        ((), "celesto ci status --repo acme/api --sha <sha> --branch <base-branch>"),
        (("--branch", "fix$x"), "celesto ci status --repo acme/api --sha <sha> --branch 'fix$x'"),
    ],
)
def test_status_gives_a_missing_pull_request_the_exact_commit_command(
    backend: Backend, run: Runner, args: tuple[str, ...], command: str
) -> None:
    """A pull request that isn't found can still be checked by its commit: the command keeps the
    branch asked for, or names the pull request's base branch, whose required checks apply."""
    backend.serve(STATUS, {"detail": {"error_code": "pull_request_not_found"}}, 404)
    ran = run("status", "--repo", "acme/api", "--pr", "7", "--target", "head", *args, "--json")
    assert _error(ran) == {
        "code": "pull_request_not_found",
        "message": f"Pull request #7 was not found in acme/api. Check its number, "
        f"or check the exact commit with '{command}'.",
    }


def test_status_shows_rules_it_could_not_read_whole(backend: Backend, run: Runner) -> None:
    """Rules the backend couldn't read whole are never shown as requiring no checks."""
    data = _answer("indeterminate", POST_MERGE, "Celesto couldn't read the branch's rules.", [])
    data["rules"].update(rulesets=[], branch_protection=False, status="incomplete")
    data["incomplete"] = ["the required checks of branch main changed while Celesto read them"]
    backend.serve(STATUS, data)
    ran = run("status", "--repo", "acme/api", "--sha", POST_MERGE)
    rules = next(line for line in ran.output.splitlines() if line.startswith("Rules:"))
    assert rules == "Rules:       main (default branch): not read whole"
    data["rules"].update(rulesets=[77], branch_protection=True)
    backend.serve(STATUS, data)
    ran = run("status", "--repo", "acme/api", "--sha", POST_MERGE)
    rules = next(line for line in ran.output.splitlines() if line.startswith("Rules:"))
    assert rules.endswith(": rulesets 77; branch protection; not read whole")


@pytest.mark.parametrize("name", ["acme/api", "Acme/Api"])
def test_status_shows_one_command_for_a_pull_request_it_cant_read_on_a_branch_with_a_control(
    backend: Backend, run: Runner, name: str
) -> None:
    """Git allows a C1 control (U+0085) in a branch. The backend's summary quotes it for a shell,
    under the repository's name as GitHub gives it (in other capitals than asked, say); a terminal
    never shows it raw, nor without it (another branch): the summary and the line below give the
    same command, the character as its UTF-8 bytes."""
    branch = "a\u0085b"
    summary = (
        f"Celesto's GitHub App can't read pull request #7 in {name}: it does not have the Pull "
        "requests: read permission. Check the exact commit instead, by its full SHA (sha in place "
        f"of pull_request and target); from the CLI: celesto ci status --repo {name} --sha <sha> "
        f"--branch '{branch}'"
    )
    answer = _answer(
        "permission_denied",
        None,
        summary,
        [],
        source="pull_request_head",
        rules=None,
        permission={"needed": "pull_requests:read", "reading": "pull request #7"},
    )
    answer["repository"] = name
    backend.serve(STATUS, _asked(answer, 7, "head", branch))
    args = ["--pr", "7", "--target", "head", "--branch", branch]
    text = run("status", "--repo", "acme/api", *args)
    command = r"celesto ci status --repo acme/api --sha <sha> --branch $'a\xc2\x85b'"
    assert text.exit_code == 1
    assert f"from the CLI: {command}" in text.output
    assert text.output.splitlines()[-1] == command
    assert "--branch 'ab'" not in text.output and "\u0085" not in text.output
    # JSON keeps the backend's summary as it is.
    data = json.loads(run("status", "--repo", "acme/api", *args, "--json").output)
    assert data["data"]["summary"] == summary


@pytest.mark.parametrize("warnings", [[], None])
def test_status_shows_a_moved_pull_request_head_whatever_the_warnings_say(
    backend: Backend, run: Runner, warnings: Any
) -> None:
    """A pull request's head that moved while the checks were read is shown from the answer's
    own field, with or without the warning; a moved head that isn't another full SHA is
    refused."""
    data = _asked(copy.deepcopy(PASSED), 7, "head")
    data["source"] = "pull_request_head"
    data["rules"]["branch_source"] = "pull_request_base"
    data["pull_request"] = {
        "number": 7,
        "state": "open",
        "target": "head",
        "head_sha": POST_MERGE,
        "head_moved_to": PRE_MERGE,
        "base_branch": "main",
        "merge_commit_sha": None,
    }
    if warnings is not None:
        data["warnings"] = warnings
    backend.serve(STATUS, data)
    ran = run("status", "--repo", "acme/api", "--pr", "7", "--target", "head")
    assert ran.exit_code == 0, ran.output
    assert (
        f"Head now:    {PRE_MERGE} (pull request #7 moved while Celesto read its checks)"
        in ran.output.splitlines()
    )
    for moved in (POST_MERGE, PRE_MERGE[:7], True):
        backend.serve(
            STATUS, {**data, "pull_request": {**data["pull_request"], "head_moved_to": moved}}
        )
        ran = run("status", "--repo", "acme/api", "--pr", "7", "--target", "head", "--json")
        assert _error(ran)["code"] == "cloud_invalid_response"


@pytest.mark.parametrize("kind", ["check_runs", "statuses"])
def test_status_refuses_a_pass_counting_more_checks_than_the_backend_reads(
    backend: Backend, run: Runner, kind: str
) -> None:
    """The backend reads at most 1,000 check runs and 1,000 commit statuses for a commit; with
    more its evidence is incomplete, never passed. A passed answer counting 1,001 is not its."""
    rules = [_required(f"test-{n:03}", "passed", "success", n + 1) for n in range(100)]
    data = _answer("passed", POST_MERGE, "All 100 required checks passed.", rules)
    omitted = 1001 - data["counts"][kind]
    data["checks_omitted"] = omitted
    for key in (kind, "contexts", "failed"):
        data["counts"][key] += omitted
    assert data["counts"][kind] == 1001
    assert _verdict(backend, run, data) == (1, "cloud_invalid_response")
    # 1,000 is as many as the backend reads.
    data["checks_omitted"] -= 1
    for key in (kind, "contexts", "failed"):
        data["counts"][key] -= 1
    assert _verdict(backend, run, data) == (0, "passed")


@pytest.mark.parametrize(
    "earlier",
    [
        "in_progress",
        "queued",
        "completed",
        None,
        "",
        " ",
        "in-progress",
        "still running",
        "Success",
    ],
)
def test_status_refuses_a_pass_on_a_rerun_whose_earlier_run_never_finished(
    backend: Backend, run: Runner, earlier: str | None
) -> None:
    """GitHub reruns a workflow run only once it finished: a passing "lint" rerun whose earlier
    run is still running, queued, finished without a conclusion, or has a result that is none of
    GitHub's conclusions is not the backend's pass."""
    rule = _required("lint", "passed", "success", 3, attempts=2, earlier=[earlier])
    data = _answer("passed", POST_MERGE, "lint passed.", [rule])
    assert _verdict(backend, run, data) == (1, "cloud_invalid_response")
    rule = _required("lint", "passed", "success", 3, attempts=2, earlier=["failure"])
    assert _verdict(backend, run, _answer("passed", POST_MERGE, "lint passed.", [rule])) == (
        0,
        "passed",
    )
    # Nor is a passing optional GitHub Actions check listed beside it with such an earlier run.
    docs = {
        **_optional("check_run", "docs", 15368, "https://github.com/acme/api/runs/9", "passed"),
        "attempts": 2,
        "earlier": [earlier],
    }
    data = _answer("passed", POST_MERGE, "lint passed.", [rule], checks=[*_listed([rule]), docs])
    assert _verdict(backend, run, data) == (1, "cloud_invalid_response")
    data["checks"][-1]["earlier"] = ["failure"]
    data["counts"] = _counts(data["checks"])
    assert _verdict(backend, run, data) == (0, "passed")


@pytest.mark.parametrize(
    ("app_id", "app", "earlier", "verdict"),
    [
        # GitHub Actions' id with another app's name, or the reverse; no app named is no rerun.
        (15368, "other-ci", [], (1, "cloud_invalid_response")),
        (None, None, ["failure"], (1, "cloud_invalid_response")),
        (None, None, [], (0, "passed")),
        (999, "github-actions", [], (1, "cloud_invalid_response")),
        # Another app's check never reruns: its earlier failure may count too.
        (999, "other-ci", ["failure"], (1, "cloud_invalid_response")),
        (999, "other-ci", ["success"], (0, "passed")),
        (999, "other-ci", [], (0, "passed")),
        (15368, "github-actions", ["failure"], (0, "passed")),
    ],
)
def test_status_refuses_an_optional_pass_its_app_evidence_contradicts(
    backend: Backend,
    run: Runner,
    app_id: int | None,
    app: str | None,
    earlier: list[str],
    verdict: tuple[int, str],
) -> None:
    """A passing check no rule counts is never two apps', and one not from GitHub Actions passes
    only over earlier passes, as the backend lists it."""
    rule = _required("lint", "passed", "success", 3)
    docs = {
        **_optional("check_run", "docs", app_id, "https://github.com/acme/api/runs/9", "passed"),
        "app": app,
        "attempts": 1 + len(earlier),
        "earlier": earlier,
    }
    data = _answer("passed", POST_MERGE, "lint passed.", [rule], checks=[*_listed([rule]), docs])
    assert _verdict(backend, run, data) == verdict


def test_status_refuses_a_pass_that_leaves_out_its_permission(
    backend: Backend, run: Runner
) -> None:
    """A passed answer gives its permission as null: one without the field doesn't say that no
    permission was missing."""
    data = copy.deepcopy(PASSED)
    del data["permission"]
    assert _verdict(backend, run, data) == (1, "cloud_invalid_response")
