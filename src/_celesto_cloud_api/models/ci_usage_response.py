from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeVar, BinaryIO, TextIO, TYPE_CHECKING, Generator

from attrs import define as _attrs_define
from attrs import field as _attrs_field

from ..types import UNSET, Unset

from typing import cast
import datetime

if TYPE_CHECKING:
    from ..models.ci_usage_day_response import CIUsageDayResponse
    from ..models.running_ci_runner_response import RunningCIRunnerResponse
    from ..models.spend_by_repository_response import SpendByRepositoryResponse


T = TypeVar("T", bound="CIUsageResponse")


@_attrs_define
class CIUsageResponse:
    """Billed CI runtime and its estimated cost over a UTC day range: the CI part of ``UsageSpendResponse``.

    A runner is billed only while its assigned job runs; queueing, boot,
    waiting for a job, teardown and spare runners are free. Totals come from
    the same rollup as the spend page (recomputed every 15 minutes, cached for
    up to 5 more). Costs are estimates at list rates, before trial, reward or
    prepaid credit applies; they are not an invoice or a balance.

        Attributes:
            from_day (datetime.date):
            to_day (datetime.date):
            billed_seconds (int):
            estimated_cost_usd (str):
            daily (list[CIUsageDayResponse]): Days with billed CI runtime, oldest first
            by_repository (list[SpendByRepositoryResponse]):
            running_now (list[RunningCIRunnerResponse]): Read live. The totals may already include part of their time; never
                add the two
    """

    from_day: datetime.date
    to_day: datetime.date
    billed_seconds: int
    estimated_cost_usd: str
    daily: list[CIUsageDayResponse]
    by_repository: list[SpendByRepositoryResponse]
    running_now: list[RunningCIRunnerResponse]
    additional_properties: dict[str, Any] = _attrs_field(init=False, factory=dict)

    def to_dict(self) -> dict[str, Any]:
        from ..models.ci_usage_day_response import CIUsageDayResponse  # noqa: PLC0415
        from ..models.running_ci_runner_response import RunningCIRunnerResponse  # noqa: PLC0415
        from ..models.spend_by_repository_response import SpendByRepositoryResponse  # noqa: PLC0415

        from_day = self.from_day.isoformat()

        to_day = self.to_day.isoformat()

        billed_seconds = self.billed_seconds

        estimated_cost_usd = self.estimated_cost_usd

        daily = []
        for daily_item_data in self.daily:
            daily_item = daily_item_data.to_dict()
            daily.append(daily_item)

        by_repository = []
        for by_repository_item_data in self.by_repository:
            by_repository_item = by_repository_item_data.to_dict()
            by_repository.append(by_repository_item)

        running_now = []
        for running_now_item_data in self.running_now:
            running_now_item = running_now_item_data.to_dict()
            running_now.append(running_now_item)

        field_dict: dict[str, Any] = {}
        field_dict.update(self.additional_properties)
        field_dict.update(
            {
                "from_day": from_day,
                "to_day": to_day,
                "billed_seconds": billed_seconds,
                "estimated_cost_usd": estimated_cost_usd,
                "daily": daily,
                "by_repository": by_repository,
                "running_now": running_now,
            }
        )

        return field_dict

    @classmethod
    def from_dict(cls: type[T], src_dict: Mapping[str, Any]) -> T:
        from ..models.ci_usage_day_response import CIUsageDayResponse  # noqa: PLC0415
        from ..models.running_ci_runner_response import RunningCIRunnerResponse  # noqa: PLC0415
        from ..models.spend_by_repository_response import SpendByRepositoryResponse  # noqa: PLC0415

        d = dict(src_dict)
        from_day = datetime.date.fromisoformat(d.pop("from_day"))

        to_day = datetime.date.fromisoformat(d.pop("to_day"))

        billed_seconds = d.pop("billed_seconds")

        estimated_cost_usd = d.pop("estimated_cost_usd")

        daily = []
        _daily = d.pop("daily")
        for daily_item_data in _daily:
            daily_item = CIUsageDayResponse.from_dict(daily_item_data)

            daily.append(daily_item)

        by_repository = []
        _by_repository = d.pop("by_repository")
        for by_repository_item_data in _by_repository:
            by_repository_item = SpendByRepositoryResponse.from_dict(
                by_repository_item_data
            )

            by_repository.append(by_repository_item)

        running_now = []
        _running_now = d.pop("running_now")
        for running_now_item_data in _running_now:
            running_now_item = RunningCIRunnerResponse.from_dict(running_now_item_data)

            running_now.append(running_now_item)

        ci_usage_response = cls(
            from_day=from_day,
            to_day=to_day,
            billed_seconds=billed_seconds,
            estimated_cost_usd=estimated_cost_usd,
            daily=daily,
            by_repository=by_repository,
            running_now=running_now,
        )

        ci_usage_response.additional_properties = d
        return ci_usage_response

    @property
    def additional_keys(self) -> list[str]:
        return list(self.additional_properties.keys())

    def __getitem__(self, key: str) -> Any:
        return self.additional_properties[key]

    def __setitem__(self, key: str, value: Any) -> None:
        self.additional_properties[key] = value

    def __delitem__(self, key: str) -> None:
        del self.additional_properties[key]

    def __contains__(self, key: str) -> bool:
        return key in self.additional_properties
