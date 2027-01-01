"""Exercise the public billing SDK and CLI through HTTP requests."""

import json
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from celesto import Billing, CloudOperationError
from celesto.cli import _credentials
from celesto.cli.main import main


@pytest.fixture
def cloud(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, httpx.Response]:
    monkeypatch.setattr(_credentials, "CREDENTIALS_PATH", tmp_path / "credentials")
    monkeypatch.setenv("CELESTO_API_KEY", "test-key")
    responses: dict[str, httpx.Response] = {}

    def respond(client: httpx.Client, request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        if request.url.path == "/v1/billing/sizes":
            assert "authorization" not in request.headers
        else:
            assert request.headers["authorization"] == "Bearer test-key"
        if request.url.host == "api.example.test":
            assert request.headers["x-current-organization"] == "workspace"
        return responses.pop(request.url.path)

    monkeypatch.setattr(httpx.Client, "_send_single_request", respond)
    return responses


def test_prepaid_credit_is_exact_and_separate_from_rewards(
    cloud: dict[str, httpx.Response], capsys: pytest.CaptureFixture[str]
) -> None:
    data = {
        "available": True,
        "state": "paid",
        "prepaid_credit_remaining_usd": "12.345678901234567891",
        "promotional_credit_remaining_usd": "25",
    }
    cloud["/v1/billing/usage-overview"] = httpx.Response(200, json=data)
    balance = Billing.balance(base_url="https://api.example.test", organization_id="workspace")
    assert balance.prepaid_credit_remaining_usd == Decimal("12.345678901234567891")
    cloud["/v1/billing/usage-overview"] = httpx.Response(200, json=data)
    assert main(["billing", "balance", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["command"] == "billing.balance"
    assert result["data"]["prepaid_credit_remaining_usd"] == "12.345678901234567891"


@pytest.mark.parametrize(("amount", "display"), [(None, "unavailable"), ("0", "$0")])
def test_distinguish_missing_credit_from_zero(
    cloud: dict[str, httpx.Response],
    capsys: pytest.CaptureFixture[str],
    amount: str | None,
    display: str,
) -> None:
    cloud["/v1/billing/usage-overview"] = httpx.Response(
        200, json={"available": True, "state": "paid", "prepaid_credit_remaining_usd": amount}
    )
    assert main(["billing", "balance"]) == 0
    assert display in capsys.readouterr().out


def test_rates_are_public(
    cloud: dict[str, httpx.Response],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CELESTO_API_KEY")
    rates = [{"id": "micro", "hourly_rate_usd": "0.015"}]
    cloud["/v1/billing/sizes"] = httpx.Response(200, json=rates)
    assert main(["billing", "rates", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["rates"] == rates


def test_rates_follow_saved_login_without_sending_credentials(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("CELESTO_API_KEY", raising=False)
    monkeypatch.setattr(_credentials, "CREDENTIALS_PATH", tmp_path / "credentials")
    _credentials.write_credentials(api_key="test-key", email="", base_url="https://saved.test")
    hosts: list[str] = []

    def respond(client: httpx.Client, request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        assert "authorization" not in request.headers
        return httpx.Response(200, json=[{"id": "large", "hourly_rate_usd": "0.08"}])

    monkeypatch.setattr(httpx.Client, "_send_single_request", respond)
    assert main(["billing", "rates", "--json"]) == 0
    Billing.rates(base_url="https://explicit.test")
    monkeypatch.setenv("CELESTO_API_KEY", "environment-key")
    Billing.rates()
    assert hosts == ["saved.test", "explicit.test", "api.celesto.ai"]


@pytest.mark.parametrize("action", ["balance", "auto-topup"])
def test_invalid_saved_url_returns_login_error(
    cloud: dict[str, httpx.Response],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    action: str,
) -> None:
    monkeypatch.delenv("CELESTO_API_KEY")
    _credentials.CREDENTIALS_PATH.write_text(json.dumps({"api_key": "test-key", "base_url": 7}))
    assert main(["billing", action, "--json"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["command"] == f"billing.{action}"
    assert result["error"]["code"] == "not_logged_in"
    assert "celesto auth login" in result["error"]["message"]


def test_auto_topup_limits_exclude_manual_purchases_and_omit_card(
    cloud: dict[str, httpx.Response], capsys: pytest.CaptureFixture[str]
) -> None:
    data = {
        "enabled": True,
        "threshold_usd": "10.00",
        "amount_usd": "25.00",
        "monthly_limit_usd": "250.00",
        "month_charged_usd": "250.00",
        "monthly_limit_reached": True,
        "paused_reason": None,
    }
    path = "/v1/billing/usage-auto-topup"
    cloud[path] = httpx.Response(200, json={**data, "payment_method_label": "private"})
    assert main(["billing", "auto-topup", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"] == data
    cloud[path] = httpx.Response(200, json=data)
    assert main(["billing", "auto-topup"]) == 0
    output = capsys.readouterr().out
    assert "Manual purchases are excluded" in output
    assert "exceed the monthly limit" in output


def test_scoped_key_has_actionable_error_without_response_body(
    cloud: dict[str, httpx.Response], capsys: pytest.CaptureFixture[str]
) -> None:
    detail = {"error_code": "api_key_endpoint_not_allowed", "message": "sensitive"}
    cloud["/v1/billing/usage-overview"] = httpx.Response(403, json={"detail": detail})
    assert main(["billing", "balance", "--json"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["error"]["code"] == "api_key_endpoint_not_allowed"
    assert "celesto auth login" in result["error"]["message"]
    assert "sensitive" not in str(result)


def test_invalid_balance_is_an_error(cloud: dict[str, httpx.Response]) -> None:
    cloud["/v1/billing/usage-overview"] = httpx.Response(
        200, json={"available": True, "state": "paid", "prepaid_credit_remaining_usd": "NaN"}
    )
    with pytest.raises(CloudOperationError, match="invalid billing data"):
        Billing.balance()
