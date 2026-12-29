"""Exercise cloud create retries through the generated client and stub HTTP transport."""

import json
import time
from threading import Event
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from _celesto_cloud_api.client import AuthenticatedClient
from celesto import CloudAPIError, CloudComputer, CloudOperationError

Reply = httpx.Response | httpx.TransportError
Cloud = tuple[list[httpx.Request], list[Reply]]


@pytest.fixture
def cloud(monkeypatch: pytest.MonkeyPatch) -> Cloud:
    requests: list[httpx.Request] = []
    replies: list[Reply] = []

    def respond(transport: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        requests.append(request)
        reply = replies.pop(0)
        if isinstance(reply, httpx.TransportError):
            raise reply
        return reply

    monkeypatch.setenv("CELESTO_API_KEY", "test-key")
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", respond)
    return requests, replies


def computer(status: str) -> httpx.Response:
    return httpx.Response(
        201 if status == "creating" else 200,
        json={
            "id": "cloud-test",
            "name": "trial",
            "status": status,
            "vcpus": 2,
            "ram_mb": 2048,
            "disk_size_mb": 10240,
            "image": "ubuntu-desktop-24.04",
            "compute_location": {"provider": "aws", "region": "us-east-1", "country_code": "US"},
            "created_at": "2026-09-19T00:00:00Z",
        },
    )


@pytest.fixture
def capacity_clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    delays: list[float] = []
    monkeypatch.setattr(
        "celesto._cloud.time",
        SimpleNamespace(
            monotonic=lambda: sum(delays), time=lambda: sum(delays), sleep=delays.append
        ),
    )
    monkeypatch.setattr("celesto._cloud.random.uniform", lambda low, high: (low + high) / 2)
    return delays


def refusal(trace: str = "a", retry_after: str | None = None) -> httpx.Response:
    headers = {"x-request-id": trace * 32}
    if retry_after is not None:
        headers["retry-after"] = retry_after
    return httpx.Response(
        503, json={"detail": {"error_code": "capacity_unavailable"}}, headers=headers
    )


def test_capacity_retry_preserves_create_and_polls_once(
    cloud: Cloud, capacity_clock: list[float]
) -> None:
    requests, replies = cloud
    replies.extend(
        [
            refusal(retry_after="2"),
            refusal(retry_after="Thu, 01 Jan 1970 00:00:05 GMT"),
            computer("creating"),
            computer("running"),
        ]
    )
    comp = CloudComputer(size_id="micro", organization_id="org-test", startup_timeout=10).start()
    assert comp.id == "cloud-test"
    assert capacity_clock == [2, 3, 0.5]
    assert [r.method for r in requests] == ["POST", "POST", "POST", "GET"]
    assert [r.extensions["timeout"]["read"] for r in requests] == [10, 8, 5, 4.5]
    first = requests[0]
    assert first.headers["idempotency-key"]
    assert json.loads(first.content)["size_id"] == "micro"
    for request in requests[:3]:
        assert request.url.path == "/v1/computers"
        assert request.headers["x-current-organization"] == "org-test"
        assert request.headers["idempotency-key"] == first.headers["idempotency-key"]
        assert request.content == first.content
    replies.append(httpx.Response(200, json=[]))
    assert comp.published_ports() == []
    assert requests[-1].extensions["timeout"]["read"] == 30
    comp.close()


def _delay_client_setup(
    monkeypatch: pytest.MonkeyPatch, capacity_clock: list[float], setup_seconds: float
) -> None:
    get_client = AuthenticatedClient.get_httpx_client

    def slow_setup(client: AuthenticatedClient) -> httpx.Client:
        if not capacity_clock:
            capacity_clock.append(setup_seconds)
        return get_client(client)

    monkeypatch.setattr(AuthenticatedClient, "get_httpx_client", slow_setup)


@pytest.mark.parametrize("setup_seconds", [0.25, 1.0, 1.5])
def test_client_setup_counts_toward_startup_deadline(
    cloud: Cloud, capacity_clock: list[float], monkeypatch: pytest.MonkeyPatch, setup_seconds: float
) -> None:
    requests, replies = cloud
    _delay_client_setup(monkeypatch, capacity_clock, setup_seconds)
    replies.append(refusal())
    comp = CloudComputer(startup_timeout=1, capacity_retry_timeout=0)
    if setup_seconds < 1:
        with pytest.raises(CloudAPIError):
            comp.start()
        assert len(requests) == 1
        assert requests[0].extensions["timeout"]["read"] == 1 - setup_seconds
    else:
        with pytest.raises(CloudOperationError) as caught:
            comp.start()
        assert caught.value.code == "cloud_operation_timeout"
        assert caught.value.side_effects == "none"
        assert not requests


@pytest.mark.parametrize(("startup_timeout", "attempts"), [(2, 2), (1, 1)])
def test_retry_window_starts_at_first_post_and_respects_startup_deadline(
    cloud: Cloud,
    capacity_clock: list[float],
    monkeypatch: pytest.MonkeyPatch,
    startup_timeout: int,
    attempts: int,
) -> None:
    requests, replies = cloud
    _delay_client_setup(monkeypatch, capacity_clock, 0.5)
    replies.extend([refusal("a"), refusal("b")])
    with pytest.raises(CloudAPIError) as caught:
        CloudComputer(startup_timeout=startup_timeout, capacity_retry_timeout=1).start()
    # The 0.75s backoff fits the retry window, but needs 1.25s including setup.
    assert len(requests) == attempts
    assert caught.value.request_id == ("b" if attempts == 2 else "a") * 32


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="Requires a configurable local timezone")
def test_asctime_retry_after_uses_utc(cloud: Cloud, capacity_clock: list[float]) -> None:
    requests, replies = cloud
    replies.extend([refusal(retry_after="Thu Jan  1 00:00:05 1970"), refusal(retry_after="60")])
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setenv("TZ", "Asia/Kolkata")
            time.tzset()
            with pytest.raises(CloudAPIError):
                CloudComputer().start()
    finally:
        time.tzset()
    assert capacity_clock == [5]
    assert len(requests) == 2


