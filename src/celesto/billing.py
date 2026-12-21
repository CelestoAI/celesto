"""Read workspace credit and automatic purchases, and the public Cloud rate card."""

from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Any, TypedDict, TypeVar

import httpx
from pydantic import BaseModel, Field, StrictBool, TypeAdapter
from typing_extensions import Unpack

from _celesto_cloud_api.api.billing import (
    get_auto_topup_v1_billing_usage_auto_topup_get as auto_topup,
)
from _celesto_cloud_api.api.billing import (
    get_sandbox_sizes_v1_billing_sizes_get as sizes,
)
from _celesto_cloud_api.api.billing import (
    get_usage_overview_v1_billing_usage_overview_get as overview,
)
from _celesto_cloud_api.types import UNSET
from celesto._cloud import _CloudComputer, _resolve_cloud_connection
from celesto.exceptions import CloudOperationError

T = TypeVar("T")
_USD = Annotated[Decimal, Field(ge=0, allow_inf_nan=False)]


class _ConnectionOptions(TypedDict, total=False):
    api_key: str | None
    base_url: str
    organization_id: str | None


class Balance(BaseModel):
    """Prepaid credit after recorded usage, excluding trial and promotional credit."""

    available: StrictBool
    state: str = Field(pattern=r"^[a-z_]+$")
    prepaid_credit_remaining_usd: _USD | None = None


class Rate(BaseModel):
    """Hourly price for one named size, billed by the second."""

    id: str = Field(pattern=r"^[a-z0-9_-]+$")
    hourly_rate_usd: _USD


class AutoTopup(BaseModel):
    """The monthly limit and month-to-date total cover automatic purchases only."""

    enabled: StrictBool
    threshold_usd: _USD
    amount_usd: _USD
    monthly_limit_usd: _USD
    month_charged_usd: _USD
    monthly_limit_reached: StrictBool
    paused_reason: str | None = Field(default=None, pattern=r"^[a-z_]+$")


def _read(client: httpx.Client, request: dict[str, Any], schema: TypeAdapter[T]) -> T:
    """Use generated requests and expose only the fields needed for billing checks."""
    try:
        response = client.request(**request)
    except httpx.HTTPError as exc:
        raise CloudOperationError(
            f"Could not reach billing ({type(exc).__name__}). Check your connection and retry.",
            code="cloud_transport_error",
            side_effects="none",
        ) from None
    request_id = _CloudComputer._request_id(response.headers)
    if response.status_code != 200:
        raise _CloudComputer._api_error(
            response.status_code,
            response.content,
            retain_error_detail=False,
            request_id=request_id,
            operation="get",
        )
    try:
        return schema.validate_json(response.content, strict=True)
    except ValueError:
        raise CloudOperationError(
            "Celesto returned invalid billing data. Retry or run 'celesto update'.",
            code="cloud_invalid_response",
            request_id=request_id,
            side_effects="none",
        ) from None


class Billing:
    """Read-only Celesto Cloud billing checks. No check reserves future runtime."""

    @staticmethod
    def balance(**options: Unpack[_ConnectionOptions]) -> Balance:
        """Read the workspace's prepaid balance. A missing balance is distinct from zero."""
        transport = _CloudComputer(**options)
        with transport._client.get_httpx_client() as client:
            request = overview._get_kwargs(x_current_organization=transport._organization)
            return _read(client, request, TypeAdapter(Balance))

    @staticmethod
    def rates(*, base_url: str | None = None) -> list[Rate]:
        """Fetch public rates from the selected API without sending credentials."""
        if base_url is None:
            _, base_url = _resolve_cloud_connection()
        with httpx.Client(base_url=base_url, timeout=30) as client:
            request = sizes._get_kwargs(price_version=UNSET)
            return _read(client, request, TypeAdapter(Annotated[list[Rate], Field(min_length=1)]))

    @staticmethod
    def auto_topup(**options: Unpack[_ConnectionOptions]) -> AutoTopup:
        """Read automatic top-up settings and usage for the current UTC calendar month."""
        transport = _CloudComputer(**options)
        with transport._client.get_httpx_client() as client:
            request = auto_topup._get_kwargs(x_current_organization=transport._organization)
            return _read(client, request, TypeAdapter(AutoTopup))
