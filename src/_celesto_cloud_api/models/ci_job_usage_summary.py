from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeVar, BinaryIO, TextIO, TYPE_CHECKING, Generator

from attrs import define as _attrs_define
from attrs import field as _attrs_field

from ..types import UNSET, Unset

from typing import cast


T = TypeVar("T", bound="CIJobUsageSummary")


@_attrs_define
class CIJobUsageSummary:
    """
    Attributes:
        average_cpu_percent (float | None):
        peak_cpu_percent (float | None):
        peak_memory_used_mb (int | None):
    """

    average_cpu_percent: float | None
    peak_cpu_percent: float | None
    peak_memory_used_mb: int | None
    additional_properties: dict[str, Any] = _attrs_field(init=False, factory=dict)

    def to_dict(self) -> dict[str, Any]:
        average_cpu_percent: float | None
        average_cpu_percent = self.average_cpu_percent

        peak_cpu_percent: float | None
        peak_cpu_percent = self.peak_cpu_percent

        peak_memory_used_mb: int | None
        peak_memory_used_mb = self.peak_memory_used_mb

        field_dict: dict[str, Any] = {}
        field_dict.update(self.additional_properties)
        field_dict.update(
            {
                "average_cpu_percent": average_cpu_percent,
                "peak_cpu_percent": peak_cpu_percent,
                "peak_memory_used_mb": peak_memory_used_mb,
            }
        )

        return field_dict

    @classmethod
    def from_dict(cls: type[T], src_dict: Mapping[str, Any]) -> T:
        d = dict(src_dict)

        def _parse_average_cpu_percent(data: object) -> float | None:
            if data is None:
                return data
            return cast(float | None, data)

        average_cpu_percent = _parse_average_cpu_percent(d.pop("average_cpu_percent"))

        def _parse_peak_cpu_percent(data: object) -> float | None:
            if data is None:
                return data
            return cast(float | None, data)

        peak_cpu_percent = _parse_peak_cpu_percent(d.pop("peak_cpu_percent"))

        def _parse_peak_memory_used_mb(data: object) -> int | None:
            if data is None:
                return data
            return cast(int | None, data)

        peak_memory_used_mb = _parse_peak_memory_used_mb(d.pop("peak_memory_used_mb"))

        ci_job_usage_summary = cls(
            average_cpu_percent=average_cpu_percent,
            peak_cpu_percent=peak_cpu_percent,
            peak_memory_used_mb=peak_memory_used_mb,
        )

        ci_job_usage_summary.additional_properties = d
        return ci_job_usage_summary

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