@pytest.mark.parametrize(
    ("options", "retry_after", "delays"),
    [
        ({}, "invalid", [0.75, 1.5, 3, 6, 6, 6, 6]),
        ({"capacity_retry_timeout": 2}, None, [0.75]),
        ({"startup_timeout": 2}, None, [0.75]),
        ({"capacity_retry_timeout": 0}, None, []),
        ({}, "31", []),
    ],
)
def test_capacity_retry_budget_returns_last_error(
    cloud: Cloud,
    capacity_clock: list[float],
    options: dict[str, Any],
    retry_after: str | None,
    delays: list[float],
) -> None:
    requests, replies = cloud
    traces = "abcdef01"
    replies.extend(refusal(trace, retry_after) for trace in traces)
    with pytest.raises(CloudAPIError) as caught:
        CloudComputer(**options).start()
    assert capacity_clock == delays
    assert len(requests) == len(delays) + 1
    error = caught.value
    assert error.code == "capacity_unavailable" and error.side_effects == "none"
    assert error.request_id == traces[len(delays)] * 32
    assert error.idempotency_key == requests[0].headers["idempotency-key"]


def test_late_capacity_retry_wakeup_does_not_send_another_request(
    cloud: Cloud, capacity_clock: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    requests, replies = cloud
    replies.append(refusal())
    monkeypatch.setattr(
        "celesto._cloud.time.sleep", lambda delay: capacity_clock.append(delay + 0.5)
    )
    with pytest.raises(CloudAPIError) as caught:
        CloudComputer(startup_timeout=1).start()
    assert caught.value.request_id == "a" * 32
    assert capacity_clock == [1.25] and len(requests) == 1


@pytest.mark.parametrize("budget", [-1, True, float("nan"), float("inf")])
def test_invalid_capacity_retry_timeout(cloud: Cloud, budget: float) -> None:
    requests, _ = cloud
    with pytest.raises(ValueError, match="capacity_retry_timeout"):
        CloudComputer(capacity_retry_timeout=budget)
    assert not requests


@pytest.mark.parametrize(
    ("status", "code"),
    [(s, "capacity_unavailable") for s in (402, 403, 422, 429, 500)]
    + [(503, "placement_busy"), (503, "organization_busy"), (503, None)],
)
def test_only_capacity_refusals_are_retried(
    cloud: Cloud, capacity_clock: list[float], status: int, code: str | None
) -> None:
    requests, replies = cloud
    replies.append(httpx.Response(status, json={"detail": {"error_code": code}}))
    with pytest.raises(CloudAPIError) as caught:
        CloudComputer().start()
    assert caught.value.status_code == status
    assert len(requests) == 1 and not capacity_clock


def test_transport_failure_after_capacity_refusal_stops_retries(
    cloud: Cloud, capacity_clock: list[float]
) -> None:
    requests, replies = cloud
    replies.extend([refusal(), httpx.ReadTimeout("lost response")])
    with pytest.raises(CloudOperationError) as caught:
        CloudComputer().start()
    assert caught.value.side_effects == "unknown" and caught.value.request_id is None
    assert caught.value.idempotency_key == requests[0].headers["idempotency-key"]
    assert len(requests) == 2 and capacity_clock == [0.75]


@pytest.mark.parametrize("before", [True, False])
def test_cancel_capacity_retry(cloud: Cloud, monkeypatch: pytest.MonkeyPatch, before: bool) -> None:
    requests, replies = cloud
    replies.append(refusal())
    event = Event()
    if before:
        event.set()

    def cancel_during_wait(delay: float) -> bool:
        assert delay > 0
        event.set()
        return True

    monkeypatch.setattr(event, "wait", cancel_during_wait)
    with pytest.raises(CloudOperationError) as caught:
        CloudComputer(create_cancel_event=event).start()
    assert caught.value.code == "cloud_create_cancelled"
    assert len(requests) == (0 if before else 1)


def test_capacity_refusal_during_readiness_does_not_repeat_create(
    cloud: Cloud, capacity_clock: list[float]
) -> None:
    requests, replies = cloud
    replies.extend([computer("creating"), refusal(), computer("deleted")])
    with pytest.raises(CloudAPIError) as caught:
        CloudComputer().start()
    assert caught.value.code == "http_503"
    assert [r.method for r in requests] == ["POST", "GET", "DELETE"]


def test_cli_capacity_refusal_preserves_create_command(
    cloud: Cloud, capsys: pytest.CaptureFixture[str]
) -> None:
    from celesto.cli.main import main

    requests, replies = cloud
    replies.append(refusal(retry_after="60"))
    args = ["computer", "create", "--cloud", "--size", "micro", "--no-internet", "--json"]
    assert main(args) == 1
    error = json.loads(capsys.readouterr().out)["error"]
    assert "No host has room" in error["message"]
    assert "celesto " + " ".join(args) in error["recovery"]
    assert len(requests) == 1
