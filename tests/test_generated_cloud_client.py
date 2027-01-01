"""Contract tests that depend only on the generated cloud client."""

from importlib import import_module
from pkgutil import walk_packages
from typing import Any

import httpx
import pytest

import _celesto_cloud_api
from _celesto_cloud_api import AuthenticatedClient
from _celesto_cloud_api.api.billing import (
    get_ci_usage_v1_billing_usage_ci_get,
    get_usage_spend_v1_billing_usage_spend_get,
)
from _celesto_cloud_api.models.computer_response import ComputerResponse
from _celesto_cloud_api.models.usage_range_error_response import UsageRangeErrorResponse


def test_every_generated_module_imports() -> None:
    modules = list(
        walk_packages(_celesto_cloud_api.__path__, prefix=f"{_celesto_cloud_api.__name__}.")
    )

    assert modules
    for module in modules:
        import_module(module.name)


def test_authenticated_client_adds_bearer_token() -> None:
    client = AuthenticatedClient(
        base_url="https://api.example.test",
        token="test-token",
    )

    with client:
        assert client.get_httpx_client().headers["Authorization"] == "Bearer test-token"


def test_computer_response_round_trips_required_fields() -> None:
    payload = {
        "id": "cmp-test",
        "name": "test-computer",
        "status": "running",
        "vcpus": 2,
        "ram_mb": 2048,
        "disk_size_mb": 10240,
        "image": "ubuntu-desktop-24.04",
        "compute_location": {"provider": "aws", "region": "us-east-1", "country_code": "US"},
        "created_at": "2026-09-19T00:00:00Z",
    }

    computer = ComputerResponse.from_dict(payload)

    assert computer.id == "cmp-test"
    assert computer.to_dict() == payload


# Both 422 bodies the backend's exception handlers send for a usage range
# (CelestoAI/backend fix/usage-range-422-schema): a refused range, and a date
# the request could not read.
USAGE_REFUSALS = [
    {"detail": "to must not be before from", "status_code": 422},
    {"detail": "Date range is limited to 92 days", "status_code": 422},
    {
        "detail": "Validation error",
        "errors": [
            {
                "type": "date_from_datetime_parsing",
                "loc": ["query", "from"],
                "msg": "Input should be a valid date",
                "input": "2026-02-30",
            }
        ],
        "status_code": 422,
    },
]


@pytest.mark.parametrize("body", USAGE_REFUSALS)
@pytest.mark.parametrize(
    "endpoint",
    [get_ci_usage_v1_billing_usage_ci_get, get_usage_spend_v1_billing_usage_spend_get],
)
def test_usage_refusals_parse_as_the_declared_422(endpoint: Any, body: dict[str, Any]) -> None:
    client = AuthenticatedClient(base_url="https://api.example.test", token="test-token")
    client.set_httpx_client(
        httpx.Client(
            base_url="https://api.example.test",
            transport=httpx.MockTransport(lambda request: httpx.Response(422, json=body)),
        )
    )

    response = endpoint.sync_detailed(client=client)

    assert response.status_code == 422
    assert isinstance(response.parsed, UsageRangeErrorResponse)
    assert response.parsed.detail == body["detail"]
    assert response.parsed.to_dict() == body
