from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeVar, BinaryIO, TextIO, TYPE_CHECKING, Generator

from attrs import define as _attrs_define
from attrs import field as _attrs_field

from ..types import UNSET, Unset

from ..models.ci_job_usage_response_status import CIJobUsageResponseStatus
from ..types import UNSET, Unset
from typing import cast
from typing import Literal, cast

if TYPE_CHECKING:
    from ..models.ci_job_usage_point import CIJobUsagePoint
    from ..models.ci_job_usage_summary import CIJobUsageSummary


T = TypeVar("T", bound="CIJobUsageResponse")


@_attrs_define
class CIJobUsageResponse:
    """
    Attributes:
        status (CIJobUsageResponseStatus):
        started_at (None | str | Unset):
        completed_at (None | str | Unset):
        sample_interval_seconds (Literal[2] | Unset):  Default: 2.
        vcpu_count (int | None | Unset):
        memory_limit_mb (int | None | Unset):
        points (list[CIJobUsagePoint] | Unset):
        summary (CIJobUsageSummary | None | Unset):
    """

    status: CIJobUsageResponseStatus
    started_at: None | str | Unset = UNSET
    completed_at: None | str | Unset = UNSET
    sample_interval_seconds: Literal[2] | Unset = 2
    vcpu_count: int | None | Unset = UNSET
    memory_limit_mb: int | None | Unset = UNSET
    points: list[CIJobUsagePoint] | Unset = UNSET
    summary: CIJobUsageSummary | None | Unset = UNSET
    additional_properties: dict[str, Any] = _attrs_field(init=False, factory=dict)

    def to_dict(self) -> dict[str, Any]:
        from ..models.ci_job_usage_point import CIJobUsagePoint  # noqa: PLC0415
        from ..models.ci_job_usage_summary import CIJobUsageSummary  # noqa: PLC0415

        status = self.status.value

        started_at: None | str | Unset
        if isinstance(self.started_at, Unset):
            started_at = UNSET
        else:
            started_at = self.started_at

        completed_at: None | str | Unset
        if isinstance(self.completed_at, Unset):
            completed_at = UNSET
        else:
            completed_at = self.completed_at

        sample_interval_seconds = self.sample_interval_seconds

        vcpu_count: int | None | Unset
        if isinstance(self.vcpu_count, Unset):
            vcpu_count = UNSET
        else:
            vcpu_count = self.vcpu_count

        memory_limit_mb: int | None | Unset
        if isinstance(self.memory_limit_mb, Unset):
            memory_limit_mb = UNSET
        else:
            memory_limit_mb = self.memory_limit_mb

        points: list[dict[str, Any]] | Unset = UNSET
        if not isinstance(self.points, Unset):
            points = []
            for points_item_data in self.points:
                points_item = points_item_data.to_dict()
                points.append(points_item)

        summary: dict[str, Any] | None | Unset
        if isinstance(self.summary, Unset):
            summary = UNSET
        elif isinstance(self.summary, CIJobUsageSummary):
            summary = self.summary.to_dict()
        else:
            summary = self.summary

        field_dict: dict[str, Any] = {}
        field_dict.update(self.additional_properties)
        field_dict.update(
            {
                "status": status,
            }
        )
        if started_at is not UNSET:
            field_dict["started_at"] = started_at
        if completed_at is not UNSET:
            field_dict["completed_at"] = completed_at
        if sample_interval_seconds is not UNSET:
            field_dict["sample_interval_seconds"] = sample_interval_seconds
        if vcpu_count is not UNSET:
            field_dict["vcpu_count"] = vcpu_count
        if memory_limit_mb is not UNSET:
            field_dict["memory_limit_mb"] = memory_limit_mb
        if points is not UNSET:
            field_dict["points"] = points
        if summary is not UNSET:
            field_dict["summary"] = summary

        return field_dict

    @classmethod
    def from_dict(cls: type[T], src_dict: Mapping[str, Any]) -> T:
        from ..models.ci_job_usage_point import CIJobUsagePoint  # noqa: PLC0415
        from ..models.ci_job_usage_summary import CIJobUsageSummary  # noqa: PLC0415

        d = dict(src_dict)
        status = CIJobUsageResponseStatus(d.pop("status"))

        def _parse_started_at(data: object) -> None | str | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(None | str | Unset, data)

        started_at = _parse_started_at(d.pop("started_at", UNSET))

        def _parse_completed_at(data: object) -> None | str | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(None | str | Unset, data)

        completed_at = _parse_completed_at(d.pop("completed_at", UNSET))

        sample_interval_seconds = cast(
            Literal[2] | Unset, d.pop("sample_interval_seconds", UNSET)
        )
        if sample_interval_seconds != 2 and not isinstance(
            sample_interval_seconds, Unset
        ):
            raise ValueError(
                f"sample_interval_seconds must match const 2, got '{sample_interval_seconds}'"
            )

        def _parse_vcpu_count(data: object) -> int | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(int | None | Unset, data)

        vcpu_count = _parse_vcpu_count(d.pop("vcpu_count", UNSET))

        def _parse_memory_limit_mb(data: object) -> int | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(int | None | Unset, data)

        memory_limit_mb = _parse_memory_limit_mb(d.pop("memory_limit_mb", UNSET))

        _points = d.pop("points", UNSET)
        points: list[CIJobUsagePoint] | Unset = UNSET
        if _points is not UNSET:
            points = []
            for points_item_data in _points:
                points_item = CIJobUsagePoint.from_dict(points_item_data)

                points.append(points_item)

        def _parse_summary(data: object) -> CIJobUsageSummary | None | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            try:
                if not isinstance(data, dict):
                    raise TypeError()
                summary_type_0 = CIJobUsageSummary.from_dict(data)

                return summary_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(CIJobUsageSummary | None | Unset, data)

        summary = _parse_summary(d.pop("summary", UNSET))

        ci_job_usage_response = cls(
            status=status,
            started_at=started_at,
            completed_at=completed_at,
            sample_interval_seconds=sample_interval_seconds,
            vcpu_count=vcpu_count,
            memory_limit_mb=memory_limit_mb,
            points=points,
            summary=summary,
        )

        ci_job_usage_response.additional_properties = d
        return ci_job_usage_response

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
